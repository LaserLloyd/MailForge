"""The data directory holds every mail, key hash and session secret: it must be
private to the user who runs MailForge.

:func:`ensure_private_data_dir` checks ``<data>`` is a real directory owned by
this user with mode 0700, and that the files directly inside it are 0600 and
directories 0700. Wider permissions on our own files are narrowed (one warning
line each); a link, another owner, or a mode that cannot be narrowed refuses
to run (:class:`DataDirError`). Another local user then cannot read the store
or call the agent API with a copied key hash.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

log = logging.getLogger(__name__)


class DataDirError(RuntimeError):
    """The data directory is not private and could not be made private."""


def _narrow(path: Path, st: os.stat_result, want: int, uid: int) -> None:
    if st.st_uid != uid:
        raise DataDirError(f"{path} belongs to another user; refusing to run")
    if stat.S_IMODE(st.st_mode) & 0o077:
        try:
            os.chmod(path, want, follow_symlinks=False)
        except (OSError, NotImplementedError) as e:
            raise DataDirError(f"{path} is readable by others and cannot be narrowed: "
                               f"{e.__class__.__name__}") from None
        log.warning("narrowed permissions of %s to %o", path, want)


def ensure_private_data_dir(path: Path | None = None) -> Path:
    if os.name != "posix":  # pragma: no cover - other systems use their own ACLs
        return Path(path) if path else Path()
    if path is None:
        from ..paths import data_dir

        path = data_dir()
    path = Path(path)
    uid = os.getuid()
    try:
        st = os.lstat(path)
    except OSError as e:
        raise DataDirError(f"cannot inspect {path}: {e.__class__.__name__}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise DataDirError(f"{path} is not a plain directory; refusing to run")
    _narrow(path, st, 0o700, uid)
    with os.scandir(path) as entries:
        for entry in entries:
            st = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                continue  # never follow or change a link's target
            if stat.S_ISDIR(st.st_mode):
                _narrow(Path(entry.path), st, 0o700, uid)
            elif stat.S_ISREG(st.st_mode):
                _narrow(Path(entry.path), st, 0o600, uid)
    return path


def ensure_db_folder_private(folder: Path) -> Path:
    """The folder holding the database must be private. MailForge's own data
    folder is narrowed as before; ANY OTHER folder (a ``db_path`` pointing at a
    home folder, say) is only checked, never chmodded: a mode wider than 0700,
    a link or another owner refuses to run with a clear message."""
    from ..paths import data_dir

    folder = Path(folder)
    if os.name != "posix":  # pragma: no cover
        return folder
    try:
        if folder.resolve() == data_dir().resolve():
            return ensure_private_data_dir(folder)
    except OSError:
        pass
    try:
        st = os.lstat(folder)
    except OSError as e:
        raise DataDirError(f"cannot inspect {folder}: {e.__class__.__name__}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise DataDirError(f"{folder} is not a plain directory; refusing to run")
    if st.st_uid != os.getuid():
        raise DataDirError(f"{folder} belongs to another user; refusing to run")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise DataDirError(
            f"the database folder {folder} is not MailForge's data folder and is readable by "
            "others; MailForge will not change its permissions. Move the database into the "
            "data folder or make that folder private (chmod 700) yourself")
    return folder
