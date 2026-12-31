import asyncio
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.client.auth import OAuthClientProvider, OAuthFlowError
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata

from odoo_mcp import server
from odoo_mcp.remote import RemoteConfig, build_app

from .fakes import CALLBACK, CLIENT_ID, CLIENT_SECRET, FakeKeycloak, FakeOdoo, free_port, serve

READ_TOOLS = {"search_records", "read_record", "list_models", "get_model_fields", "get_model_doc"}
WRITE_TOOLS = {"create_record", "update_records", "delete_records", "call_method"}


class Env:
    def __init__(self, url, keycloak, odoo, keys_dir):
        self.url, self.keycloak, self.odoo, self.keys_dir = url, keycloak, odoo, keys_dir

    async def rpc(self, token, method, params=None, **headers):
        headers = {"Accept": "application/json, text/event-stream", **headers}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with httpx.AsyncClient() as client:
            return await client.post(
                self.url,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers=headers,
            )

    async def call(self, token, tool, **arguments):
        response = await self.rpc(token, "tools/call", {"name": tool, "arguments": arguments})
        assert response.status_code == 200, response.text
        return response.json()["result"]


@pytest.fixture
def make_env(tmp_path, monkeypatch):
    stack = []

    def make(**overrides) -> Env:
        ports = [free_port() for _ in range(3)]
        url = f"http://127.0.0.1:{ports[0]}/mcp"
        keycloak, odoo = FakeKeycloak(ports[1], audience=url), FakeOdoo()
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()
        (keys_dir / keycloak.user["sub"]).write_text("marc-key\n")
        monkeypatch.setenv("ODOO_URL", f"http://127.0.0.1:{ports[2]}")
        # A key left in the environment must never be used for a remote caller.
        monkeypatch.setenv("ODOO_API_KEY", "env-key")
        monkeypatch.setattr(server, "_client_provider", server._client_provider)
        config = RemoteConfig(
            public_url=url,
            issuer=keycloak.issuer,
            client_id=CLIENT_ID,
            keys_dir=keys_dir,
            jwks_url=f"{keycloak.issuer}/protocol/openid-connect/certs",
            **overrides,
        )
        for app, port in ((keycloak.app, ports[1]), (odoo.app, ports[2]), (build_app(config), ports[0])):
            stack.append(serve(app, port))
        return Env(url, keycloak, odoo, keys_dir)

    yield make
    for running, _thread in stack:
        running.should_exit = True
    for _running, thread in stack:
        thread.join(timeout=10)


@pytest.fixture
def env(make_env):
    return make_env()


# -- Discovery ---------------------------------------------------------------


async def test_401_points_to_metadata_that_names_this_exact_url(env):
    response = await env.rpc(None, "tools/list")
    assert response.status_code == 401
    header = response.headers["www-authenticate"]
    metadata_url = header.split('resource_metadata="')[1].split('"')[0]
    async with httpx.AsyncClient() as client:
        metadata = (await client.get(metadata_url)).json()
    assert metadata["resource"] == env.url
    assert metadata["authorization_servers"] == [env.keycloak.issuer]
    assert metadata["scopes_supported"] == ["openid"]


# -- The whole sign-in, with the MCP SDK's own OAuth client -------------------


class _Storage:
    """Holds the client ID and secret an owner enters by hand."""

    def __init__(self):
        self.tokens = None
        self.client = OAuthClientInformationFull(
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
            redirect_uris=[CALLBACK],
            token_endpoint_auth_method="client_secret_post",
        )

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, info):
        self.client = info


async def _sign_in_and_search(env):
    redirect = {}

    async def open_browser(url):
        async with httpx.AsyncClient() as client:
            location = (await client.get(url)).headers["location"]
        redirect.update({k: v[0] for k, v in parse_qs(urlsplit(location).query).items()})

    async def wait_for_callback():
        if "error" in redirect:
            raise OAuthFlowError(redirect["error"])
        return redirect["code"], redirect["state"]

    auth = OAuthClientProvider(
        server_url=env.url,
        client_metadata=OAuthClientMetadata(redirect_uris=[CALLBACK], client_name="Claude"),
        storage=_Storage(),
        redirect_handler=open_browser,
        callback_handler=wait_for_callback,
    )
    async with httpx.AsyncClient(auth=auth) as http:
        async with streamable_http_client(env.url, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {tool.name for tool in (await session.list_tools()).tools}
                result = await session.call_tool(
                    "search_records", {"model": "project.task", "fields": ["name"], "limit": 5}
                )
    return tools, result


@pytest.mark.parametrize("resource_indicators", [False, True])
async def test_sign_in_then_read_odoo(env, resource_indicators):
    env.keycloak.resource_indicators = resource_indicators
    async with asyncio.timeout(20):
        tools, result = await _sign_in_and_search(env)
    assert tools == READ_TOOLS
    assert not result.isError
    assert "seen by marc-key" in result.content[0].text
    assert env.odoo.calls == [
        {
            "model": "project.task",
            "method": "search_read",
            "key": "marc-key",
            "body": {"fields": ["name"], "limit": 5},
        }
    ]
    request = env.keycloak.auth_requests[0]
    assert (request["resource"], request["scope"]) == (env.url, "openid")


# -- Tokens that must be refused ---------------------------------------------


async def test_good_token_is_accepted(env):
    assert (await env.rpc(env.keycloak.access_token(), "tools/list")).status_code == 200


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"aud": "account"}, id="no audience mapper"),
        pytest.param({"aud": None}, id="no audience at all"),
        pytest.param({"aud": "https://other.example.com/mcp"}, id="another server"),
        pytest.param({"azp": "grafana"}, id="another client, same audience"),
        pytest.param({"typ": "ID"}, id="ID token"),
        pytest.param({"iss": "https://kc.example.com/realms/customers"}, id="another realm"),
        pytest.param({"exp": int(time.time()) - 60}, id="expired"),
        pytest.param({"exp": None}, id="never expires"),
        pytest.param({"sub": None}, id="no sub, basic scope missing"),
    ],
)
async def test_wrong_token_is_refused(env, changes):
    response = await env.rpc(env.keycloak.access_token(**changes), "tools/list")
    assert response.status_code == 401


async def test_forged_tokens_are_refused(env):
    keycloak = env.keycloak
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = keycloak.key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header, payload, _ = keycloak.access_token().split(".")
    claims = jwt.decode(keycloak.access_token(), options={"verify_signature": False})
    hmac = jwt.api_jws.PyJWS()
    hmac.unregister_algorithm("HS256")

    class RawHMAC(jwt.algorithms.HMACAlgorithm):
        def prepare_key(self, key):  # skip PyJWT's refusal to sign with a PEM
            return key

    hmac.register_algorithm("HS256", RawHMAC(RawHMAC.SHA256))
    forged = {
        "wrong key": keycloak.access_token(key=stranger),
        "alg none": jwt.encode(claims, None, algorithm="none", headers={"kid": "k1"}),
        "public key as HMAC secret": hmac.encode(
            json.dumps(claims).encode(), public_pem, algorithm="HS256", headers={"kid": "k1"}
        ),
        "signature cut off": f"{header}.{payload}.",
        "not a token": "abc",
    }
    for name, token in forged.items():
        assert (await env.rpc(token, "tools/list")).status_code == 401, name


async def test_keycloak_down_is_not_reported_as_a_bad_token(env):
    token = env.keycloak.access_token()
    env.keycloak.app.router.routes = []
    assert (await env.rpc(token, "tools/list")).status_code == 500


# -- Who acts as whom in Odoo ------------------------------------------------


async def test_person_without_a_key_reaches_nothing(env):
    token = env.keycloak.access_token(sub="11111111-2222-3333-4444-555555555555")
    result = await env.call(token, "search_records", model="project.task")
    assert result["isError"]
    assert "11111111-2222-3333-4444-555555555555" in result["content"][0]["text"]
    assert env.odoo.calls == []


@pytest.mark.parametrize("sub", ["../secret", "..", ".", "a/b", ""])
async def test_sub_cannot_leave_the_keys_directory(env, sub):
    (env.keys_dir.parent / "secret").write_text("other-key")
    response = await env.rpc(
        env.keycloak.access_token(sub=sub),
        "tools/call",
        {"name": "search_records", "arguments": {"model": "project.task"}},
    )
    assert response.status_code == 401 or response.json()["result"]["isError"]
    assert env.odoo.calls == []


async def test_simultaneous_callers_keep_their_own_identity(env):
    people = [f"person-{n}" for n in range(20)]
    for person in people:
        (env.keys_dir / person).write_text(f"key-of-{person}")
    results = await asyncio.gather(
        *(
            env.call(env.keycloak.access_token(sub=person), "search_records", model="project.task")
            for person in people * 3
        )
    )
    for person, result in zip(people * 3, results):
        assert f'"seen by key-of-{person}"' in result["content"][0]["text"]


async def test_key_changes_apply_without_restart(env):
    token = env.keycloak.access_token()
    key_file = env.keys_dir / env.keycloak.user["sub"]
    for key in ("marc-key", "rotated"):
        key_file.write_text(key)
        await env.call(token, "search_records", model="project.task")
        assert env.odoo.calls[-1]["key"] == key
    key_file.unlink()
    assert (await env.call(token, "search_records", model="project.task"))["isError"]


async def test_log_says_who_called_what_but_never_the_data(env, caplog):
    caplog.set_level("INFO", logger="odoo_mcp.remote")
    token = env.keycloak.access_token()
    await env.call(token, "search_records", model="project.task", domain=[["name", "=", "private"]])
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("call ")]
    assert "tool='search_records' model='project.task'" in line and "user='marc'" in line
    for secret in ("private", "marc-key", token):
        assert secret not in caplog.text


# -- Read-only ---------------------------------------------------------------


@pytest.mark.parametrize("tool", sorted(WRITE_TOOLS))
async def test_write_tools_do_not_exist_by_default(env, tool):
    result = await env.call(
        env.keycloak.access_token(), tool, model="res.partner", ids=[1], values={}, method="unlink"
    )
    assert result["isError"]
    assert "Unknown tool" in result["content"][0]["text"]
    assert env.odoo.calls == []


@pytest.mark.parametrize(
    "model", ["res.partner/unlink?", "res.partner/unlink#", "../../web", "..", "res.partner%2Funlink"]
)
async def test_model_name_cannot_turn_a_read_into_a_write(env, model):
    result = await env.call(env.keycloak.access_token(), "read_record", model=model, ids=[1])
    assert result["isError"]
    assert env.odoo.calls == []


async def test_writes_can_be_allowed(make_env):
    env = make_env(allow_writes=True)
    listed = (await env.rpc(env.keycloak.access_token(), "tools/list")).json()["result"]["tools"]
    assert {tool["name"] for tool in listed} == READ_TOOLS | WRITE_TOOLS


def test_local_mode_still_offers_every_tool():
    assert {tool.name for tool in server.mcp._tool_manager.list_tools()} == READ_TOOLS | WRITE_TOOLS


# -- Transport and configuration ---------------------------------------------


async def test_other_hosts_and_origins_are_refused(env):
    token = env.keycloak.access_token()
    assert (await env.rpc(token, "tools/list", Host="evil.example.com")).status_code == 421
    assert (await env.rpc(token, "tools/list", Origin="https://evil.example.com")).status_code == 403


async def test_health_check_needs_no_sign_in(env):
    async with httpx.AsyncClient() as client:
        response = await client.get(env.url.replace("/mcp", "/healthz"))
    assert (response.status_code, response.text) == (200, "ok")


@pytest.mark.parametrize(
    "changes",
    [
        {"ODOO_MCP_PUBLIC_URL": "http://odoo-mcp.example.com/mcp"},
        {"ODOO_MCP_PUBLIC_URL": "https://odoo-mcp.example.com"},
        {"ODOO_MCP_PUBLIC_URL": "https://odoo-mcp.example.com/mcp/"},
        {"ODOO_MCP_PUBLIC_URL": "https://Odoo-MCP.example.com/mcp"},
        {"ODOO_MCP_ISSUER": "https://sso.example.com/realms/bemade/"},
        {"ODOO_MCP_CLIENT_ID": ""},
    ],
)
def test_bad_configuration_stops_the_start(monkeypatch, changes):
    good = {
        "ODOO_URL": "https://odoo.example.com",
        "ODOO_MCP_PUBLIC_URL": "https://odoo-mcp.example.com/mcp",
        "ODOO_MCP_ISSUER": "https://sso.example.com/realms/bemade",
        "ODOO_MCP_CLIENT_ID": CLIENT_ID,
    }
    for name, value in good.items():
        monkeypatch.setenv(name, value)
    assert not RemoteConfig.from_env().allow_writes
    for name, value in changes.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        RemoteConfig.from_env()
