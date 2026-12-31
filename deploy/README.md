# Remote mode: Odoo as a Claude connector

`odoo-mcp --http` serves the read-only tools over HTTPS (Streamable HTTP), with
sign-in through Keycloak. `odoo-mcp` without arguments is unchanged: local, over
stdio, with every tool.

```
Claude ──1. no token: 401──▶ odoo-mcp ──5. that person's API key──▶ Odoo
   │  ◀─ "sign in at Keycloak" ─┘  ▲
   │                               │ 4. access token (checked on every call)
   └──2. person signs in──▶ Keycloak ──3. token for this server only
```

The server refuses a token unless Keycloak signed it, for this realm, for the
`claude-odoo` client, with this server's URL as audience, and it is an access
token that has not expired. The person it names is then mapped to **their own**
Odoo API key. No key, no Odoo.

## What you need first

- A hostname for the server, say `odoo-mcp.example.com`, with a public `A`
  record. Claude's servers connect from the internet, over IPv4, from
  `160.79.104.0/21`.
- Keycloak reachable from that same range too: Claude calls its discovery and
  token endpoints directly. A VPN-only or IP-filtered Keycloak won't work.
- The two exact strings below. They are compared character by character.

| | Example | Where it goes |
| - | - | - |
| Public URL | `https://odoo-mcp.example.com/mcp` | Claude, `ODOO_MCP_PUBLIC_URL`, the audience mapper |
| Issuer | `https://sso.example.com/realms/bemade` | `ODOO_MCP_ISSUER` |

Read the issuer from the realm itself:
`curl -s https://sso.example.com/realms/bemade/.well-known/openid-configuration | jq -r .issuer`

## 1. Keycloak client

Edit the audience in [`keycloak-client.json`](keycloak-client.json) to your
public URL. Then, in the staff realm: **Clients > Import client**, choose the
file, save. Keycloak generates the secret; it is on the **Credentials** tab.

What the file sets, if you would rather click through or keep it in your own
Keycloak-as-code:

| Setting | Value | Why |
| - | - | - |
| Client authentication | On (confidential) | A stolen refresh token is useless without the secret |
| Flows | Standard flow only | |
| Valid redirect URI | `https://claude.ai/api/mcp/auth_callback`, no wildcard | Claude's web, desktop and mobile apps |
| PKCE method | `S256` | Claude always sends it |
| Default client scopes | `basic`, `profile` | Since Keycloak 25, `basic` carries `sub`; without it every token is refused |
| Optional client scopes | `offline_access` | Claude asks for it because Keycloak advertises it. If the client lacks it, sign-in ends in `invalid_scope` |
| Audience mapper | Included Custom Audience = public URL, in the access token | This is what ties tokens to this server |

Keep the mapper on this client, not on a realm default scope: there it would
give every client in the realm tokens that name this server. (The server would
still refuse them, as it also checks the client.)

People need the realm role `offline_access`, which Keycloak grants by default.

**The `resource` parameter.** Claude sends the server's URL as `resource`.
Keycloak ignores it unless its experimental `resource-indicators` feature is
on, which is why the audience comes from a mapper. If you do have that feature
on, Keycloak answers `invalid_target` until a client with the attribute
`resource_url` = public URL exists, and the audience mapper must then use
*Included Client Audience* pointing to that client. See Keycloak's guide,
<https://www.keycloak.org/securing-apps/mcp-authz-server>.

This setup needs no experimental Keycloak feature and no open client
registration.

## 2. Odoo API keys

For each person who may use the connector:

1. In Odoo, signed in **as the user Claude should act as**: Preferences >
   Security > Add API Key. Odoo makes non-administrators choose an expiry date,
   up to the longest duration one of their groups allows.
2. In Keycloak, **Users > the person > Details**, copy the **ID** (a UUID).
3. Add an entry `<ID>: <API key>` to the Secret `odoo-mcp-keys`, with whatever
   you use for secrets.

A person who signs in without an entry gets an error that states their ID, and
reaches nothing. Adding, changing or removing an entry needs no restart; it
applies once the kubelet has synced the Secret, usually within a minute or two.

`get_model_doc` also needs the Odoo group that allows reading the API
documentation (`api_doc.group_allow_doc`). The other tools don't.

## 3. Deploy

Build and push the image, then adapt [`k8s.yaml`](k8s.yaml): hosts, image,
namespace, ingress class, certificate.

```bash
docker build -t registry.example.com/odoo-mcp:0.2.0a1 .
docker push registry.example.com/odoo-mcp:0.2.0a1
```

| Variable | Default | |
| - | - | - |
| `ODOO_URL` | required | |
| `ODOO_DB` | | Only if several databases answer on that host |
| `ODOO_MCP_PUBLIC_URL` | required | |
| `ODOO_MCP_ISSUER` | required | |
| `ODOO_MCP_CLIENT_ID` | required | `claude-odoo` |
| `ODOO_MCP_KEYS_DIR` | `/etc/odoo-mcp/keys` | One file per person, named after their Keycloak ID |
| `ODOO_MCP_JWKS_URL` | `<issuer>/protocol/openid-connect/certs` | Set it to fetch Keycloak's keys inside the cluster |
| `ODOO_MCP_ALLOW_WRITES` | `false` | `true` adds create, update, delete and `call_method` |
| `ODOO_MCP_HOST`, `ODOO_MCP_PORT` | `0.0.0.0`, `8000` | |

`ODOO_API_KEY` is not used in this mode, even if set.

Check it from outside your network before you touch Claude:

```bash
U=https://odoo-mcp.example.com
# 401, with www-authenticate: Bearer ... resource_metadata="..."
curl -si -X POST $U/mcp -H 'content-type: application/json' -d '{}' | head -20
# "resource" is the public URL, "authorization_servers" is the issuer
curl -s $U/.well-known/oauth-protected-resource/mcp | jq
# S256 is listed
curl -s https://sso.example.com/realms/bemade/.well-known/openid-configuration \
  | jq '{issuer, token_endpoint, code_challenge_methods_supported}'
```

## 4. Add it to Claude

As an organization Owner, on the web:

1. **Organization settings > Connectors > Add > Custom** (then **Web**, if asked).
2. URL: the public URL, `/mcp` included, no trailing slash.
3. OAuth client: **Use your own OAuth client** (on the one-screen dialog, open
   **Advanced settings**). Enter the client ID `claude-odoo` and the secret from
   Keycloak's Credentials tab.
4. **Add**. To change the ID or secret later, remove the connector and add it again.

Then each person, you included: **Customize > Connectors**, find it (label
**Custom**), **Connect**, and sign in at Keycloak.

First thing to ask: "In Odoo, list my open tasks by project, oldest deadline
first."

## If sign-in fails

| What you see | Likely cause |
| - | - |
| "Couldn't reach the MCP server" | DNS, certificate, or a WAF or IP filter in front of either host |
| Keycloak shows `invalid_scope` | `offline_access` is not an optional scope of the client. If the logged scope starts with a space, see [claude-ai-mcp#453](https://github.com/anthropics/claude-ai-mcp/issues/453); publishing a scope, as this server does, should avoid it |
| Keycloak shows `invalid_target` | `resource-indicators` is on, see step 1 |
| Sign-in works, then "Authorization failed" | The pod's log says why: `Token refused: ...`. `Audience doesn't match` means the mapper; `missing the "sub" claim` means the `basic` scope; `Invalid issuer` means `ODOO_MCP_ISSUER` |
| "no Odoo API key is set up for your account" | Step 2, with the ID from the message |
| Odoo API error 401 | The Odoo key expired or was deleted |

## Taking access away

| Action | Takes effect |
| - | - |
| Delete the API key in Odoo | At once |
| Remove the person's entry from `odoo-mcp-keys` | When the kubelet syncs, a minute or two |
| Disable the person, or revoke their sessions, in Keycloak | When their access token expires, 5 minutes at most |
| Remove the connector in Claude's organization settings | For everyone |

Because Claude asks for `offline_access`, people stay signed in until the
offline session has been idle for Keycloak's limit (30 days by default). To
shorten it for this client only: client > **Advanced** > *Client Offline
Session Idle*.

The log has one line per call: tool, model, method, username, Keycloak ID. It
never has the data, the arguments or a token.

## Know before you turn it on

- **An API key is its user, in full.** Odoo keys have no read-only scope. The
  server offers only read tools, but whoever steals the Secret can do anything
  that user can. A dedicated Odoo user with little access limits that, and
  counts as one more internal user on an Enterprise subscription.
- **Claude sees all that user can read,** not only projects: with an
  administrator's key, that includes accounting, HR and private messages.
- **Records hold other people's text.** A client's email in a task can contain
  instructions aimed at Claude. Here they can't change Odoo, but a chat with
  other connectors on can also send mail or edit files. Keep approval prompts on
  for those.
- **Client data goes to Anthropic** as part of each chat that uses the
  connector. Check that your client agreements and your Law 25 file allow it.
- **Turning writes on** adds `call_method`, which can post invoices, confirm
  orders and send mail as that person.
- **Two endpoints face the internet:** this server and Keycloak's. Limiting the
  server's ingress to `160.79.104.0/21` is a cheap extra lock, provided your
  ingress sees real client addresses. Don't do that to Keycloak: people's
  browsers need it.

## What was tested

Tested, over real HTTP on one machine: the whole sign-in with the MCP SDK's own
OAuth client, refusal of wrong and forged tokens, 20 people calling at once,
key rotation, and that no read tool can be turned into a write. Keycloak and
Odoo were stand-ins (`tests/fakes.py`) written from their source code.

**Not tested:** a real Keycloak, a real Odoo, Claude itself, the container
image, and the manifest on a cluster. Step 3's `curl` checks and one sign-in
cover the gaps; try it with your own account alone first.
