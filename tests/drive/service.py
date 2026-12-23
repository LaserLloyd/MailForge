"""The real service against ``outside.py``, in a home of its own.

    python tests/drive/service.py HOME UI_PORT

The first start writes the settings (one mailbox, a local model); later starts keep them, as after
a reboot. The password store is a file: while ``HOME/trouble/keyring`` says ``locked`` every call
hangs, as a desktop keyring does until somebody signs in.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()


def main(home: Path, port: int) -> None:
    out = json.loads((home / "outside.json").read_text(encoding="utf-8"))
    os.environ.update(MAILFORGE_HOME=str(home / "mf"), SSL_CERT_FILE=out["cert"], MAILFORGE_UI_PORT=str(port))
    sys.path[:0] = [str(HERE.parents[2] / "src"), str(HERE.parents[1])]
    import keyring
    import keyring.backend

    ring = home / "keyring.json"

    class Store(keyring.backend.KeyringBackend):
        priority = 1

        def _all(self) -> dict:
            while True:
                try:
                    if (home / "trouble/keyring").read_text(encoding="utf-8").strip() != "locked":
                        break
                except OSError:
                    break
                time.sleep(0.2)
            return json.loads(ring.read_text(encoding="utf-8")) if ring.exists() else {}

        def get_password(self, service, username):
            return self._all().get(f"{service}|{username}")

        def set_password(self, service, username, password):
            ring.write_text(json.dumps(self._all() | {f"{service}|{username}": password}), encoding="utf-8")

        def delete_password(self, service, username):
            left = self._all()
            left.pop(f"{service}|{username}", None)
            ring.write_text(json.dumps(left), encoding="utf-8")

    keyring.set_keyring(Store())
    from mailforge import accounts
    from mailforge import secrets as S
    from mailforge.config import AiSettings, load_settings

    S._fallback_configured = True
    settings = load_settings()
    if not settings.imap_accounts:
        accounts.add_account(settings, name="demo", username="me@example.test", site_id=next(iter(settings.sites)),
                             imap_host="127.0.0.1", imap_port=out["imap"], imap_secret=out["word"],
                             auth_method="password", smtp_host="127.0.0.1", smtp_port=out["smtp"], smtp_starttls=False)
        settings.ai = AiSettings(backend="local", local={"base_url": f"http://127.0.0.1:{out['model']}/v1",
                                                         "model": "drive-model"})
    for a in settings.imap_accounts:  # the outside may have come back on other ports
        a.port, a.smtp_port = out["imap"], out["smtp"]
    settings.ai.local.base_url = f"http://127.0.0.1:{out['model']}/v1"
    settings.save()
    from mailforge.runtime import run_serve

    run_serve(start_ui=True, ui_port=port)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), int(sys.argv[2]))
