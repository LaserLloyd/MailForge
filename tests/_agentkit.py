"""Shared fixtures for the agents tests: three mailboxes on two sites, an
agent with a key, and a one-line gate call."""

from __future__ import annotations

import pytest

from mailforge.agents import store as astore
from mailforge.agents.gate import GateError, call
from mailforge.agents.keys import issue_key
from mailforge.agents.limits import LIMITER
from mailforge.config import Settings
from mailforge.db.store import register_sites

USERS = {"sales": ("main", "sales@example.test"), "support": ("main", "help@example.test"),
         "shop": ("shop", "orders@shop.test")}


@pytest.fixture(autouse=True)
def _registry_and_limits():
    register_sites(["main", "shop"])
    LIMITER.reset()
    yield
    LIMITER.reset()
    register_sites(["main", "shop"])


def settings(**extra) -> Settings:
    return Settings(
        imap_accounts=[{"name": n, "site_id": s, "host": "imap.example", "username": u}
                       for n, (s, u) in USERS.items()],
        smtp={"host": "smtp.example", "port": 587, "username": "sales@example.test"},
        agents={"agent_compose_per_day": 50},
        **extra,
    )


def inbound(store, mailbox="sales", *, uid=1, sender="customer@example.test", subject=None,
            status=None, quarantined=0, received="2026-11-02T00:00:00+00:00") -> int:
    site, user = USERS[mailbox]
    account = store.upsert_account(mailbox, "imap", "imap.example", 993, user, site)
    mid = store.insert_message(
        account_id=account, folder="INBOX", uid=uid, message_id=f"<m{mailbox}{uid}@example.test>",
        thread_id=f"t{mailbox}{uid}", from_addr=sender, from_name="Customer",
        to_addrs=user, cc_addrs="", subject=subject or f"Subject {uid}",
        received_at=received, raw_html=b"", sanitized_text="Hello there, please call me back.",
        has_attachments=0, link_count=0, quarantined=quarantined,
    )
    if status:
        store.conn.execute("UPDATE messages SET screening_status=? WHERE id=?", (status, mid))
        store.conn.commit()
    return mid


def agent(store, agent_id="bot", grants=None, folders=None) -> str:
    astore.add_agent(store, agent_id)
    for mailbox, caps in (grants or {}).items():
        astore.grant(store, agent_id, mailbox, caps, known_mailboxes=USERS,
                     folders=(folders or ["Projects"]) if "move_folder" in caps else None)
    key, _ = issue_key(store, agent_id)
    return key


def ok(store, s, key, op, mailbox, payload=None):
    out = call(store, s, key, op, mailbox, payload or {})
    assert out["ok"] is True
    return out


def refused(store, s, key, op, mailbox, payload=None) -> GateError:
    with pytest.raises(GateError) as e:
        call(store, s, key, op, mailbox, payload or {})
    return e.value
