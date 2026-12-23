"""On-demand local dashboard for the governed browser.

The browser is headless by design: it never opens a window on the operator's
desktop and never steals focus. This dashboard is how a person *watches* it
when they want to, over HTTP on loopback, with the same API key that protects
the MCP transport.

Three defences apply to every state-changing request:

* **API key** - the same ``ApiKeyRegistry`` the HTTP transport uses; the tenant
  is derived from the key, never from the request body
* **Host allowlist** - rejects DNS-rebinding, where an attacker's hostname
  resolves to 127.0.0.1 and the browser then sends the attacker's ``Host``
* **Origin + CSRF** - a cross-site form post cannot set a custom header, so
  requiring ``X-WebLens-CSRF`` plus a same-origin ``Origin`` closes the CSRF gap

Nothing here lets the browser act on its own. ``/browser/api/execute`` only
dispatches an action that was already prepared and approved through the MCP
surface. ``/browser/api/handoff/begin`` and ``/handoff/end`` pause and resume
agent control for an explicit manual takeover (login, CAPTCHA, a sensitive
confirmation); both require the session lease, like every other session call.
"""

from __future__ import annotations

import html
import json
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from ..config import Settings
from ..tenancy import ApiKeyRegistry

__all__ = ["create_dashboard", "create_test_dashboard", "dashboard_routes"]

_CSRF_HEADER = "x-weblens-csrf"


def _detail(message: str, status: int) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=status)


def _as_dict(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return value


class _Guard:
    """Shared auth + anti-CSRF checks for every dashboard route."""

    def __init__(self, settings: Settings, registry: ApiKeyRegistry, runtime: Any):
        self.s = settings
        self.registry = registry
        self.runtime = runtime

    # -- individual checks -------------------------------------------------

    def tenant(self, request: Request) -> str | None:
        return self.registry.authenticate_header(
            request.headers.get("authorization"),
            request.headers.get("x-api-key"),
        )

    def host_ok(self, request: Request) -> bool:
        allowed = self.s.mcp_host_allowlist
        if not allowed or "*" in allowed:
            return True
        raw = (request.headers.get("host") or "").strip().lower()
        if not raw:
            return False
        # Split the port off without assuming there is at most one colon:
        # ``[::1]:8000`` and ``::1`` are both valid Host values.
        if raw.startswith("["):
            hostname = raw[1 : raw.find("]")] if "]" in raw else raw
        elif raw.count(":") == 1:
            hostname = raw.rsplit(":", 1)[0]
        else:
            hostname = raw
        # ``localhost.`` reaches loopback exactly like ``localhost``. An
        # allowlist that treats them differently is matching the string, not
        # the destination.
        hostname = hostname.strip().rstrip(".").lower()
        if not hostname:
            return False
        return hostname in {str(a).strip().lower().rstrip(".") for a in allowed}

    def origin_ok(self, request: Request) -> bool:
        origin = (request.headers.get("origin") or "").strip()
        if not origin:
            # A same-origin GET or a non-browser client sends no Origin.
            return True
        explicit = self.s.origin_allowlist
        if "*" in explicit:
            return True
        parts = urlsplit(origin)
        origin_host = (parts.hostname or "").lower()
        if explicit:
            return origin_host in explicit or origin.lower() in explicit
        return origin_host in self.s.mcp_host_allowlist

    def csrf_ok(self, request: Request) -> bool:
        return bool((request.headers.get(_CSRF_HEADER) or "").strip())

    # -- combined ----------------------------------------------------------

    def gate(self, request: Request, *, mutating: bool) -> Response | None:
        """Return an error response, or ``None`` when the request may proceed."""
        if not getattr(self.s, "browser_agent_enabled", False):
            return _detail("interactive browsing is disabled", 404)
        if self.tenant(request) is None:
            return _detail("missing or invalid API key", 401)
        if not self.host_ok(request):
            return _detail("Host not allowed", 403)
        if mutating:
            if not self.csrf_ok(request):
                return _detail("missing CSRF header", 403)
            if not self.origin_ok(request):
                return _detail("Origin not allowed", 403)
        return None


_INDEX = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WebLens browser</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
background:#0d1117;color:#c9d1d9}
header{display:flex;align-items:center;gap:12px;padding:12px 16px;
border-bottom:1px solid #21262d;background:#161b22;position:sticky;top:0;z-index:5}
h1{font-size:13px;margin:0;letter-spacing:.08em;text-transform:uppercase;color:#8b949e}
main{display:grid;grid-template-columns:280px 1fr;height:calc(100vh - 49px)}
#side{border-right:1px solid #21262d;overflow:auto;display:flex;flex-direction:column}
#approvals{border-bottom:1px solid #21262d;flex:0 0 auto}
#sessions{flex:1 1 auto;overflow:auto}
.panel-h{padding:6px 14px;font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#8b949e;background:#161b22}
.appr{padding:8px 14px;border-top:1px solid #161b22}
.appr .k{color:#d29922}
.appr .u{color:#6e7681;font-size:11px;word-break:break-all;margin:2px 0 5px}
.appr button{font-size:11px;padding:3px 8px}
.sess{padding:10px 14px;border-bottom:1px solid #161b22;cursor:pointer}
.sess:hover{background:#161b22}
.sess.on{background:#1f2937;border-left:2px solid #58a6ff}
.sess .u{color:#58a6ff;word-break:break-all;font-size:12px}
.sess .m{color:#6e7681;font-size:11px;margin-top:3px}
#view{padding:16px;overflow:auto}
#meta{color:#8b949e;font-size:12px;margin-bottom:10px;word-break:break-all}
#text{white-space:pre-wrap;background:#161b22;border:1px solid #21262d;
border-radius:6px;padding:14px;max-height:70vh;overflow:auto}
button{background:#21262d;color:#c9d1d9;border:1px solid #30363d;border-radius:6px;
padding:5px 10px;font:inherit;cursor:pointer}
button:hover{background:#30363d}
.badge{font-size:11px;padding:2px 7px;border-radius:999px;border:1px solid #30363d}
.blocked{color:#f85149;border-color:#f85149}
.ok{color:#3fb950;border-color:#3fb950}
.hand{color:#d29922}
.sess button{margin-top:5px;font-size:11px}
#empty{color:#6e7681;padding:24px}
</style></head><body>
<header>
<h1>WebLens browser</h1>
<span class="badge" id="count">0 sessions</span>
<button id="refresh">refresh</button>
<span style="color:#6e7681;font-size:11px" id="status"></span>
</header>
<main>
<div id="side"><div id="approvals"></div><div id="sessions"></div></div>
<div id="view"><div id="empty">Select a session to watch it.</div>
<div id="meta"></div><div id="text"></div></div>
</main>
<script>
const key = sessionStorage.getItem('wl_key') || prompt('API key') || '';
sessionStorage.setItem('wl_key', key);
const H = {'X-API-Key': key, 'X-WebLens-CSRF': '1'};
let current = null;

async function api(path, opts) {
  const r = await fetch(path, Object.assign({headers: H}, opts || {}));
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r.json();
}
function el(tag, cls, txt) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (txt != null) n.textContent = txt;
  return n;
}
async function loadSessions() {
  const box = document.getElementById('sessions');
  const status = document.getElementById('status');
  try {
    const list = await api('/browser/api/sessions');
    box.textContent = '';
    document.getElementById('count').textContent = list.length + (list.length === 1 ? ' session' : ' sessions');
    if (!list.length) { box.append(el('div', 'sess', 'No live sessions.')); return; }
    for (const s of list) {
      const d = el('div', 'sess' + (current && current.session_id === s.session_id ? ' on' : ''));
      d.append(el('div', 'u', s.url || 'about:blank'));
      d.append(el('div', 'm', s.label || s.session_id.slice(0, 12)));
      d.append(el('div', 'm', 'steps ' + s.steps + ' · actions ' + s.actions + ' · bytes ' + s.typed_bytes));
      if (s.handoff) {
        const left = Math.max(0, Math.round(s.handoff.expires_at - Date.now() / 1000));
        d.append(el('div', 'm hand', 'MANUAL TAKEOVER · ' + (s.handoff.reason || 'operator')
          + ' · ' + left + 's left · ' + (s.handoff.visible ? 'window shown' : 'headless')));
        const rb = el('button', '', 'resume agent');
        rb.onclick = (ev) => { ev.stopPropagation(); endHandoff(s); };
        d.append(rb);
      } else {
        const tb = el('button', '', 'take over');
        tb.onclick = (ev) => { ev.stopPropagation(); beginHandoff(s); };
        d.append(tb);
      }
      // The listing never carries the lease, so watching needs one the operator
      // supplies for that session. It is held in memory only, never persisted.
      d.onclick = () => {
        const lease = sessionStorage.getItem('wl_lease_' + s.session_id)
          || prompt('Lease for ' + s.session_id.slice(0, 12)) || '';
        if (!lease) return;
        sessionStorage.setItem('wl_lease_' + s.session_id, lease);
        current = {session_id: s.session_id, lease: lease};
        loadSessions(); watch();
      };
      box.append(d);
    }
    status.textContent = '';
  } catch (e) { status.textContent = e.message; }
}
async function watch() {
  if (!current) return;
  const meta = document.getElementById('meta'), text = document.getElementById('text');
  try {
    const o = await api('/browser/api/observe', {
      method: 'POST', headers: Object.assign({'Content-Type': 'application/json'}, H),
      body: JSON.stringify({session_id: current.session_id, lease: current.lease})
    });
    const badge = o.challenge ? ' · BLOCKED' : '';
    meta.textContent = (o.title || '(untitled)') + ' — ' + o.url + badge;
    meta.className = o.challenge ? 'blocked' : '';
    text.textContent = (o.text || '').slice(0, 20000) || '(no readable text)';
  } catch (e) { meta.textContent = e.message; }
}
// approvals
async function loadApprovals() {
  const box = document.getElementById('approvals');
  try {
    const list = await api('/browser/api/approvals');
    box.textContent = '';
    box.append(el('div', 'panel-h', 'Pending approvals (' + list.length + ')'));
    for (const a of list) {
      const row = el('div', 'appr');
      row.append(el('div', 'k', a.kind + ' · ' + (a.node || '(no node)')));
      row.append(el('div', 'u', a.url || ''));
      const exp = a.expiry ? Math.max(0, Math.round(a.expiry - Date.now() / 1000)) : null;
      row.append(el('div', 'm', (a.sensitive ? 'sensitive · ' : '') + (exp == null ? '' : exp + 's left')));
      const b = el('button', '', 'execute');
      b.onclick = () => executeApproval(a);
      row.append(b);
      box.append(row);
    }
  } catch (e) { /* surfaced via #status by the session poll */ }
}
async function leaseFor(sessionId) {
  let lease = sessionStorage.getItem('wl_lease_' + sessionId) || '';
  if (!lease) {
    lease = prompt('Lease for ' + sessionId.slice(0, 12)) || '';
    if (lease) sessionStorage.setItem('wl_lease_' + sessionId, lease);
  }
  return lease;
}
async function beginHandoff(s) {
  const status = document.getElementById('status');
  const lease = await leaseFor(s.session_id);
  if (!lease) return;
  const reason = prompt('Reason for manual takeover (login / captcha / confirmation)', 'login') || '';
  try {
    const r = await api('/browser/api/handoff/begin', {
      method: 'POST', headers: Object.assign({'Content-Type': 'application/json'}, H),
      body: JSON.stringify({session_id: s.session_id, lease: lease, reason: reason})
    });
    status.textContent = 'manual takeover active: ' + (r.visible
      ? 'window revealed — operate the browser, then resume the agent'
      : 'browser is headless — set WEBLENS_BROWSER_VISIBLE=true to show a window');
    current = {session_id: s.session_id, lease: lease};
    loadSessions(); watch();
  } catch (e) { status.textContent = e.message; }
}
async function endHandoff(s) {
  const status = document.getElementById('status');
  const lease = await leaseFor(s.session_id);
  if (!lease) return;
  try {
    const r = await api('/browser/api/handoff/end', {
      method: 'POST', headers: Object.assign({'Content-Type': 'application/json'}, H),
      body: JSON.stringify({
        session_id: s.session_id, lease: lease,
        handoff_id: s.handoff ? s.handoff.handoff_id : undefined
      })
    });
    status.textContent = 'agent resumed (epoch ' + r.epoch + ')';
    loadSessions(); watch();
  } catch (e) { status.textContent = e.message; }
}
async function executeApproval(a) {
  const status = document.getElementById('status');
  let lease = sessionStorage.getItem('wl_lease_' + a.session_id) || '';
  if (!lease) {
    lease = prompt('Lease for ' + a.session_id.slice(0, 12)) || '';
    if (!lease) return;
    sessionStorage.setItem('wl_lease_' + a.session_id, lease);
  }
  try {
    const r = await api('/browser/api/execute', {
      method: 'POST', headers: Object.assign({'Content-Type': 'application/json'}, H),
      body: JSON.stringify({
        session_id: a.session_id, lease: lease,
        approval_id: a.approval_id, action_hash: a.action_hash
      })
    });
    status.textContent = 'executed ' + a.kind + ': '
      + (r.semantic_status || (r.dispatched ? 'dispatched' : 'not dispatched'));
    loadApprovals();
    if (current && current.session_id === a.session_id) watch();
  } catch (e) { status.textContent = e.message; }
}
document.getElementById('refresh').onclick = loadSessions;
loadSessions();
loadApprovals();
setInterval(loadSessions, 4000);
setInterval(loadApprovals, 2000);
setInterval(watch, 2000);
</script></body></html>"""


def create_dashboard(
    settings: Settings,
    registry: ApiKeyRegistry,
    *,
    runtime: Any = None,
) -> Starlette:
    """Build the dashboard ASGI app. Mount it under ``/browser``."""
    guard = _Guard(settings, registry, runtime)

    async def index(request: Request) -> Response:
        if not getattr(settings, "browser_dashboard_enabled", False):
            return _detail("dashboard disabled", 404)
        if not getattr(settings, "browser_agent_enabled", False):
            return _detail("interactive browsing is disabled", 404)
        if guard.tenant(request) is None:
            return _detail("missing or invalid API key", 401)
        # The UI itself is the DNS-rebinding target: an attacker page that
        # rebinds its domain to 127.0.0.1 and opens a window to it would get a
        # working dashboard origin. The Host check belongs here, not only on
        # the API routes.
        if not guard.host_ok(request):
            return _detail("Host not allowed", 403)
        return HTMLResponse(_INDEX)

    async def sessions(request: Request) -> Response:
        blocked = guard.gate(request, mutating=False)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        rows = await runtime.list_sessions(tenant)
        return JSONResponse([_as_dict(r) for r in rows])

    async def observe(request: Request) -> Response:
        blocked = guard.gate(request, mutating=True)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _detail("body must be JSON", 400)
        session_id = str(body.get("session_id") or "")
        lease = str(body.get("lease") or "")
        if not session_id or not lease:
            return _detail("session_id and lease are required", 400)
        observation = await runtime.observe(tenant, session_id, lease)
        return JSONResponse(_as_dict(observation))

    async def execute(request: Request) -> Response:
        blocked = guard.gate(request, mutating=True)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _detail("body must be JSON", 400)
        session_id = str(body.get("session_id") or "")
        lease = str(body.get("lease") or "")
        approval_id = body.get("approval_id")
        action_hash = body.get("action_hash")
        if not session_id or not lease or not action_hash:
            return _detail("session_id, lease and action_hash are required", 400)
        result = await runtime.execute_action(tenant, session_id, lease, approval_id, action_hash)
        return JSONResponse(_as_dict(result))

    async def approvals(request: Request) -> Response:
        blocked = guard.gate(request, mutating=False)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        rows = await runtime.list_approvals(tenant)
        return JSONResponse([_as_dict(r) for r in rows])

    async def screenshot(request: Request) -> Response:
        # POST + JSON body, never a query-string token: URLs end up in access
        # logs and browser history, and a lease is a session credential. The
        # request is still read-only, so no CSRF/Origin gate is required - it
        # cannot change remote state.
        blocked = guard.gate(request, mutating=True)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _detail("body must be JSON", 400)
        session_id = str(body.get("session_id") or "")
        lease = str(body.get("lease") or "")
        if not session_id or not lease:
            return _detail("session_id and lease are required", 400)
        shot = await runtime.screenshot(tenant, session_id, lease)
        if shot is None:
            return _detail("this adapter does not render screenshots", 501)
        return Response(shot, media_type="image/png")

    async def handoff_begin(request: Request) -> Response:
        blocked = guard.gate(request, mutating=True)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _detail("body must be JSON", 400)
        session_id = str(body.get("session_id") or "")
        lease = str(body.get("lease") or "")
        if not session_id or not lease:
            return _detail("session_id and lease are required", 400)
        result = await runtime.begin_handoff(tenant, session_id, lease, str(body.get("reason") or ""))
        return JSONResponse(_as_dict(result))

    async def handoff_end(request: Request) -> Response:
        blocked = guard.gate(request, mutating=True)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _detail("body must be JSON", 400)
        session_id = str(body.get("session_id") or "")
        lease = str(body.get("lease") or "")
        if not session_id or not lease:
            return _detail("session_id and lease are required", 400)
        handoff_id = body.get("handoff_id")
        result = await runtime.end_handoff(
            tenant, session_id, lease, str(handoff_id) if handoff_id else None
        )
        return JSONResponse(_as_dict(result))

    routes = [
        Route("/browser", index, methods=["GET"]),
        Route("/browser/", index, methods=["GET"]),
        Route("/browser/api/sessions", sessions, methods=["GET"]),
        Route("/browser/api/approvals", approvals, methods=["GET"]),
        Route("/browser/api/observe", observe, methods=["POST"]),
        Route("/browser/api/execute", execute, methods=["POST"]),
        Route("/browser/api/screenshot", screenshot, methods=["POST"]),
        Route("/browser/api/handoff/begin", handoff_begin, methods=["POST"]),
        Route("/browser/api/handoff/end", handoff_end, methods=["POST"]),
    ]
    return Starlette(routes=routes)


def dashboard_routes(
    settings: Settings,
    registry: ApiKeyRegistry,
    *,
    runtime: Any = None,
) -> list[Any]:
    """The same routes, for mounting into an existing Starlette app."""
    return list(create_dashboard(settings, registry, runtime=runtime).routes)


def create_test_dashboard(
    settings: Settings,
    registry: ApiKeyRegistry,
    *,
    runtime: Any = None,
) -> Any:
    """Return a ``TestClient`` bound to the dashboard app (test helper)."""
    from starlette.testclient import TestClient

    return TestClient(create_dashboard(settings, registry, runtime=runtime))


def _render_error_page(message: str) -> str:  # pragma: no cover - defensive
    return f"<!doctype html><title>WebLens</title><p>{html.escape(message)}</p>"
