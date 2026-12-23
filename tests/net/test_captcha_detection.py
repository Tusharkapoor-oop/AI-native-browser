"""Tests for bot-block detection and the pluggable solver registry.

`BotBlockDetector.detect()` returns ``(blocked, block_type)`` so the fetcher can
report an anti-bot gate honestly instead of mislabelling it as a generic failure.
`SolverRegistry` resolves a dotted path to a user-supplied solver; it must never
raise at construction time and must fail closed (no hook -> no solving).

These modules were added without tests, leaving them at 29-76% coverage and
unverified. `solve()` is deliberately NOT exercised: it only runs when an
operator installs a solver hook, and this project's charter forbids shipping
anti-bot circumvention. Detection and the fail-closed path are what matter.
"""

from __future__ import annotations

import httpx
import pytest

from weblens.net.captcha import BlockDetection, BotBlockDetector, SolverRegistry


def _response(status: int, body: str, **headers: str) -> httpx.Response:
    return httpx.Response(
        status,
        text=body,
        headers={"content-type": "text/html", **headers},
        request=httpx.Request("GET", "https://example.com/"),
    )


# --------------------------------------------------------------------------- #
# disabled / degenerate input
# --------------------------------------------------------------------------- #
def test_disabled_detector_never_flags():
    d = BotBlockDetector(enabled=False)
    assert d.detect(response=_response(403, "Just a moment...")) == (False, None)


def test_no_response_and_no_text_is_not_a_block():
    assert BotBlockDetector().detect(response=None, text="") == (False, None)


def test_none_everywhere_is_not_a_block():
    assert BotBlockDetector().detect() == (False, None)


# --------------------------------------------------------------------------- #
# cloudflare
# --------------------------------------------------------------------------- #
def test_cloudflare_challenge_title_is_detected():
    body = "<html><head><title>Just a moment...</title></head><body>checking</body></html>"
    blocked, kind = BotBlockDetector().detect(response=_response(403, body))
    assert blocked is True
    assert kind == "cloudflare"


def test_cloudflare_detected_from_cf_ray_header():
    """The header is authoritative even when the body looks ordinary."""
    blocked, kind = BotBlockDetector().detect(response=_response(403, "<html>ok</html>", **{"cf-ray": "abc123"}))
    assert blocked is True
    assert kind == "cloudflare"


def test_cloudflare_detected_from_server_header():
    blocked, kind = BotBlockDetector().detect(
        response=_response(503, "<html>busy</html>", server="cloudflare")
    )
    assert blocked is True
    assert kind == "cloudflare"


# --------------------------------------------------------------------------- #
# datadome
# --------------------------------------------------------------------------- #
def test_datadome_title_is_detected():
    body = "<html><head><title>Access to this page has been denied</title></head></html>"
    blocked, kind = BotBlockDetector().detect(response=_response(403, body))
    assert blocked is True
    assert kind == "datadome"


def test_datadome_captcha_delivery_marker_is_detected():
    body = "<html><body>datadome protection active</body></html>"
    blocked, kind = BotBlockDetector().detect(response=_response(403, body))
    assert blocked is True
    assert kind == "datadome"


# --------------------------------------------------------------------------- #
# generic
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [403, 429, 503])
def test_generic_block_on_likely_statuses(status):
    body = "<html><body>Please verify you are human. CAPTCHA required.</body></html>"
    blocked, kind = BotBlockDetector().detect(response=_response(status, body))
    assert blocked is True
    assert kind in {"generic", "cloudflare", "datadome"}


@pytest.mark.parametrize("status", [200, 201, 404, 500])
def test_ordinary_statuses_are_not_blocks(status):
    """404/500 are failures, not anti-bot gates; confusing them misleads callers."""
    blocked, _ = BotBlockDetector().detect(
        response=_response(status, "<html><body>ordinary page content here</body></html>")
    )
    assert blocked is False


def test_normal_page_is_not_flagged():
    body = "<html><head><title>Real Article</title></head><body>" + ("content " * 200) + "</body></html>"
    assert BotBlockDetector().detect(response=_response(200, body)) == (False, None)


def test_text_argument_is_used_when_response_is_absent():
    blocked, _ = BotBlockDetector().detect(response=None, text="Just a moment... please wait")
    assert blocked is True


def test_block_detection_dataclass_carries_confidence():
    det = BlockDetection(blocked=True, block_type="cloudflare")
    assert det.blocked is True
    assert det.block_type == "cloudflare"
    assert det.confidence == 0.0


# --------------------------------------------------------------------------- #
# solver registry: fail closed
# --------------------------------------------------------------------------- #
def test_registry_without_hook_is_not_configured():
    assert SolverRegistry(None).is_configured() is False


def test_registry_with_blank_hook_is_not_configured():
    assert SolverRegistry("").is_configured() is False
    assert SolverRegistry("   ").is_configured() is False


def test_registry_with_unimportable_hook_is_not_configured():
    """A bad dotted path must not raise at construction time."""
    assert SolverRegistry("module_that_definitely_does_not_exist_xyz.callable_name").is_configured() is False


def test_registry_with_non_solver_object_is_not_configured():
    """Resolving to a plain function must not count as a solver."""
    assert SolverRegistry("os.path.join").is_configured() is False


def test_registry_construction_never_raises():
    for path in ["", "no_dot", "a.b.c.d", "os.path.join", None]:
        SolverRegistry(path)  # must not raise
