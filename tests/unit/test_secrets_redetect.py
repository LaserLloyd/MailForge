"""A service started before the desktop login caches a keyring backend list
without the Secret Service (keyring's get_all_keyring is @once). A later miss
must re-detect the backend instead of returning None forever (2026-11-20)."""
import keyring
import keyring.core
from keyring.backends import chainer

from mailforge import secrets


def _setup(monkeypatch):
    monkeypatch.setattr(secrets, "_ensure_backend", lambda: None)
    monkeypatch.setattr(secrets, "_last_redetect", float("-inf"))
    secrets._inflight.clear()
    secrets._warned.clear()
    state = {"secret_service": False, "inits": 0}

    def fake_init(limit=None):
        state["inits"] += 1
        state["secret_service"] = True  # the login keyring is up by now

    def fake_get(service, user):
        return "pw" if state["secret_service"] else None

    monkeypatch.setattr(keyring.core, "init_backend", fake_init)
    # the boot-time state: keyring auto-detected a chain (that lacked Secret Service)
    monkeypatch.setattr(keyring.core, "_keyring_backend", chainer.ChainerBackend())
    monkeypatch.setattr(keyring, "get_password", fake_get)
    return state


def test_miss_redetects_backend_and_finds_secret(monkeypatch):
    state = _setup(monkeypatch)
    got = secrets.get_imap_secret("acct")
    assert got is not None and got.get_secret_value() == "pw"
    assert state["inits"] == 1


def test_redetect_is_rate_limited(monkeypatch):
    state = _setup(monkeypatch)
    monkeypatch.setattr(keyring, "get_password", lambda s, u: None)  # secret truly absent
    assert secrets.get_imap_secret("acct") is None
    assert secrets.get_imap_secret("acct") is None
    assert state["inits"] == 1  # second miss inside REDETECT_MIN_S does not re-probe


def test_explicitly_set_backend_is_left_alone(monkeypatch):
    state = _setup(monkeypatch)

    class Custom(keyring.backend.KeyringBackend):
        priority = 1

        def get_password(self, s, u):
            return None

        def set_password(self, s, u, p):
            pass

        def delete_password(self, s, u):
            pass

    custom = Custom()
    monkeypatch.setattr(keyring.core, "_keyring_backend", custom)
    assert secrets.get_imap_secret("acct") is None
    assert state["inits"] == 0
    assert keyring.get_keyring() is custom
