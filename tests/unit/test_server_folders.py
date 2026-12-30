"""The Folders page's server side, against the fake IMAP server."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from fakes.imap_fake import FakeImap, make_self_signed, raw_mail
from mailforge.config import IMAPAccount
from mailforge.mail import server_folders as S

USER, PW = "me@example.test", "pw"


@pytest.fixture
def server(tmp_path, monkeypatch):
    from pydantic import SecretStr

    cert, key = make_self_signed(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setattr("mailforge.mail.imap_listener.get_imap_secret", lambda _n: SecretStr(PW))
    with FakeImap({USER: PW}, certfile=cert, keyfile=key) as imap:
        imap.account = IMAPAccount(name="me", host="127.0.0.1", port=imap.port, username=USER,
                                   auth_method="password")
        yield imap


def _mail(n, days, **kw):
    kw.setdefault("subject", f"Mail {n}")
    return raw_mail(sender="Sam <sam@friend.example>", msgid=f"<{n}@x.test>",
                    date=datetime.now(timezone.utc) - timedelta(days=days), **kw)


def test_tree_names_and_counts(server):
    server.add_message("仕事/忘年会", _mail(1, 1))
    server.folders["仕事"] = []
    folders = {f.name: f for f in S.list_folders(server.account)}
    assert [*folders][0] == "INBOX"
    party = folders["仕事/忘年会"]
    assert (party.label, party.depth, party.total, party.unread) == ("忘年会", 1, 1, 1)
    assert folders["Sent"].role == "sent"


def test_pages_newest_first_and_recipients_in_sent(server):
    for n in range(1, 56):  # the oldest arrives last, so UID order is not date order
        server.add_message("Archive", _mail(n, n))
    server.add_message("Sent", _mail("s", 1, to="Kim <kim@friend.example>", attachments=("a.pdf",)))
    first = S.list_mails(server.account, "Archive")
    assert (first.total, len(first.rows), first.rows[0].subject) == (55, 50, "Mail 1")
    assert [r.subject for r in S.list_mails(server.account, "Archive", page=1).rows][-1] == "Mail 55"
    sent = S.list_mails(server.account, "Sent").rows[0]
    assert (sent.who, sent.has_files) == ("Kim", True)
    assert not first.rows[0].has_files


def test_japanese_search(server):
    server.add_message("Archive", _mail(1, 1, subject="忘年会のご案内", body="駅前で開きます"))
    server.add_message("Archive", _mail(2, 2))
    assert [r.uid for r in S.list_mails(server.account, "Archive", query="駅前").rows] == [1]
    assert S.list_mails(server.account, "Archive", query="nothing like it").total == 0


def test_reading_changes_nothing_and_move_goes_to_inbox(server):
    server.add_message("Archive", _mail(1, 1, attachments=("a.pdf",)))
    mail = S.read_mail(server.account, "Archive", 1)
    assert mail.attachments[0].name == "a.pdf" and mail.from_addr == "sam@friend.example"
    assert server.flags_of("Archive", 1) == set()
    assert S.read_mail(server.account, "Archive", 99) is None
    assert S.move_to_inbox(server.account, "Archive", mail)
    assert server.uids("Archive") == [] and len(server.uids("INBOX")) == 1
    assert not S.move_to_inbox(server.account, "Archive", mail)


def test_a_folder_that_is_gone(server):
    assert S.list_mails(server.account, "Nope") is None
    assert S.read_mail(server.account, "Nope", 1) is None
