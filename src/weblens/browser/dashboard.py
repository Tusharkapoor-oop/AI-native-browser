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

``weblens tray`` mounts this same app with ``browser_dashboard_local_access``
on a loopback-only bind: a browser navigation to the dashboard is admitted as
the shared ``default`` tenant (what an unauthenticated loopback MCP client
gets) instead of the sign-in form. Cross-site pages are refused, and every
state-changing route still requires the CSRF header plus a same-origin Origin.
"""

from __future__ import annotations

import html
import json
import secrets
import threading
import time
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
_COOKIE_NAME = "weblens_dashboard"
_COOKIE_PATH = "/browser"
_SESSION_TTL_S = 12 * 3600
_MAX_SESSIONS = 256
# Tenant used by the loopback-only, key-less desktop companion (``weblens
# tray``). It must equal the MCP transport's default tenant so the dashboard
# shows the same sessions and activity an agent on this machine sees.
_LOCAL_TENANT = "default"
_HTML_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; "
        "frame-ancestors 'none'"
    ),
}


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
        # Browser visitors cannot attach an X-API-Key header to a top-level
        # navigation, so the sign-in form exchanges a key for an opaque,
        # HttpOnly, SameSite=Strict cookie held in this process only. The key
        # itself is never stored or put in a URL.
        self._sessions: dict[str, tuple[str, float]] = {}
        self._sessions_lock = threading.Lock()

    # -- cookie sessions ---------------------------------------------------

    def _purge_sessions_locked(self, now: float) -> None:
        expired = [token for token, (_, exp) in self._sessions.items() if exp <= now]
        for token in expired:
            self._sessions.pop(token, None)

    def issue_cookie(self, tenant: str) -> str:
        now = time.time()
        token = secrets.token_urlsafe(32)
        with self._sessions_lock:
            self._purge_sessions_locked(now)
            while len(self._sessions) >= _MAX_SESSIONS:
                self._sessions.pop(next(iter(self._sessions)))
            self._sessions[token] = (tenant, now + _SESSION_TTL_S)
        return token

    def revoke_cookie(self, token: str | None) -> None:
        if not token:
            return
        with self._sessions_lock:
            self._sessions.pop(token, None)

    def _cookie_tenant(self, token: str | None) -> str | None:
        if not token:
            return None
        now = time.time()
        with self._sessions_lock:
            entry = self._sessions.get(token)
            if entry is None:
                return None
            tenant, expires = entry
            if expires <= now:
                self._sessions.pop(token, None)
                return None
            return tenant

    # -- individual checks -------------------------------------------------

    def tenant(self, request: Request) -> str | None:
        via_header = self.registry.authenticate_header(
            request.headers.get("authorization"),
            request.headers.get("x-api-key"),
        )
        if via_header is not None:
            return via_header
        via_cookie = self._cookie_tenant(request.cookies.get(_COOKIE_NAME))
        if via_cookie is not None:
            return via_cookie
        # Local desktop companion: the tray dashboard on a loopback-only bind
        # gets the same identity an unauthenticated loopback MCP client gets.
        # Cross-site pages are refused below, and mutating routes still pass
        # the CSRF/Origin checks in gate(), so a hostile website can neither
        # read the feed nor trigger an action.
        if self.local_ok(request):
            return _LOCAL_TENANT
        return None

    def local_access(self) -> bool:
        """True when the operator launched the key-less desktop companion."""
        return bool(getattr(self.s, "browser_dashboard_local_access", False))

    def local_ok(self, request: Request) -> bool:
        """Local-access admission: loopback companion rules, nothing weaker.

        * the flag must be on (only ``weblens tray`` sets it, and only for a
          loopback bind)
        * the Host allowlist must already accept the request (DNS-rebinding
          defence), so only localhost/127.0.0.1/[::1] hosts pass by default
        * a cross-site web page is refused: browsers send ``Origin`` on
          cross-origin requests and ``Sec-Fetch-Site: cross-site`` on
          navigations, and the tray/bookmarks (``none``) and same-origin
          fetches pass.
        """
        if not self.local_access():
            return False
        if not self.host_ok(request):
            return False
        origin = (request.headers.get("origin") or "").strip()
        if origin and not self.origin_ok(request):
            return False
        fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        return fetch_site != "cross-site"

    @staticmethod
    def _host_name(value: str) -> str:
        """Reduce a Host header or allowlist entry to a bare hostname."""
        raw = (value or "").strip().lower()
        if not raw:
            return ""
        if raw.startswith("["):
            hostname = raw[1 : raw.find("]")] if "]" in raw else raw
        elif raw.count(":") == 1:
            hostname = raw.rsplit(":", 1)[0]
        else:
            hostname = raw
        return hostname.strip().rstrip(".").lower()

    @classmethod
    def _origin_host(cls, entry: str) -> str:
        raw = str(entry).strip().lower()
        if not raw:
            return ""
        if "://" in raw or raw.startswith("//"):
            candidate = raw if "://" in raw else "//" + raw
            try:
                return (urlsplit(candidate).hostname or "").rstrip(".")
            except ValueError:
                return ""
        return cls._host_name(raw)

    def host_ok(self, request: Request) -> bool:
        allowed = self.s.mcp_host_allowlist
        if not allowed or "*" in allowed:
            return True
        # Normalise both sides: entries may be written as ``localhost``,
        # ``localhost:8765`` or ``[::1]:8765`` while the Host header always
        # carries the port. Comparing raw strings rejected valid loopback/IPv6.
        hostname = self._host_name(request.headers.get("host") or "")
        if not hostname:
            return False
        return hostname in {self._host_name(str(a)) for a in allowed}

    def origin_ok(self, request: Request) -> bool:
        origin = (request.headers.get("origin") or "").strip()
        if not origin:
            # A same-origin GET or a non-browser client sends no Origin.
            return True
        explicit = self.s.origin_allowlist
        if "*" in explicit:
            return True
        parts = urlsplit(origin)
        origin_host = (parts.hostname or "").lower().rstrip(".")
        if explicit:
            return bool(origin_host) and any(
                origin_host == self._origin_host(str(item)) or origin.lower() == str(item).strip().lower()
                for item in explicit
            )
        allowed_hosts = self.s.mcp_host_allowlist
        if not allowed_hosts or "*" in allowed_hosts:
            return bool(allowed_hosts)
        return bool(origin_host) and origin_host in {self._host_name(str(h)) for h in allowed_hosts}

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


_LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WebLens sign in</title>
<style>
:root{color-scheme:dark}
body{margin:0;min-height:100vh;display:grid;place-items:center;
font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
background:#0d1117;color:#c9d1d9}
form{width:min(360px,90vw);background:#161b22;border:1px solid #21262d;border-radius:10px;padding:22px}
h1{font-size:13px;margin:0 0 4px;letter-spacing:.08em;text-transform:uppercase;color:#8b949e}
p{margin:0 0 14px;color:#6e7681;font-size:12px}
input{width:100%;box-sizing:border-box;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;
border-radius:6px;padding:9px 10px;font:inherit}
button{margin-top:12px;width:100%;background:#238636;color:#fff;border:1px solid #2ea043;border-radius:6px;
padding:8px 10px;font:inherit;cursor:pointer}
button:disabled{opacity:.6;cursor:default}
#err{min-height:18px;margin-top:10px;color:#f85149;font-size:12px}
</style></head><body>
<form id="f" autocomplete="off">
<h1>WebLens browser</h1>
<p>Enter the dashboard API key. It is exchanged for an HttpOnly session cookie
and is not stored in this page or in a URL.</p>
<input id="k" type="password" name="api_key" placeholder="API key" autocomplete="off" autofocus required>
<button id="b" type="submit">sign in</button>
<div id="err" role="alert"></div>
</form>
<script>
document.getElementById('f').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const key = document.getElementById('k').value.trim();
  const err = document.getElementById('err'), btn = document.getElementById('b');
  err.textContent = '';
  if (!key) { err.textContent = 'API key is required'; return; }
  btn.disabled = true;
  try {
    const r = await fetch('/browser/api/login', {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-WebLens-CSRF': '1'},
      body: JSON.stringify({api_key: key})
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    location.replace('/browser');
  } catch (e) {
    err.textContent = e.message || 'sign in failed';
    document.getElementById('k').value = '';
    btn.disabled = false;
  }
});
</script></body></html>"""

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
main{display:grid;grid-template-columns:260px minmax(400px,1.2fr) minmax(300px,0.8fr);height:calc(100vh - 49px)}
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
#empty,.feed-empty{color:#6e7681;padding:24px}
#activity{border-right:1px solid #21262d;display:flex;flex-direction:column;overflow:hidden;min-height:0}
#act-head{display:flex;align-items:center;gap:8px;justify-content:space-between}
#act-status{color:#6e7681;font-size:10px;letter-spacing:0;text-transform:none}
#feed{flex:1 1 auto;overflow:auto;min-height:0}
.ev{padding:7px 12px;border-bottom:1px solid #161b22;display:grid;grid-template-columns:auto 1fr;gap:4px 8px}
.ev .t{color:#6e7681;font-size:10px;white-space:nowrap;padding-top:2px}
.ev .body{min-width:0}
.ev .line{display:flex;gap:6px;align-items:baseline;flex-wrap:wrap}
.ev .kind{font-size:10px;letter-spacing:.05em;text-transform:uppercase;padding:1px 6px;
border-radius:999px;border:1px solid #30363d;color:#8b949e;white-space:nowrap}
.ev .sum{font-size:12px;word-break:break-word}
.ev .u{color:#58a6ff;font-size:10px;word-break:break-all;margin-top:1px}
.ev .x{color:#8b949e;font-size:11px;margin-top:3px;white-space:pre-wrap;word-break:break-word;
background:#0d1117;border-left:2px solid #21262d;padding:2px 6px;max-height:74px;overflow:hidden}
.ev .x.clickable{cursor:pointer}
.ev .x.open{max-height:none}
.ev .intent{border-color:#6e7681;color:#c9d1d9;text-transform:none}
#act-tools{display:flex;gap:5px;flex-wrap:wrap;padding:6px 12px;border-bottom:1px solid #161b22;background:#0d1117}
#act-tools input{flex:1 1 100%;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;
border-radius:6px;padding:3px 7px;font:inherit;font-size:11px}
#act-tools button{font-size:10px;padding:2px 7px}
#act-tools button[aria-pressed="true"]{border-color:#58a6ff;color:#58a6ff}
.k-navigate{color:#58a6ff;border-color:#58a6ff}
.k-read{color:#3fb950;border-color:#3fb950}
.k-action{color:#d2a8ff;border-color:#d2a8ff}
.k-scroll{color:#79c0ff;border-color:#79c0ff}
.k-approval{color:#d29922;border-color:#d29922}
.k-challenge{color:#f85149;border-color:#f85149}
.k-error{color:#f85149;border-color:#f85149}
.k-handoff{color:#d29922;border-color:#d29922}
.k-session{color:#8b949e}
#act-foot{padding:6px 12px;border-top:1px solid #21262d;color:#6e7681;font-size:11px;
background:#161b22;display:flex;gap:10px;flex-wrap:wrap}
#adblock b{color:#c9d1d9;font-weight:600}
button.live-on{border-color:#3fb950;color:#3fb950}
button.live-off{color:#8b949e}
@media (max-width:1100px){
  /* The live AI activity feed is the point of this window: on a narrow app
     window it moves above the session list and page text instead of below
     the fold, so a tray click shows the feed immediately. */
  main{grid-template-columns:1fr;height:auto}
  #activity{order:-1;border-right:0;border-bottom:1px solid #21262d;max-height:none;min-height:60vh}
  #side{border-right:0;border-bottom:1px solid #21262d}
  #view{max-height:none}
}
#shot{max-width:100%;border:1px solid #21262d;border-radius:6px;margin-top:10px;display:none}
#view-tools{display:flex;align-items:center;gap:8px;margin:8px 0}
#shot-note{color:#6e7681;font-size:11px}
</style></head><body>
<header>
<h1>WebLens browser</h1>
<span class="badge" id="count">0 sessions</span>
<span class="badge" id="adblock-badge">adblock –</span>
<button id="refresh">refresh</button>
<button id="live" class="live-on" aria-pressed="true">live: on</button>
<button id="signout">sign out</button>
<span style="color:#6e7681;font-size:11px" id="status"></span>
</header>
<main>
<div id="side"><div id="approvals"></div>
<div class="panel-h" id="sessions-head">Sessions</div><div id="sessions"></div></div>
<div id="activity" aria-label="Live AI activity">
<div class="panel-h" id="act-head"><span>Live AI activity</span><span id="act-status"></span></div>
<div id="act-tools">
<input id="q" type="search" placeholder="search activity (url, node, text)" aria-label="Search activity">
<button class="chip" data-cat="all" aria-pressed="true">all</button>
<button class="chip" data-cat="nav" aria-pressed="false">navigate</button>
<button class="chip" data-cat="read" aria-pressed="false">read</button>
<button class="chip" data-cat="scroll" aria-pressed="false">scroll</button>
<button class="chip" data-cat="action" aria-pressed="false">actions</button>
<button class="chip" data-cat="email" aria-pressed="false">email</button>
<button class="chip" data-cat="approval" aria-pressed="false">approvals</button>
<button class="chip" data-cat="alert" aria-pressed="false">alerts</button>
</div>
<div id="feed"><div class="feed-empty" id="feed-empty">Waiting for the agent to start… Activity appears here as
the AI navigates, reads paragraphs, scrolls, clicks, types, sends email and asks for approvals.</div></div>
<div id="act-foot"><span id="adblock">adblock: no requests yet</span></div>
</div>
<div id="view"><div id="empty">Select a session on the left to watch its page here. Enter its lease
when asked — the agent prints it once when it creates the session — to see live page text and a screenshot.</div>
<div id="meta"></div>
<div id="view-tools"><button id="shot-btn">screenshot</button><span id="shot-note"></span></div>
<div id="text"></div><img id="shot" alt="Screenshot of the watched page"></div>
</main>
<script>
const H = {'X-WebLens-CSRF': '1'};
let current = null;
let liveOn = true;
let activitySince = 0;
let activityEvents = [];
let activityFilter = 'all';
let activityQuery = '';
const KIND = {
  session_open: ['session', 'k-session'], session_close: ['closed', 'k-session'],
  navigate: ['navigate', 'k-navigate'], read: ['read', 'k-read'],
  action_prepared: ['prepared', 'k-action'], approval_requested: ['approval', 'k-approval'],
  action_executed: ['action', 'k-action'], action_uncertain: ['uncertain', 'k-approval'],
  error: ['error', 'k-error'], blocked: ['blocked', 'k-challenge'],
  challenge: ['challenge', 'k-challenge'], handoff: ['handoff', 'k-handoff'],
  resumed: ['resumed', 'k-read'], screenshot: ['screenshot', 'k-session'],
  scroll: ['scroll', 'k-scroll'], type: ['type', 'k-action'], click: ['click', 'k-action'],
  submit: ['submit', 'k-action'], select: ['select', 'k-action'], press: ['press', 'k-action'],
  hover: ['hover', 'k-action'], wait: ['wait', 'k-action'], back: ['back', 'k-navigate'],
  forward: ['forward', 'k-navigate'], reload: ['reload', 'k-navigate'],
  extract: ['extract', 'k-read']
};
function kindLabel(e) {
  if (e.kind) {
    const k = KIND[e.kind] || [e.kind, 'k-action'];
    if (e.event === 'approval_requested') return ['approval ' + k[0], 'k-approval'];
    if (e.event === 'challenge' || e.status === 'blocked') return ['blocked ' + k[0], 'k-challenge'];
    if (e.event === 'error') return ['error ' + k[0], 'k-error'];
    if (e.event === 'action_uncertain') return ['uncertain ' + k[0], 'k-approval'];
    if (e.event === 'action_prepared') return ['prepared ' + k[0], k[1]];
    if (e.event === 'action_executed') return [k[0], k[1]];
  }
  const pair = KIND[e.event] || [e.event || 'event', 'k-session'];
  return pair;
}
function category(e) {
  if (e.event === 'navigate') return 'nav';
  if (e.event === 'read') return 'read';
  if (e.kind === 'scroll') return 'scroll';
  if (e.event === 'approval_requested') return 'approval';
  if (e.event === 'challenge' || e.event === 'blocked' || e.event === 'error') return 'alert';
  if (['action_prepared', 'action_executed', 'action_uncertain', 'screenshot'].includes(e.event)) return 'action';
  return 'session';
}
function matches(e) {
  if (activityFilter === 'email') {
    if ((e.intent || '') !== 'email') return false;
  } else if (activityFilter !== 'all' && category(e) !== activityFilter) return false;
  if (!activityQuery) return true;
  const hay = [e.event, e.kind, e.summary, e.detail, e.node, e.url, e.excerpt, e.intent, e.status]
    .filter(Boolean).join(' ').toLowerCase();
  return hay.includes(activityQuery);
}
function hhmmss(ts) {
  const d = new Date((ts || 0) * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}
function describe(e) {
  const bits = [];
  if (e.summary) bits.push(e.summary);
  else if (e.kind) bits.push(e.kind);
  if (e.detail && !bits.includes(e.detail)) bits.push(e.detail);
  else if (e.value_excerpt) bits.push('input: ' + e.value_excerpt);
  if (e.node && e.summary && !String(e.summary).includes(e.node)) bits.push(e.node);
  if (e.session_id) bits.push('sess ' + String(e.session_id).slice(0, 10));
  if (e.steps != null && e.event === 'navigate') bits.push('step ' + e.steps);
  if (e.chars != null && e.event === 'read') bits.push(e.chars + ' chars');
  if (e.paragraphs != null) bits.push(e.paragraphs + (e.paragraphs === 1 ? ' paragraph' : ' paragraphs'));
  if (e.status) bits.push(e.status);
  if (e.verified === true) bits.push('verified');
  if (e.approved === true) bits.push('approved');
  if (e.sensitive === true) bits.push('sensitive');
  if (e.challenge_vendor) bits.push('vendor: ' + e.challenge_vendor);
  return bits.join(' · ');
}

async function api(path, opts) {
  const r = await fetch(path, Object.assign({credentials: 'same-origin', headers: H}, opts || {}));
  if (r.status === 401) { location.reload(); throw new Error('signed out'); }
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
    if (!list.length) {
      box.append(el('div', 'sess', 'No live sessions yet. Create one from your agent '
        + '(MCP browser_create_session); it appears here with its activity.'));
      return;
    }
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
        const img = document.getElementById('shot');
        img.style.display = 'none';
        img.removeAttribute('src');
        document.getElementById('shot-note').textContent = '';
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
    const vendor = o.challenge_vendor ? ' (' + o.challenge_vendor + ')' : '';
    const badge = o.challenge ? ' · BLOCKED' + vendor : '';
    meta.textContent = (o.title || '(untitled)') + ' — ' + o.url + badge;
    meta.className = o.challenge ? 'blocked' : '';
    text.textContent = (o.text || '').slice(0, 20000) || '(no readable text)';
    const empty = document.getElementById('empty');
    if (empty) empty.style.display = 'none';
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
function evRow(e) {
  const pair = kindLabel(e);
  const row = el('div', 'ev');
  row.append(el('div', 't', hhmmss(e.ts)));
  const body = el('div', 'body');
  const line = el('div', 'line');
  line.append(el('span', 'kind ' + pair[1], pair[0]));
  if (e.intent) line.append(el('span', 'kind intent', e.intent));
  line.append(el('span', 'sum', describe(e)));
  body.append(line);
  if (e.url) body.append(el('div', 'u', e.url));
  if (e.excerpt) {
    const x = el('div', 'x clickable', e.excerpt);
    x.title = 'click to expand or collapse';
    x.onclick = () => x.classList.toggle('open');
    body.append(x);
  }
  row.append(body);
  return row;
}
function renderActivity() {
  const feed = document.getElementById('feed');
  const status = document.getElementById('act-status');
  feed.textContent = '';
  if (!activityEvents.length) {
    feed.append(el('div', 'sess', 'Waiting for the agent to start… Navigations, paragraph reads, '
      + 'scrolls, clicks, typed input, emails and approvals show up here live.'));
    status.textContent = '';
    return;
  }
  const visible = activityEvents.filter(matches);
  if (!visible.length) {
    feed.append(el('div', 'sess', 'No events match this filter.'));
    status.textContent = '0/' + activityEvents.length + ' events';
    return;
  }
  const sorted = visible.slice().sort((a, b) => (b.seq || 0) - (a.seq || 0));
  for (const e of sorted.slice(0, 300)) feed.append(evRow(e));
  status.textContent = visible.length + '/' + activityEvents.length + ' events';
}
function renderAdblock(a) {
  const badge = document.getElementById('adblock-badge');
  const foot = document.getElementById('adblock');
  if (!a || (!a.checked && !a.blocked)) {
    badge.textContent = 'adblock –';
    foot.textContent = 'adblock: no requests yet';
    return;
  }
  badge.textContent = 'adblock ' + a.blocked + '/' + a.checked;
  badge.className = 'badge' + (a.blocked > 0 ? ' ok' : '');
  const hosts = Object.keys(a.hosts || {}).slice(0, 4);
  const parts = ['adblock:', a.blocked + ' of ' + a.checked + ' requests blocked'];
  if (hosts.length) parts.push('top: ' + hosts.join(', '));
  const src = Object.keys(a.sources || {});
  if (src.length) parts.push('rules: ' + src.map((k) => k + '=' + a.sources[k]).join(', '));
  foot.textContent = parts.join(' · ');
}
async function loadActivity() {
  if (!liveOn) return;
  const status = document.getElementById('act-status');
  try {
    const r = await api('/browser/api/activity?since=' + activitySince + '&limit=200');
    const incoming = r.events || [];
    if (incoming.length) {
      activityEvents = activityEvents.concat(incoming);
      if (activityEvents.length > 300) activityEvents = activityEvents.slice(-300);
      renderActivity();
    }
    if (typeof r.cursor === 'number' && r.cursor >= activitySince) activitySince = r.cursor;
    renderAdblock(r.adblock);
    if (!incoming.length) {
      status.textContent = activityEvents.length
        ? (activityEvents.filter(matches).length + '/' + activityEvents.length + ' events') : '';
    }
  } catch (e) { status.textContent = e.message; }
}
function setLive(on) {
  liveOn = !!on;
  const b = document.getElementById('live');
  b.textContent = 'live: ' + (liveOn ? 'on' : 'off');
  b.className = liveOn ? 'live-on' : 'live-off';
  b.setAttribute('aria-pressed', liveOn ? 'true' : 'false');
  if (liveOn) { loadActivity(); loadSessions(); loadApprovals(); }
}
document.getElementById('live').onclick = () => setLive(!liveOn);
document.getElementById('refresh').onclick = () => { loadSessions(); loadApprovals(); loadActivity(); };
async function takeShot() {
  const note = document.getElementById('shot-note');
  const img = document.getElementById('shot');
  if (!current) { note.textContent = 'select a session first'; return; }
  note.textContent = 'capturing…';
  try {
    const r = await fetch('/browser/api/screenshot', {
      method: 'POST', credentials: 'same-origin',
      headers: Object.assign({'Content-Type': 'application/json'}, H),
      body: JSON.stringify({session_id: current.session_id, lease: current.lease})
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    const blob = await r.blob();
    const reader = new FileReader();
    reader.onload = () => {
      img.src = String(reader.result || '');
      img.style.display = 'block';
      note.textContent = 'captured ' + hhmmss(Date.now() / 1000);
    };
    reader.readAsDataURL(blob);
  } catch (e) { note.textContent = e.message; }
}
document.getElementById('shot-btn').onclick = takeShot;
for (const chip of document.querySelectorAll('#act-tools button.chip')) {
  chip.onclick = () => {
    activityFilter = chip.getAttribute('data-cat') || 'all';
    for (const c of document.querySelectorAll('#act-tools button.chip')) {
      c.setAttribute('aria-pressed', c === chip ? 'true' : 'false');
    }
    renderActivity();
  };
}
document.getElementById('q').addEventListener('input', (ev) => {
  activityQuery = String(ev.target.value || '').trim().toLowerCase();
  renderActivity();
});
document.getElementById('signout').onclick = async () => {
  await fetch('/browser/api/logout', {method: 'POST', credentials: 'same-origin',
    headers: Object.assign({'Content-Type': 'application/json'}, H), body: '{}'});
  location.reload();
};
loadSessions();
loadApprovals();
loadActivity();
setInterval(loadSessions, 4000);
setInterval(loadApprovals, 2000);
setInterval(watch, 2000);
setInterval(loadActivity, 1500);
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
            # A browser navigation cannot attach X-API-Key. Serve the static
            # sign-in form (no data, no secrets) so an operator can exchange a
            # key for an HttpOnly cookie; API/JSON clients still get 401.
            # The loopback desktop companion never reaches this branch:
            # local_ok() inside tenant() already admitted it, so the tray
            # click lands straight on the live activity view.
            accept = (request.headers.get("accept") or "").lower()
            if "text/html" in accept:
                if not guard.host_ok(request):
                    return _detail("Host not allowed", 403)
                return HTMLResponse(_LOGIN_PAGE, headers=_HTML_HEADERS)
            return _detail("missing or invalid API key", 401)
        # The UI itself is the DNS-rebinding target: an attacker page that
        # rebinds its domain to 127.0.0.1 and opens a window to it would get a
        # working dashboard origin. The Host check belongs here, not only on
        # the API routes.
        if not guard.host_ok(request):
            return _detail("Host not allowed", 403)
        return HTMLResponse(_INDEX, headers=_HTML_HEADERS)

    async def login(request: Request) -> Response:
        if not getattr(settings, "browser_dashboard_enabled", False):
            return _detail("dashboard disabled", 404)
        if not getattr(settings, "browser_agent_enabled", False):
            return _detail("interactive browsing is disabled", 404)
        if not guard.host_ok(request):
            return _detail("Host not allowed", 403)
        if not guard.origin_ok(request):
            return _detail("Origin not allowed", 403)
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _detail("body must be JSON", 400)
        if not isinstance(body, dict):
            return _detail("body must be a JSON object", 400)
        api_key = body.get("api_key")
        if not isinstance(api_key, str) or not api_key.strip():
            return _detail("api_key is required", 400)
        tenant = registry.authenticate_header("", api_key.strip())
        if tenant is None:
            return _detail("missing or invalid API key", 401)
        token = guard.issue_cookie(tenant)
        response = JSONResponse({"ok": True})
        response.set_cookie(
            _COOKIE_NAME,
            token,
            max_age=_SESSION_TTL_S,
            path=_COOKIE_PATH,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response

    async def logout(request: Request) -> Response:
        blocked = guard.gate(request, mutating=True)
        if blocked is not None:
            return blocked
        guard.revoke_cookie(request.cookies.get(_COOKIE_NAME))
        response = JSONResponse({"ok": True})
        response.delete_cookie(_COOKIE_NAME, path=_COOKIE_PATH)
        return response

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
        if not isinstance(body, dict):
            return _detail("body must be a JSON object", 400)
        session_id = str(body.get("session_id") or "")
        lease = str(body.get("lease") or "")
        if not session_id or not lease:
            return _detail("session_id and lease are required", 400)
        # Watching a page is the operator looking through the window, not the
        # agent reading it: record=False keeps the 2-second UI poll out of the
        # activity feed and the session's read history.
        observation = await runtime.observe(tenant, session_id, lease, record=False)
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
        if not isinstance(body, dict):
            return _detail("body must be a JSON object", 400)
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
        # route goes through the mutating gate anyway, so a cross-origin page
        # cannot trigger screenshots with a leaked lease.
        blocked = guard.gate(request, mutating=True)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _detail("body must be JSON", 400)
        if not isinstance(body, dict):
            return _detail("body must be a JSON object", 400)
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
        if not isinstance(body, dict):
            return _detail("body must be a JSON object", 400)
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
        if not isinstance(body, dict):
            return _detail("body must be a JSON object", 400)
        session_id = str(body.get("session_id") or "")
        lease = str(body.get("lease") or "")
        if not session_id or not lease:
            return _detail("session_id and lease are required", 400)
        handoff_id = body.get("handoff_id")
        result = await runtime.end_handoff(tenant, session_id, lease, str(handoff_id) if handoff_id else None)
        return JSONResponse(_as_dict(result))

    async def activity(request: Request) -> Response:
        # Read-only operator view of what the agent is doing. Tenant-scoped from
        # the authenticated key/cookie; never accepts a tenant from the query.
        blocked = guard.gate(request, mutating=False)
        if blocked is not None:
            return blocked
        tenant = guard.tenant(request) or ""
        reader: Any = getattr(runtime, "activity", None)
        if not callable(reader):
            return _detail("activity feed is unavailable for this runtime", 501)
        try:
            since = max(0, int(request.query_params.get("since") or "0"))
            limit = int(request.query_params.get("limit") or "200")
        except ValueError:
            return _detail("since and limit must be integers", 400)
        limit = max(1, min(limit, 500))
        rows: Any
        try:
            rows = reader(tenant, since=since, limit=limit)
        except TypeError:
            rows = reader(tenant)
        events = [_as_dict(row) for row in rows]
        cursor_fn: Any = getattr(runtime, "activity_cursor", None)
        if callable(cursor_fn):
            raw_cursor: Any = cursor_fn()
            cursor = int(raw_cursor)
        else:
            cursor = max((int(row.get("seq", 0) or 0) for row in events if isinstance(row, dict)), default=0)
        status_fn: Any = getattr(runtime, "adblock_status", None)
        adblock: Any = {}
        if callable(status_fn):
            try:
                adblock = _as_dict(status_fn())
            except Exception:
                adblock = {}
        return JSONResponse({"cursor": cursor, "events": events, "adblock": adblock})

    routes = [
        Route("/browser", index, methods=["GET"]),
        Route("/browser/", index, methods=["GET"]),
        Route("/browser/api/login", login, methods=["POST"]),
        Route("/browser/api/logout", logout, methods=["POST"]),
        Route("/browser/api/activity", activity, methods=["GET"]),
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
