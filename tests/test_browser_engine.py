"""BrowserEngine tests without a real Chromium.

Playwright is replaced by a stub injected into ``sys.modules``, so the real
``BrowserEngine`` code - proxy wiring, context options, route handler, action
dispatch, teardown - runs and is asserted on. Only the browser process itself is
fake; every branch in this module belongs to WebLens.
"""

from __future__ import annotations

import sys
import types

import pytest

from weblens.browser.engine import (
    MUTATING_WORDS,
    READ_ONLY_ACTIONS,
    ActionKind,
    BrowserEngine,
    VerificationPredicate,
    classify_challenge_vendor,
    detect_challenge,
    fatal_redirect,
    host_allowed,
    is_mutating,
)
from weblens.config import Settings
from weblens.errors import BlockedURLError

# --- pure helpers --------------------------------------------------------------


def test_detect_challenge_markers() -> None:
    assert detect_challenge("Please verify you are human") is True
    assert detect_challenge("nothing", "https://x.test/captcha") is True
    assert detect_challenge("checking your browser before accessing") is True
    assert detect_challenge("Suspicious unusual traffic detected") is True
    assert detect_challenge("A perfectly normal article about birds") is False
    assert detect_challenge("") is False


def test_detect_challenge_covers_observed_live_walls() -> None:
    # Observed on reddit.com in Dec 2026: title plus a body challenge prompt.
    assert (
        detect_challenge(
            "We're committed to safety and security. But not for bots. "
            "Complete the challenge below and let us know you're a real person.",
            "https://www.reddit.com/?js_challenge=1&jsc_token=abc",
        )
        is True
    )
    # Title-only detection (Cloudflare "Just a moment..." / Indeed).
    assert detect_challenge("", "https://www.indeed.com/", "Just a moment...") is True
    assert detect_challenge("", "", "Reddit - Prove your humanity") is True
    assert detect_challenge("", "https://x.test/?jsc_token=abc") is True


def test_detect_challenge_multilingual_prompts_and_title_markers() -> None:
    assert detect_challenge("Veuillez vérifier que vous êtes humain pour continuer.") is True
    assert detect_challenge("Bitte bestätigen Sie, dass Sie ein Mensch sind.") is True
    assert detect_challenge("Verifica que eres humano para continuar.") is True
    assert detect_challenge("Confirme que você é humano para continuar.") is True
    assert detect_challenge("Подтвердите, что вы человек, чтобы продолжить.") is True
    assert detect_challenge("人間であることを確認してください") is True
    assert detect_challenge("请验证您是真人后继续访问") is True
    assert detect_challenge("사람인지 확인하세요") is True
    assert detect_challenge("يرجى التحقق من أنك إنسان للمتابعة") is True
    assert detect_challenge("Insan olduğunuzu doğrulayın") is True
    assert detect_challenge("", "", "Un instant...") is True
    assert detect_challenge("", "", "请稍候") is True
    # A long article quoting a localised prompt is not a challenge page.
    article = ("Vérifiez que vous êtes humain " + "ordinary words " * 400)
    assert detect_challenge(article, "https://news.example/article", "Actualité") is False


def test_classify_challenge_vendor_labels_detected_challenges() -> None:
    assert classify_challenge_vendor("Please complete the hCaptcha", "https://x.test/", "Verify") == "hcaptcha"
    assert classify_challenge_vendor("", "https://x.test/", "Just a moment...") == "cloudflare"
    assert (
        classify_challenge_vendor("Complete the challenge below", "https://www.reddit.com/?js_challenge=1") == "generic"
    )
    assert classify_challenge_vendor("Use g-recaptcha to continue", "https://x.test/") == "recaptcha"
    assert (
        classify_challenge_vendor(
            "Verify you are human. Turnstile is checking your browser.",
            "https://x.test/",
            "Just a moment...",
        )
        == "cloudflare"
    )
    assert (
        classify_challenge_vendor(
            "Verify you are human before joining the queue.",
            "https://queue-it.net/queue",
            "Waiting room",
        )
        == "queue-it"
    )
    assert (
        classify_challenge_vendor(
            "Verify you are human",
            "https://x.test/",
            "DDoS-Guard",
        )
        == "ddos-guard"
    )
    assert classify_challenge_vendor("Please verify you are human", "https://x.test/geetest") == "geetest"
    assert (
        classify_challenge_vendor("Please verify you are human", "https://x.test/smartcaptcha")
        == "yandex-smartcaptcha"
    )
    # A normal page is never labelled, even if it mentions a vendor script.
    assert classify_challenge_vendor("A normal article about birds", "https://news.test/", "News") == ""


def test_is_mutating_by_name() -> None:
    assert is_mutating("Buy now") is True
    assert is_mutating("Delete account") is True
    assert is_mutating("Subscribe") is True
    assert is_mutating("Next page") is False
    assert is_mutating("", "https://shop.test/checkout") is True


def test_is_mutating_by_action_kind() -> None:
    assert is_mutating("anything", kind=ActionKind.SUBMIT) is True
    assert is_mutating("anything", kind=ActionKind.SELECT) is True
    assert is_mutating("Read more", kind=ActionKind.CLICK) is False


def test_mutating_vocabulary_is_lowercase() -> None:
    assert all(word == word.lower() for word in MUTATING_WORDS)


# --- allowlist normalisation ---------------------------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        "example.com",
        "https://example.com",
        "https://example.com:8443/deep/path?q=1",
        "http://EXAMPLE.com./",
        "//example.com",
        ".example.com",
    ],
)
def test_allowlist_entry_may_be_a_bare_host_or_a_url(entry: str) -> None:
    """A caller who passes the URL they are about to visit must still match.

    Comparing the raw entry against a hostname made full-URL entries match
    nothing, which surfaced as a bogus "redirected outside the allowlist" error
    on a navigation that never redirected.
    """
    assert host_allowed("example.com", [entry]) is True
    assert host_allowed("docs.example.com", [entry]) is True


def test_allowlist_url_entry_still_rejects_foreign_hosts() -> None:
    assert host_allowed("notexample.com", ["https://example.com"]) is False
    assert host_allowed("example.com.evil.test", ["https://example.com"]) is False


def test_redirect_to_same_host_under_url_entry_is_not_fatal() -> None:
    """The live-browser regression: same-origin navigation with a URL entry."""
    offender = fatal_redirect(
        "http://127.0.0.1:8000/",
        "http://127.0.0.1:8000/somewhere",
        ["http://127.0.0.1:8000"],
    )
    assert offender is None


def test_redirect_to_foreign_host_under_url_entry_is_fatal() -> None:
    offender = fatal_redirect(
        "http://127.0.0.1:8000/",
        "http://169.254.169.254/latest/meta-data/",
        ["http://127.0.0.1:8000"],
    )
    assert offender == "169.254.169.254"


def test_read_only_actions_exclude_mutating_kinds() -> None:
    assert ActionKind.CLICK not in READ_ONLY_ACTIONS
    assert ActionKind.TYPE not in READ_ONLY_ACTIONS
    assert ActionKind.NAVIGATE in READ_ONLY_ACTIONS
    assert ActionKind.SCREENSHOT in READ_ONLY_ACTIONS


def test_verification_predicate_empty_and_dict() -> None:
    assert VerificationPredicate().is_empty() is True
    predicate = VerificationPredicate(text_contains="done", url_contains="/thanks")
    assert predicate.is_empty() is False
    assert predicate.to_dict() == {
        "text_contains": "done",
        "url_contains": "/thanks",
        "selector_present": None,
    }


# --- stub Playwright -----------------------------------------------------------


class StubRoute:
    def __init__(self, url: str, resource_type: str = "document", *, page=None) -> None:
        frame = types.SimpleNamespace(url=url, page=page) if page is not None else None
        self.request = types.SimpleNamespace(url=url, resource_type=resource_type, frame=frame)
        self.aborted = False
        self.continued = False

    async def abort(self) -> None:
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True


class StubLocator:
    def __init__(self, recorder: list, selector: str) -> None:
        self.recorder = recorder
        self.selector = selector
        self.first = self

    async def click(self, timeout=None) -> None:
        self.recorder.append(("click", self.selector, timeout))

    async def fill(self, value) -> None:
        self.recorder.append(("fill", self.selector, value))

    async def press(self, key) -> None:
        self.recorder.append(("press", self.selector, key))

    async def select_option(self, label=None) -> None:
        self.recorder.append(("select", self.selector, label))

    async def hover(self) -> None:
        self.recorder.append(("hover", self.selector))


class StubMouse:
    def __init__(self, recorder: list) -> None:
        self.recorder = recorder

    async def wheel(self, x, y) -> None:
        self.recorder.append(("wheel", x, y))


class StubPage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.calls: list[tuple] = []
        self.routes: list = []
        self.default_timeout = None
        self._weblens_state = None
        self.mouse = StubMouse(self.calls)
        self.html = "<html><head><title>Stub</title></head><body><p>hello</p><a href='/a'>a</a></body></html>"

    def set_default_timeout(self, ms) -> None:
        self.default_timeout = ms

    async def route(self, pattern, handler) -> None:
        self.routes.append((pattern, handler))

    async def goto(self, url, wait_until=None, timeout=None) -> None:
        self.calls.append(("goto", url, wait_until, timeout))
        self.url = url

    async def content(self) -> str:
        return self.html

    async def evaluate(self, script, *args):
        self.calls.append(("evaluate", script, *args))
        return None

    async def wait_for_timeout(self, ms) -> None:
        self.calls.append(("wait", ms))

    async def wait_for_load_state(self, state=None, timeout=None) -> None:
        self.calls.append(("load_state", state))

    def locator(self, selector):
        return StubLocator(self.calls, selector)

    async def go_back(self) -> None:
        self.calls.append(("back",))

    async def go_forward(self) -> None:
        self.calls.append(("forward",))

    async def reload(self) -> None:
        self.calls.append(("reload",))

    async def close(self) -> None:
        self.calls.append(("close",))

    async def bring_to_front(self) -> None:
        self.calls.append(("bring_to_front",))


class StubContext:
    def __init__(self, recorder: list) -> None:
        self.recorder = recorder
        self.options = None
        self.routes: list = []
        self.events: dict[str, list] = {}
        self.page = StubPage()
        self.page.context = self
        # The engine registers routing at context level; expose the same list
        # on the stub page so existing route-handler tests stay concise.
        self.page.routes = self.routes

    async def add_init_script(self, script) -> None:
        self.recorder.append(("add_init_script", script))

    async def route(self, pattern, handler) -> None:
        self.routes.append((pattern, handler))

    def on(self, event, handler) -> None:
        self.events.setdefault(event, []).append(handler)

    async def new_page(self) -> StubPage:
        return self.page

    async def close(self) -> None:
        self.recorder.append(("context_close",))


class StubBrowser:
    def __init__(self, recorder: list) -> None:
        self.recorder = recorder
        self.context = None
        self.closed = False

    async def new_context(self, **kwargs) -> StubContext:
        self.recorder.append(("new_context", kwargs))
        self.context = StubContext(self.recorder)
        return self.context

    async def close(self) -> None:
        self.closed = True


class StubChromium:
    def __init__(self, recorder: list, launch_error: Exception | None = None) -> None:
        self.recorder = recorder
        self.launch_error = launch_error
        self.launch_kwargs = None

    async def launch(self, **kwargs) -> StubBrowser:
        self.recorder.append(("launch", kwargs))
        self.launch_kwargs = kwargs
        if self.launch_error is not None:
            raise self.launch_error
        return StubBrowser(self.recorder)


class StubPlaywright:
    def __init__(self, recorder: list, launch_error=None) -> None:
        self.chromium = StubChromium(recorder, launch_error)
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture
def stub_playwright(monkeypatch):
    """Install a stub ``playwright.async_api`` module and record the instance."""
    recorder: list = []
    holder: dict = {}

    def _start(launch_error=None):
        instance = StubPlaywright(recorder, launch_error)
        holder["instance"] = instance

        class _Starter:
            async def start(self):
                recorder.append(("start",))
                return instance

        module = types.ModuleType("playwright.async_api")
        module.async_playwright = lambda: _Starter()
        parent = types.ModuleType("playwright")
        parent.async_api = module
        monkeypatch.setitem(sys.modules, "playwright", parent)
        monkeypatch.setitem(sys.modules, "playwright.async_api", module)
        return recorder, holder

    return _start


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        allow_private_networks=True,
    )


def _engine(settings: Settings) -> BrowserEngine:
    engine = BrowserEngine(settings)

    # The egress proxy needs a real loopback listener; stub it so the test stays
    # focused on the engine and does not depend on BrowserEgressProxy internals.
    class _Proxy:
        async def start(self) -> str:
            return "http://127.0.0.1:9"

        async def close(self) -> None:
            pass

    engine._proxy_factory = lambda: _Proxy()
    return engine


# BrowserEngine builds the proxy directly; patch the symbol it uses.
@pytest.fixture(autouse=True)
def _patch_proxy(monkeypatch):
    class _Proxy:
        def __init__(self, settings, policy):
            pass

        async def start(self) -> str:
            return "http://127.0.0.1:9"

        async def close(self) -> None:
            pass

    import weblens.browser.engine as engine_module

    monkeypatch.setattr(engine_module, "BrowserEgressProxy", _Proxy)


async def test_ensure_launches_headless_behind_proxy(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    browser = await engine._ensure()
    assert browser is not None
    launch = [entry for entry in recorder if entry[0] == "launch"][0][1]
    assert launch["headless"] is True
    assert launch["proxy"] == {"server": "http://127.0.0.1:9"}
    assert "--disable-sync" in launch["args"]
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in launch["args"]
    # Second call reuses the same browser.
    assert await engine._ensure() is browser


async def test_reveal_is_refused_when_headless(settings, stub_playwright) -> None:
    """Headless is the default: a takeover must not claim it showed a window."""
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = StubPage()
    assert await engine.reveal(page) is False
    assert ("bring_to_front",) not in page.calls
    await engine._ensure()
    assert await engine.reveal(page) is False
    assert ("bring_to_front",) not in page.calls


async def test_reveal_surfaces_window_when_visible_is_configured(tmp_path, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    visible = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_visible=True,
        browser_timeout_s=5.0,
        allow_private_networks=True,
    )
    engine = BrowserEngine(visible)
    page = StubPage()
    await engine._ensure()
    launch = [entry for entry in recorder if entry[0] == "launch"][0][1]
    assert launch["headless"] is False
    assert await engine.reveal(page) is True
    assert ("bring_to_front",) in page.calls


async def test_ensure_stops_process_on_launch_failure(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright(launch_error=RuntimeError("no chromium"))
    engine = BrowserEngine(settings)
    with pytest.raises(RuntimeError):
        await engine._ensure()
    assert engine._browser is None
    assert engine._proxy is None


async def test_new_page_context_is_hardened(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page(allowed_domains=["example.com"])
    context_kwargs = [entry for entry in recorder if entry[0] == "new_context"][0][1]
    assert context_kwargs["service_workers"] == "block"
    assert context_kwargs["accept_downloads"] is False
    assert context_kwargs["ignore_https_errors"] is False
    assert page.default_timeout == 5000
    assert page._weblens_state["allowed"] == ["example.com"]
    assert page.routes and page.routes[0][0] == "**/*"


async def test_route_handler_allows_document(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    handler = page.routes[0][1]
    route = StubRoute("https://example.com/page")
    await handler(route)
    assert route.continued is True
    assert route.aborted is False


async def test_route_handler_aborts_ad_tracker_requests(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    handler = page.routes[0][1]
    for resource_type in ("script", "xhr", "fetch", "document", "websocket"):
        route = StubRoute("https://ad.doubleclick.net/ad.js", resource_type=resource_type)
        await handler(route)
        assert route.aborted is True
        assert route.continued is False


async def test_route_handler_adblock_respects_additions_and_allowlist(tmp_path, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    custom = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        allow_private_networks=True,
        browser_adblock_extra_domains="ads.example.test",
        browser_adblock_allow_domains="doubleclick.net",
    )
    engine = BrowserEngine(custom)
    page = await engine.new_page()
    handler = page.routes[0][1]

    blocked = StubRoute("https://ads.example.test/pixel.js", resource_type="script")
    await handler(blocked)
    assert blocked.aborted is True

    allowed = StubRoute("https://ad.doubleclick.net/ad.js", resource_type="script")
    await handler(allowed)
    assert allowed.continued is True
    assert allowed.aborted is False


async def test_route_handler_enforces_the_session_allowlist(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page(allowed_domains=["example.com"])
    handler = page.routes[0][1]

    blocked = StubRoute("https://evil.example.net/collect", resource_type="fetch")
    await handler(blocked)
    assert blocked.aborted is True
    assert blocked.continued is False

    allowed = StubRoute("https://docs.example.com/page")
    await handler(allowed)
    assert allowed.continued is True
    assert allowed.aborted is False


async def test_route_handler_adblock_can_be_disabled(tmp_path, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    disabled = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        allow_private_networks=True,
        browser_adblock_enabled=False,
    )
    engine = BrowserEngine(disabled)
    page = await engine.new_page()
    handler = page.routes[0][1]
    route = StubRoute("https://ad.doubleclick.net/ad.js", resource_type="script")
    await handler(route)
    assert route.continued is True
    assert route.aborted is False


async def test_cosmetic_adblock_script_is_injected_only_when_enabled(tmp_path, settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    await engine.new_page()
    scripts = [entry[1] for entry in recorder if entry[0] == "add_init_script"]
    assert any("weblens-adblock-style" in script for script in scripts)

    disabled = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        browser_adblock_cosmetic=False,
    )
    recorder.clear()
    engine2 = BrowserEngine(disabled)
    await engine2.new_page()
    scripts2 = [entry[1] for entry in recorder if entry[0] == "add_init_script"]
    assert not any("weblens-adblock-style" in script for script in scripts2)


async def test_route_handler_uses_page_url_for_domain_scoped_filter_rules(tmp_path, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    list_path = tmp_path / "rules.txt"
    list_path.write_text("||track.example.test^$domain=example.com\n", encoding="utf-8")
    custom = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        allow_private_networks=True,
        browser_adblock_filter_lists=str(list_path),
    )
    engine = BrowserEngine(custom)
    page = await engine.new_page()
    await engine.navigate(page, "https://example.com/article")
    handler = page.routes[0][1]

    blocked = StubRoute("https://track.example.test/a.js", resource_type="script")
    await handler(blocked)
    assert blocked.aborted is True

    other = await engine.new_page()
    await engine.navigate(other, "https://other.example/article")
    other_handler = other.routes[0][1]
    untouched = StubRoute("https://track.example.test/a.js", resource_type="script")
    await other_handler(untouched)
    assert untouched.continued is True
    assert untouched.aborted is False


async def test_navigate_injects_domain_cosmetic_css_from_filter_list(tmp_path, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    list_path = tmp_path / "rules.txt"
    list_path.write_text(
        "example.com##.site-sponsored\nexample.com#@#.generic-ad\n##.generic-ad\n",
        encoding="utf-8",
    )
    custom = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        browser_adblock_filter_lists=str(list_path),
    )
    engine = BrowserEngine(custom)
    page = await engine.new_page()
    await engine.navigate(page, "https://example.com/article")
    evaluations = [entry[1] for entry in page.calls if entry[0] == "evaluate"]
    assert evaluations
    assert "weblens-adblock-site-style" in evaluations[0]
    assert ".site-sponsored" in evaluations[0]
    assert ".generic-ad{display:revert!important;}" in evaluations[0]

    recorder.clear()
    no_cosmetic = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        allow_private_networks=True,
        browser_adblock_cosmetic=False,
    )
    engine = BrowserEngine(no_cosmetic)
    await engine.new_page()
    scripts = [entry[1] for entry in recorder if entry[0] == "add_init_script"]
    assert not any("weblens-adblock-style" in script for script in scripts)


async def test_route_handler_aborts_static_assets(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    handler = page.routes[0][1]
    for resource_type in ("image", "media", "font", "stylesheet"):
        route = StubRoute("https://example.com/x", resource_type=resource_type)
        await handler(route)
        assert route.aborted is True


async def test_route_handler_aborts_non_http(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    handler = page.routes[0][1]
    route = StubRoute("file:///etc/passwd")
    await handler(route)
    assert route.aborted is True


async def test_route_handler_aborts_credentials_in_url(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    handler = page.routes[0][1]
    route = StubRoute("https://user:pass@example.com/x")
    await handler(route)
    assert route.aborted is True


async def test_navigate_policy_blocks_private_host(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    settings.allow_private_networks = False
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    with pytest.raises(BlockedURLError):
        await engine.navigate(page, "http://127.0.0.1/admin")


async def test_navigate_advances_generation(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    await engine.navigate(page, "https://example.com/a")
    assert page._weblens_state["generation"] == 1
    assert page._weblens_state["document_id"] == "doc-1"
    await engine.navigate(page, "https://example.com/b")
    assert page._weblens_state["generation"] == 2
    assert page._weblens_state["document_id"] == "doc-2"


async def test_navigate_settle_probe_can_be_disabled(settings, stub_playwright) -> None:
    settings.browser_settle_timeout_s = 0.0
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    await engine.navigate(page, "https://example.com/a")
    assert not [call for call in page.calls if call[0] in {"evaluate", "wait_for_timeout"}]


async def test_settle_waits_for_network_idle_then_dom_stability(settings) -> None:
    engine = BrowserEngine(settings)
    engine.s.browser_settle_timeout_s = 1.0

    class SettlePage:
        def __init__(self) -> None:
            self.probes = 0
            self.load_state: tuple | None = None

        async def wait_for_load_state(self, state, timeout=None) -> None:
            self.load_state = (state, timeout)

        async def evaluate(self, script):
            self.probes += 1
            # First probe sees 5 nodes, later probes see 6 and then stay
            # stable; two identical consecutive probes mark the DOM settled.
            return ["complete", 5 if self.probes == 1 else 6, 0]

        async def wait_for_timeout(self, ms) -> None:
            pass

    page = SettlePage()
    await engine._settle(page)
    assert page.load_state is not None
    assert page.load_state[0] == "networkidle"
    assert page.load_state[1] <= 1000
    assert page.probes >= 4


async def test_settle_ignores_busy_dom(settings) -> None:
    engine = BrowserEngine(settings)
    engine.s.browser_settle_timeout_s = 0.05

    class BusyPage:
        async def evaluate(self, script):
            return ["interactive", 10, 1]  # aria-busy stays true

        async def wait_for_timeout(self, ms) -> None:
            pass

    # Busy forever is bounded by the timeout and returns instead of hanging.
    await engine._settle(BusyPage())


async def test_observe_returns_snapshot_shape(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    await engine.navigate(page, "https://example.com/a")
    observation = await engine.observe(page, max_chars=500)
    assert observation.url == "https://example.com/a"
    assert observation.title == "Stub"
    assert isinstance(observation.elements, list)
    assert len(observation.text) <= 500


async def test_observe_detects_challenge(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    page.html = "<html><head><title>Just a moment</title></head><body>checking your browser</body></html>"
    observation = await engine.observe(page)
    assert observation.challenge is True


async def test_observe_detects_title_only_challenge(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    page.html = "<html><head><title>Just a moment...</title></head><body>Loading</body></html>"
    observation = await engine.observe(page)
    assert observation.challenge is True


async def test_observe_classifies_challenge_vendor(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    page.html = (
        "<html><head><title>Just a moment...</title></head><body>"
        "checking your browser"
        "<script src='https://challenges.cloudflare.com/turnstile/v0/api.js'></script>"
        "</body></html>"
    )
    observation = await engine.observe(page)
    assert observation.challenge is True
    assert observation.challenge_vendor == "cloudflare"
    assert observation.to_dict()["challenge_vendor"] == "cloudflare"


async def test_observe_detects_html_only_challenge_marker(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    page.html = "<html><head><title>Stub</title></head><body><div id='cf-challenge'></div></body></html>"
    observation = await engine.observe(page)
    assert observation.challenge is True
    assert observation.challenge_vendor == "cloudflare"


async def test_observe_normal_page_with_recaptcha_widget_is_not_a_challenge(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    page.html = (
        "<html><head><title>Contact</title></head><body><p>Contact us</p>"
        "<script src='https://www.google.com/recaptcha/api.js'></script></body></html>"
    )
    observation = await engine.observe(page)
    assert observation.challenge is False
    assert observation.challenge_vendor == ""


async def test_route_handler_records_adblock_metrics(tmp_path, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    list_path = tmp_path / "rules.txt"
    list_path.write_text("||track.example.test^$script\n", encoding="utf-8")
    custom = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        allow_private_networks=True,
        browser_adblock_filter_lists=str(list_path),
    )
    engine = BrowserEngine(custom)
    page = await engine.new_page()
    await engine.navigate(page, "https://example.com/article")
    handler = page.routes[0][1]
    blocked = StubRoute("https://track.example.test/a.js", resource_type="script")
    await handler(blocked)
    allowed = StubRoute("https://cdn.example.com/app.js", resource_type="script")
    await handler(allowed)
    assert blocked.aborted is True
    assert allowed.continued is True
    metrics = engine.adblock_metrics()
    assert metrics["checked"] == 2
    assert metrics["blocked"] == 1
    assert metrics["sources"].get("rule") == 1
    assert metrics["blocked_hosts"].get("track.example.test") == 1
    assert metrics["blocked_samples"] == ["https://track.example.test/a.js"]


async def test_route_handler_redacts_blocked_sample_urls(tmp_path, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    list_path = tmp_path / "rules.txt"
    list_path.write_text("||track.example.test^$script\n", encoding="utf-8")
    custom = Settings(
        cache_dir=tmp_path / "cache",
        browser_agent_enabled=True,
        browser_timeout_s=5.0,
        allow_private_networks=True,
        browser_adblock_filter_lists=str(list_path),
    )
    engine = BrowserEngine(custom)
    page = await engine.new_page()
    await engine.navigate(page, "https://example.com/article")
    handler = page.routes[0][1]
    blocked = StubRoute("https://track.example.test/a.js?token=supersecret&x=1", resource_type="script")
    await handler(blocked)
    assert blocked.aborted is True
    samples = engine.adblock_metrics()["blocked_samples"]
    assert len(samples) == 1
    assert "supersecret" not in samples[0]
    assert "REDACTED" in samples[0]


async def test_route_handler_fails_closed_without_session_state(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    page._weblens_state = None
    handler = page.routes[0][1]
    request = StubRoute("https://example.com/app.js", resource_type="script")
    await handler(request)
    assert request.aborted is True
    assert request.continued is False


async def test_act_dispatches_each_kind(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    await engine.act(page, ActionKind.CLICK, node="#a")
    await engine.act(page, ActionKind.TYPE, node="#b", value="hi")
    await engine.act(page, ActionKind.PRESS, node="#c", value="Enter")
    await engine.act(page, ActionKind.SELECT, node="#d", value="opt")
    await engine.act(page, ActionKind.HOVER, node="#e")
    assert ("click", "#a", 5000) in page.calls
    assert ("fill", "#b", "hi") in page.calls
    assert ("press", "#c", "Enter") in page.calls
    assert ("select", "#d", "opt") in page.calls
    assert ("hover", "#e") in page.calls


async def test_act_scroll_wait_back_forward_reload(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    await engine.act(page, ActionKind.SCROLL, value="400")
    await engine.act(page, ActionKind.SCROLL, value="down")
    await engine.act(page, ActionKind.SCROLL, value="up")
    await engine.act(page, ActionKind.SCROLL, value="sideways")
    await engine.act(page, ActionKind.WAIT, value="50")
    await engine.act(page, ActionKind.BACK)
    await engine.act(page, ActionKind.FORWARD)
    await engine.act(page, ActionKind.RELOAD)
    assert ("wheel", 0, 400) in page.calls
    assert ("wheel", 0, 800) in page.calls
    assert ("wheel", 0, -800) in page.calls
    assert ("wait", 50) in page.calls
    assert ("back",) in page.calls
    assert ("forward",) in page.calls
    assert ("reload",) in page.calls


async def test_act_wait_is_capped(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    await engine.act(page, ActionKind.WAIT, value="999999")
    assert ("wait", 10000) in page.calls


async def test_act_read_and_screenshot_are_noops(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    before = len(page.calls)
    await engine.act(page, ActionKind.READ)
    await engine.act(page, ActionKind.EXTRACT)
    await engine.act(page, ActionKind.SCREENSHOT)
    assert len(page.calls) == before


async def test_act_navigate_delegates(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    await engine.act(page, ActionKind.NAVIGATE, value="https://example.com/z")
    assert page.url == "https://example.com/z"


async def test_act_unknown_kind_raises(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    with pytest.raises(ValueError):
        await engine.act(page, "teleport")  # type: ignore[arg-type]


async def test_new_page_routes_and_closes_unexpected_popups(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page(allowed_domains=["example.com"])
    context = page.context
    assert context.routes and context.routes[0][0] == "**/*"
    assert context.events.get("page"), "context page listener must be registered"

    popup = StubPage()
    popup.url = "https://example.com/popup"
    route = StubRoute("https://example.com/popup", resource_type="document", page=popup)
    await context.routes[0][1](route)
    assert route.aborted is True
    assert route.continued is False
    assert ("close",) in popup.calls

    popup2 = StubPage()
    for handler in context.events["page"]:
        await handler(popup2)
    assert ("close",) in popup2.calls

    # The original page is never closed by the popup listener.
    for handler in context.events["page"]:
        await handler(page)
    assert ("close",) not in page.calls


async def test_close_page(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    page = await engine.new_page()
    await engine.close_page(page)
    assert ("close",) in page.calls
    assert ("context_close",) in recorder


async def test_close_tears_everything_down(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    await engine.new_page()
    await engine.close()
    assert engine._browser is None
    assert engine._pw is None
    assert engine._proxy is None
    assert holder["instance"].stopped is True


async def test_close_is_idempotent(settings, stub_playwright) -> None:
    recorder, holder = stub_playwright()
    engine = BrowserEngine(settings)
    await engine.close()
    await engine.close()
    assert engine._browser is None
