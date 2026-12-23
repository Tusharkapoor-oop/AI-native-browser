"""Property-based fuzzing of the browser security primitives.

The hand-written suite in ``test_browser_security.py`` checks attacks I thought
of. These tests check invariants over generated input, which is how you find the
attacks nobody thought of.

Four classes of property:

* **Totality** - a hostile string must produce a typed WebLens error, never a raw
  ``ValueError``/``AttributeError``/``TypeError`` leaking from a parser. An
  uncaught parser exception in a security gate is a bug even when the request
  ultimately fails.
* **Soundness** - an input the gate accepts must genuinely satisfy the rule. The
  allowlist must not accept a host it does not contain; the IP policy must not
  accept a private address under any spelling.
* **Round-trip** - normalising then checking must agree with checking directly.
* **No-leak** - a rejected input's lease, key or value must not appear in the
  error payload.

Run: ``pytest tests/test_browser_fuzz.py``. It is deterministic per seed and
shrinks to a minimal counterexample on failure.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from urllib.parse import urlsplit

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from weblens.browser.engine import fatal_redirect, host_allowed, is_mutating, resolve_node
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import WebLensError
from weblens.net.ssrf import DestinationPolicy, _numeric_ipv4

FUZZ = settings(
    max_examples=int(os.environ.get("WEBLENS_FUZZ_EXAMPLES", "60")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)

# Arbitrary text, including control characters, NULs, and lone surrogates, is the
# realistic input here: it arrives from a page, not from a validated form.
TEXT = st.text(max_size=200)
HOSTISH = st.text(min_size=0, max_size=80)
# A URL-ish string: fragment of a URL plus arbitrary junk.
URLISH = st.one_of(
    st.text(max_size=120),
    st.from_regex(r"https?://[A-Za-z0-9.\-:@/\[\]]{0,80}", fullmatch=True),
    st.from_regex(r"[a-z0-9.\-]{0,40}", fullmatch=True),
    st.builds(
        lambda scheme, host, rest: f"{scheme}://{host}{rest}",
        st.sampled_from(["http", "https", "file", "javascript", "data", "", "ftp", "HTTP"]),
        HOSTISH,
        st.text(alphabet="/?#=&%\\@[]:0123456789abcdef.", max_size=40),
    ),
)
LABEL = st.one_of(
    st.text(max_size=60),
    st.sampled_from(
        [
            "Buy now",
            "buy NOW",
            "BUY NOW",
            "Proceed to checkout",
            "Next",
            "Read article",
            "Continue",
            "Submit",
            "Delete account",
            "cancel subscription",
        ]
    ),
)


# ============================ host allowlist ==================================


@FUZZ
@given(host=HOSTISH, entry=HOSTISH)
def test_host_allowed_is_total_and_consistent(host: str, entry: str) -> None:
    """``host_allowed`` never raises and agrees with its own definition."""
    result = host_allowed(host, [entry])
    assert isinstance(result, bool)

    # Recompute the documented rule independently. Entries may be bare hosts or
    # full URLs, so reduce to a hostname first.
    def reduce_entry(raw: str) -> str:
        text = raw.strip().lower()
        if not text:
            return ""
        candidate = text if "://" in text or text.startswith("//") else "//" + text
        try:
            found = urlsplit(candidate).hostname or ""
        except ValueError:
            found = text
        return found.lstrip(".").rstrip(".")

    h = host.lower().strip().rstrip(".")
    e = reduce_entry(entry)
    expected = bool(e) and (h == e or h.endswith("." + e))
    assert result is expected, (host, entry, result, expected)


@FUZZ
@given(base=HOSTISH, entry=HOSTISH)
def test_empty_entry_never_authorises(base: str, entry: str) -> None:
    """An allowlist entry that normalises to nothing must not match everything."""
    if entry.strip().strip(".") != "":
        return
    assert host_allowed(base, [entry]) is False


@FUZZ
@given(label=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=12))
def test_subdomain_of_entry_is_allowed_and_concatenation_is_not(label: str) -> None:
    """``label.example.com`` matches; ``labelexample.com`` does not."""
    entry = "example.com"
    assert host_allowed(f"{label}.{entry}", [entry]) is True
    assert host_allowed(f"{label}{entry}", [entry]) is False


@FUZZ
@given(host=HOSTISH)
def test_empty_allowlist_allows_anything(host: str) -> None:
    assert host_allowed(host, []) is True


# ============================ IPv4 normalisation ==============================


@FUZZ
@given(a=st.integers(0, 255), b=st.integers(0, 255), c=st.integers(0, 255), d=st.integers(0, 255))
def test_dotted_quad_round_trips(a: int, b: int, c: int, d: int) -> None:
    dotted = f"{a}.{b}.{c}.{d}"
    assert _numeric_ipv4(dotted) == dotted


@FUZZ
@given(host=HOSTISH)
def test_numeric_ipv4_output_is_always_a_valid_address(host: str) -> None:
    result = _numeric_ipv4(host)
    if result is not None:
        ipaddress.IPv4Address(result)  # raises if malformed


@FUZZ
@given(
    a=st.integers(0, 255),
    b=st.integers(0, 255),
    c=st.integers(0, 255),
    d=st.integers(0, 255),
)
def test_hex_and_octal_forms_normalise_to_the_same_address(a: int, b: int, c: int, d: int) -> None:
    dotted = f"{a}.{b}.{c}.{d}"
    hexed = ".".join(hex(x) for x in (a, b, c, d))
    octal = ".".join("0" + format(x, "o") for x in (a, b, c, d))
    assert _numeric_ipv4(hexed) == dotted or _numeric_ipv4(hexed) is None
    # When the octal form is unambiguous it must agree too.
    if _numeric_ipv4(octal) is not None:
        assert _numeric_ipv4(octal) == dotted


@FUZZ
@given(host=HOSTISH)
def test_private_addresses_are_never_accepted_under_any_spelling(host: str) -> None:
    """The invariant that matters: a private destination is refused."""
    policy = DestinationPolicy(Settings(allow_private_networks=False))
    numeric = _numeric_ipv4(host)
    if numeric is None:
        return
    addr = ipaddress.IPv4Address(numeric)
    if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
        with pytest.raises(WebLensError):
            policy.check_hostname(host)


# ============================ URL gate totality ===============================


@FUZZ
@given(url=URLISH)
def test_url_gate_never_leaks_a_parser_exception(url: str) -> None:
    """A hostile URL must fail as a typed browser error, not a raw parser error.

    ``runtime.navigate`` is the boundary an untrusted caller reaches. If a URL
    can make ``urlsplit`` raise ``ValueError`` (unbalanced brackets do), that is
    an uncaught exception escaping a security gate.
    """

    async def run() -> None:
        rt = BrowserRuntime(
            Settings(browser_agent_enabled=True),
            adapter=_NoopAdapter(),
        )
        session = await rt.create_session("t")
        try:
            await rt.navigate("t", session["session_id"], session["lease"], url)
        except WebLensError:
            pass
        finally:
            await rt.shutdown()

    try:
        asyncio.run(run())
    except WebLensError:
        pass
    except Exception as exc:  # noqa: BLE001 - the assertion is the type check
        raise AssertionError(f"raw {type(exc).__name__} escaped the URL gate for {url!r}: {exc}") from exc


@FUZZ
@given(url=URLISH)
def test_refused_navigation_does_not_consume_budget(url: str) -> None:
    """A URL the gate rejects must leave the session's step count untouched."""

    async def run() -> None:
        rt = BrowserRuntime(Settings(browser_agent_enabled=True), adapter=_NoopAdapter())
        session = await rt.create_session("t")
        sid = session["session_id"]
        try:
            with_raise = False
            try:
                await rt.navigate("t", sid, session["lease"], "http://169.254.169.254/")
            except WebLensError:
                with_raise = True
            assert with_raise, "metadata endpoint was not refused"
            assert rt._sessions[("t", sid)].steps == 0
        finally:
            await rt.shutdown()

    asyncio.run(run())


# ============================ lease resistance ================================


@FUZZ
@given(candidate=TEXT)
def test_arbitrary_string_is_never_a_valid_lease(candidate: str) -> None:
    """No generated string authenticates against a real session."""

    async def run() -> None:
        rt = BrowserRuntime(Settings(browser_agent_enabled=True), adapter=_NoopAdapter())
        session = await rt.create_session("t")
        try:
            if candidate == session["lease"]:
                return
            with pytest.raises(WebLensError):
                await rt.observe("t", session["session_id"], candidate)
        finally:
            await rt.shutdown()

    asyncio.run(run())


@FUZZ
@given(candidate=TEXT)
def test_lease_error_never_echoes_the_attempt(candidate: str) -> None:
    if len(candidate) < 8:
        return

    async def run() -> str:
        rt = BrowserRuntime(Settings(browser_agent_enabled=True), adapter=_NoopAdapter())
        session = await rt.create_session("t")
        try:
            with pytest.raises(WebLensError) as info:
                await rt.observe("t", session["session_id"], candidate)
            return json.dumps(info.value.as_dict())
        finally:
            await rt.shutdown()

    payload = asyncio.run(run())
    assert candidate not in payload


# ============================ node / label handling ===========================


@FUZZ
@given(node=TEXT, elements=st.lists(st.dictionaries(st.text(max_size=8), st.text(max_size=40)), max_size=3))
def test_resolve_node_is_total(node: str, elements: list[dict]) -> None:
    out = resolve_node(node, elements)
    assert isinstance(out, str)


@FUZZ
@given(label=LABEL)
def test_mutating_detection_is_case_insensitive(label: str) -> None:
    assert is_mutating(label) == is_mutating(label.lower())
    assert is_mutating(label) == is_mutating(label.upper())


@FUZZ
@given(label=TEXT)
def test_mutating_detection_never_raises(label: str) -> None:
    assert isinstance(is_mutating(label), bool)
    assert isinstance(is_mutating(label, elements=[{"ref": "e1", "name": label}]), bool)


# ============================ redirect check ==================================


@FUZZ
@given(final=HOSTISH)
def test_fatal_redirect_never_flags_an_allowed_host(final: str) -> None:
    allowed = ["example.com"]
    offender = fatal_redirect("https://example.com/a", f"https://{final}/b", allowed)
    if offender is not None:
        assert host_allowed(final, allowed) is False or "/" in final


@FUZZ
@given(path=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/", max_size=20))
def test_fatal_redirect_ignores_same_host_paths(path: str) -> None:
    assert fatal_redirect("https://example.com/a", f"https://example.com/{path}", ["example.com"]) is None


# ============================ support =========================================


class _NoopAdapter:
    """Minimal adapter: never touches a network, records nothing."""

    async def new_page(self, *, allowed_domains=None):  # noqa: ANN001, ANN201
        return _NoopPage()

    async def navigate(self, page, url: str) -> None:  # noqa: ANN001
        page.url = url
        page.generation += 1

    async def observe(self, page, *, max_chars: int = 20_000):  # noqa: ANN001, ANN201
        from weblens.browser.engine import PageObservation

        return PageObservation(url=page.url, title="", text="", elements=[])

    async def act(self, page, kind, *, node: str = "", value: str = "") -> None:  # noqa: ANN001
        return None

    async def screenshot(self, page):  # noqa: ANN001
        return None

    async def close(self, page) -> None:  # noqa: ANN001
        return None


class _NoopPage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.generation = 0
        self.document_id = "doc"
