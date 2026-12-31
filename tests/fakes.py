"""Stand-ins for Keycloak and Odoo, served over real HTTP.

FakeKeycloak follows Keycloak's behaviour as read in its source: the shape of
its access and ID tokens, scopes refused when the client doesn't have them,
`resource` ignored unless the resource-indicators feature is on, and the
audience added by a mapper on the client. It signs in one fixed user without a
login page. It is not a substitute for a test against a real Keycloak.
"""

import base64
import hashlib
import json
import socket
import threading
import time
import uuid
from urllib.parse import parse_qs, urlencode

import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

CLIENT_ID = "claude-odoo"
CLIENT_SECRET = "test-only-secret"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"


_SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    return server, thread


class FakeKeycloak:
    def __init__(self, port: int, audience: str):
        self.issuer = f"http://127.0.0.1:{port}/realms/bemade"
        self.audience = audience
        self.optional_scopes = {"offline_access"}
        self.resource_indicators = False
        self.user = {"sub": str(uuid.uuid4()), "preferred_username": "marc"}
        self.key = _SIGNING_KEY
        self.codes: dict[str, dict] = {}
        self.auth_requests: list[dict] = []
        base = "/realms/bemade"
        oidc = f"{base}/protocol/openid-connect"
        self.app = Starlette(
            routes=[
                Route(f"{base}/.well-known/openid-configuration", self.metadata),
                Route(f"/.well-known/oauth-authorization-server{base}", self.metadata),
                Route(f"{oidc}/certs", self.certs),
                Route(f"{oidc}/auth", self.authorize),
                Route(f"{oidc}/token", self.token, methods=["POST"]),
            ]
        )

    async def metadata(self, _request: Request):
        oidc = f"{self.issuer}/protocol/openid-connect"
        return JSONResponse(
            {
                "issuer": self.issuer,
                "authorization_endpoint": f"{oidc}/auth",
                "token_endpoint": f"{oidc}/token",
                "jwks_uri": f"{oidc}/certs",
                "registration_endpoint": f"{self.issuer}/clients-registrations/openid-connect",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "scopes_supported": ["openid", "basic", "profile", "email", "offline_access"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
                "code_challenge_methods_supported": ["plain", "S256"],
            }
        )

    async def certs(self, _request: Request):
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return JSONResponse({"keys": [jwk | {"kid": "k1", "use": "sig", "alg": "RS256"}]})

    async def authorize(self, request: Request):
        query = dict(request.query_params)
        self.auth_requests.append(query)
        if query["client_id"] != CLIENT_ID or query["redirect_uri"] != CALLBACK:
            return JSONResponse({"error": "invalid_request"}, status_code=400)

        def back(**params):
            return RedirectResponse(f"{CALLBACK}?{urlencode(params | {'state': query['state'], 'iss': self.issuer})}")

        # Like Keycloak, split on each space: a leading one gives an empty scope.
        scopes = set(query["scope"].split(" ")) if "scope" in query else set()
        if scopes - {"openid", "basic", "profile", "email"} - self.optional_scopes:
            return back(error="invalid_scope")
        if query.get("code_challenge_method") != "S256":
            return back(error="invalid_request")
        if self.resource_indicators and query.get("resource") != self.audience:
            return back(error="invalid_target")
        code = uuid.uuid4().hex
        self.codes[code] = query
        return back(code=code)

    async def token(self, request: Request):
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        client_id, secret = form.get("client_id"), form.get("client_secret")
        basic = request.headers.get("authorization", "")
        if basic.startswith("Basic "):
            client_id, secret = base64.b64decode(basic[6:]).decode().split(":", 1)
        if (client_id, secret) != (CLIENT_ID, CLIENT_SECRET):
            return JSONResponse({"error": "unauthorized_client"}, status_code=401)
        query = self.codes.pop(form.get("code", ""), None)
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if query is None or query["code_challenge"] != challenge:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse(
            {
                "access_token": self.access_token(),
                "refresh_token": "opaque",
                "token_type": "Bearer",
                "expires_in": 300,
                "scope": "openid email profile",
            }
        )

    def access_token(self, *, key=None, algorithm="RS256", **changes) -> str:
        """An access token as Keycloak issues it. A change to None drops the claim."""
        now = int(time.time())
        claims = {
            "exp": now + 300,
            "iat": now,
            "jti": f"onrtac:{uuid.uuid4()}",
            "iss": self.issuer,
            "aud": [self.audience, "account"],
            "typ": "Bearer",
            "azp": CLIENT_ID,
            "sid": uuid.uuid4().hex,
            "acr": "1",
            "realm_access": {"roles": ["offline_access", "default-roles-bemade"]},
            "scope": "openid email profile",
            **self.user,
            **changes,
        }
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, key or self.key, algorithm=algorithm, headers={"kid": "k1"})


class FakeOdoo:
    """Records each JSON-2 call, and answers with the key that made it."""

    def __init__(self):
        self.calls: list[dict] = []
        self.app = Starlette(
            routes=[Route("/json/2/{model}/{method}", self.call, methods=["POST"])]
        )

    async def call(self, request: Request):
        key = request.headers["authorization"].removeprefix("Bearer ")
        self.calls.append({**request.path_params, "key": key, "body": await request.json()})
        return JSONResponse([{"id": 1, "name": f"seen by {key}"}])
