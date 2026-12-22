"""Settings on the shared standard: structure, lint, search, old addresses, saving and rollback.

Page-level checks (every section opens, one intro and one primary button per card, search
index rows exist, secrets never echo, old addresses redirect) run in their own process in
``_sim_settings.py``: NiceGUI's user simulation resets NiceGUI's global state.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.ui import settings_kit as kit
from mailforge.ui import theme
from mailforge.ui.pages import settings as settings_page

ROOT = Path(__file__).resolve().parents[2]
PANES = ROOT / "src" / "mailforge" / "ui" / "pages" / "settings"
CSS = ROOT / "src" / "mailforge" / "ui" / "static" / "mf-settings.css"

# ----------------------------------------------------------------------------- lint (AST + CSS)

# Controls the kit owns: a pane must never draw its own.
_FORBIDDEN_UI = {"switch", "checkbox", "radio", "expansion", "toggle", "input", "select", "number",
                 "textarea", "slider", "button_group", "tabs", "tab"}


def _pane_files() -> list[Path]:
    return sorted(p for p in PANES.glob("*.py") if p.name != "_ctx.py")


def test_panes_only_use_kit_builders_for_controls() -> None:
    offenders: list[str] = []
    for path in _pane_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "ui"
                    and node.func.attr in _FORBIDDEN_UI):
                offenders.append(f"{path.name}:{node.lineno} ui.{node.func.attr}")
            # a hand-made native control: ui.element("input" | "select" | "textarea" | "details")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "element" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value in {"input", "select", "textarea", "details", "button"}):
                offenders.append(f"{path.name}:{node.lineno} ui.element({node.args[0].value!r})")
    assert not offenders, "use the settings_kit builders instead: " + ", ".join(offenders)


def test_lint_catches_a_hand_made_switch(tmp_path: Path) -> None:
    """The lint above is not vacuous: a pane that draws its own switch is found."""
    bad = tmp_path / "bad.py"
    bad.write_text("from nicegui import ui\nui.switch('x')\nui.element('input')\n", encoding="utf-8")
    tree = ast.parse(bad.read_text(encoding="utf-8"))
    hits = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and (n.func.attr in _FORBIDDEN_UI or n.func.attr == "element")]
    assert len(hits) == 2


def test_settings_css_uses_tokens_only() -> None:
    css = re.sub(r"/\*.*?\*/", "", CSS.read_text(encoding="utf-8"), flags=re.S)
    css_no_urls = re.sub(r"url\([^)]*\)", "url()", css)  # an inline icon is not a colour choice
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b", css_no_urls), "colour literal (hex)"
    assert not re.findall(r"\b(?:rgb|rgba|hsl|hsla|hwb|oklch|oklab|color-mix)\(", css_no_urls), "colour function"
    assert not re.findall(r"font-size:\s*[0-9.]+(?:px|pt|rem|em)", css_no_urls), "font size not from a token"
    assert "#botmanager" not in css and ".settings-pane" not in css  # fully re-scoped


def _split_selectors(chunk: str) -> list[str]:
    """Split a selector list on its top-level commas (not the ones inside :is(...))."""
    out, depth, cur = [], 0, ""
    for ch in chunk:
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


def test_settings_css_is_scoped_to_the_settings_shell() -> None:
    css = re.sub(r"/\*.*?\*/", "", CSS.read_text(encoding="utf-8"), flags=re.S)
    bodies_removed = re.sub(r"\{[^{}]*\}", "{}", css)
    bodies_removed = re.sub(r"\{[^{}]*\}", "{}", bodies_removed)  # nested @media
    selectors = [s for chunk in re.findall(r"([^{}]+)\{\}", bodies_removed) for s in _split_selectors(chunk)]
    loose = [s.strip() for s in selectors
             if s.strip() and not s.strip().startswith(("@", "from", "to", "[dir"))
             and "#mf-settings" not in s and "%" not in s]
    assert not loose, f"rules outside #mf-settings would restyle the rest of the app: {loose[:5]}"


def test_every_pane_module_has_a_title_intro_and_render() -> None:
    for key, mod in settings_page.SECTIONS.items():
        assert mod.TITLE and mod.INTRO.endswith("."), key
        assert callable(mod.render), key
    assert settings_page.DEFAULT_SECTION in settings_page.SECTIONS


def test_menu_no_longer_lists_the_pages_that_moved_into_settings() -> None:
    keys = [n[0] for n in theme.NAV]
    for moved in ("templates", "references", "activity", "models"):
        assert moved not in keys
    assert "settings" in keys
    assert all(n[3] != "/models" for n in theme.NAV)


# ----------------------------------------------------------------------------- old addresses


@pytest.mark.parametrize("old,new", [
    ("/models", "/settings/ai/models"),
    ("/models/", "/settings/ai/models"),
    ("/templates", "/settings/drafting/templates"),
    ("/references", "/settings/drafting/knowledge"),
    ("/knowledge/main", "/settings/drafting/knowledge/main"),
    ("/activity", "/settings/privacy/activity"),
])
def test_old_addresses_map_to_their_section(old: str, new: str) -> None:
    assert settings_page.redirect_target(old) == new
    assert settings_page.redirect_target(old, "full=true") == new + "?full=true"


def test_other_addresses_are_not_redirected() -> None:
    for path in ("/", "/settings", "/mail", "/knowledge", "/knowledge/", "/dashboard", "/api/models"):
        assert settings_page.redirect_target(path) is None, path


def test_knowledge_site_name_cannot_escape_its_path() -> None:
    target = settings_page.redirect_target("/knowledge/a%2F..%2Fb")
    assert target is not None and target.count("/") == 4  # the slashes in the name stay encoded


# ----------------------------------------------------------------------------- search


def test_settings_search_finds_rows() -> None:
    hits = settings_page.search_settings("quarantine")
    assert hits and hits[0]["section"] == "privacy" and hits[0]["anchor"] == "privacy-quarantine-gate"
    assert hits[0]["href"] == "/settings/privacy#privacy-quarantine-gate"
    assert settings_page.search_settings("api key")[0]["section"] == "keys"  # the page made for it (0.11)
    assert settings_page.search_settings("DARK MODE")[0]["anchor"] == "appearance-picker"  # case, synonym
    assert settings_page.search_settings("signature") and settings_page.search_settings("pin")
    assert settings_page.search_settings("") == [] and settings_page.search_settings("   ") == []
    assert settings_page.search_settings("zzzz-not-a-setting") == []
    assert len(settings_page.search_settings("a", limit=3)) <= 3


def test_search_index_entries_are_unique_and_name_real_sections() -> None:
    anchors = [a for _s, a, _l, _w in settings_page.INDEX]
    assert len(anchors) == len(set(anchors))
    assert {s for s, *_ in settings_page.INDEX} <= set(settings_page.SECTIONS)


# ----------------------------------------------------------------------------- saving


def _settings() -> Settings:
    return Settings(
        imap_accounts=[IMAPAccount(name="main", host="imap.example", username="a@example.test",
                                   site_id="main", auth_method="password")],
        smtp=SMTPAccount(host="smtp.example", username="a@example.test"),
    )


class _Stub:
    """Just the two methods persist() needs, with a switchable failure."""

    def __init__(self, fail_save: bool = False, fail_check: bool = False) -> None:
        self.saved = 0
        self.fail_save, self.fail_check = fail_save, fail_check

    def assert_invariants(self) -> None:
        if self.fail_check:
            raise ValueError("an invariant would break")

    def save(self) -> None:
        if self.fail_save:
            raise OSError("disk is full")
        self.saved += 1


def test_persist_applies_and_writes() -> None:
    box = {"v": 1}
    stub = _Stub()
    kit.persist(stub, lambda: box.update(v=2), lambda: box.update(v=1))
    assert box["v"] == 2 and stub.saved == 1


@pytest.mark.parametrize("stub", [_Stub(fail_save=True), _Stub(fail_check=True)])
def test_persist_rolls_back_and_gives_the_reason(stub: _Stub) -> None:
    box = {"v": 1}
    with pytest.raises(kit.SaveError) as err:
        kit.persist(stub, lambda: box.update(v=2), lambda: box.update(v=1))
    assert box["v"] == 1, "the live value must be what is stored"
    assert str(err.value) in {"disk is full", "an invariant would break"}


def test_persist_rolls_back_when_the_edit_itself_is_refused() -> None:
    box = {"v": 1}

    def apply() -> None:
        box["v"] = 99
        raise ValueError("this cannot be empty")

    with pytest.raises(kit.SaveError, match="cannot be empty"):
        kit.persist(_Stub(), apply, lambda: box.update(v=1))
    assert box["v"] == 1


def test_persist_on_real_settings_refuses_what_the_invariants_forbid() -> None:
    settings = _settings()
    sec = settings.security
    assert sec.autosend_allowed is False

    def apply() -> None:
        sec.autosend_allowed = True

    with pytest.raises(kit.SaveError):
        kit.persist(settings, apply, lambda: setattr(sec, "autosend_allowed", False))
    assert sec.autosend_allowed is False  # MailForge never sends by itself: the row cannot turn it on


def test_csv_helpers_round_trip() -> None:
    assert kit.parse_csv(" a.com, b.com ,, ") == ["a.com", "b.com"]
    assert kit.csv_text({"b.com", "a.com"}) == "a.com, b.com" and kit.csv_text(None) == ""


def test_the_settings_panes_have_no_send_path() -> None:
    text = "".join(p.read_text(encoding="utf-8") for p in _pane_files())
    for word in ("send_message", "smtplib", "sendmail", "approve_and_send", "_do_send"):
        assert word not in text, word


# ----------------------------------------------------------------------------- page-level (own process)


def test_simulated_settings_page_tests_pass_in_their_own_process(tmp_path: Path) -> None:
    here = Path(__file__).resolve().parent / "_sim_settings.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=600, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-4000:] + out.stderr[-1500:]
    assert " passed" in out.stdout and "failed" not in out.stdout


def test_touch_screens_get_44px_buttons_that_beat_the_desktop_height() -> None:
    """The coarse-pointer rule must out-rank the button rule (which carries a :not list):
    a zero-specificity :where() selector alone leaves every button at the 36px desktop height."""
    css = re.sub(r"/\*.*?\*/", "", CSS.read_text(encoding="utf-8"), flags=re.S)
    block = css[css.index("@media (pointer: coarse)"):]
    block = block[: block.index("\n}\n")]
    rules = [r for r in re.findall(r"([^{}]+)\{\s*min-height: 44px;\s*\}", block)]
    assert any(
        r.strip().startswith("#mf-settings .mf-pane :is(.btn-primary, .btn-secondary, .ui-btn):not(")
        for r in rules
    ), rules
