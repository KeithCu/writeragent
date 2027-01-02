# MCP Protocol — Status and Future Work

## What Is This?

MCP (Model Context Protocol) is a standard for exposing tool sets to external AI clients
(Claude Desktop, Cursor, LM Studio, custom scripts, etc.) over HTTP. The `libreoffice-mcp-extension/`
directory in this repo is an existing standalone extension that implements a similar HTTP API
for LibreOffice.

WriterAgent now includes an **MCP HTTP server** built in: users who install WriterAgent can
use it as an embedded AI editing tool (the sidebar) **and** as a source of document tools
for external AI clients. This document describes what was implemented, how it works, and
what to consider doing next.

---

## Current HTTP MCP (2026)

**Enable:** Settings → **Enable MCP Server** (`mcp.mcp_enabled`, default off). Default port **18765** (`mcp.mcp_port`).

**Client URL:** `http://localhost:18765/mcp` (streamable HTTP / JSON-RPC 2.0). External clients must include the `/mcp` path (not the server base URL alone).

**Public tunnel (optional):** Settings → **Expose via public tunnel** (`mcp.tunnel_enabled`, default off), **Provider** (`mcp.tunnel_provider`, default `cloudflare`), and optional **Provider config** (`mcp.tunnel_provider_token`, password — stored in the OS keystore via `get_secret_config` when available). When MCP is running, WriterAgent starts the selected CLI tunnel to the local MCP port and shows the public `/mcp` URL in **MCP Server Status** (and in the Start toast once the URL is known). One shared config string — meaning depends on provider:

| Provider | Empty Provider config | Non-empty Provider config |
|----------|----------------------|---------------------------|
| Cloudflare | Quick tunnel, argv `cloudflared tunnel --no-autoupdate --url http://localhost:<port>`. The public URL is the hostname in cloudflared's route box (`INF \|  https://…`); the host need not be under `trycloudflare.com`. | Argv `cloudflared tunnel --no-autoupdate run`, token in the environment as `TUNNEL_TOKEN` (not `--token`). Dashboard ingress still has to point at the MCP port. `cloudflared tunnel run` prints no URL; the public hostname is the first ingress rule whose service ends in the MCP port and whose hostname is not a wildcard, from the `Updated to new configuration` log line (printed at start and again when dashboard routes change). |
| Bore | `--to bore.pub` | `server`, `server secret`, or `server:secret` (bare value with no `.` = secret for `bore.pub`) |
| Ngrok | Existing CLI config or an already-set `NGROK_AUTHTOKEN`. | `NGROK_AUTHTOKEN` in the environment. Argv is `ngrok http http://localhost:<port> --log stdout --log-format json` with no `--authtoken`. |
| Tailscale | Start is foreground `tailscale funnel <localport>` (HTTPS 443; the number is the local target) and stop runs `tailscale funnel --https=443 off`. The public URL is the `https://<host>.<tailnet>.ts.net` line printed on its own after `Available on the internet:` (`serve_v2.go` `messageForPort`). | Ignored |

The chosen binary must be on `PATH`. `start()` stores a different `last_error` when the version probe cannot find the binary (`<name> binary not found on PATH`), when that probe times out (`<name> binary check timed out`), and when the binary cannot be executed (`could not execute <name>`). A non-zero version exit is still treated as present. If `mcp.tunnel_provider_token` holds a `keystore:` reference that cannot be read, Cloudflare, Bore, and Ngrok refuse to start (`FAILED` with `last_error`) rather than starting without their token (clearing the ref in Settings removes it); Tailscale never reads the token and is unaffected, and an empty Provider config works as before. There is **no auth** on the MCP HTTP API itself — anyone who has the public URL can call tools against open documents. The public URL is therefore treated as a secret and is not written to `writeragent_debug.log` by the tunnel code or by the message-box fallbacks, which mask every http(s) URL. Tunnel start/auth failures (missing binary, unreadable token, bad ngrok/Cloudflare token, early process exit) are stored on `TunnelManager.last_error` and shown in **MCP Server Status** (and the Start toast when known immediately). The same failure also appears on the sidebar status line (`mcp:tunnel_failed`, or a sidebar that opens while the tunnel is still `FAILED`). After a settings sync stops the tunnel or a start succeeds, an open sidebar that still shows that failure line goes back to Ready (`mcp:tunnel_synced`). `TunnelManager` keeps the CLI's last non-empty line (cut to 200 characters, with terminal colour codes removed) for that start; **MCP Server Status** shows it in a read-only field under starting, reconnecting, and failed so a login URL can be copied. The sidebar and the debug log stay on `last_error`. When a tunnel connection drops unexpectedly, the pure state machine in [`plugin/mcp_server/tunnel_state.py`](../plugin/mcp_server/tunnel_state.py) automatically transitions through **reconnecting** with exponential backoff (1s, 2s, 4s, 8s, 16s, up to max retries) before declaring a failure. Fatal auth errors fail immediately without retrying. Implementation: [`plugin/mcp_server/tunnel.py`](../plugin/mcp_server/tunnel.py), [`plugin/mcp_server/tunnel_state.py`](../plugin/mcp_server/tunnel_state.py), wired from [`plugin/mcp_server/__init__.py`](../plugin/mcp_server/__init__.py).

**Port rebind:** Changing `mcp.mcp_port` while MCP is enabled stops and starts the HTTP listener so the socket matches Settings. A port-only save emits `config:changed` with `key="mcp.mcp_port"` (a bulk `key=""` is only used when more than one key changes). Both paths rebind when the live port differs. MCP does not need a LibreOffice restart.

**Tunnel restart:** A provider or token change terminates the old subprocess and starts a new one. The old process's exit callback is ignored unless that process is still the one `TunnelManager` is tracking, so it cannot clear the new process or force a reconnect. A pending reconnect timer is the same kind of callback: `Timer.cancel()` does not stop one that has already started. The provider binary check runs with the tunnel lock released, and the retry callback is ignored unless that timer is still the one `TunnelManager` is tracking, so it cannot start a second tunnel. Tailscale `pre_start` and `post_stop` are both `tailscale funnel --https=443 off` (`funnel <localport> off` is rejected by current Tailscale and must not be used). This off removes the shared HTTPS/443 handler (a user Serve on 443 goes with it); `funnel reset` and `serve reset` are not used because they clear every port. `pre_start` runs with the lock released; `start()` spawns `tailscale funnel <port>` only when that start's epoch and generation are still current. `TerminateProcessEffect.provider` is the provider that owned the process being stopped. Giving up after max retries, an auth failure, and leaving Tailscale while `RECONNECTING` or `FAILED` all emit that effect, so `post_stop` runs after the subprocess is already gone. Funnel/serve config persists on tailscaled. The reset is a background thread that captured the tunnel generation when it was scheduled; it no-ops when a newer Tailscale session has bumped that generation, so a late reset cannot clear a Funnel the new session already configured. On normal LibreOffice quit, registered quit hooks run `TunnelManager.stop()` before `shutdown_all`, which terminates the tunnel CLI and schedules `tailscale funnel --https=443 off` in the background without joining; if the process exits before reset finishes, the armed marker triggers a retry on the next process. Spawn writes `writeragent-tailscale-funnel-armed` next to `writeragent.json` before the CLI starts. A later process whose tunnel is still `STOPPED` runs `tailscale funnel --https=443 off` when that marker is present, which covers LibreOffice being killed while Funnel was armed. The marker is removed only after that command exits 0. A non-zero exit, an exception, or a reset that loses the generation race leaves the marker in place. The in-flight count stops a second idle `stop()` from starting another reset before the first body finishes. When the count returns to zero and the marker is still there, the next idle `stop()` tries again. An idle `stop()` that was already stopped and has no marker does not reset, so a settings save does not wipe Funnel.

**Start failures:** If the HTTP listener cannot bind (usually port already in use), Toggle / Settings / Status show `host:port`, the exception line, and guidance to free the port or change `mcp.mcp_port` — not only “check the debug log”. At startup the reason shows in the sidebar's status line. A failed public tunnel uses the same sidebar line (`Public tunnel via … failed: …`). Turning MCP off after a failed start clears that stored reason and replaces an open sidebar's failure line with the stopped line; a sidebar opened afterwards stays Ready. Stopping the tunnel after it failed likewise leaves a later sidebar Ready, and an open sidebar that still shows the failure line goes back to Ready. Port conflicts do not offer Report bug. Full traceback remains in `writeragent_debug.log`. Formatter: `format_bind_failure(...)` in [`plugin/mcp_server/__init__.py`](../plugin/mcp_server/__init__.py).

**Stale public URL:** Settings caches a tested or connected public URL per provider (`_tested_provider_tunnel_urls` in [`plugin/mcp_server/mcp_ui.py`](../plugin/mcp_server/mcp_ui.py)). When the tunnel stops, fails, or drops that URL (including reconnect), that provider's entry is retired. The client snippet and its copy button then use the local URL or the provider template, and MCP Server Status already reads `TunnelManager.mcp_public_url()` (cleared with the tunnel state). A later successful Test or a new connection stores a fresh URL.

**Route registry:** [`HttpRouteRegistry`](../plugin/mcp_server/routes.py) locks route reads together with `add` / `remove`. MCP toggle registers and unregisters while HTTP workers serve `GET /`, which copies the route keys. The lock — held for the whole register or unregister batch — keeps that copy from raising `RuntimeError` and returns one consistent route set.

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/mcp` | JSON-RPC: `initialize`, `tools/list`, `tools/call`, … |
| `GET` | `/mcp` | SSE stream: keepalive comments and `notifications/tools/list_changed` when the open document-type set or `mcp.tool_exposure_mode` changes. `HttpServer.stop` shuts those sockets down so the request threads leave `select` instead of surviving the accept-loop shutdown |
| `POST` | `/sse`, `/messages` | Same JSON-RPC as `/mcp` |
| `GET` | `/health` | Liveness and `tool_catalog_generation` counter |
| `GET` | `/` | Server info; includes `mcp_endpoint` when MCP is enabled |

There is **no** `/api/config` endpoint (removed — config is Settings / `writeragent.json` only).

**Code:** [`plugin/mcp_server/mcp_protocol.py`](../plugin/mcp_server/mcp_protocol.py), [`plugin/mcp_server/wire_types.py`](../plugin/mcp_server/wire_types.py), [`plugin/mcp_server/__init__.py`](../plugin/mcp_server/__init__.py), [`plugin/mcp_server/server.py`](../plugin/mcp_server/server.py) (`mcp_endpoint_url`).

**Wire types:** MCP JSON-RPC message shapes live in [`plugin/mcp_server/wire_types.py`](../plugin/mcp_server/wire_types.py) — stdlib dataclass mirrors of the official [`mcp.types`](https://github.com/modelcontextprotocol/python-sdk) subset (initialize, tools/list, tools/call). The official Python SDK and Pydantic are **not** bundled; the HTTP server and routing remain custom. `GET /mcp` and `GET /sse` streams send keepalive comments plus `notifications/tools/list_changed` events when the open document-type set changes. `_mcp_initialize` filters to `_SUPPORTED_HTTP_PROTOCOL_VERSIONS` or else `MCP_PROTOCOL_VERSION`, and `initialize_result` copies that single `protocol_version`. Release OXTs strip `@deal`.

**Document targeting:** `X-Document-URL` header on MCP requests (see below).

**Concurrency:** Multiple MCP clients may call `tools/call` in parallel. See [Concurrency and parallel `tools/call`](#concurrency-and-parallel-toolscall) and [Threading architecture — MCP](framework/threading.md#2-http-server-and-mcp-protocol-pluginmcp_server).

### Live smoke test (running LibreOffice)

Use [`scripts/mcp_live_smoke.py`](../scripts/mcp_live_smoke.py) when LibreOffice is already open with WriterAgent and MCP enabled. It does **not** start `soffice`; it checks `/health`, `tools/list`, then calls `apply_content` with plain text at `target=end` (default) so you can confirm edits **on screen** in the active Writer window. The chat sidebar shows `[MCP Result]` for JSON-RPC `tools/call` (not for `--use-debug`). Default host is **localhost** (port 18765).

```bash
python scripts/mcp_live_smoke.py
python scripts/mcp_live_smoke.py --text "Hello from MCP"
python scripts/mcp_live_smoke.py --document-url 'vnd.libreoffice:...'
python scripts/mcp_live_smoke.py --use-debug   # POST /debug call_tool (localhost only)
```

**Localhost debug shortcut:** `GET /debug` (introspection) and `POST /debug` with `{"action":"call_tool","tool":"…","args":{…}}` run without the full MCP client handshake. Both are raw HTTP handlers. Access requires a loopback peer (`127.0.0.1`, `::1`, or `localhost`); a missing or unusable client address is refused. No `Origin` header. `X-WriterAgent-Debug-Token` is compared as UTF-8 bytes to the token in `writeragent_mcp_debug_token`, written next to `writeragent.json`. On POSIX the file is mode `0600` and a symlink at that path is not followed. `call_tool` resolves `document_url` the same way as `tools/call`: the argument wins over `X-Document-URL`, and the argument is dropped before the tool runs only when the tool schema does not declare `document_url`. Same port as MCP; see `handle_debug_info` and `handle_debug_post` in [`plugin/mcp_server/mcp_protocol.py`](../plugin/mcp_server/mcp_protocol.py).

### OPTIONS `/mcp` (CORS preflight)

Browser and streamable-HTTP MCP clients send **`OPTIONS /mcp`** before `POST /mcp`. The server responds with **HTTP 204** and an **empty body** — that is **success**, not an error. Logs that only show `HTTP/1.0 204 No Content` (or `HTTP/1.1 204`) are normal; you must inspect the **response headers** (DevTools → Network → Headers, or `curl -i`).

CORS must allow every header the client names in `Access-Control-Request-Headers`, including **`Mcp-Protocol-Version`** / `mcp-protocol-version` (and often `Content-Type`, `Mcp-Session-Id`, `X-Document-URL`). POST responses also send **`Mcp-Protocol-Version`** and expose it via **`Access-Control-Expose-Headers`** so browser JavaScript can read session and version headers. Implementation: [`plugin/mcp_server/cors.py`](../plugin/mcp_server/cors.py), used from [`plugin/mcp_server/server.py`](../plugin/mcp_server/server.py) and [`plugin/mcp_server/mcp_session.py`](../plugin/mcp_server/mcp_session.py).

Verify preflight from a shell:

```bash
curl -i -X OPTIONS 'http://localhost:18765/mcp' \
  -H 'Origin: http://localhost:3000' \
  -H 'Access-Control-Request-Method: POST' \
  -H 'Access-Control-Request-Headers: content-type, Mcp-Protocol-Version, Mcp-Session-Id'
```

Expect:

- Status **`204`**, empty body
- **`Access-Control-Allow-Origin`** reflecting the `Origin` value (loopback: `localhost`, `127.0.0.1`, `[::1]`, plus configured extras — see below)
- **`Access-Control-Allow-Headers`** containing `Mcp-Protocol-Version` (any casing)
- **`Access-Control-Expose-Headers`**: `Mcp-Session-Id, Mcp-Protocol-Version`

### Browser CORS (local/private origins + optional list)

Browser MCP clients send an `Origin` header (e.g. `https://localai.local`). The server must reflect that exact origin in `Access-Control-Allow-Origin` (no wildcard patterns).

**JSON-only** (`mcp.cors_allow_private_origins` in `writeragent.json`, default **on**): automatically allows Origins whose host is:

- A suffix: `.local`, `.lan`, `.home.arpa`, `.internal`, `.intern` (e.g. `https://localai.local`, `http://nas.lan:8080`, `https://localai.intern:3000`)
- A private or link-local IP in the Origin (e.g. `http://192.168.1.50:3000`)

**Loopback** (`localhost`, `127.0.0.1`, `[::1]`) is always allowed without this setting.

A successful read whose `mcp.cors_allow_private_origins` value is missing still defaults to **on**.

**Optional explicit list** — only for origins **not** covered above (e.g. public `https://app.company.com`). Edit `writeragent.json` (not the Settings dialog):

```json
"mcp.cors_allow_private_origins": true,
"mcp.cors_allowed_origins": ["https://tools.mycompany.com"]
```

Homelab / LocalAI setups typically need **no** entries in `mcp.cors_allowed_origins`. Implementation: [`plugin/mcp_server/cors.py`](../plugin/mcp_server/cors.py).

**Origin ACL (shipped):** If `Origin` is present and **not** `is_safe_origin()`, every method and path (`/mcp`, `/health`, `/debug`, …) returns **HTTP 403**, empty body, **no** `Access-Control-*` headers. Requests with **no** `Origin` (Claude Code, curl, most MCP clients) are unchanged. Loopback and private/LAN defaults stay as above — this is not Nelson’s empty allow list. Implementation: `origin_is_forbidden` / `reject_forbidden_origin` in [`plugin/mcp_server/cors.py`](../plugin/mcp_server/cors.py). Tests: [`tests/mcp_server/test_cors.py`](../tests/mcp_server/test_cors.py).

**Session (shipped):** One `Mcp-Session-Id` for the whole soffice process, minted on first successful `initialize` and never rotated. Implementation: [`plugin/mcp_server/mcp_session.py`](../plugin/mcp_server/mcp_session.py) (`mint_session_id_once`, `mcp_session_id`, `reject_stale_session`). A notifications-only JSON-RPC batch (HTTP 202, empty body) sends that header the same way a single notification does. `DELETE /mcp` returns **405** (`Allow: GET, POST, OPTIONS`, `handle_mcp_delete` in [`plugin/mcp_server/mcp_protocol.py`](../plugin/mcp_server/mcp_protocol.py)) and does **not** terminate that id — every client shares it. A later POST/GET whose `Mcp-Session-Id` does not match (LibreOffice restarted) returns **HTTP 404** JSON-RPC `INVALID_REQUEST` (“Session expired… Call initialize again.”); that 404 carries `Mcp-Protocol-Version` and CORS headers but never `Mcp-Session-Id`, so it does not advertise the live id. Spec clients recover on 404, not 409. Missing session header is still allowed (CLI / curl / first contact). `initialize` sent as one JSON-RPC object is always allowed with a stale or missing id (recovery after restart). An `initialize` call must not be part of a JSON-RPC batch; batches containing `initialize` are rejected immediately with HTTP 400 JSON-RPC `INVALID_REQUEST` before processing or session minting. Send `initialize` by itself as a single JSON-RPC object.

**Troubleshooting — OPTIONS succeeds but MCP never connects**

1. In the browser Network tab, confirm OPTIONS is **204** (not **403**) and a **`POST /mcp`** appears after it. **403** means `Origin` is present and not on the allow list. If OPTIONS is 204 but POST is missing, the browser rejected preflight (wrong `Allow-Headers` or missing `Allow-Origin`).
2. On POST, check response headers include **`Mcp-Session-Id`** (after `initialize`) and **`Mcp-Protocol-Version`**, and that **`Access-Control-Expose-Headers`** lists both (otherwise JS cannot read them).
3. Ensure the client URL includes the **`/mcp`** path and MCP is enabled in Settings.

The forbidden-Origin line logs the path without its query string.

**Debug log patterns** (`writeragent_debug.log`, Settings → `log_level` **DEBUG** recommended):

| Log line | Meaning |
|----------|---------|
| `[MCP-CORS] … Origin … forbidden — HTTP 403` | Origin present and not allowed — enable `mcp.cors_allow_private_origins` or add host to `mcp.cors_allowed_origins` in `writeragent.json`. |
| `[MCP-CORS] OPTIONS /mcp` only, **no** `[MCP-HTTP] POST /mcp` | Preflight reached server; **POST never arrived** (CORS or client config). |
| `[MCP-HTTP] POST /mcp` but **no** `[MCP] <<< initialize` | POST hit HTTP layer then failed parsing, routing, or protocol version (see `rejected unsupported Mcp-Protocol-Version`). |
| `[MCP-HTTP] POST /mcp` + `[MCP] <<< initialize` + `[MCP] >>> initialize -> 200` | Server side OK; failure is likely in the host app reading session headers or later JSON-RPC calls. |
| `[MCP-HTTP] no route for POST /mcp` | Wrong path or MCP routes not registered (server started without `mcp_enabled`). |
| `curl` / CLI POST **never returns**; py-spy shows worker in `readline` | Often HTTP-layer (see [HTTP/1.0 vs HTTP/1.1](#http10-vs-http11-curl-hangs-and-worker-threads)); not always the same thread as your `curl` socket. |

### HTTP/1.0 vs HTTP/1.1 (curl hangs and worker threads)

**Current behavior (minimal fix):** [`GenericRequestHandler`](../plugin/mcp_server/server.py) does **not** set `protocol_version`, so Python’s `BaseHTTPRequestHandler` advertises **HTTP/1.0**. That matches pre–CORS-logging behavior and avoids several HTTP/1.1 client quirks. OPTIONS still returns **`204`** with an empty body; status line may read `HTTP/1.0 204` — that is normal.

JSON responses (including HTTP **400** for an unsupported `Mcp-Protocol-Version` header) are written by [`write_http_json`](../plugin/mcp_server/server.py) with **`Content-Length`** and an explicit flush. Without that, Darwin urllib can raise `ConnectionResetError` (errno 54) while reading the 400 body after the `ThreadingMixIn` request thread exits.

**Request body limits:** [`read_json_body`](../plugin/mcp_server/server.py) (shared by `GenericRequestHandler` and `MCPProtocolHandler`) rejects `Content-Length` above 4 MiB (`MCP_HTTP_MAX_BODY_BYTES`) with HTTP **413**, a `Transfer-Encoding` value containing `chunked` (case-insensitive substring, same rule as `compute_service` `_transfer_encoding_is_chunked`) with HTTP **400** `PARSE_ERROR`, and a `Content-Length` that is not ASCII digits only (`+12`, `1_0`, `-1`; `parse_content_length` in `plugin/framework/http_server.py`, shared with `compute_service`) with HTTP **400** `PARSE_ERROR`. All early refusals that leave the body unread (including Host/Origin **403** in [`_write_forbidden`](../plugin/mcp_server/cors.py) and JSON refusals through [`write_http_json_and_close`](../plugin/mcp_server/server.py)) send `Connection: close` and finish with [`close_after_refusal`](../plugin/mcp_server/server.py), which shuts down the write side (`SHUT_WR`) and drains unread bytes (discarding non-zero bodies with `read1` in 64 KiB chunks, up to the declared length (capped at `MCP_HTTP_MAX_DRAIN_BYTES`, which is also the limit when no valid length is given), and stopping after a 1 s total deadline (`_DRAIN_DEADLINE_SEC`), whichever comes first) so Windows does not emit a TCP RST before the client reads the error. A missing `Content-Length` without chunked coding is still `{}`. `GenericRequestHandler.timeout` and the accept loop (used by `get_request`) set a 30s socket timeout (`MCP_HTTP_SOCKET_TIMEOUT_SEC`); a stall while reading a body under the cap is HTTP **408** (closed via `write_http_json_and_close(..., drain=False)`). SSE keepalive waits in `select()`, which does not follow that socket timeout, so a long `GET /mcp` is not cut off by it. When select reports the socket readable, the keepalive loop calls recv with no flags: an empty read is client disconnect, and any bytes are discarded so the wait does not spin. MSG_PEEK is not used, because after the TLS handshake ssl.SSLSocket.recv raises ValueError for a non-zero flags argument.

This section is for **future** changes if you need HTTP/1.1 on the wire (some proxies, clients, or spec wording). It explains a regression seen in 2026 and how to debug similar hangs without expanding the default fix.

#### What changed and why `curl` hung

Commit `2418a7b9` added `protocol_version = "HTTP/1.1"` on the MCP HTTP handler. Shortly after, shell clients reported:

```bash
curl -X POST http://127.0.0.1:18765/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

hanging indefinitely. CORS (`OPTIONS`, `Access-Control-*`) was unrelated; the hang correlated with the HTTP version line only.

Two separate HTTP/1.1 mechanisms matter:

| Mechanism | What happens | Symptom if mishandled |
|-----------|----------------|------------------------|
| **`Expect: 100-continue`** | On POST, curl/libcurl often sends headers, waits for **`100 Continue`**, then sends the body. `parse_request()` must call `handle_expect_100()` before `do_POST` reads the body. | **Deadlock:** client waits for `100`, server waits for body bytes (or the reverse on older/bundled Python). |
| **Keep-alive** | HTTP/1.1 defaults to persistent connections. After `OPTIONS` returns `204`, the worker may block in `handle_one_request` → `readline()` waiting for the **next** request on the same socket. | py-spy shows an “idle” worker in `readline`; that may be a **browser preflight** connection, not the `curl` POST. |

Removing `protocol_version` restores HTTP/1.0 defaults: curl typically sends the full POST without `Expect: 100-continue`, and connections close after each response unless the client requests keep-alive explicitly.

#### How to read py-spy stacks (do not over-interpret one thread)

Example snapshot:

- **MainThread** — idle (VCL event loop not inside UNO for this request).
- **http-server** — `serve_forever` (listener).
- **Thread-N (`process_request_thread`)** — `readline` in `handle_one_request` (waiting for the next request line on **that** socket).

That pattern usually means “connection still open, no new request yet,” not “stuck inside `tools/list`.” Once POST is parsed, the worker should move to `do_POST` → [`handle_mcp_post`](../plugin/mcp_server/mcp_protocol.py) → `read_json_body` → JSON-RPC. For `tools/list`, the worker may then block on [`QueueExecutor.execute`](../plugin/framework/queue_executor.py) (up to **10s** timeout when AsyncCallback is available), which looks like `_wait_for_result`, not `readline`.

If POST never reaches the server, logs show **`[MCP-CORS] OPTIONS`** without **`[MCP-HTTP] POST /mcp`** (browser CORS) or curl blocks before any POST log (HTTP handshake / Expect deadlock).

Quick confirmation from a shell:

```bash
# If this works but default curl hangs, suspect Expect / HTTP/1.1:
curl -v -H 'Expect:' -X POST http://127.0.0.1:18765/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

(`Expect:` disables libcurl’s `100-continue` behavior.)

#### Request path (where time is spent)

```mermaid
sequenceDiagram
    participant Client as curl_or_browser
    participant Worker as HTTP_worker_thread
    participant Main as VCL_main_thread

    Client->>Worker: TCP connect
    Worker->>Worker: readline request line
    Worker->>Worker: parse_request headers
    alt Expect 100-continue
        Worker->>Client: 100 Continue
        Client->>Worker: request body
    end
    Worker->>Worker: do_POST handle_mcp_post
    alt tools/list with AsyncCallback
        Worker->>Main: queue get_active_document
        Main-->>Worker: result or TimeoutError 10s
    end
    Worker->>Client: JSON-RPC response
    Note over Worker: HTTP/1.1 keep-alive may wait on readline again
```

JSON-RPC and CORS logic live above this layer; fix transport first when the client never gets bytes back.

#### Future options (if you re-enable HTTP/1.1)

Pick **one** small change at a time; avoid combining socket timeouts, `tools/list` changes, and HTTP version in one patch.

1. **Keep HTTP/1.0 (current default)** — Simplest; sufficient for localhost MCP, browsers, and `curl`. Document that `HTTP/1.0 204` on OPTIONS is success.

2. **HTTP/1.1 + explicit `handle_expect_100` only** — In [`server.py`](../plugin/mcp_server/server.py), set `protocol_version = "HTTP/1.1"` and override:

   ```python
   def handle_expect_100(self):
       self.send_response_only(100)
       self.end_headers()
       return True
   ```

   Stdlib already does this on modern Python; an explicit override helps if LibreOffice’s bundled runtime differs. **Do not** add this without re-testing `curl` and browser POST on that LO build.

3. **Force `Connection: close`** — Set `self.close_connection = True` at the start of each handler (`_dispatch` / `do_OPTIONS`) so workers do not sit in `readline` after preflight. Does **not** fix Expect deadlock on POST; only reduces idle keep-alive threads.

4. **Per-connection read timeout** — Shipped as 30s (`MCP_HTTP_SOCKET_TIMEOUT_SEC`) on `GenericRequestHandler.timeout`. A stall under the body cap returns HTTP 408. SSE keepalive uses `select()` and is not cut by that timeout. The timeout does not fix an Expect handshake deadlock.

5. **`tools/list` without blocking on active document** — Separate issue: if AsyncCallback is missing, `QueueExecutor.execute` runs UNO on the HTTP thread and can hang forever (no timeout). That is **not** fixed by HTTP version; would need a dedicated change in [`mcp_protocol.py`](../plugin/mcp_server/mcp_protocol.py) (e.g. skip `get_active_document` when dispatch is unavailable). Only consider if py-spy shows the worker past `do_POST`, inside UNO, with MainThread idle.

#### What we are not doing by default

- Advertising HTTP/1.1 without verifying Expect handling on the **LibreOffice-shipped** Python.
- Large worker-pool or `tools/list` refactors bundled with a transport tweak.
- Mandatory integration tests for `100-continue` unless HTTP/1.1 is re-enabled permanently.

> **Historical note:** From [Historical archive (pre-`plugin/` layout)](#historical-archive-pre-plugin-layout) downward, text that mentions `GET /tools`, `POST /tools/{name}`, or `core/*.py` describes an older REST-style layout. The live server uses JSON-RPC on `/mcp` only — see [Current HTTP MCP (2026)](#current-http-mcp-2026).

---

## MCP architecture for developers (outer host vs inner agent)

This section is the important mental model for integrating Cursor, LM Studio, or custom MCP clients. It applies to **all** advanced WriterAgent capabilities, not only web research.

### What the MCP host actually sees

`tools/list` (in default `delegate` mode) returns **core** tools plus a few MCP-only helpers. Tools with `tier="specialized"`, `tier="specialized_control"`, or `tier="unlisted"` are omitted (see [`plugin/framework/tool.py`](../plugin/framework/tool.py) `get_tools` / `get_schemas`). The host typically receives:

- Document I/O: `get_content`, `apply_content`, `search`, `get_tree`, …
- Guidance: **`manual_read(topic)`** — the on-demand how-to manual (topics per document type, and the tool description lists only the target document type's topics when known; only Writer's `manual_read` description adds the review-modes/search/images line; single source: the shared prompt pieces in `plugin/framework/prompts.py`, mapped by `plugin/chatbot/agent_manual.py`)
- A single gateway: **`delegate_to_subagent`** ([`plugin/doc/specialized_base.py`](../plugin/doc/specialized_base.py), Writer variant in [`plugin/writer/specialized_base.py`](../plugin/writer/specialized_base.py))
- MCP helpers: `document_list_open`, `document_open`, `document_save`, `document_export` (`tier="mcp"`), and `image_get` (always kept on MCP; chat may hide it for text-only models)

It does **not** receive dozens of low-level UNO tools (`style_list`, page margin APIs, chart editors, etc.) as separate MCP tools.

**Which document the catalog follows:** every **open** document type, the active one first
(`_add_other_open_doc_schemas`). Filtering by the *active* document alone hid every Writer tool
whenever a spreadsheet had focus with a Writer document open beside it, which a host cannot tell
from the extension being down. Every tool takes `document_url`, and a call without it still targets
the active document. The
no-document gate counts open **documents**, not types: with none active it proceeds on the single
open document, and with several it returns `NO_ACTIVE_DOCUMENT` naming them so the caller passes
`document_url` — two Writer documents are one type, and picking "the" Writer document would edit
the wrong one.

#### Tool counts by surface

Registry totals at a typical build: **240** registered tools (core 39, specialized 178, specialized_control 6, mcp 5, chat 2, unlisted 10). Default sidebar listing excludes `specialized`, `specialized_control`, `mcp`, and `unlisted` tiers; MCP **`delegate`** mode excludes `specialized`, `specialized_control`, `chat`, and `unlisted`, and adds MCP helpers such as `document_list_open`, `document_open`, `document_save`, and `document_export`.

| App | Sidebar chat | MCP `tools/list` (`delegate`) | `direct_flat` (vision venv absent) |
|-----|--------------|--------------------------------|-------------------------------------|
| Writer | 14 | 18 | 146 (145) |
| Calc | 15 | 19 | 97 (96) |
| Draw | 22 | 26 | 85 (84) |
| Impress | 22 | 26 | 85 (84) |

**Notes:** Delegate is the sidebar list plus `document_list_open`, `document_open`, `document_save`, and `document_export` (4 MCP helpers); the outer sidebar list does not include the peer tools. A text-only chat model has one tool fewer (`image_get` is omitted; these counts **include** `image_get`). `mcp` and `web_research` are omitted from the delegate enum and `tool_find` on MCP; delegate error lists (`VALIDATION_ERROR` options, `UNSUPPORTED_DOCUMENT` `available`) also leave out chat-tier domains for MCP callers. The nine sidebar-mode tools (`brainstorming_search_web`, `deep_research_search_web`, `brainstorming_save_design_spec`, `writing_plan_write_section`, `writing_plan_search_web`, `apply_ppt_master_native_enhance`, `apply_ppt_master_template_fill`, `export_presentation_project`, `validate_ppt_master_project`) and `web_research` are tier `unlisted`, so every MCP mode hides them and refuses a call with `UNKNOWN_TOOL`. Parentheses on `direct_flat` are when `image_extract_structure` is dropped (vision venv not configured).

The Writer-only row below is illustrative; use the table above for integration planning.

| Surface | Schema protocol | Tier filter | Writer size (today) | Notable deltas |
|---------|-----------------|-------------|---------------------|----------------|
| **Sidebar chat** | `openai` | Default excludes `specialized`, `specialized_control`, `mcp`, **and** `unlisted` | **14** tools | No `document_list_open`/`document_open`/`document_save`/`document_export`; `image_get` only if the selected text model is vision-capable |
| **MCP `tools/list` (`delegate`)** | `mcp` | Excludes `specialized`, `specialized_control`, `chat`, and `unlisted` | **18** tools | Adds `document_list_open`, `document_open`, `document_save`, `document_export`; every schema also gets optional `document_url` |

**Document file tools:** `document_open`, `document_save`, and `document_export` (`plugin/doc/document_file_tools.py`) are `tier="mcp"` helpers—exposed on MCP and reachable from Python scripts as `wa.document.open`, `wa.document.save`, and `wa.document.export`, but not offered to the sidebar chat model—that pick LibreOffice export filters from a per-document-type extension table rather than accepting a raw filter name (passing a filter from another LibreOffice module crashes `soffice`). `document_open` checks `resolve_document_by_url` first (matching the same file across symlinks, hard links, and letter-case variants, which `document_save` and `document_export` also treat as open) and returns `already_open: true` without reloading, falls back to `_default` (reusing an unmodified empty untitled window), and supports `as_template=true` for an untitled copy. HTML files are loaded with `HTML (StarWriter)` so they open as Writer documents rather than Writer/Web. Unsupported document types (such as master documents, formulas, and databases) are rejected with `UNSUPPORTED_DOCUMENT` before loading, or if already open as an unsupported type. `document_save` saves in place when `path` is omitted (or reaches the document's own file, keeping its current filter and password) or switches the open document to the new file via `storeAsURL` when `path` is given (overwriting existing files without prompting unless open, changed, or locked, and refusing another open document's path with `PATH_IS_OPEN`; PDF/PNG/SVG are export-only), and returns a `warning` when the resulting format is plain text, CSV, or HTML. `document_save` refuses multi-sheet saves to single-sheet formats (`CSV`, `DIF`, `SYLK`, `dBase`) with `SHEET_REQUIRED` rather than silently dropping sheets or hitting LibreOffice's active-sheet modal, and has no `sheet` parameter because LibreOffice's sheet-filter option writes `<name>-<sheet>.csv`, leaves the requested URL uncreated, and leaves the open document attached to that missing URL (so the next `store()` writes an empty file). `document_export` writes a copy via `storeToURL` while keeping the open document's current file and format; for `.csv` it accepts an optional `sheet` name (defaulting to the active sheet and reporting the exported sheet name and index; rejected for other formats with `SHEET_NOT_SUPPORTED`). For a named `sheet` or a multi-sheet `.csv` workbook, it exports via a temp folder so the output lands at the exact requested `path` (overwriting existing files without prompting; LibreOffice does not see that copy, so any lock file on the target returns `FILE_LOCKED`). `document_export` refuses any path open in LibreOffice (`PATH_IS_OPEN`, for all formats including the document's own path), and both `document_save` and every other `document_export` pass a call-level interaction handler so LibreOffice never opens a modal prompt: an externally modified or removed file returns `FILE_CHANGED_ON_DISK`, and a target locked by another user or another LibreOffice session returns `FILE_LOCKED`.

Chat gets a short pointer block in the **system prompt** and the domain catalog in `delegate_to_subagent`'s description; MCP puts routing hints on the delegate tool’s schema/`initialize.instructions` instead (see below).

### Where delegation guidance lives (MCP vs sidebar chat)

Sidebar chat injects the short pointer block into the **system prompt** via [`get_chat_system_prompt_for_document()`](../plugin/framework/prompts.py) (`SPECIALIZED_DELEGATION_TEMPLATE`) and places the dynamic `domain: description` catalog in `delegate_to_subagent`'s tool description (`DelegateToSubagent.description_for_services`).

MCP hosts do **not** get that system prompt by default. Instead, **`tools/list`** enriches the gateway tool only (see [`to_mcp_schema()`](../plugin/framework/tool.py)):

| Field | What the host sees |
|--------|-------------------|
| **`delegate_to_subagent` → `description`** | Short tool summary (`_WRITER_/_CALC_` lead, or Draw MCP description naming the bound domains) plus a pointer to the `domain` and `task` properties; the delegation template is sidebar-only |
| **`inputSchema.properties.domain.description`** | `domain one of:` plus the same semicolon-separated domain list (enum values stay in `enum`) |
| **`inputSchema.properties.task.description`** | [`DELEGATE_SPECIALIZED_TASK_PARAM_HINT`](../plugin/framework/prompts.py) (carries the full task-writing rules) |

OpenAI/chat tool schemas are **not** duplicated this way—the sidebar already has the system prompt.

Other MCP surfaces (for integrators):

| Surface | Status | Delegation / routing hints |
|---------|--------|----------------------------|
| **`tools/list`** | Implemented | **Primary** — use the delegate gateway tool metadata above |
| **`initialize` → `instructions`** | Connection-time local date/time + tool-choice guidance (multi-doc targeting via `document_list_open` / `document_url`, `tools/list` type filter) + mode hint + pointer to the on-demand manual (`manual_read` topics, per document type) | Does not include the full chat prompt or UNO/threading internals; the behavioral manual is pulled per topic via `manual_read`. Clock is fixed until the client reconnects; hosts **may** ignore `instructions` (verify Page Assist / Claude Desktop) |
| **`prompts/list` / `prompts/get`** | Implemented | Serve `manual_read` topics for the document resolved like `tools/list` (`X-Document-URL` or active document) |
| **`resources/list` / `resources/read`** | Empty list / not implemented | Not used for guidance |
| **`GET /`** | Server name, version, routes | Does **not** return agent instructions (older docs were wrong) |

If a client ignores `initialize.instructions` and only binds tools from `tools/list`, the delegate tool entry is the intended place to learn **which `domain` to pick** and **how to write `task`**.

### What happens when the host calls `delegate`

With `delegate_to_subagent`, WriterAgent does **not** “switch tools” on the MCP host. Instead WriterAgent:

1. Resolves the `domain` enum (`styles`, `page`, `charts`, `shapes`, …).
2. Collects all tools registered for that domain.
3. Runs a **nested** smolagents `ToolCallingAgent` ([`build_toolcalling_agent`](../plugin/chatbot/smol_agent.py) + [`SmolAgentExecutor`](../plugin/chatbot/smol_agent.py)) on the LibreOffice main thread.
4. Returns **one JSON tool result** (usually a summary string) to the MCP host.

The outer MCP model never holds the specialized tool schemas in its context; it only sees the delegate call and the final payload. That is intentional: smaller host prompts, fewer direct UNO foot-guns, and the same pattern as the in-app sidebar when using delegation.

**Sidebar-only special case `domain="web_research"`:** in sidebar chat, the gateway forwards to [`WebResearchTool`](../plugin/chatbot/web_research.py) instead of the generic specialized sub-agent: an **internal** ReAct loop with `DuckDuckGoSearchTool` / `VisitWebpageTool`, not MCP-exposed search tools. MCP callers do not see `web_research` and receive `DOMAIN_CHAT_ONLY` if they call it anyway.

### LLM endpoint: the sub-agent still needs your API config

Delegated work does **not** use the MCP host’s LLM. It uses WriterAgent’s configured chat endpoint via [`get_api_config`](../plugin/framework/config.py) and [`WriterAgentSmolModel`](../plugin/chatbot/smol_agent.py) inside the LibreOffice process that is handling the MCP request.

Implications for integrators:

- **Configure endpoint, model, and API keys in WriterAgent Settings** (same as sidebar chat). If chat cannot reach OpenRouter/Ollama/LM Studio, delegated MCP calls will fail too.
- The MCP host’s model (e.g. Claude in Cursor) only orchestrates **which** WriterAgent tools to call; it does not power the inner research/formatting loop unless you do that work on the host side yourself.
- **Web research checkbox** in the sidebar is a separate UX entry point to [`WebResearchTool`](../plugin/chatbot/web_research.py) (sidebar-only; not exposed over MCP).

### Recommended integration patterns

1. **Document-centric (default):** Host uses MCP for read/write/search on the open LO document; uses `delegate` when a task needs specialized UNO APIs (styles, pages, charts, …). Write a **detailed `task` string**—the inner agent does not see the host’s full conversation unless you paste context into `task` or related tool args.

2. **Web research:** Do web search on the **host** (Cursor web, etc.) and use WriterAgent MCP for document updates.

3. **Do not assume** `tools/list` is the full WriterAgent surface. If you need direct `style_list`-style control from the host, set `mcp.tool_exposure_mode` to `direct_flat` or `direct_discovery` ([Exposing specialized tools directly](#exposing-specialized-tools-directly-mcptool_exposure_mode)).

### Concurrency and parallel `tools/call`

External MCP hosts often fire several `tools/call` requests at once (e.g. research on one connection while another edits the document). WriterAgent uses **two layers** (global semaphore in [`plugin/mcp_server/mcp_protocol.py`](../plugin/mcp_server/mcp_protocol.py) and per-document gate in [`plugin/mcp_server/document_mutation_gate.py`](../plugin/mcp_server/document_mutation_gate.py)):

| Layer | Applies to | Effect |
|-------|------------|--------|
| **Global semaphore** | Prepare for every tool; body for sync tools (`is_async()` is not `True`) | At most one fast prepare or sync body on the main thread; overload → HTTP 429 `BusyError` |
| **Per-document gate** | Mutating tools on **both** backpressure and long-running paths | Same resolved document key (`document_url` / RuntimeUID) → mutating runs serialize; different docs and read-only runs stay concurrent |

`_run_tool` takes `_permit()` around `prepare` for every tool and releases it before the per-document gate, then takes `_permit()` again for the body of sync tools only. Tools whose `is_async()` is exactly `True` (e.g. `delegate_to_subagent`, `image_generate`) hold **no** permit during their body so a minutes-long job does not block every other MCP client. The `long_running` attribute does not select this path. A positive `timeout` is checked later in `_prepare_mcp_execution`; it does not choose the path. They still take the per-document gate when they mutate. Read-only delegations (`domain: "document_research"`) opt out via [`ToolBase.detects_mutation()`](../plugin/framework/tool.py) / [`ToolBase.requires_document_lock()`](../plugin/framework/tool.py).

**UNO:** All LibreOffice access is marshalled to the main thread. The per-document gate prevents overlapping *mutating MCP tool runs* on the same file, not raw cross-thread UNO (that is already forbidden). Both paths wait for that gate on the HTTP worker. A backpressure tool then runs its body on the main thread, so a long-running mutator cannot freeze the LibreOffice UI for the gate timeout. A `tools/call` argument cannot disable the thread guard. A fast mutating call releases the global semaphore before that gate wait and takes it again only to run the tool body, so one document's slow edit does not turn other documents' fast calls into HTTP 429. A per-document gate timeout returns `SERVER_BUSY` (HTTP 429) with a generic client message; the document key appears only in the local log. A cancelled request stops waiting for the per-document gate or queued main-thread work and returns `USER_STOPPED` without running the tool body.

Sidebar `mcp:request` and `mcp:result` run on the HTTP worker that emitted them. `SendButtonListener._last_mcp_turn` is rebuilt, popped, and cleared only under `_mcp_turn_lock`, and `disposing` takes that same lock after it sets `_panel_teardown`. A request that acquires the lock after teardown has started does not store a turn.

**Targeting:** Pass **`document_url`** in each `tools/call` `arguments` (preferred — a `url` or `uid` from `document_list_open`; non-string values return JSON-RPC `INVALID_PARAMS`). The legacy **`X-Document-URL`** HTTP header still works for clients that set headers once per connection. Resolved URLs and RuntimeUIDs map to the same per-document gate key (normalized trailing slashes stripped).

**Per-result document echo:** Successful tool results include `document: {name, uid}` when the tool did not already set a `document` field. The echo reflects the **resolved** target for that call (from `document_url`, header, or active window) — not necessarily the user's current focus. Check it when multiple documents are open or when you did not pass an explicit target.

**Tests:** [`tests/mcp_server/test_long_running_concurrency.py`](../tests/mcp_server/test_long_running_concurrency.py), [`tests/mcp_server/test_mcp_protocol.py`](../tests/mcp_server/test_mcp_protocol.py).

**Full design:** [Threading architecture — MCP](framework/threading.md#2-http-server-and-mcp-protocol-pluginmcp_server) (paths, diagram, known limits: sidebar chat, gate dict lifetime, save-as key changes).

### Per-connection vs global configuration (multiple servers)

Today, all MCP traffic in a given LibreOffice process shares:

- One HTTP listener (port from `mcp.mcp_port` in [`writeragent.json`](../plugin/framework/config.py) for that user profile).
- One tool registry and one **`get_api_config`** / chat stack for sub-agents.

There is **no** per-MCP-client or per-TCP-connection LLM profile. A Cursor session and an LM Studio session hitting the same LO instance use the same WriterAgent API settings.

**Could this change?** Yes, but it is awkward:

- A per-connection override (e.g. “this MCP client uses endpoint B”) would need to live on the **HTTP session** (`Mcp-Session-Id` or similar) or a client-identifying header, not a single global `writeragent.json` key—otherwise two clients would fight over one setting.
- **Multiple MCP servers** (e.g. two LibreOffice processes on ports 18765 and 18766) are uncommon but possible. Each process has its own config file path only if it uses a **different LibreOffice user profile**; two instances sharing one profile still share one `writeragent.json` and the same API keys. Only one process can bind a given port on `localhost`.
- Any future per-client endpoint feature must **not** assume a single global “MCP model” key; design for **session-scoped** or **instance-scoped** settings so a second server or parallel client does not break the first.

Until then, document for users: **point MCP at `http://localhost:<port>/mcp`, enable MCP in Settings, and configure the chat endpoint for WriterAgent—the inner sub-agent uses that stack.**

### `delegate` or `direct_flat`: trade-offs

Both are available through `mcp.tool_exposure_mode` ([Exposing specialized tools directly](#exposing-specialized-tools-directly-mcptool_exposure_mode)):

| Approach | Pros | Cons |
|----------|------|------|
| **`delegate`** (default) | Small `tools/list`; stable host prompts; inner ReAct + step limits | Host must delegate; no step visibility over MCP; two-hop workflows |
| **`direct_flat`** | True “pure MCP”; host calls `style_list` etc. | Huge schemas; token cost every turn; more misuse of UNO tools |

### Why `delegate` is the default

WriterAgent’s primary integration path—sidebar chat and MCP via `delegate_to_subagent`—uses an **internal sub-agent** with a **domain-scoped** tool list and a single natural-language `task`. That isolated context improves success on hard UNO work (styles, pages, charts, etc.) compared with dumping the entire specialized registry onto the outer host.

An outer MCP model that **alternates** between unrelated tool groups in one long thread (document edits, then styles, then charts, then research) carries stale assumptions, bloated schemas, and cross-domain mistakes. We intentionally keep **`tools/list` small** and push complexity behind `delegate`.

**In-place tool switching** without sub-agents would cause the same failure mode: **tool-set thrashing** without a clean sub-context.

**Still required internally:** Even with a larger MCP surface, the internal agent stack remains necessary for features that are **not** orchestrated by an MCP client— notably the **background grammar checker** ([`writer/grammar-checker-plan.md`](writer/grammar-checker-plan.md)) and similar automatic pipelines we may add later. Those run on their own schedules inside LibreOffice; an outer model cannot replace them by calling MCP tools in a chat session.

### Exposing specialized tools directly: `mcp.tool_exposure_mode`

The `mcp.tool_exposure_mode` setting (default `delegate`) controls how the 178 specialized tools are surfaced over MCP. The two opt-in modes let clients reach the specialized tools **without** the delegate sub-agent (so no LLM backend is needed for tool access):

| Mode | `tools/list` | For |
|------|--------------|-----|
| `delegate` *(default)* | core + MCP helpers (Writer **18** / Calc **19** / Draw **26** / Impress **26** in delegate mode); specialized reached via the `delegate_*` gateway | most clients, including small local models; delegated tasks need a chat endpoint configured in WriterAgent |
| `direct_flat` | core **+ all MCP-reachable specialized** (doc-type filtered — Writer **146** (145 without vision), Calc **97** (96), Draw **85** (84), Impress **85** (84); `unlisted` tools, which include the sidebar-only flows, excluded) | clients with native tool-search (Claude API; OpenAI `defer_loading`) |
| `direct_discovery` | core **+ a `tool_find` search tool** | any client (engine-agnostic) |

> **Warning — `direct_flat` uses a lot of model context:** it exposes all MCP-reachable specialized tools at once, so every one of their schemas is in `tools/list`. It is best suited for clients with native tool-search or deferred tool loading, and is heavy for small local models. `delegate` remains the default.

In both direct modes the specialized tools are invoked **by name** — which already works, since `tools/call` routes through the registry, not the advertised list.

The direct modes **add** direct access; they don't remove delegation. The `delegate_to_subagent` gateway stays listed in every mode (it is core-tier), so a client can still delegate if it prefers — this is intentional, the direct modes are additive.

`tool_find(domain?)` (advertised only in `direct_discovery`) returns the same specialized domain catalog as the delegate gateway (hiding chat-tier domains such as `mcp` and `web_research`), then lists every tool schema in a chosen domain. Workflow: `tool_find()` → pick a domain → `tool_find(domain=…)` → `tools/call` by name. It is document-optional (with no document the catalog merges all apps) and is rejected by name in the other modes. The no-document merge forwards `for_discovery` the same way the Writer, Calc, and Draw branches do, so a domain hidden only from the Calc chat prompt is still listed when `tool_find` asks for discovery. Sidebar-only domains stay out of those results: Writer brainstorming / writing plan / deep research and Draw/Impress `ppt-master` return an empty tool list with a `note` (those tools are tier `unlisted`, so every MCP mode hides them and refuses `tools/call` with `UNKNOWN_TOOL`). Calling a chat-tier domain through `delegate_to_subagent` over MCP anyway returns `DOMAIN_CHAT_ONLY`.

`tool_find(domain=…)` returns `status`, `domain`, `available_domains`, `tools`, optional `domain_guidance` (keyed by the chosen domain), and an optional `note` (no document open, or a sidebar-only domain). An unknown or misspelled domain returns `status: "error"`, `code: "UNKNOWN_DOMAIN"`, plus `available_domains`.

> **Vision tools:** The delegate gateway, MCP `tools/list`, and `tool_find` all drop the `vision` domain when the vision venv is not configured ([`vision_venv_configured`](../plugin/vision/vision_availability.py)). Configure the vision venv if you rely on OCR tools.

> Note: with **no document open** and no `X-Document-URL`, `direct_flat` can't filter by document type, so it lists the **broad** tool catalog (core + specialized, all apps); once a document is active or targeted the list narrows to that app's tools. An `X-Document-URL` that doesn't resolve keeps the normal filtered list (and `tools/call` returns `DOCUMENT_NOT_FOUND`). `delegate` and `direct_discovery` keep the normal document-filtered list (in `direct_discovery`, `tool_find` covers the full no-document catalog on demand).

> Note: `initialize` advertises `tools.listChanged: true` so clients re-list when a document type is opened or closed. Changing `mcp.tool_exposure_mode` in Settings also advances the counter and sends `tools/list_changed`; the `instructions` text sent at `initialize` still describes the old mode until the client reconnects.

**Tool list changes:** Registering MCP routes installs one process-wide `GlobalEventBroadcaster` listener (`DocumentService.watch_open_doc_types`) that records `open_doc_types()` in `mcp_session.record_open_doc_types`. WriterAgent's own scratch documents (including files opened hidden for research) are excluded by `RuntimeUID`, while documents the user opened hidden still count. When the set of open document types changes (a new type opens, or the last document of a type closes), or when `mcp.tool_exposure_mode` changes in Settings (`mcp_session.advance_tool_catalog`), `tool_catalog_generation()` advances. Connected `GET /mcp` and `GET /sse` streams check the counter every 0.5 s (`_SSE_STOP_POLL_SEC`) and write `event: message` / `data: {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}`. Multiple document events inside one 0.5 s slice coalesce into one notification, and because WriterAgent has one process-wide session every connected stream receives the same frame. `/health` exposes `tool_catalog_generation` for the stdio bridge. Clients that never open `GET /mcp` or ignore `notifications/tools/list_changed` must re-run `tools/list` or reconnect.

---

## Current Status — What Was Implemented

The MCP server is **implemented and opt-in** (default off). Live summary (paths under `plugin/`):

- **HTTP + JSON-RPC:** [`plugin/mcp_server/server.py`](../plugin/mcp_server/server.py), [`plugin/mcp_server/mcp_protocol.py`](../plugin/mcp_server/mcp_protocol.py), [`plugin/mcp_server/wire_types.py`](../plugin/mcp_server/wire_types.py), [`plugin/mcp_server/cors.py`](../plugin/mcp_server/cors.py), package wiring in [`plugin/mcp_server/__init__.py`](../plugin/mcp_server/__init__.py). Endpoints: `/mcp`, `/health`, `/`, optional localhost `POST /debug` (see [Current HTTP MCP (2026)](#current-http-mcp-2026)).
- **Main-thread marshalling:** [`plugin/framework/queue_executor.py`](../plugin/framework/queue_executor.py) (`main.call`, `main.post`, queue drain via `com.sun.star.awt.AsyncCallback`). Chat streaming uses [`plugin/framework/async_stream.py`](../plugin/framework/async_stream.py) separately — MCP does **not** piggyback on the chat drain loop.
- **Document targeting** (two supported paths):
  - **Preferred:** `document_url` in `tools/call` arguments (popped before tool dispatch). Best for multi-document clients (Cursor, Hermes, custom agents).
  - **Fallback:** `X-Document-URL` HTTP header.
  - **RuntimeUID:** `document_url` may be a file URL **or** session `RuntimeUID` (untitled docs). Discover via `document_list_open` (`url` + `uid`).
  - **Per-result echo / mutation gates:** resolved target echoed as `document: {name, uid}` when the tool does not supply its own; concurrent mutating calls serialize per `uid:` / `url:` key. See `_resolve_mcp_doc_key` / `_mcp_tools_call` in `mcp_protocol.py`. Writer heading-tree / proximity / FTS caches share that `uid:` / `url:` identity (`DocumentService.doc_key`); document edits and unload emit `document:cache_invalidated`.
  - Companion guidance: https://github.com/KeithCu/cursor-libreoffice , https://github.com/KeithCu/libreoffice-skill
- **Config:** `mcp.mcp_enabled` (default false), `mcp.mcp_port` (default **18765**) in [`plugin/framework/config.py`](../plugin/framework/config.py) / `writeragent.json`.
- **UI:** Settings Page 1 (enable + port); menu Toggle / Status under WriterAgent; auto-start at LO launch (`McpModule.start_background`) and when Settings saves with MCP enabled. The sidebar hamburger items call `_dispatch_command` when those commands are not in the action-handler registry, which is how `McpModule.on_action` runs for the toolbar. Registered hamburger items still receive the sidebar frame.
- **Stdio bridge (optional):** [`scripts/mcp_bridge.py`](../scripts/mcp_bridge.py) for clients that speak stdio MCP.
- **Prompts / guidance:** specialized-delegation and review rules live in [`plugin/framework/prompts.py`](../plugin/framework/prompts.py); MCP `manual_read` maps the same pieces via [`plugin/chatbot/agent_manual.py`](../plugin/chatbot/agent_manual.py).

Orientation for AI assistants: [`AGENTS.md`](../AGENTS.md). Deep threading notes: [threading architecture — MCP](framework/threading.md#2-http-server-and-mcp-protocol-pluginmcp_server).

---

## Historical archive (pre-`plugin/` layout)

> **Archive mixed with later notes.** Subsections that still say `core/*.py` or REST `GET /tools` / `POST /tools/{name}` are design history — **not** the live map. Prefer [Current HTTP MCP (2026)](#current-http-mcp-2026) and [Current Status](#current-status--what-was-implemented) when anything conflicts. Rough path map: `core/mcp_server.py` → `plugin/mcp_server/`; main-thread helpers → `plugin/framework/queue_executor.py`; `core/async_stream.py` → `plugin/framework/async_stream.py`; prompt constants → `plugin/framework/prompts.py`; `core/config.py` → `plugin/framework/config.py`; `core/format_support.py` → `plugin/writer/html_import.py` / `html_export.py`.

### What Had Already Been Done (Writer Tools, Pre-MCP)

Before building the MCP server itself, the Writer tool set was expanded so that WriterAgent's
embedded AI (and future MCP clients) have a richer set of operations to work with.

### New file: `core/writer_ops.py`

Ported from `libreoffice-mcp-extension/pythonpath/uno_bridge.py` and adapted to WriterAgent's
`(model, ctx, args) → JSON string` function signatures. Contains both implementations and
`WRITER_OPS_TOOLS` schemas (OpenAI function-calling format).

**12 new Writer tools in 4 groups:**

| Group | Tools |
|---|---|
| Styles | `style_list`, `style_get_info` |
| Comments | `comment_list`, `comment_add`, `comment_delete`; specialized: `comment_scan_tasks`, `comment_get_workflow`, `comment_set_workflow`, `comment_check_stop` |
| Track changes | `tracking_start` / `stop` / `list` / `show`, `tracking_manage` |
| Tables | `table_list`, `table_get_cells`, `table_set_cell`, `table_manage_structure` |

### Updated: `core/document_tools.py`

- Removed 7 legacy unused functions (all superseded by `apply_content` /
  `get_content` / `search`).
- Imports `WRITER_OPS_TOOLS` from `writer_ops.py` and adds all 12 new functions to
  `TOOL_DISPATCH`. `WRITER_TOOLS` went from 5 tools to 17.

### Updated: `core/constants.py` (now `plugin/framework/prompts.py`)

`DEFAULT_CHAT_SYSTEM_PROMPT` / template assembly updated historically to list the new tool groups so the embedded AI knows they exist (live: `prompts.py`).

---

## Current State of the Standalone Extension

The standalone `libreoffice-mcp-extension` works but has a critical missing dependency:

```python
# ai_interface.py line 17 — this module does not exist in the repo
from main_thread_executor import execute_on_main_thread
```

All UNO calls must happen on LibreOffice's VCL main thread. The HTTP server runs on a
background thread. Without `main_thread_executor`, the HTTP handler has no safe way to call
UNO APIs.

This is the central engineering problem. Everything else (HTTP routing, tool dispatch, config)
is straightforward.

---

## How Clients Discover Tools and Context (implemented)

### Live MCP (JSON-RPC on `/mcp`)

Use **`POST /mcp`** with JSON-RPC 2.0:

- **`initialize`** — protocol handshake; `result.instructions` starts with the host machine's local date/time (zero tool calls), then lean tool-choice guidance (multi-doc targeting, document-type filter on `tools/list`), a mode hint, and a pointer to `manual_read(topic)`, the on-demand behavioral manual (not the full sidebar system prompt). Sidebar chat date injection is unchanged and separate.
- **`tools/list`** — core-tier tools for the target document (`X-Document-URL` header or active document). Each tool has `name`, `description`, and `inputSchema`. Specialized domains are documented on **`delegate_to_subagent`** (see [Where delegation guidance lives](#where-delegation-guidance-lives-mcp-vs-sidebar-chat)).
- **`tools/call`** — request → execute → JSON-RPC result. Document targeting (`document_url` / active doc) happens inside the executor on the LibreOffice main thread; long-running tool bodies then run on the HTTP worker. A failed tool is an MCP **tool result** (`isError`, `TOOL_EXECUTION_ERROR` or the tool's own code), HTTP 200 — not JSON-RPC `INTERNAL_ERROR` / HTTP 500. Clients treat HTTP 500 as transient and retry (Hermes retried `apply_style` ~150× in 0.5s). `BusyError` stays HTTP 429; timeouts stay 504.

Supporting HTTP routes: **`GET /health`**, **`GET /`** (server info and `mcp_endpoint` when enabled—not agent instructions).

> **Historical REST API:** `GET /tools`, `GET /documents`, `POST /tools/{name}` described in older notes are **not** the current transport. The live server is JSON-RPC on `/mcp` only (see [Current HTTP MCP](#current-http-mcp-2026)).

---

### Critical distinction: HTTP MCP vs stdio-only clients

WriterAgent's live server speaks **JSON-RPC 2.0 over HTTP** on `POST /mcp` (streamable HTTP). That works directly with Cursor and other HTTP-capable MCP hosts.

Clients that only support **stdio** (e.g. Claude Desktop spawning a subprocess) cannot connect to `http://localhost:18765/mcp` natively. Use the shipped stdio bridge instead.

### Stdio bridge (`scripts/mcp_bridge.py`)

The bridge is a **pure-stdlib** stdio MCP server that forwards JSON-RPC to LibreOffice's HTTP endpoint. The client spawns it once; the bridge **retries when LibreOffice is not up yet**, so startup order no longer matters.

**Configure** (absolute path to your checkout):

```json
{
  "mcpServers": {
    "writeragent": {
      "command": "python3",
      "args": ["/abs/path/to/writeragent/scripts/mcp_bridge.py"]
    }
  }
}
```

| Env var | Default | Purpose |
|---------|---------|---------|
| `WRITERAGENT_MCP_URL` | `http://localhost:18765/mcp` | Target MCP endpoint |
| `WRITERAGENT_MCP_PROTOCOL` | `2025-11-25` (keep in sync with [`wire_types.py`](../plugin/mcp_server/wire_types.py)) | Protocol version in placeholder `initialize` when LO is down |

**When LibreOffice is down at handshake:** `initialize` still succeeds locally (placeholder `instructions`, `tools.listChanged: true`); `tools/list` returns `[]`; other methods return a clear "not reachable" error. When LibreOffice answers a request with a JSON-RPC error and an HTTP error status (for example 400 `INVALID_PARAMS` or 429 `SERVER_BUSY`), the bridge forwards that error unchanged; only connection failures produce the "not reachable" error. A background watcher emits `notifications/tools/list_changed` when `/health` transitions to up or its `tool_catalog_generation` changes, so tools refresh **without restarting the MCP client**.

**Stale instructions edge case:** `initialize` `instructions` are delivered **once per MCP session**. If the bridge served the placeholder because LO was still starting, the client will **not** automatically receive the real manual when LO comes up — only the tool list refreshes. **Restart the MCP client** (or reconnect) after LibreOffice is running if you need the full `initialize` instructions. Direct HTTP clients that connect after LO is up are unaffected.

**Lone UTF-16 surrogates:** The bridge reads stdin with `surrogateescape` so malformed UTF-8 bytes do not terminate the read loop, and both the bridge and the HTTP MCP protocol handler reject any JSON-RPC request containing an unpaired surrogate (U+D800–U+DFFF, whether from malformed stdin bytes or `\uD800`–`\uDFFF` JSON escapes) with JSON-RPC `-32602` (`INVALID_PARAMS`). `prepare_tool_call` enforces the same rejection (as `VALIDATION_ERROR`) for chat, `wa.*` scripts, and sub-agents so lone surrogates never reach PyUNO.

**Implementation:** [`scripts/mcp_bridge.py`](../scripts/mcp_bridge.py). Tests: [`tests/mcp_server/test_mcp_bridge.py`](../tests/mcp_server/test_mcp_bridge.py).

> **Historical note:** Older docs described a ~30-line REST proxy hitting `GET /tools` / `POST /tools/{name}`. That REST API was never the live transport; use the bridge above for stdio clients.

---



```
External AI client (Claude Desktop, Cursor, etc.)
        |
        | HTTP POST /tools/table_list  + header X-Document-URL: file:///path/to/doc.odt
        v
  HTTPServer thread (background)
  MCPHandler.do_POST()
        |
        | put (func, args, future) on _mcp_queue; future.result(timeout=30)  <-- blocks HTTP thread
        v
  AsyncCallback Thread (loops every 100ms)
  Adds XCallback to LibreOffice main thread message queue
        |
  Main UI Thread (VCL event loop)
  drain_mcp_queue()
        |
        | _resolve_document(ctx, X-Document-URL) -> doc; execute_tool(tool_name, args, doc, ctx)
        | future.set_result(json_result)
        v
  HTTP thread unblocks, returns JSON to client
```

The key insight: **`com.sun.star.awt.AsyncCallback` safely executes code on the main UI thread**. 
By having a background Python thread repeatedly schedule an `XCallback`, we guarantee that `drain_mcp_queue()` is invoked on the correct VCL thread without locking up the UI or hitting OS-level thread-safety violations.

#### Why not a UNO Timer, Direct Dispatch, or UI Hacks?
*(Preserved from previous implementation documents)*
- **UNO Timer**: Using `com.sun.star.util.XTimerListener` fails to initialize. The LibreOffice system Python environment where the extension runs lacks the `com` package, and `uno.getTypeByName` fails to recognize the type.
- **Direct Dispatch**: Calling `DispatchHelper.executeDispatch` directly from the background thread causes a fatal "Operation not supported on this operating system" exception because GUI methods must strictly execute on the originating VCL thread.
- **UI Hacks**: We previously attempted to drain the MCP queue during active chat stream loops or sidebar layout recalculations (e.g., `getHeightForWidth`). However, this meant the MCP server would hang and time out whenever the user was idle.

`AsyncCallback` provides the only robust, thread-safe, and idle-friendly mechanism for this environment.

---

## Existing Pattern to Reuse (archive)

> Live chat drain: [`plugin/framework/async_stream.py`](../plugin/framework/async_stream.py). Live MCP main-thread queue: [`plugin/framework/queue_executor.py`](../plugin/framework/queue_executor.py). The sketch below is the original design note.

WriterAgent already had the correct threading pattern in `core/async_stream.py` (now `plugin/framework/async_stream.py`):

- **Worker thread** puts items on a `queue.Queue`.
- **Main thread** runs `run_stream_drain_loop()`. With `AsyncCallback` it takes one ready batch and returns to the VCL loop (re-arm via `addCallback`, or ~100 ms when idle). The blocking fallback is `q.get(timeout=0.1)` and `pump_ui_idle` (`processEventsToIdle`) when no callback can be armed.

This IS `main_thread_executor`. Do not reinvent it. The `_Future` class and
`execute_on_main_thread()` are thin additions on top of this existing pattern:

```python
# core/mcp_thread.py — thin wrapper around the existing queue pattern (~40 lines)
import threading, queue

_mcp_queue = queue.Queue()

class _Future:
    def __init__(self):
        self._event = threading.Event()
        self._result = None
        self._exc = None

    def set_result(self, v):   self._result = v; self._event.set()
    def set_exception(self, e): self._exc = e;   self._event.set()

    def result(self, timeout=30.0):
        if not self._event.wait(timeout):
            raise TimeoutError("UNO main-thread call timed out")
        if self._exc:
            raise self._exc
        return self._result

def execute_on_main_thread(func, *args, timeout=30.0):
    future = _Future()
    _mcp_queue.put((func, args, future))
    return future.result(timeout=timeout)

def drain_mcp_queue(max_per_tick=5):
    """Drain pending MCP requests. Called on the main thread."""
    for _ in range(max_per_tick):
        try:
            func, args, future = _mcp_queue.get_nowait()
        except queue.Empty:
            break
        try:
            future.set_result(func(*args))
        except Exception as e:
            future.set_exception(e)
```

### Idle-Time Draining (implemented: AsyncCallback)

The existing drain loop in `run_stream_drain_loop` only runs **during an active chat send**.
Between user interactions, the main thread is in LibreOffice’s VCL event loop, so MCP requests
would never be serviced if we only drained there.

**Implemented: AsyncCallback Thread.** A background thread in `main.py` loops (100ms, repeating) and schedules `drain_mcp_queue()` on the main thread using `com.sun.star.awt.AsyncCallback`. The listener class and `XCallback` import are defined inside `_start_mcp_timer()` so the module can load without UNO (e.g. for registry writing). See `main.py` for the exact code.

**Piggybacking on the chat drain loop was not used.** Servicing MCP only during active chat would break standalone use (e.g. external client with no sidebar chat). So we use the AsyncCallback thread only.

### Reference: `core/mcp_server.py` (archive — live is `plugin/mcp_server/`)

Early REST sketch: thin HTTP server reusing `execute_tool()` / Calc / Draw helpers, `GET /tools`, `POST /tools/{name}`, header-based `_resolve_document`. **Shipped surface is JSON-RPC on `/mcp`** in [`plugin/mcp_server/mcp_protocol.py`](../plugin/mcp_server/mcp_protocol.py) + [`plugin/mcp_server/server.py`](../plugin/mcp_server/server.py), with `document_url` args and `X-Document-URL` fallback, all UNO work via `main.call`.

---

## Tool List for External Clients

When the MCP server is enabled, external clients see the same **core-tier** tools WriterAgent exposes to sidebar chat for the resolved document type (counts in [Tool counts by surface](#tool-counts-by-surface)), not the full specialized registry unless `mcp.tool_exposure_mode` is `direct_flat` or `direct_discovery`.

**Writer (core examples):** `get_content`, `apply_content`, `search`, `apply_style`, `get_tree`, `style_list`, `style_get_info`, `comment_list`, `comment_add`, `comment_delete`, **`comment_edit`**, `tracking_start` / `stop` / `list` / `show`, `tracking_manage`, `table_*`, `image_generate` (…). Specialized UNO tools (`style_list` as domain tool, pages, charts, …) are reached via **`delegate_to_subagent`** unless direct exposure mode is enabled — see the count table instead of duplicating every specialized name here.

**Calc / Draw**: Core-tier tools registered from `plugin/calc/` and `plugin/draw/` (same registry MCP `tools/list` uses).

The server resolves the target document via **`document_url` in `tools/call` arguments** (preferred) or the **`X-Document-URL`** header (or active document if absent) and routes by document type.

---

## Document Targeting (implemented)

When multiple documents are open, the server does **not** rely on “active document” only —
that would race with focus and multiple users.

- **Preferred:** `document_url` argument on `tools/call` (file URL or RuntimeUID from `document_list_open`).
- **Fallback:** `X-Document-URL` HTTP header; if both missing, active document.
- Resolution and mutation gates: see [Current Status](#current-status--what-was-implemented) and `plugin/mcp_server/mcp_protocol.py`.

(Older notes below that only mention the header or `GET /documents` are incomplete.)

---

## Edit Tool Result Fields (structured returns)

The mutating edit tools return **structured, machine-readable fields** alongside the human `message`, so a client (MCP host or the in-app agent) can tell what actually happened instead of assuming `status: "ok"` means success.

**`apply_content`** (search path)
- `replaced_count` — how many occurrences were actually replaced. **`replaced_count: 0` returns `status: "error"`** (a search that matched nothing is no longer a silent "ok"); `> 0` returns `status: "ok"`.
- `occurrence` — optional 0-based selector for one replaceable Writer text match when `target="search"`; it cannot be combined with `all_matches=true`. Successful edits (replace and `position=before/after`) echo `occurrence`. Out of range uses `code: OCCURRENCE_OUT_OF_RANGE` and `use 0..N-1`. Empty replaceable ranges fall through to the existing miss / drawing-shape path; when only floating shapes match and review mode is off, `position="replace"` counts matches across those shapes.
- `position=before/after` — `inserted: true` and no `replaced_count`. Inline content (including inline math) lands at the exact match edge; block content (`<p>`, headings, lists, tables) lands before/after the paragraph that holds the match, and `snapped_to_paragraph: true` says the insert moved off the match edge to get there. When only floating shapes match, nothing is inserted and the call returns `SHAPE_TEXT_NEEDS_DELEGATION`.
- If a replacement raises mid-`all_matches`, the existing abort behavior stands (no partial-replace handling — the call surfaces the error).
- `dry_run=true` — does not edit; returns `replaceable` and `not_replaceable` lists (see §4).

**`apply_content`** (selection path, at a collapsed caret)
- Inline content (no block tags, no real newline) goes in at the caret without splitting the paragraph.
- Block content (`<p>`, headings, lists, tables, or text with line breaks) goes in as new paragraphs after the caret's paragraph, or before it when the caret is at the paragraph start.
- `snapped_to_paragraph: true` says the insert moved off the caret (only when the caret was mid-paragraph).
- In an empty paragraph the content is imported in place (styles apply); content with math segments is imported at the caret and may split the paragraph.

**`table_insert`** (Writer body cursor) — when the caret is inside or right after a word, the table goes in a new paragraph below the caret's paragraph; `snapped_to_paragraph: true` is set when the caret was not at the paragraph end.

**`apply_style`** — `applied` (bool), `target`, and `matched` (only when `target="search"`; a search miss returns `status:"error"`, `applied:false`, `matched:false`).

**`comment_add`** — `matched` (anchor found) and `comment_added`; an anchor miss returns `status:"error"`. `anchor_text` is echoed on success. Success also returns `name` (LibreOffice annotation Name) so a later call can reply. Optional `parent_name` (the `name` from `comment_list`) creates a threaded reply at that **immediate** parent — not coerced to the thread root — and skips `search` / `occurrence`. The parent stays unresolved; `comment_resolve` is the reply-and-resolve path. A reply success payload includes `parent_name`.

These fields are intended for clients to avoid parsing message strings; branch on `replaced_count` / `applied` / `comment_added`. Search no-ops now return `status:"error"` so clients do not treat missed edits as successful mutations.

---

## Security Notes

- Bind to `localhost` only by default. Never expose to external interfaces without understanding the risk.
- **No authentication** on the MCP HTTP API. Any process on the local machine can call the tools when the listener is up.
- **Optional public tunnels** (Settings → Expose via public tunnel — Cloudflare, Bore, ngrok, Tailscale; see [Public tunnel (optional)](#current-http-mcp-2026)) publish the same unauthenticated `/mcp` endpoint. Anyone who obtains the public URL can invoke tools against open documents in that LibreOffice instance.
- The HTTP server should be **opt-in** (`mcp_enabled: false` default). It starts when the user enables MCP and saves Settings, or uses Toggle / Status menu actions — not silently on every launch.

---

## What to Reuse from `libreoffice-mcp-extension/`

### `registration.py` — The Most Valuable Non-UNO File

This file contains several production-quality pieces that would take time to write from
scratch and should be copied nearly verbatim (adapting identifier strings only).

---

#### 1. Port management utilities (~60 lines) — copy verbatim

These three functions handle the full port lifecycle. Copy them into `core/mcp_server.py`:

```python
def _probe_health(host, port, timeout=2):
    """Probe /health endpoint. Returns True if OUR server responds."""
    # Uses http.client.HTTPConnection — no extra dependencies.
    # Checks for "WriterAgent MCP" in response body to distinguish from
    # other HTTP servers on the same port.

def _is_port_bound(host, port, timeout=1):
    """Returns True if anything at all is listening on host:port."""

def _kill_zombies_on_port(host, port):
    """Kill processes bound to the port that aren't our server (Windows only).
    On Linux just verifies the port is free. Safe to call on all platforms."""
```

Why you need these: without them, starting the server when the port is already bound
silently fails or throws an unhelpful `OSError: [Errno 98] Address already in use`.
The zombie killer is especially important on Windows where sockets linger after crashes.

---

#### 2. Dynamic menu state (~60 lines) — copy and adapt

The menu item that says "Start Server" when stopped and "Stop Server" when running, with
a "Starting..." transitional state. This uses the standard LibreOffice `XDispatch`
status-listener pattern:

```python
_STATE_STOPPED = "stopped"
_STATE_STARTING = "starting"
_STATE_RUNNING  = "running"
_server_state   = _STATE_STOPPED
_status_listeners_lock = threading.Lock()
_status_listeners_list = []   # [(listener, url), ...]

def _set_server_state(new_state): ...         # updates state + notifies listeners
def _notify_all_listeners(): ...              # pushes FeatureStateEvent to all
def _fire_status_event(listener, url, text): # sends one FeatureStateEvent

# On the dispatch handler class:
def addStatusListener(self, listener, url): ...
def removeStatusListener(self, listener, url): ...
```

Adapt: change the command URL prefix from `org.mcp.libreoffice:` to
`org.extension.writeragent:`. The rest is identical.

---

#### 3. Status dialog (~80 lines) — copy nearly verbatim

`_do_status()` builds a small programmatic dialog that shows version, host:port, autostart
flag, and a live health-check result. The health check runs in a background thread and
updates the dialog label while it is open — a clean UX pattern:

```python
def _do_status(self):
    # Shows: "MCP Server: STARTED / STOPPED"
    # "Version: ...", "Port: ...", "Autostart: ..."
    # "Health check: probing..." → updated to "OK" or "FAIL" from background thread
```

The programmatic dialog approach (creates controls via UNO service manager, no XDL file
needed) is fine here because it is small and entirely informational.

---

#### 4. `MCPAutoStartJob` (~25 lines) — copy verbatim

**Not needed:** auto-start ships via the `OnStartApp` startup job (`extension/Jobs.xcu`) → `McpModule.start_background`; do not add a second job.

```python
class MCPAutoStartJob(unohelper.Base, XJob, XServiceInfo):
    """Triggered by onFirstVisibleTask — starts MCP server at LO launch."""
    def execute(self, args):
        if _config.get("mcp_enabled", False):
            threading.Thread(target=_start_mcp_server, daemon=True).start()
        return ()
```

Adapt: use WriterAgent's existing `writeragent.json` config key `mcp_enabled` instead of
the LO native registry. Register this in `META-INF/manifest.xml` alongside WriterAgent's
existing jobs. The `onFirstVisibleTask` trigger is already used by the standalone extension
and does not conflict.

---

#### 5. Icons — copy directly

The running and stopped icon files live in WriterAgent [`extension/assets/`](../extension/assets/) (`running_{16,24,32,40}.png` and `stopped_{16,24,32,40}.png`). **MCP Server Status** declares `icon: stopped` in [`plugin/mcp_server/module.yaml`](../plugin/mcp_server/module.yaml); Toggle MCP Server is text-only. Hand-maintained [`extension/Addons.xcu`](../extension/Addons.xcu) reserves the Status menu slot (`ImageIdentifier`) and ships a default `Images` node (`%origin%/assets/stopped_16.png`). At runtime `MenuIcons.apply` ([`plugin/menu_state.py`](../plugin/menu_state.py)) loads `menu_icon_filename(prefix)` through `load_menu_graphic` and inserts/replaces the command image in each document module's ImageManager (which caps the menubar at 16 px).

---

#### 6. Menu entries — adapt from `Addons.xcu`

Add a `MCP Server` submenu under WriterAgent's existing `WriterAgent` top-level menu:

```xml
<node oor:name="N003" oor:op="replace">
  <prop oor:name="URL"><value>org.extension.writeragent:toggle_mcp_server</value></prop>
  <prop oor:name="Title"><value xml:lang="en-US">Start MCP Server</value></prop>
  <!-- icon: assets/stopped_16.png -->
</node>
<node oor:name="N004" oor:op="replace">
  <prop oor:name="URL"><value>org.extension.writeragent:mcp_status</value></prop>
  <prop oor:name="Title"><value xml:lang="en-US">MCP Server Status</value></prop>
</node>
```

Add the corresponding dispatch cases to WriterAgent's existing `trigger()` / dispatch
handler in `main.py`. No new UNO component registration needed — these commands go through
WriterAgent's existing `XDispatch` implementation.

---

#### 7. `MCPOptionsHandler` — optional, consider skipping

The standalone extension registers a `Tools > Options > MCP Server` page via
`XContainerWindowEventHandler`. This is more work to integrate (requires `OptionsDialog.xcu`
and `MCPServerConfig.xcs/xcu`) and uses the LO native config registry rather than
WriterAgent's `writeragent.json`.

**Recommendation**: skip this. Instead, add a new "MCP Server" tab to WriterAgent's existing
`WriterAgentDialogs/SettingsDialog.xdl` (which already uses the `dlg:page` multi-page
approach). The config reads/writes go through the existing `get_config()` / `set_config()`
in `core/config.py`. This is ~60 lines of XDL and ~30 lines of Python, consistent with how
WriterAgent already handles settings.

---

### Other Files

| File | Action |
|---|---|
| `uno_bridge.py` | Reference for future UNO operations (heading tree, text frames). Already covered in AGENTS.md. |
| `ai_interface.py` | HTTP server structure and CORS headers — rewrite as `core/mcp_server.py` (simpler, no `get_mcp_server()` indirection). |
| `mcp_server.py` | Tool schema catalog — cherry-pick when adding future Writer/Calc tools. |
| `MCPServerConfig.xcs/xcu` | Skip — WriterAgent uses `writeragent.json`. |
| `OptionsDialog.xcu` | Skip — use WriterAgent's existing Settings dialog tab instead. |
| `dialogs/MCPSettings.xdl` | Reference only — adapt controls into WriterAgent's SettingsDialog.xdl. |
| `description.xml` | Skip — different extension identity. |
| `Addons.xcu` (theirs) | Reference for menu XML structure — adapt to `org.extension.writeragent:` URLs. |
| `ProtocolHandler.xcu` (theirs) | Skip — WriterAgent already has its own protocol handler. |

---

## Tool Description and System Prompt Analysis

The standalone extension has no `AGENT.md` (the file doesn't exist — `GET /` returns empty
instructions). So this comparison is entirely about tool `description` strings in
`mcp_server.py` vs WriterAgent's descriptions (archive paths `core/writer_ops.py`,
`core/format_support.py`, `core/constants.py` → live `plugin/writer/`, `plugin/writer/html_import.py`, `plugin/writer/html_export.py`,
`plugin/framework/prompts.py`).

---

### What they do well (worth adopting)

#### 1. Behavioral guarantees in the description line

Their descriptions often embed a critical behavioral note directly in the one-line summary:

```
"Find and replace text (preserves formatting)"
"Replace the entire text of a paragraph (preserves style)"
"Duplicate a paragraph (with style) after itself."
```

WriterAgent's `apply_content` with `target="search"` automatically preserves
character-level formatting (fonts, colors, bold, background colors) when the replacement is
plain text — but the description doesn't say so. An AI that doesn't know this will
unnecessarily re-specify formatting it read from the document, or avoid the `search` target
when it's the right choice.

**Suggested addition** to `apply_content` description:

> "Plain-text replacements via `target='search'` automatically preserve all character
> formatting (bold, color, font, etc.) on the replaced text."

#### 2. Explaining the "why" of a feature

Their `bookmark_resolve` says "(bookmarks are stable across edits)" — this tells the AI
*why* it should prefer bookmarks over paragraph indices. The reason matters more than the
mechanism.

WriterAgent doesn't have the bookmark/locator system yet, but the same principle applies
to existing descriptions. For example, `style_list` says "they may be localized" — that's
good. The **standalone extension's** `find_text` description mentions "LO strips search string to plain to match" — that
explains a gotcha that would otherwise produce confusing failures. This is the right instinct;
do more of it.

#### 3. Inline usage hints in parameter descriptions

Their tools include brief usage hints inline with parameter definitions:

```python
"depth": {"description": "Levels: 1=direct children, 2=two levels, 0=unlimited (default: 1)"}
"count": {"description": "Consecutive paragraphs to duplicate (default: 1)"}
```

WriterAgent's parameter descriptions are generally good (especially `apply_content`
which is quite thorough). The new `writer_ops.py` tools could be tighter in a few spots.
For example, `set_track_changes` has `"enabled": {"type": "boolean", "description": "True
to enable track changes, False to disable."}` — functional but doesn't say when to use it.

**Suggested addition** to `set_track_changes` description:

> "Enable before AI edits to make changes reviewable by the user; disable when finished."

#### 4. `search` match shape (updated 2026-07)

`search` returns `{status, matches, count, returned}` where each match is
`{text, location, context}` — **not** `paragraph_index`. `text` is visible text (pending tracked deletions hidden), and hits with nothing visible left are omitted; a literal phrase (`regex=false`) is also found across a pending tracked deletion within one paragraph (`regex=true` is not). `location` is human-readable
(e.g. `"body"`, `"table 'Table1' cell B2"`, `"shape 'Callout 1'"`, `"comment by 'Ana'"`).
`context` is the enclosing paragraph or shape/comment text.

Parameters: `pattern` (required), `regex` (default **false**), `case_sensitive` (default **false** for read tools; shared property `case_sensitive_param()` in [`search_options.py`](../plugin/writer/search_options.py) for Writer, Calc, Draw and research grep search tools),
`max_results` (default 20), `return_offsets` (default **false** — body literal offsets in `get_content`'s `document_length` space only; no tables, regex,
no shapes/comments). An invalid regex returns `code: INVALID_REGEX`: the pattern is validated by LibreOffice's ICU engine via `TextSearch2` before searching (LibreOffice itself reports a bad pattern as zero hits); floating shapes and comments use Python `re` with no separate check (ICU-only syntax matches nothing there). Read search tools across domains share this case-insensitive default (omitted or JSON `null` means case-insensitive) and report `matched_case_sensitive`. Writer edit and anchor tools use the exact-first ladder (exact case first, insensitive fallback only when nothing matches); `apply_content`, `apply_style`, `set_selection`, `add_comment`, `footnotes_insert`, `page_insert_break`, and `page_replace_header_footer_text` report both `matched_case_sensitive` and `matched_folded` (cursor-only specialized `target='search'` inserts and TOC tools use the ladder without adding those fields).

`max_results` must be a positive integer. Body, table, and text frame searches use LibreOffice/ICU regex, while floating shapes and comments use Python `re`; `SEARCH_FAILED` includes the underlying exception text. A zero-width match stops the text-model walk, preserves `status: "ok"`, and sets `truncated: true` with a warning. A global cap of 10000 matches covers body text plus shapes and comments. `return_offsets=true` drops non-body `XText` hits (such as headers, footers, tables, and frames); offsets are in the `document_length` space (tracked deletions hidden), and an empty `ranges` result carries `note` when tracked deletions are pending. A failure while computing `return_offsets` (closed document or UNO error) is not `status: ok` with an empty `ranges` list; it is `DOCUMENT_DISPOSED` or `TOOL_EXECUTION_ERROR`. With `regex=false`, the floating-shape and comment sweep folds typographic quotes (`‘’‚‛` to `'`, `“”„‟` to `"`) and returns the original characters; dashes and spaces are not folded there, and `regex=true` does not rewrite the pattern.

`apply_content` `dry_run=true` previews edit-reachable matches in `replaceable` plus shape/comment previews in
`not_replaceable` (see `edit_reach_note` in the result). Replaceable body/table/frame rows include `occurrence`
(0-based, the index to pass back); `not_replaceable` rows have no `occurrence`. A row the edit would refuse carries
the refusal code in `edit_refused`, checked in the edit's order (protection before another author's Format change). `replaceable_count` is the
edit-path index space. An out-of-range `occurrence` returns `OCCURRENCE_OUT_OF_RANGE` with `replaceable` and
`not_replaceable` in `details` so the caller can recover. Regex on the edit path uses the same INVALID_REGEX check.
The preview validates parameters exactly as the edit does, so a call the edit would refuse (for example
`position='before'` with `all_matches=true`) is refused by the preview with the same error. `hyperlink_url_after`
is computed from the same normalized replacement the edit writes (complete entities decoded, the edge spaces
dropped from `old_content` also dropped from `content`).

#### 4b. (historical) Collabora `context_paragraphs` comparison

Collabora's `search` had a `context_paragraphs` parameter (default: 1) that returned
N paragraphs around each match. The **standalone extension's** `find_text` returned only `{start, end, text}`
per match. The current search tool uses a single enclosing-paragraph `context` string instead.

#### 5. Index / field refresh (implemented)

Document index and field refresh live as specialized tools `index_update_all` and
`field_update_all` (no duplicate alias names). Call `index_update_all` after bibliography
cite edits. A TOC rebuild drops customized formatting; one-entry
`index_insert_toc_entry`, `index_delete_toc_entry`, and `index_refresh_toc_entry`
do not call `update()`.

---

### Where WriterAgent is already ahead

#### 1. System prompt provides overarching workflow

WriterAgent's `DEFAULT_CHAT_SYSTEM_PROMPT` in `core/constants.py` (live: `plugin/framework/prompts.py`) provides the AI with
high-level workflow guidance before any tool call happens:

```
TRANSLATION: You are the translator. There is no translation tool and you need none.
FORMATTING RULES (CRITICAL): ...
```

The standalone extension has none of this — their `AGENT.md` was never written. Every
behavioral hint has to live inside individual tool descriptions, which is less efficient and
harder to update.

For WriterAgent's MCP server, `GET /` should serve the existing system prompt (per the
"Client Discovery" section above). This gives external clients the same preparation the
embedded AI gets.

#### 2. The HTML/Markdown gotcha is documented

`"DO NOT escape HTML entities: Send <h1> NOT &lt;h1&gt;"` is a LibreOffice-specific gotcha
that the standalone extension ignores entirely because it doesn't use the Markdown/HTML
import path. WriterAgent's system prompt covers this thoroughly and correctly.

#### 3. Standalone extension `find_text` "LO strips to plain" warning

The note that LibreOffice strips formatted text to plain for search is critical — it means
the AI can search for "Chapter 1" even if the document has it formatted bold. The standalone
extension's `replace_in_document` doesn't mention this, which could lead to confused AI
behavior when a formatted-text search fails.

#### 4. `apply_content` description is more complete

WriterAgent's `search` / `apply_content` descriptions cover the full range of targets in one sentence and cross-
reference each other for the range workflow. The standalone extension's `replace_in_document`
is much simpler and doesn't explain when to use it vs rewriting the whole document.

---

### System prompt additions worth making now

> **Historical analysis — superseded.** The review-workflow suggestion below predates the shipped review-mode contract: `WRITER_REVIEW_MODES_RULES` in [`prompts.py`](../plugin/framework/prompts.py) now says the USER picks the review mode and the agent must NEVER accept/reject its own tracked changes. Paths/names are also stale (`core/constants.py` → `plugin/framework/prompts.py`; `target="full"` → `full_document`; "FORMATTING RULES" → "APPLY_DOCUMENT_CONTENT AND HTML"). Kept for history only.

The `DEFAULT_CHAT_SYSTEM_PROMPT` in `core/constants.py` (archive) should get a workflow section for
the new tools. Currently the TOOLS list mentions them but gives no usage patterns. Suggested
additions to that section:

```
REVIEW WORKFLOW: set_track_changes(enabled=true) → make edits → get_tracked_changes (to
show user what changed) → accept_all_changes or reject_all_changes → set_track_changes(enabled=false).

TABLE WORKFLOW: table_list → table_get_cells (understand structure) → table_set_cell for
targeted edits. For new tables or full rewrites, use apply_content with an HTML/Markdown table.

STYLE WORKFLOW: style_list (discover exact localized names) → apply a style by name in
apply_content markup, or use set_paragraph_style (see uno_bridge) for direct style application.
```

---

### What they have that WriterAgent lacks and should eventually add

In priority order (updated 2026-11-05):

1. ~~**`context` in search**~~ — **Shipped:** `search` returns enclosing-paragraph `context` strings; offset mode remains body-only via `return_offsets`.

2. **`set_paragraph_style` (direct)** — not a registered tool name today. The `style_list`
   tool makes a direct style-by-name API useful; consider exposing something equivalent now that `style_list` exists (do not treat removed `find_text` / markdown tool names as the live surface).

3. **`set_document_protection`** — useful for "lock the document while I review AI edits" workflow.

4. ~~**`document_get_properties` / `document_set_properties`**~~ — **Shipped** as fields-domain specialized tools (title,
   author, subject, keywords, user-defined properties; product `WriterAgent*` names are read-only).

---

## Future Work — Consider Doing Next

Use this list to keep MCP and related tooling moving forward. Nothing here is required for
current functionality.

### Shipped since this doc was written (removed from backlog)

- **Auto-start on LO launch:** `McpModule.start_background` ([`plugin/mcp_server/__init__.py`](../plugin/mcp_server/__init__.py)), called by [`plugin/main.py`](../plugin/main.py) during the `OnStartApp` bootstrap ([`extension/Jobs.xcu`](../extension/Jobs.xcu)), starts the MCP server at launch when `mcp.mcp_enabled` is true (so no separate `XJob` was needed; `McpModule.initialize` only registers routes).
- **Stdio proxy:** [`scripts/mcp_bridge.py`](../scripts/mcp_bridge.py) for stdio MCP clients.
- **JSON-RPC on `/mcp`:** streamable HTTP + JSON-RPC 2.0 ([Current HTTP MCP (2026)](#current-http-mcp-2026)).
- **`document_url` on `tools/call`:** preferred targeting ([Document Targeting](#document-targeting-implemented)).
- **`tool_find` + `mcp.tool_exposure_mode`:** `direct_flat` / `direct_discovery` ([Exposing specialized tools directly](#exposing-specialized-tools-directly-mcptool_exposure_mode)).
- **`get_tree`:** core-tier outline tool.
- **Search `context` on `search`.**
- **`apply_style`:** core-tier style application (including search target).

### Tool and prompt improvements (optional)

- **Tool descriptions:** e.g. add to `apply_content`: “Plain-text replacements via
  `target='search'` automatically preserve character formatting.” Add usage hints to
  `set_track_changes` and similar.
- **`set_document_protection`** and other protection UX as needed. Index/field refresh remains
  `index_update_all` / `field_update_all`.

### Dynamic Domain Discovery ("Learn-on-the-Fly")

**Superseded in part by shipped `tool_find(domain?)` in `direct_discovery` mode** — the manual-discovery sketch below is historical; live workflow is `tool_find()` → domain → `tools/call` by name.

*Historical sketch:*

*   **The Idea:** Instead of listing every specialized tool in `tools/list`, we provide a "Toolbox Discovery" tool.
*   **The Tools:**
    1.  `get_domain_toolbox(domain)` — Returns a human-readable text summary of all tool schemas for a specific domain (e.g., `shapes`, `styles`).
    2.  `execute_specialized_tool(tool_name, arguments)` — A generic executor that takes a JSON blob of arguments and runs the tool via the existing `ToolRegistry`.
*   **The Workflow:** 
    1.  The host model sees it needs to edit a shape.
    2.  It calls `get_domain_toolbox(domain="shapes")`.
    3.  The server returns the documentation for `create_shape`, `edit_shape`, etc.
    4.  The host "learns" the API on-the-fly and calls `execute_specialized_tool` with the correct parameters.
*   **Benefit:** Zero schema bloat on the host, no refetching required, and it leverages the server's existing validation logic.

## Open

- `[feature S many]` Expose a direct paragraph-style setter tool (a `set_paragraph_style` equivalent now that `style_list` exists). (§ What they have that WriterAgent lacks and should eventually add)
- `[feature S few]` Add a `set_document_protection` tool so users can lock the document while reviewing AI edits. (§ What they have that WriterAgent lacks and should eventually add)
- `[eng S many]` Add behavioral hints to tool descriptions, such as noting that plain-text `target='search'` replacements preserve character formatting and when to use `set_track_changes`. (§ Tool and prompt improvements (optional))
- `[idea L few]` Per-client or per-session LLM endpoint settings for MCP so two hosts can use different sub-agent backends. (§ Per-connection vs global configuration (multiple servers))
- `[eng S few]` Optionally re-enable HTTP/1.1 on the MCP listener with an explicit `handle_expect_100` override, retested against LibreOffice's bundled Python. (§ Future options (if you re-enable HTTP/1.1))
- [x] `[eng S few]` Skip `get_active_document` in `tools/list` when AsyncCallback dispatch is unavailable so the HTTP worker cannot hang with no timeout. (§ Future options (if you re-enable HTTP/1.1)) (Fixed: `QueueExecutor.call` raises `RuntimeError` off-main when AsyncCallback is unavailable, and the call has a 10 s timeout.)
- `[eng S few]` Remove the rule pointer in the `tracking_manage` description, which costs tokens on every `tools/list` `[3214]`.
- `[eng S few]` MCP listener: add a whole-request deadline covering the known-length drain and `read_json_body` (each read already has the handler timeout) `[3670]`.
- `[eng S few]` Check that `compute_service`'s own request-body reader follows the same drain rule `[4591]`.
- `[eng S few]` Make the stdio bridge (`scripts/mcp_bridge.py`) forward `notifications/cancelled` during a call `[4629]`.
