#!/usr/bin/env python3
"""
MCP server exposing the Ratsinfo search/query API.

Tools:
  search - hybrid/lexical/semantic search over the council meeting documents,
           with filters and recency boost (delegates to POST /search)
  health - status of the API and the Qdrant instance (GET /health)

The server talks to the FastAPI service (env API_URL; default
http://api:8000 inside the compose network, http://localhost:8000 on the
host) and uses stdio transport: it is spawned by the MCP client.

Usage in MCP clients (stdio), run from the project directory:
  docker compose run --rm -T mcp
"""

from __future__ import annotations

import hmac
import json
import os
import urllib.error
import urllib.request

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

API_URL = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")

# Bearer token guard for the streamable-http transport. MCP clients answer
# a 401 with OAuth discovery and then prompt for a token, so bearer auth is
# the one method every client can use (HTTP basic auth is not supported by
# the MCP spec). Empty token (default, local dev) disables the check.
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")

# Host validation (DNS rebinding protection). FastMCP enables it with an
# empty allowlist when binding to 0.0.0.0, which rejects every request
# (HTTP 421) - so the allowlist is set explicitly. Portless and port-suffixed
# variants both match, for the nginx reverse proxy (Host: 127.0.0.1:18083)
# and direct local access (Host: localhost:8003).
mcp = FastMCP(
    "ratsinfo-search",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=os.environ.get(
            "MCP_ALLOWED_HOSTS",
            "127.0.0.1,127.0.0.1:*,localhost,localhost:*,[::1]:*,[::1]").split(","),
        allowed_origins=[
            o for o in os.environ.get("MCP_ALLOWED_ORIGINS", "").split(",") if o],
    ),
)


def api_request(method: str, path: str, body: dict | None = None) -> dict:
    """Call the REST API, return the parsed JSON body (raises on errors)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


@mcp.tool()
def search(
    query: str,
    limit: int = 10,
    mode: str = "hybrid",
    committee: str | list[str] | None = None,
    doc_type: str | list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    recency_boost: float = 0.0,
) -> str:
    """Search the council meeting documents of the city of Flensburg
    (Ratsinformationssystem).

    Args:
        query: Search query text (German works best, e.g. "Haushalt Kulturbüro").
        limit: Maximum number of hits (1-100, default 10).
        mode: "hybrid" (dense + sparse, RRF fusion, default), "lexical"
              (keyword/BM25 only) or "semantic" (embedding only).
        committee: Committee name(s) to filter by, e.g. "Hauptausschuss" or
                   ["Ratsversammlung", "Hauptausschuss"] (OR-combined).
        doc_type: Document type(s) to filter by: one of "session package",
                  "invitation", "agenda", "minutes", "protocol",
                  "resolution text", "resolution draft", "motion",
                  "info text", "objection note", "announcement",
                  "supplement", "amendment", "other" (list allowed, OR-combined).
        date_from: Earliest meeting date, YYYY-MM-DD.
        date_to: Latest meeting date, YYYY-MM-DD.
        recency_boost: 0.0 (off, default) to 1.0 (maximum); multiplies each
                       hit's score by (1 + boost * 2^(-age_days/90)).

    Returns:
        JSON with query, mode, count and a results array; each hit has
        score, text (chunk), chunk_index, document_url (source PDF),
        title, type and found_in (meeting contexts with committee and date).
    """
    body: dict = {"query": query, "limit": limit, "mode": mode,
                  "recency_boost": recency_boost}
    filters: dict = {}
    if committee:
        filters["committee"] = committee
    if doc_type:
        filters["type"] = doc_type
    if date_from:
        filters["date_from"] = date_from
    if date_to:
        filters["date_to"] = date_to
    if filters:
        body["filters"] = filters

    try:
        result = api_request("POST", "/search", body)
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")[:500]
        return json.dumps({"error": f"API error HTTP {err.code}: {detail}"})
    except urllib.error.URLError as err:
        return json.dumps({"error": f"API not reachable at {API_URL}: {err}"})

    # Keep the response compact: truncate the chunk texts
    for hit in result.get("results", []):
        text = hit.get("text") or ""
        hit["text"] = text[:1500] + ("…" if len(text) > 1500 else "")
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def health() -> str:
    """Check the status of the Ratsinfo API and the Qdrant instance.

    Returns JSON with the overall status ("ok" or "degraded") and the Qdrant
    version, or the connection error.
    """
    try:
        result = api_request("GET", "/health")
    except urllib.error.URLError as err:
        return json.dumps({"error": f"API not reachable at {API_URL}: {err}"})
    return json.dumps(result, ensure_ascii=False)


MANUAL_STYLE = """
body { font-family: -apple-system, 'Segoe UI', Roboto, sans-serif; max-width: 720px;
       margin: 2rem auto; padding: 0 1rem; line-height: 1.55; color: #1a1a2e; }
h1 { font-size: 1.6rem; } h2 { font-size: 1.2rem; margin-top: 2rem; }
code, pre { font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; }
pre { background: #f4f4f8; border-radius: 8px; padding: 0.9rem; overflow-x: auto;
      font-size: 0.85rem; }
.auth { background: #fff7e0; border: 1px solid #e8b93c; border-radius: 8px;
        padding: 0.9rem 1rem; }
.muted { color: #666; }
"""

FAVICON = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
           "viewBox='0 0 16 16'%3E%3Crect width='16' height='16' rx='3' "
           "fill='%231a1a2e'/%3E%3Crect x='3.5' y='6.5' width='9' "
           "height='6.5' rx='1' fill='%23e8b93c'/%3E%3Cpath d='M5.5 6.5V5a2.5 "
           "2.5 0 0 1 5 0v1.5' fill='none' stroke='%23e8b93c' "
           "stroke-width='1.5'/%3E%3C/svg%3E")


def client_manual_html(endpoint_url: str) -> str:
    """HTML setup manual shown for plain GET requests to the MCP endpoint."""
    stdio_conf = {
        "mcpServers": {
            "ratsinfo-search": {
                "command": "docker",
                "args": ["compose", "run", "--rm", "-T", "mcp"],
            }
        }
    }
    http_conf = {
        "mcpServers": {
            "ratsinfo-search": {"url": endpoint_url}
        }
    }
    curl = (
        f'curl -X POST {endpoint_url} \\\n'
        "  -H 'Content-Type: application/json' \\\n"
        "  -H 'Accept: application/json, text/event-stream' \\\n"
        '  -d \'{"jsonrpc":"2.0","id":1,"method":"initialize",'
        '"params":{"protocolVersion":"2025-03-26","capabilities":{},'
        '"clientInfo":{"name":"curl","version":"0"}}}\''
    )
    token_required = bool(MCP_AUTH_TOKEN)
    title = "Ratsinfo Search MCP Server"
    if token_required:
        title += " — Bearer token required"
    if token_required:
        auth_html = f"""
<h2>Authentication</h2>
<p class="auth">This MCP endpoint requires a <strong>bearer token</strong>
(the server's <code>MCP_AUTH_TOKEN</code>): requests must send
<code>Authorization: Bearer &lt;token&gt;</code>. MCP clients react to the
<code>401</code> challenge by asking for a token &mdash; paste the token
value there, or configure the header directly in your client's server
entry.</p>
<p>The rest of this site (chat, search UI, statistics) is behind HTTP basic
auth. The MCP endpoint is exempt from that and uses the bearer token
instead &mdash; do <em>not</em> enter a basic-auth username/password when
your client asks for a token.</p>
"""
    else:
        auth_html = """
<h2>Authentication</h2>
<p>Token auth is currently disabled (no <code>MCP_AUTH_TOKEN</code> set).
In production this endpoint requires a bearer token
(<code>Authorization: Bearer &lt;token&gt;</code>): clients prompt for it
after the <code>401</code> challenge.</p>
"""
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>{title}</title>
<link rel="icon" href="{FAVICON}">
<style>{MANUAL_STYLE}</style></head>
<body>
<h1>Ratsinfo Search &mdash; MCP Server</h1>
<p>Model Context Protocol server exposing search over the council meeting
documents (Ratsinformationssystem) of the city of Flensburg.</p>
{auth_html}

<h2>Tools</h2>
<ul>
  <li><code>search</code> &ndash; hybrid/lexical/semantic search over the council
      meeting documents, with filters (committee, document type, date range) and
      a recency boost.</li>
  <li><code>health</code> &ndash; status of the search API and the Qdrant instance.</li>
</ul>

<h2>Connect via streamable HTTP (this URL)</h2>
<p>Point any MCP client that supports the streamable HTTP transport
(spec 2025-03-26) at this endpoint:</p>
<pre><code>{endpoint_url}</code></pre>
<p>Client configuration (e.g. Claude Desktop, Cursor, VS Code &ndash; exact shape
varies by client):</p>
<pre><code>{json.dumps(http_conf, indent=2)}</code></pre>
<p class="muted">MCP requests are POSTed to this URL; a browser GET shows this
page.</p>

<h2>Connect via stdio (docker)</h2>
<p>Alternatively, let the client spawn the server as a subprocess. Run from the
flenski2 project directory (or add
<code>--project-directory /path/to/flenski2</code> to the args):</p>
<pre><code>{json.dumps(stdio_conf, indent=2)}</code></pre>

<h2>Verify with curl</h2>
<pre><code>{curl}</code></pre>

<h2>Environment variables</h2>
<ul>
  <li><code>API_URL</code> &ndash; search API used by the tools
      (default <code>http://localhost:8000</code>).</li>
  <li><code>MCP_TRANSPORT</code> &ndash; <code>stdio</code> (default) or
      <code>streamable-http</code>.</li>
  <li><code>MCP_HOST</code> / <code>MCP_PORT</code> &ndash; bind address for
      streamable-http (default <code>0.0.0.0:8000</code>).</li>
  <li><code>MCP_AUTH_TOKEN</code> &ndash; when set, the streamable-http
      endpoint requires <code>Authorization: Bearer &lt;token&gt;</code>;
      enter the token in your MCP client when it asks for one.</li>
</ul>
</body>
</html>"""


class ClientManualMiddleware:
    """ASGI wrapper that answers plain browser GETs with the setup manual.

    The streamable-HTTP protocol uses GET (Accept: text/event-stream) and
    POST on the same path; those requests pass through unchanged. Any other
    GET (browser, curl) receives the manual as HTML.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("method") == "GET":
            headers = {
                key.decode("latin-1").lower(): value.decode("latin-1")
                for key, value in scope.get("headers", [])
            }
            if "text/event-stream" not in headers.get("accept", ""):
                path = scope.get("path", "")
                if path == "/" or path.rstrip("/") == "/mcp":
                    from starlette.responses import HTMLResponse

                    scheme = headers.get("x-forwarded-proto", "http")
                    host = (headers.get("x-forwarded-host")
                            or headers.get("host", "localhost"))
                    url = os.environ.get("MCP_PUBLIC_URL",
                                         f"{scheme}://{host}/mcp")
                    await HTMLResponse(
                        client_manual_html(url))(scope, receive, send)
                    return
        await self.app(scope, receive, send)


class BearerAuthMiddleware:
    """Requires ``Authorization: Bearer <token>`` when MCP_AUTH_TOKEN is set.

    Rejects with 401 + ``WWW-Authenticate: Bearer`` (the challenge MCP clients
    expect; it makes them prompt for a token). Wrapped INSIDE
    ClientManualMiddleware, so plain browser GETs still show the setup manual
    (it contains no secrets); real MCP traffic (POST, SSE GET) is checked.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if MCP_AUTH_TOKEN and scope["type"] == "http":
            headers = {
                key.decode("latin-1").lower(): value.decode("latin-1")
                for key, value in scope.get("headers", [])
            }
            auth = headers.get("authorization", "")
            expected = "Bearer " + MCP_AUTH_TOKEN
            if not hmac.compare_digest(auth, expected):
                from starlette.responses import JSONResponse

                await JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )(scope, receive, send)
                return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    # stdio transport (default): spawned by an MCP client as a subprocess.
    # "streamable-http": serves the tools over HTTP for remote clients
    # (behind the host nginx, see deploy/). A plain GET on the endpoint
    # (e.g. opened in a browser) returns the client setup manual.
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "streamable-http":
        import uvicorn

        mcp.settings.host = os.environ.get("MCP_HOST", "0.0.0.0")
        mcp.settings.port = int(os.environ.get("MCP_PORT", "8000"))
        app = ClientManualMiddleware(
            BearerAuthMiddleware(mcp.streamable_http_app()))
        uvicorn.run(app, host=mcp.settings.host, port=mcp.settings.port)
    else:
        mcp.run()
