"""The copy of ThemeForge (ui/static/ui-theme/) is whole, unedited and what forgeui.json asks for.

ThemeForge's refresh command writes the copy, ``forgeui.lock.json`` and
``scripts/themeforge/check.py`` (docs/UI.md). The check needs only this repository, so it runs
here as it does in CI. The other tests are about MailForge's side: its themes and the manifest that travels with the package.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "forgeui.json"
PACKAGED_MANIFEST = ROOT / "src" / "mailforge" / "ui" / "forgeui.json"


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _dest() -> Path:
    return ROOT / _manifest()["dest"]


def test_the_copy_is_whole_and_unedited() -> None:
    where = ROOT / "scripts" / "themeforge" / "check.py"
    spec = importlib.util.spec_from_file_location("themeforge_check", where)
    assert spec and spec.loader
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    assert check.problems(ROOT) == []


def test_vendored_copy_is_the_version_the_manifest_accepts() -> None:
    stamp = (_dest() / "VERSION").read_text(encoding="utf-8").split()
    assert stamp[0] in {"CoreForge", "ThemeForge", "ForgeUI"}, stamp
    want = _manifest()["version"]
    assert stamp[1] == want or stamp[1].startswith(want + "."), (stamp, want)
    assert re.fullmatch(r"\d+\.\d+\.\d+", stamp[1]), stamp


def test_settings_name_themes_the_bundle_has() -> None:
    settings = _manifest()["settings"]
    registry = json.loads((_dest() / "themes.json").read_text(encoding="utf-8"))["themes"]
    known = {t["slug"]: t for t in registry}
    assert set(settings["themes"]) <= set(known)
    assert settings["default"] == "auto" or settings["default"] in settings["themes"]
    # ForgeUI 1.2's accessibility themes are offered; opt-in themes only if listed on purpose.
    assert {"slate", "high-contrast", "high-contrast-light"} <= set(settings["themes"])
    extra_opt_in = {s for s in settings["themes"] if known[s].get("set") == "opt-in"}
    assert extra_opt_in <= {"night-red"}, extra_opt_in


def test_the_packaged_manifest_is_a_byte_copy_of_the_root_one() -> None:
    """The container image, wheel and frozen build have no repository root, so theme.py reads
    the copy inside the package. Edit forgeui.json, then `cp forgeui.json
    src/mailforge/ui/forgeui.json`; this test is the reminder."""
    assert PACKAGED_MANIFEST.read_bytes().replace(b"\r\n", b"\n") == MANIFEST.read_bytes().replace(
        b"\r\n", b"\n"
    )


def test_app_theme_settings_have_one_source() -> None:
    from mailforge.ui import theme

    settings = _manifest()["settings"]
    assert theme.THEME_SETTINGS == settings
    head = theme._theme_head()
    assert f'data-themes="{",".join(settings["themes"])}"' in head
    assert f'data-default="{settings["default"]}"' in head
    assert f'data-storage-key="{settings["storage_key"]}"' in head
