"""Cross-platform application paths.

Single source of truth for where config, data, and the DB live. Uses
``platformdirs`` so the same code resolves correct locations on Linux
(``~/.config`` / ``~/.local/share``) and Windows (``%APPDATA%`` /
``%LOCALAPPDATA%``). The build spec gives Linux-style defaults; we honour
those on Linux and use the OS-native equivalents elsewhere.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from platformdirs import user_config_dir, user_data_dir

APP_NAME = "mailforge"

#: Single env var that relocates BOTH config and data (``<home>/config`` and
#: ``<home>/data``). Used by ``mailforge demo`` to run against a throwaway
#: tree, and handy for testing a second profile without touching the real one.
HOME_ENV = "MAILFORGE_HOME"


def _expand(p: str | os.PathLike[str]) -> Path:
    return Path(os.path.expanduser(os.path.expandvars(str(p)))).resolve()


def app_home() -> Path | None:
    """Explicit application home from ``MAILFORGE_HOME``, if set."""
    value = os.environ.get(HOME_ENV, "").strip()
    return _expand(value) if value else None


def config_dir() -> Path:
    home = app_home()
    d = _expand(home / "config") if home else _expand(user_config_dir(APP_NAME, appauthor=False))
    d.mkdir(parents=True, exist_ok=True)
    return d


def data_dir() -> Path:
    home = app_home()
    d = _expand(home / "data") if home else _expand(user_data_dir(APP_NAME, appauthor=False))
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_file() -> Path:
    return config_dir() / "config.toml"


def default_db_path() -> Path:
    return data_dir() / "agent.db"


def runtime_file(name: str) -> Path:
    """Small runtime state files that play no part in opening a UI session.

    The web UI's secrets and its port file never come from here: use :func:`private_file`.
    """
    if name in PRIVATE_FILES:
        raise ValueError(f"{name} is a private file; use paths.private_file()")
    return data_dir() / name


# --- Owner-session secrets ----------------------------------------------------
#: Files that let their reader open an owner session in the web UI (the launcher
#: key, the PIN/password hash, the cookie-signing secret) and the port file that
#: says where ``mailforge open`` and other launchers send the launcher key (whoever
#: can rewrite it can point them at a listener of their own). They live in
#: ``<data>/private/`` (0700, files 0600) so a deployment can hide that one
#: directory from other local processes (a sandbox, a container mount) while
#: those still read the mail store. A directory is used rather than single files
#: because the launcher key is replaced by rename after every launch, and a
#: replaced file escapes a per-file mount.
PRIVATE_DIR_NAME = "private"
PRIVATE_FILES = ("ui_launcher_key", "ui_pin", "ui_storage_secret", "ui_port")
#: Written once the one-time move from the old layout (the files directly in the
#: data folder) has finished. After that, a file at an old path is never moved in
#: again (it could have been planted by anyone who can write the data folder); it
#: is deleted.
PRIVATE_LAYOUT_MARKER = ".layout"


class PrivateDirError(RuntimeError):
    """The private directory is unsafe or the move into it failed. Never carries a secret."""


def _check_private_dir(d: Path) -> None:
    import stat

    try:
        st = os.lstat(d)
    except OSError as e:
        raise PrivateDirError(f"cannot read {d}: {e.__class__.__name__}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PrivateDirError(f"{d} must be a real directory (not a link or a file)")
    if os.name == "posix":
        if st.st_uid != os.geteuid():
            raise PrivateDirError(f"{d} is owned by another user")
        if stat.S_IMODE(st.st_mode) != 0o700:
            try:
                os.chmod(d, 0o700)
            except OSError as e:
                raise PrivateDirError(f"cannot set {d} to 0700: {e.__class__.__name__}") from None


def _fsync_dir(d: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _migrate_into_private(data: Path, d: Path) -> None:
    """Move the secrets from the old layout once; atomic per file (same filesystem rename)."""
    import stat

    for name in PRIVATE_FILES:
        old, new = data / name, d / name
        try:
            st = os.lstat(old)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode):
            raise PrivateDirError(f"{old} is not a regular file; move or delete it by hand")
        # Before the marker, the file at the old path is the owner's real one: it replaces
        # anything already in private/ (which only someone who could write there put there).
        try:
            os.replace(old, new)
        except FileNotFoundError:  # another process moved it first
            if not new.exists():
                raise PrivateDirError(f"{name} vanished during the move") from None
        if os.name == "posix":
            os.chmod(new, 0o600)
    _fsync_dir(d)
    _fsync_dir(data)
    try:
        fd = os.open(d / PRIVATE_LAYOUT_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("1\n")
        fh.flush()
        os.fsync(fh.fileno())
    _fsync_dir(d)


def private_dir() -> Path:
    """``<data>/private/``: created 0700 on first use, old-layout files moved in once.

    Raises :class:`PrivateDirError` when the directory is unsafe (a link, another
    owner) or a secret cannot be moved or removed from the old location: callers
    must not fall back to the old paths.
    """
    data = data_dir()
    d = data / PRIVATE_DIR_NAME
    try:
        d.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as e:
        raise PrivateDirError(f"cannot create {d}: {e.__class__.__name__}") from None
    _check_private_dir(d)
    try:
        if not (d / PRIVATE_LAYOUT_MARKER).exists():
            _migrate_into_private(data, d)
        else:
            for name in PRIVATE_FILES:  # stray copies at the old paths (an older version, or planted)
                old = data / name
                if os.path.lexists(old):
                    old.unlink()
                    log.warning("removed %s from the old location; the copy in %s is used", name, d)
    except PrivateDirError:
        raise
    except OSError as e:
        raise PrivateDirError(f"moving the UI secrets into {d} failed: {e.__class__.__name__}") from None
    return d


def private_file(name: str) -> Path:
    """Path of one owner-session secret (see :data:`PRIVATE_FILES`)."""
    if name not in PRIVATE_FILES:
        raise ValueError(f"{name} is not a private file")
    return private_dir() / name


def nicegui_storage_dir() -> Path:
    """NiceGUI's per-browser session store. It records which browser is signed in,
    so it sits in the private directory too (its default is ``./.nicegui`` in the
    working directory, often the home folder)."""
    return private_dir() / "nicegui"


def prompt_override_dir() -> Path:
    """User-writable prompt override directory (the 'OpenClaw link' seam).

    OpenClaw (or the user) may drop updated ``<name>.txt`` prompt templates
    here; :func:`mailforge.llm.prompts.load` prefers them over the
    packaged defaults. Absent/empty => packaged defaults are used, so the app
    is fully standalone. Overridable via ``MAILFORGE_PROMPT_DIR``.
    """
    env = os.environ.get("MAILFORGE_PROMPT_DIR")
    if env:
        return _expand(env)
    return config_dir() / "prompts"


# --- Web UI binding (container / reverse-proxy deployments) -------------------
#: By default the UI binds 127.0.0.1 on a random persisted port and answers only
#: ``Host: 127.0.0.1:PORT`` / ``localhost:PORT``. A container cannot be reached
#: that way (the published port is not loopback inside it, and the browser's
#: Host header carries the *published* port), so these three variables relax
#: exactly those three things and nothing else; unset, behaviour is unchanged.
log = logging.getLogger(__name__)
_bad_port_warned: str | None = None

UI_HOST_ENV = "MAILFORGE_UI_HOST"
UI_PORT_ENV = "MAILFORGE_UI_PORT"
UI_ALLOWED_HOSTS_ENV = "MAILFORGE_UI_ALLOWED_HOSTS"


def url_host(host: str) -> str:
    """``host`` as it must appear in a URL: IPv6 literals get ``[brackets]``."""
    h = host.strip()
    if ":" in h and not (h.startswith("[") and h.endswith("]")):
        return f"[{h}]"
    return h


def ui_host() -> str:
    """Interface the UI binds: ``MAILFORGE_UI_HOST`` or ``127.0.0.1``."""
    return os.environ.get(UI_HOST_ENV, "").strip() or "127.0.0.1"


def ui_port_override() -> int | None:
    """Fixed UI port from ``MAILFORGE_UI_PORT`` (None: use the persisted random one)."""
    raw = os.environ.get(UI_PORT_ENV, "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        _warn_bad_port(raw)
        return None
    if 0 < port < 65536:
        return port
    _warn_bad_port(raw)
    return None


def _warn_bad_port(raw: str) -> None:
    global _bad_port_warned
    if _bad_port_warned == raw:
        return
    _bad_port_warned = raw
    log.warning(
        "%s=%r is not a valid port (1-65535); ignoring it and using the persisted random port",
        UI_PORT_ENV,
        raw[:32],
    )


def ui_extra_allowed_hosts() -> set[str]:
    """Extra ``Host`` header values to accept (comma-separated ``host:port``).

    Browsers leave a default port out of ``Host`` and ``Origin`` (a TLS proxy at
    ``https://mail.example.lan`` sends ``Host: mail.example.lan``), so an entry
    written as ``name:443`` or ``name:80`` also accepts the bare ``name``;
    otherwise every request through the proxy would answer 403.
    """
    raw = os.environ.get(UI_ALLOWED_HOSTS_ENV, "")
    hosts = {h.strip().lower() for h in raw.split(",") if h.strip()}
    for h in list(hosts):
        name, sep, port = h.rpartition(":")
        if sep and name and port in ("80", "443") and not name.endswith(":"):
            hosts.add(name)
    return hosts


def desktop_entry_path() -> Path:
    """``~/.local/share/applications/mailforge.desktop`` (XDG app drawer)."""
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(base) / "applications" / "mailforge.desktop"


def icon_path() -> Path:
    """Installed app icon location (hicolor scalable theme)."""
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(base) / "icons" / "hicolor" / "scalable" / "apps" / "mailforge.svg"
