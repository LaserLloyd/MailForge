"""The publication gate must catch what it claims to catch.

``scripts/scrub_check.py`` is stdlib-only and lives outside the package, so it
is loaded here by path — exactly how the hooks and CI run it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scrub_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("scrub_check_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


scrub = _load()


def test_self_test_passes():
    assert scrub.self_test() == 0


@pytest.mark.parametrize("category, sample", scrub.SELF_TEST_CASES)
def test_each_category_is_caught(category, sample):
    assert category in {hit.category for hit in scrub.scan_text(sample)}


@pytest.mark.parametrize("sample", scrub.SELF_TEST_CLEAN)
def test_clean_samples_do_not_trip(sample):
    assert scrub.scan_text(sample) == []


def test_scan_reports_path_and_line(tmp_path):
    target = tmp_path / "leak.py"
    target.write_text("ok = 1\nhost = 'imap.provider-x.net'\n", encoding="utf-8")  # scrub-check: allow
    hits = scrub.scan_paths([tmp_path])
    assert [(h.line_no, h.category) for h in hits] == [(2, "infra-host")]
    assert hits[0].render(tmp_path) == "leak.py:2: infra-host: imap.provider-x.net"  # scrub-check: allow


def test_skips_vcs_venv_and_binaries(tmp_path):
    for name in (".git", ".venv", "__pycache__"):
        skipped = tmp_path / name
        skipped.mkdir()
        (skipped / "x.py").write_text(
            "host = 'imap.provider-x.net'\n", encoding="utf-8")  # scrub-check: allow
    (tmp_path / "image.png").write_bytes(b"imap.provider-x.net")  # scrub-check: allow
    assert scrub.scan_paths([tmp_path]) == []


def test_pragma_and_region_exempt_lines(tmp_path):
    target = tmp_path / "fixtures.py"
    target.write_text(
        "sample = 'imap.provider-x.net'  # scrub-check: allow\n"
        "# scrub-check: begin-allow\n"
        "other = '/home/mallory/notes'\n"  # scrub-check: allow
        "# scrub-check: end-allow\n"
        "clean = 'imap.example.com'\n",
        encoding="utf-8",
    )
    assert scrub.scan_paths([tmp_path]) == []


def test_allowlisted_attribution_is_permitted():
    assert scrub.scan_text("Published by Laser Lloyd — https://www.laserlloyd.com") == []
    # ...but the same name anywhere else is still a hit.
    if scrub.load_local_rules():
        assert scrub.scan_text("author = 'Laser Lloyd'")  # scrub-check: allow


def test_copyright_notice_exception_is_scoped_to_the_licence_line():
    """The LICENSE carries a copyright notice, and naming the holder is a
    deliberate public authorship statement. The exception must not widen past
    that one line in that one file."""
    if not scrub.load_local_rules():
        pytest.skip("no scrub-rules.local.txt on this machine (CI)")
    notice = "Copyright (c) 2026 Ada Lovelace"  # a name, whoever it is

    # exempt: the copyright line of a LICENSE
    assert scrub.scan_text(notice, Path("LICENSE"),
                           rules=(scrub.Rule(scrub.LOCAL_CATEGORY,
                                             scrub._rx(r"\blovelace\b")),)) == []
    # exempt too: the MIT-0 form of the notice, without "(c)"
    assert scrub.scan_text("Copyright 2026 Ada Lovelace", Path("LICENSE"),
                           rules=(scrub.Rule(scrub.LOCAL_CATEGORY,
                                             scrub._rx(r"\blovelace\b")),)) == []
    # NOT exempt: the same line in any other file
    assert scrub.scan_text(notice, Path("README.md"),
                           rules=(scrub.Rule(scrub.LOCAL_CATEGORY,
                                             scrub._rx(r"\blovelace\b")),))
    # NOT exempt: any other line of the LICENSE
    assert scrub.scan_text("contact Ada Lovelace", Path("LICENSE"),
                           rules=(scrub.Rule(scrub.LOCAL_CATEGORY,
                                             scrub._rx(r"\blovelace\b")),))


def test_generic_rules_still_apply_to_the_licence_copyright_line():
    """A hostname, key or address on that line is still a leak: only the
    LOCAL identifier rules are relaxed, never the generic ones."""
    leaky = "Copyright (c) 2026 Ada Lovelace <ada@realdomain.co>"  # scrub-check: allow
    hits = scrub.scan_text(leaky, Path("LICENSE"))
    assert "email-address" in {h.category for h in hits}
    assert scrub.scan_text("Copyright (c) 2026 admin at 192.168.222.11",  # scrub-check: allow
                           Path("LICENSE"))


def test_main_exit_codes(tmp_path, capsys):
    clean = tmp_path / "clean.md"
    clean.write_text("Mail for site 'main' at imap.example.com\n", encoding="utf-8")
    assert scrub.main([str(clean)]) == 0

    dirty = tmp_path / "dirty.md"
    dirty.write_text("run this on 192.168.222.11\n", encoding="utf-8")  # scrub-check: allow
    assert scrub.main([str(dirty)]) == 1
    assert "NOT publishable" in capsys.readouterr().out


def test_self_test_flag():
    assert scrub.main(["--self-test"]) == 0


def test_repository_sources_are_publishable():
    """The tree this test ships in must itself pass the gate."""
    root = SCRIPT.parents[1]
    targets = [
        root / "src",
        root / "tests",
        root / "scripts",
        root / "docs",
        root / "installer",
        root / "packaging",
        root / "README.md",
        root / "pyproject.toml",
    ]
    hits = scrub.scan_paths([t for t in targets if t.exists()])
    assert [h.render(root) for h in hits] == []


# --------------------------------------------------------------------------- #
# The fork's private identifiers must NOT be in this repository.
# --------------------------------------------------------------------------- #
def test_rules_in_the_repository_name_no_private_identifier():
    """The denylist must describe shapes, never literals.

    This is the whole point of ``scripts/scrub-rules.local.txt``: a hardcoded
    identifier ships with the file that forbids it, in every revision history
    keeps. So the shipped source of the gate — and its self-test fixtures — are
    read here and checked against the fork's own private list, which is exactly
    the list a reader of the public repo must not be able to reconstruct.
    """
    local = scrub.load_local_rules()
    if not local:
        pytest.skip("no scrub-rules.local.txt on this machine (CI): nothing to compare")
    shipped = SCRIPT.read_text(encoding="utf-8")
    offenders = [
        f"{SCRIPT.name}:{line_no}: {rule.pattern.pattern}"
        for line_no, line in enumerate(shipped.splitlines(), start=1)
        if not any(allowed in line for allowed in scrub.ALLOWLIST)
        for rule in local
        if rule.pattern.search(line)
    ]
    assert offenders == [], offenders


def test_self_test_fixtures_are_invented():
    """Every sample the gate proves itself with must be made up."""
    local = scrub.load_local_rules()
    if not local:
        pytest.skip("no scrub-rules.local.txt on this machine (CI): nothing to compare")
    samples = [s for _, s in scrub.SELF_TEST_CASES] + list(scrub.SELF_TEST_CLEAN)
    offenders = [
        (sample, rule.pattern.pattern)
        for sample in samples
        if not any(allowed in sample for allowed in scrub.ALLOWLIST)
        for rule in local
        if rule.pattern.search(sample)
    ]
    assert offenders == [], offenders


def test_the_private_rules_file_is_never_scanned(tmp_path):
    """It is git-ignored, it is 100% denylist, and it must never be read as a
    finding — nor, obviously, published."""
    (tmp_path / scrub.LOCAL_RULES_PATH.name).write_text(
        r"\bwintermute\b" + "\n", encoding="utf-8")
    assert scrub.scan_paths([tmp_path]) == []


def test_local_rules_load_and_apply(tmp_path):
    probe = tmp_path / scrub.LOCAL_RULES_PATH.name
    probe.write_text("# a comment\n\n" + r"\bwintermute\b" + "\n", encoding="utf-8")
    rules = scrub.load_local_rules(probe)
    assert [r.category for r in rules] == [scrub.LOCAL_CATEGORY]
    assert scrub.scan_text("host = 'WINTERMUTE'", rules=rules)   # case-insensitive
    assert scrub.scan_text("host = 'other'", rules=rules) == []


def test_missing_local_rules_file_says_so_once(tmp_path, capsys, monkeypatch):
    """Silence here would let CI print 'clean' for a run that could not have
    checked a name. It has to be announced — and only once per process."""
    monkeypatch.setattr(scrub, "_local_noted", False)
    missing = tmp_path / "absent.txt"
    assert scrub.load_local_rules(missing) == ()
    first = capsys.readouterr().err
    assert "NOT loaded" in first and missing.name in first
    assert scrub.load_local_rules(missing) == ()
    assert capsys.readouterr().err == ""


def test_bad_regex_in_local_rules_is_fatal(tmp_path):
    bad = tmp_path / scrub.LOCAL_RULES_PATH.name
    bad.write_text("[unclosed\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        scrub.load_local_rules(bad)
    assert e.value.code == 2


# --------------------------------------------------------------------------- #
# The vendored theme folder: only the local-identifier category is exempt.
# --------------------------------------------------------------------------- #
def test_vendored_theme_folder_exempts_only_local_identifiers():
    rules = (
        scrub.Rule(scrub.LOCAL_CATEGORY, scrub._rx(r"\bexamplebrand\b")),
        scrub.Rule("private-ip", scrub._rx(r"\b192\.168\.\d+\.\d+\b")),
    )
    text = '[data-palette="examplebrand"] { }\nhost 192.168.9.9\n'  # scrub-check: allow
    vendored = Path("src/mailforge/ui/static/ui-theme/ui-theme.css")
    elsewhere = Path("src/mailforge/ui/theme.py")
    assert [h.category for h in scrub.scan_text(text, vendored, rules)] == ["private-ip"]
    assert sorted(h.category for h in scrub.scan_text(text, elsewhere, rules)) == [
        scrub.LOCAL_CATEGORY, "private-ip"]


def test_vendored_checksum_table_exempts_only_secret_blobs():
    """ForgeUI's files.json is a table of sha256 digests: not secrets. The exemption is for
    that one file and that one category; the same digest anywhere else still fails."""
    digest = "ab" * 32
    text = '{"files": {"ui-theme.css": "' + digest + '"}}\n'
    table = Path("src/mailforge/ui/static/ui-theme/files.json")
    assert scrub.scan_text(text, table) == []
    elsewhere = Path("src/mailforge/ui/static/ui-theme/ui-theme.css")
    assert {h.category for h in scrub.scan_text(text, elsewhere)} == {"secret-blob"}
    assert {h.category for h in scrub.scan_text(text, Path("docs/files.json"))} == {"secret-blob"}
    key = '"sk-' + "a1" * 12 + '"'  # a real secret shape inside the table is still caught
    assert scrub.scan_text(key + "\n", table) != []


def test_files_json_exemption_covers_sha256_digests_only():
    """The vendored bundle's files.json may carry its sha256 table; nothing else in it,
    and no other file, gets the secret-blob exemption. Samples are built at run time so
    this file itself stays clean for the scanner."""
    import hashlib

    digest = hashlib.sha256(b"ui-theme.css").hexdigest()
    token = "Zq9+" * 16  # base64-shaped, 64 chars
    short_hex = hashlib.sha1(b"x").hexdigest()  # 40 hex: not a sha256
    files_json = Path("src/mailforge/ui/static/ui-theme/files.json")

    def blobs(line, path):
        return [h for h in scrub.scan_text(line, path) if h.category == "secret-blob"]

    assert blobs(f'"ui-theme.css": "{digest}",', files_json) == []
    assert blobs(f'"note": "{token}",', files_json)
    assert blobs(f'"x": "{short_hex}",', files_json)
    assert blobs(f'"ui-theme.css": "{digest}",', Path("src/mailforge/ui/static/ui-theme/themes.json"))


def test_git_commit_pin_in_a_vcs_requirement_is_not_a_secret():
    """`pkg @ git+https://host/owner/repo@<40 hex>` pins a public commit: allowed, but
    only that exact shape. Samples are built at run time so this file stays clean."""
    import hashlib

    sha = hashlib.sha1(b"pin").hexdigest()  # 40 hex
    longer = sha + "ab"  # 42 hex: not a sha-1
    pin = f"git+https://github.com/some-org/some-repo@{sha}"

    def blobs(line):
        return [h for h in scrub.scan_text(line, Path("ci.yml")) if h.category == "secret-blob"]

    assert blobs(f'uv pip install "pkg @ {pin}"') == []
    assert blobs(f'uv pip install "pkg @ {pin}" --hash {sha}')  # same sha elsewhere on the line
    assert blobs(f'uv pip install "pkg @ git+https://github.com/some-org/some-repo@{longer}"')
    assert blobs(f"token_ref: {sha}")  # a bare sha is still a blob
    assert blobs(f"https://github.com/some-org/some-repo@{sha}")  # not a git+https requirement
    # the pin exemption is for secret-blob only: other rules still fire on the line
    other = scrub.scan_text(f'"pkg @ {pin}" # 192.168.222.11', Path("ci.yml"))  # scrub-check: allow
    assert {h.category for h in other} == {"private-ip"}


def test_the_shared_parts_public_address_is_allowed(tmp_path):
    probe = tmp_path / "rules.local.txt"
    probe.write_text("themeforge\ncoreforge\nzorblat\n", encoding="utf-8")
    rules = scrub.load_local_rules(probe)
    for address in ("https://github.com/LaserLloyd/ThemeForge", "https://github.com/LaserLloyd/CoreForge"):
        link = f"[{address.rsplit('/', 1)[1]}]({address}) and are committed here"
        assert scrub.scan_text(link, rules=rules) == []
    other = f"[x]({address.rsplit('/', 1)[0]}/zorblat-notes)"
    assert [h.match for h in scrub.scan_text(other, rules=rules)] == ["zorblat"]


def test_no_unrecognised_allow_pragma_in_the_tree():
    """Only ``scrub-check: allow`` exempts a line. A look-alike such as
    ``scrub-ok`` is silently ignored by the gate, so the line it was meant to
    exempt fails the scan on any machine that has the local rules (and CI,
    which has none, never notices)."""
    import re

    root = SCRIPT.parents[1]
    bogus = re.compile(r"scrub[-_ ]ok\b", re.IGNORECASE)
    offenders = []
    for base in ("src", "tests", "scripts", "docs", "installer", "packaging", ".github"):
        for path in (root / base).rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path == Path(__file__):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            offenders += [f"{path.relative_to(root)}:{n}" for n, line in
                          enumerate(text.splitlines(), 1) if bogus.search(line)]
    for name in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md"):
        path = root / name
        if path.exists():
            offenders += [f"{name}:{n}" for n, line in
                          enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                          if bogus.search(line)]
    assert offenders == [], f"use '{scrub.PRAGMA}' instead: {offenders}"


def test_pinned_vendored_files_are_exempt_only_with_their_exact_content():
    folder = Path(scrub.VENDORED_PINNED_DIR)
    root = Path(scrub.__file__).resolve().parents[1]
    for name in scrub.VENDORED_PINNED:
        text = (root / folder / name).read_text(encoding="utf-8")
        assert scrub.scan_text(text, folder / name) == []
        changed = text + "\npeer = '192.168." + "222.11'\n"
        assert "private-ip" in {h.category for h in scrub.scan_text(changed, folder / name)}
        assert scrub.scan_text(text, Path("src/other.js"))  # the same bytes elsewhere are reported
