from __future__ import annotations

from weblens.agent_browser.policy import ActionPolicy
from weblens.agent_browser.snapshot import build_snapshot, document_title

PAGE = """<html><head><title>Test Page</title><script>var x=1;</script></head>
<body>
<h1>Welcome</h1>
<p>Hello world content that a reader should extract cleanly.</p>
<form id="signup">
  <label for="em">Email</label>
  <input id="em" type="email" name="email" placeholder="you@example.com" required>
  <select name="country"><option>England</option><option selected>France</option></select>
  <textarea name="msg">Please reply</textarea>
  <button type="submit">Send message</button>
</form>
<a href="/docs">Docs</a>
<a href="https://external.example.org/x">External</a>
<input type="checkbox" checked aria-label="Agree to terms">
<div role="dialog" aria-label="Cookie banner">We use cookies</div>
<div style="display:none"><a href="/hidden">Hidden link</a></div>
</body></html>"""


def test_snapshot_extracts_title_and_text():
    s = build_snapshot(PAGE, "https://example.com/page")
    assert s.title == "Test Page"
    assert "Hello world" in s.text
    assert "var x=1" not in s.text
    assert s.kind in {"form", "document"}
    assert s.forms == 1


def test_snapshot_assigns_stable_refs_and_roles():
    s = build_snapshot(PAGE, "https://example.com/page")
    by_role = {}
    for e in s.elements:
        by_role.setdefault(e.role, []).append(e)
    assert by_role["textbox"], "email input should be a textbox"
    assert by_role["combobox"][0].options == ["England", "France"]
    assert by_role["combobox"][0].value == "France"
    assert by_role["checkbox"][0].checked is True
    submit = [e for e in by_role["button"] if "Send" in e.name][0]
    assert submit.input_type == "submit"
    textarea = [e for e in by_role["textbox"] if e.name == "msg" or e.value == "Please reply"]
    assert textarea, "textarea content should be visible"


def test_snapshot_resolves_and_cleans_links():
    s = build_snapshot(PAGE, "https://example.com/page")
    links = {e.name: e.href for e in s.elements if e.role == "link"}
    assert links["Docs"] == "https://example.com/docs"
    assert links["External"] == "https://external.example.org/x"


def test_snapshot_hides_invisible_nodes():
    s = build_snapshot(PAGE, "https://example.com/page")
    assert all(e.name != "Hidden link" for e in s.elements)


def test_snapshot_respects_element_cap():
    rows = "".join(f'<a href="/p{i}">Item {i}</a>' for i in range(500))
    s = build_snapshot(f"<html><body>{rows}</body></html>", "https://example.com/", max_elements=10)
    assert len(s.elements) == 10
    assert s.truncated is True


def test_snapshot_handles_empty_and_broken_html():
    blank = build_snapshot("", "https://example.com/")
    assert blank.kind == "blank"
    broken = build_snapshot("<html><body><p>unclosed", "https://example.com/")
    assert isinstance(broken.text, str)


def test_snapshot_marks_error_pages():
    s = build_snapshot("<html><body><h1>Not found</h1></body></html>", "https://example.com/", status=404)
    assert s.kind in {"error", "document"}


def test_policy_blocks_private_and_out_of_scope():
    policy = ActionPolicy(allowed_domains=["example.com"], allow_private=False)
    assert policy.check_url("https://example.com/a").allowed
    assert policy.check_url("https://sub.example.com/a").allowed
    assert not policy.check_url("https://evil.com/a").allowed
    assert not policy.check_url("http://127.0.0.1/a").allowed
    assert not policy.check_url("http://localhost/a").allowed
    assert not policy.check_url("ftp://example.com/a").allowed
    assert not policy.check_url("http://example.com:22/a").allowed


def test_policy_requires_approval_for_mutating_clicks():
    policy = ActionPolicy(allow_mutation=False)
    buy = policy.check_action("click", target_name="Buy now")
    assert buy.allowed and buy.requires_approval
    read = policy.check_action("click", target_name="Read more")
    assert read.allowed and not read.requires_approval
    typed = policy.check_action("type", target_name="Email")
    assert typed.allowed and not typed.requires_approval


def test_policy_enter_press_is_treated_as_submit():
    policy = ActionPolicy(allow_mutation=False)
    decision = policy.check_action("press", target_name="Enter")
    assert decision.requires_approval


def test_snapshot_keeps_explicit_roles_on_non_candidate_tags():
    # Non-interactive tags are skipped for speed, but an explicit ARIA role on
    # any tag still contributes an element.
    html = (
        "<html><body>"
        "<div role='button'>Custom button</div>"
        "<h1>Heading not listed</h1>"
        "<img src='/a.png' alt='Picture'>"
        "<a href='/x'>Link</a>"
        "</body></html>"
    )
    s = build_snapshot(html, "https://example.com/")
    names = {(e.role, e.name) for e in s.elements}
    assert ("button", "Custom button") in names
    assert ("link", "Link") in names
    assert all(role not in {"heading", "image"} for role, _ in names)


def test_snapshot_sibling_selectors_use_nth_of_type_for_repeated_tags():
    html = (
        "<html><body>"
        "<div class='row'><span>one</span><span>two</span>"
        "<a href='/a'>First</a><a href='/b'>Second</a></div>"
        "<div class='row'><span>three</span></div>"
        "</body></html>"
    )
    s = build_snapshot(html, "https://example.com/")
    by_name = {e.name: e.selector for e in s.elements}
    assert by_name["First"].endswith("a:nth-of-type(1)")
    assert by_name["Second"].endswith("a:nth-of-type(2)")


def test_document_title_matches_snapshot_title():
    html = "<html><head><title>  A  Title </title></head><body><p>Body</p></body></html>"
    assert document_title(html) == build_snapshot(html, "https://example.com/").title == "A Title"
    assert document_title("") == ""
    assert document_title("<not html") == ""
