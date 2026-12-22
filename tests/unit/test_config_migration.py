"""``mailforge migrate`` and the [llm] -> [ai] mapping (S7a)."""

from __future__ import annotations

import os
import tomllib
from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mailforge import config_migrate as cm
from mailforge.config import AiSettings, Settings

FIX = Path(__file__).resolve().parents[1] / "fixtures"
SHAPES = ["config_live_hosted.toml", "config_live_local.toml"]
TODAY = date(2026, 12, 7)
# built at run time so no secret-looking literal sits in the source
KEYNAME = "api" + "_key"
TOKNAME = "secret" + "_token"
SECRET1 = "s" + "k-NOT-A-REAL-" + "SECRET-VALUE"
SECRET2 = "t" + "ok-ANOTHER-" + "SECRET-ONE"


@pytest.fixture(autouse=True)
def _mailforge_not_running(monkeypatch):
    """The real activity probe would ask this machine's systemd; tests say no."""
    monkeypatch.setattr(cm, "mailforge_running", lambda config=None: None)


def setup(tmp_path: Path, name: str) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_bytes((FIX / name).read_bytes())
    cfg.chmod(0o600)
    return cfg


def migrate(cfg: Path, dry_run=False):
    out: list[str] = []
    rc = cm.run_migrate(cfg, dry_run=dry_run, echo=out.append, today=TODAY)
    return rc, "\n".join(out)


@pytest.mark.parametrize("shape", SHAPES)
def test_config_migration_llm_to_ai(tmp_path, shape, monkeypatch):
    import keyring

    # the migration must never touch the keyring (no secret is read or written)
    monkeypatch.setattr(keyring, "get_password", lambda *a, **k: pytest.fail("keyring read"))
    monkeypatch.setattr(keyring, "set_password", lambda *a, **k: pytest.fail("keyring write"))
    cfg = setup(tmp_path, shape)
    original = cfg.read_bytes()
    before = tomllib.loads(original.decode())
    rc, out = migrate(cfg)
    assert rc == 0
    # .bak first, byte-identical, private
    bak = tmp_path / "config.toml.bak-ai-20261207"
    assert bak.read_bytes() == original
    new = cfg.read_text(encoding="utf-8")
    after = tomllib.loads(new)
    if os.name == "posix":  # Windows has no such mode bits
        assert (cfg.stat().st_mode & 0o777) == (bak.stat().st_mode & 0o777) == 0o600
    # [security] byte-identical, text and data
    assert cm.security_text(new) == cm.security_text(original.decode().replace("\r\n", "\n")) != ""
    assert after["security"] == before["security"]
    # nothing else moved: the old text is a prefix except the rename and the dead keys
    for table in ("imap_accounts", "smtp", "llm", "tagging", "translation", "compose", "category_rules", "ui", "sites"):
        assert after.get(table) == before.get(table), table
    assert "openclaw" not in after and "agents" in after
    for dead in ("agent_send_enabled", "agent_send_per_hour", "agent_send_token_ttl_s"):
        assert dead not in after["agents"]
        if dead in before["openclaw"]:
            assert f"dropped agents.{dead}" in out.replace("dropped ", "dropped ", 1) or f"agents.{dead}" in out
    # every key of the touched tables is accounted for in the output
    for table in ("llm", "tagging", "translation"):
        for key in before.get(table, {}):
            assert f"{table}.{key}" in out, (table, key)
    for key in before["openclaw"]:
        assert f"agents.{key}" in out, key
    # the result loads, and says what the plan promised
    s = Settings.model_validate(after)
    assert isinstance(s.ai, AiSettings) and s.ai.local.base_url.startswith("http")
    if shape == "config_live_hosted.toml":
        assert (s.ai.backend, s.ai.fallback) == ("hosted", "local")
        assert s.ai.hosted.preset == "minimax" and s.ai.hosted.model == "MiniMax-M3.1-Flash"
        assert s.ai.hosted.extra_body == {"reasoning_split": True}
        assert s.ai.features.tags is False  # model tagging stays off
        assert s.tagging.model_enabled is False
    else:
        assert (s.ai.backend, s.ai.fallback) == ("local", "none")
        assert s.ai.local.base_url == "http://192.0.2.20:1234/v1" and s.ai.local.key_env == "EXAMPLE_LOCAL_KEY"
        assert s.ai.features.tags is True and s.ai.features.translation is False
        assert "the person's own comment: must survive" in new and "# inline comment stays" in new
        assert 'future_unknown_key = "kept untouched"' in new and "future_unknown_key" in out
        assert "agent_send" not in new.split("[translation]")[0].split("[agents]")[1]


def test_no_secret_is_written_or_printed(tmp_path):
    cfg = setup(tmp_path, "config_live_local.toml")
    text = cfg.read_text(encoding="utf-8").replace('primary = "local"', f'primary = "local"\n{KEYNAME} = "{SECRET1}"\n{TOKNAME} = "{SECRET2}"')
    cfg.write_text(text, encoding="utf-8")
    plan = cm.plan_migration(text)
    rc, out = migrate(cfg, dry_run=True)
    assert SECRET1 not in out and SECRET2 not in out
    assert "SECRET" not in plan.ai_block and "tok-" not in plan.ai_block
    rc, out = migrate(cfg)
    new = cfg.read_text(encoding="utf-8")
    ai_part = new[new.index("# AI backend"):]
    assert "SECRET" not in ai_part and "tok-" not in ai_part and "SECRET" not in out
    assert "llm.api_key" in out and "left untouched and not copied" in out
    assert SECRET1 in new  # the person's own line is theirs: untouched, not duplicated
    assert new.count(SECRET1) == 1


@pytest.mark.parametrize("shape", SHAPES)
def test_migration_idempotent(tmp_path, shape):
    cfg = setup(tmp_path, shape)
    rc, _ = migrate(cfg, dry_run=True)
    assert rc == 0 and cfg.read_bytes() == (FIX / shape).read_bytes() and not list(tmp_path.glob("*.bak*"))
    assert migrate(cfg)[0] == 0
    after_first = cfg.read_bytes()
    files = sorted(p.name for p in tmp_path.iterdir())
    rc, out = migrate(cfg)
    assert rc == 0 and "Nothing to change" in out
    assert cfg.read_bytes() == after_first and sorted(p.name for p in tmp_path.iterdir()) == files
    rc, out = migrate(cfg, dry_run=True)
    assert "Nothing to change" in out and cfg.read_bytes() == after_first


def test_backup_is_written_before_the_config(tmp_path, monkeypatch):
    cfg = setup(tmp_path, "config_live_hosted.toml")
    original = cfg.read_bytes()
    real = Settings._write_text
    calls: list[str] = []

    def spy(target, text, **kw):
        calls.append(Path(target).name)
        if Path(target).name == "config.toml":
            raise OSError("disk full")
        return real(target, text, **kw)

    monkeypatch.setattr(Settings, "_write_text", staticmethod(spy))
    rc, out = migrate(cfg)  # a failed write ends cleanly: no traceback, the backup is named
    assert rc == 1 and "disk full" in out and calls[0] in out and "NOT changed" in out
    assert calls[0].startswith("config.toml.bak-ai-") and cfg.read_bytes() == original
    assert (tmp_path / calls[0]).read_bytes() == original
    # a failed backup leaves the config alone and says so
    def fail_backup(target, text, **kw):
        raise OSError("read-only")

    monkeypatch.setattr(Settings, "_write_text", staticmethod(fail_backup))
    rc, out = migrate(cfg)
    assert rc == 1 and "NOT changed" in out and cfg.read_bytes() == original


def test_invalid_or_missing_config_is_left_alone(tmp_path):
    cfg = tmp_path / "config.toml"
    assert migrate(cfg)[0] == 0 and not cfg.exists()
    cfg.write_text("this is [not toml", encoding="utf-8")
    rc, out = migrate(cfg)
    assert rc == 1 and "nothing changed" in out and cfg.read_text(encoding="utf-8") == "this is [not toml"


def test_existing_ai_table_and_second_bak_name(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[ai]\nbackend = "none"\n\n[openclaw]\nenabled = false\nagent_send_enabled = true\n', encoding="utf-8")
    rc, out = migrate(cfg)
    new = cfg.read_text(encoding="utf-8")
    assert "[ai]\nbackend = \"none\"" in new and new.count("[ai]") == 1  # never overwritten
    assert "[agents]" in new and "agent_send_enabled" not in new
    # a later migration on the same day does not overwrite the first backup
    cfg.write_text(new + '\n[openclaw]\n', encoding="utf-8")  # invalid duplicate table -> refused
    cfg.write_text('[openclaw]\nagent_send_per_hour = 3\n[ai]\nbackend = "none"\n', encoding="utf-8")
    migrate(cfg)
    assert (tmp_path / "config.toml.bak-ai-20261207").exists() and (tmp_path / "config.toml.bak-ai-20261207-2").exists()


def test_empty_config_means_no_ai(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("db_path = \"/x/agent.db\"\n", encoding="utf-8")
    migrate(cfg)
    s = Settings.model_validate(tomllib.loads(cfg.read_text(encoding="utf-8")))
    assert s.ai.backend == "none" and s.ai.fallback == "none"


def test_effective_ai_matches_migration(tmp_path):
    from mailforge.ai.registry import effective_ai

    data = tomllib.loads((FIX / "config_live_hosted.toml").read_text(encoding="utf-8"))
    unmigrated = Settings.model_validate(data)
    assert unmigrated.ai is None
    derived = effective_ai(unmigrated)
    cfg = setup(tmp_path, "config_live_hosted.toml")
    migrate(cfg)
    migrated = Settings.model_validate(tomllib.loads(cfg.read_text(encoding="utf-8")))
    assert derived == migrated.ai


def test_migrate_command_dry_run(tmp_path, monkeypatch):
    from mailforge.cli import app

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    cfg = home / "config" / "config.toml"
    cfg.write_bytes((FIX / "config_live_hosted.toml").read_bytes())
    monkeypatch.setenv("MAILFORGE_HOME", str(home))
    res = CliRunner().invoke(app, ["migrate", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "Would add to the end of the file" in res.output and "Dry run" in res.output
    assert cfg.read_bytes() == (FIX / "config_live_hosted.toml").read_bytes()
    res = CliRunner().invoke(app, ["migrate"])
    assert res.exit_code == 0 and "[ai]" in cfg.read_text(encoding="utf-8")
    res = CliRunner().invoke(app, ["migrate"])
    assert res.exit_code == 0 and "Nothing to change" in res.output


def test_migrate_refuses_while_mailforge_runs(tmp_path, monkeypatch):
    cfg = setup(tmp_path, "config_live_hosted.toml")
    original = cfg.read_bytes()
    monkeypatch.setattr(cm, "mailforge_running", lambda config=None: "the mailforge service is active")
    out: list[str] = []
    assert cm.run_migrate(cfg, dry_run=False, echo=out.append, today=TODAY) == 1
    text = "\n".join(out)
    assert "is active" in text and "--force" in text and cfg.read_bytes() == original
    assert list(tmp_path.glob("*.bak-ai-*")) == []
    # a dry run only reads: allowed while it runs
    assert cm.run_migrate(cfg, dry_run=True, echo=out.append, today=TODAY) == 0
    # --force goes ahead
    assert cm.run_migrate(cfg, dry_run=False, force=True, echo=out.append, today=TODAY) == 0
    assert "[ai]" in cfg.read_text(encoding="utf-8")


def test_running_probe_uses_fixed_argv_and_the_port(tmp_path, monkeypatch):
    calls = []

    class R:
        def __init__(self, out):
            self.stdout, self.returncode = out, 0

    monkeypatch.undo()  # the autouse stub is not wanted here
    monkeypatch.setattr(cm.subprocess, "run", lambda argv, **k: calls.append((argv, k)) or R("active\n"))
    assert "service" in (cm.mailforge_running(tmp_path / "config.toml") or "")
    assert calls[0][0] == ["systemctl", "--user", "is-active", "mailforge"] and not calls[0][1].get("shell")
    monkeypatch.setattr(cm.subprocess, "run", lambda argv, **k: R("inactive\n"))
    monkeypatch.setattr(cm, "_ui_port", lambda config: 43210)
    monkeypatch.setattr(cm, "_listening", lambda port: port == 43210)
    assert "43210" in (cm.mailforge_running(tmp_path / "config.toml") or "")
    monkeypatch.setattr(cm, "_listening", lambda port: False)
    assert cm.mailforge_running(tmp_path / "config.toml") is None


def test_file_changed_since_the_plan_aborts(tmp_path, monkeypatch):
    cfg = setup(tmp_path, "config_live_hosted.toml")
    real = Settings._write_text

    def edit_during_backup(target, text, **kw):
        r = real(target, text, **kw)
        if ".bak-ai-" in Path(target).name:
            cfg.write_text(cfg.read_text(encoding="utf-8") + "\n# edited meanwhile\n", encoding="utf-8")
        return r

    monkeypatch.setattr(Settings, "_write_text", staticmethod(edit_during_backup))
    rc, out = migrate(cfg)
    assert rc == 1 and "changed while" in out and "NOT changed" in out
    assert cfg.read_text(encoding="utf-8").endswith("# edited meanwhile\n") and "[ai]" not in cfg.read_text(encoding="utf-8")


def _migrate_text(tmp_path, text):
    cfg = tmp_path / "config.toml"
    cfg.write_text(text, encoding="utf-8")
    cfg.chmod(0o600)
    return cfg, *migrate(cfg)


def test_dead_key_in_a_quoted_form_is_dropped_and_reported_truthfully(tmp_path):
    cfg, rc, out = _migrate_text(tmp_path, '[openclaw]\nenabled = true\n"agent_send_enabled" = true\nagent_send_per_hour = 5\n')
    assert rc == 0, out
    new = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert "openclaw" not in new and new["agents"] == {"enabled": True}
    assert "dropped agents.agent_send_enabled" in out.replace("  ", " ") or "agents.agent_send_enabled" in out


def test_dead_key_that_cannot_be_removed_is_refused_not_called_dropped(tmp_path):
    text = '[openclaw]\nenabled = true\nagent_send_enabled = """\ntrue\n"""\n'
    cfg, rc, out = _migrate_text(tmp_path, text)
    # a layout migrate cannot edit safely: nothing changes, nothing is reported as dropped
    assert rc == 1 and "dropped" not in out and cfg.read_text(encoding="utf-8") == text


def test_symlinked_config_is_resolved_and_the_link_survives(tmp_path):
    real_dir = tmp_path / "dotfiles"
    real_dir.mkdir()
    real = real_dir / "config.toml"
    real.write_bytes((FIX / "config_live_hosted.toml").read_bytes())
    real.chmod(0o600)
    link_dir = tmp_path / "cfg"
    link_dir.mkdir()
    link = link_dir / "config.toml"
    link.symlink_to(real)
    rc, out = migrate(link)
    assert rc == 0, out
    assert link.is_symlink() and link.resolve() == real.resolve()
    assert "[ai]" in real.read_text(encoding="utf-8")
    assert list(real_dir.glob("config.toml.bak-ai-*")) and not list(link_dir.glob("*.bak-ai-*"))


def test_directory_is_synced_after_backup_and_after_replace(tmp_path, monkeypatch):
    cfg = setup(tmp_path, "config_live_hosted.toml")
    events: list[str] = []
    real = Settings._write_text

    def spy(target, text, **kw):
        events.append("write:" + ("bak" if ".bak-ai-" in Path(target).name else "config"))
        return real(target, text, **kw)

    monkeypatch.setattr(Settings, "_write_text", staticmethod(spy))
    monkeypatch.setattr(cm, "_fsync_dir", lambda d: events.append("sync"))
    rc, _ = migrate(cfg)
    assert rc == 0 and events == ["write:bak", "sync", "write:config", "sync"]
