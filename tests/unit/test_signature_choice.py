"""Several signatures per mailbox: which one a mail starts with, and swapping them."""

from __future__ import annotations

import pytest

from mailforge import signatures as S
from mailforge.config import IMAPAccount, Settings, Signature


def _account(name: str, **kw) -> IMAPAccount:
    return IMAPAccount(name=name, host="h", username=f"{name}@example.test", **kw)


@pytest.fixture()
def settings():
    return Settings(imap_accounts=[
        _account("work", signature="Jo\nExample Ltd", signature_reply="Short",
                 signatures=[Signature(name="Short", text="Jo"), Signature(name="Japanese", text="ジョー"),
                             Signature(name="Empty")]),
        _account("home", signature="Jo at home", signatures=[Signature(name="Japanese", text="ジョー(自宅)")]),
        _account("bare"),
    ])


def test_new_mail_and_replies_have_their_own_default(settings):
    assert list(S.choices(settings, "work")) == ["Standard", "Short", "Japanese"]
    assert S.signature_for(settings, "work@example.test") == "Jo\nExample Ltd"
    assert S.signature_for(settings, "work", reply=True) == "Jo"
    assert S.signature_for(settings, "home", reply=True) == "Jo at home"  # not set: the same as new mail
    settings.imap_accounts[0].signature_reply = S.NONE
    assert S.signature_for(settings, "work", reply=True) == ""
    settings.imap_accounts[0].signature_reply = "Gone"  # a name that was removed: the usual one
    assert S.signature_for(settings, "work", reply=True) == "Jo\nExample Ltd"
    assert S.default_name(settings, "bare") == S.NONE


@pytest.mark.parametrize("text", ["", "Hello", "Hello Jo", "Hi\n\nOn Monday, Bob wrote:\n> x\n\n-- \nBob"])
def test_every_choice_can_be_taken_back_and_no_word_is_lost(settings, text):
    body = text
    for name in ("Standard", "Short", "Japanese", "Standard", S.NONE):
        body = S.choose(settings, "work", body, name)
        assert S.chosen(settings, "work", body) == name
        assert S.chosen(settings, "work", body.strip()) == name  # as a saved draft holds it
    assert body == text


def test_a_signature_edited_by_hand_is_the_owners_text(settings):
    edited = S.choose(settings, "work", "Hello", "Standard") + ", Osaka"
    assert S.chosen(settings, "work", edited) == S.NONE
    assert S.choose(settings, "work", edited, "Short").startswith(edited)


def test_another_mailbox_keeps_the_kind_of_signature(settings):
    def moved(name: str, **kw) -> str:
        return S.change_mailbox(settings, "work", "home", S.choose(settings, "work", "Hello", name), **kw)

    assert moved("Standard") == "Hello\n\n-- \nJo at home"
    assert moved("Japanese") == "Hello\n\n-- \nジョー(自宅)"
    assert moved("Short", reply=True) == "Hello\n\n-- \nJo at home"
    assert moved(S.NONE) == "Hello"
    assert S.change_mailbox(settings, "home", "bare", "Hello\n\n-- \nJo at home") == "Hello"


def test_a_rewritten_text_is_signed_like_the_one_it_replaces(settings):
    def like(old: str) -> str:
        return S.sign_like(settings, "work", old, "New text")

    assert like("Old\n\n-- \nJo") == "New text\n\n-- \nJo"
    assert like("Old\n\n-- \nJo\nExample Ltd, Osaka") == "New text\n\n-- \nJo\nExample Ltd, Osaka"  # by hand
    assert like("Old") == "New text"
    assert like("Old\n\nBob wrote:\n> hi\n> \n-- \n> Bob") == "New text"  # not a signature of ours


def test_a_text_that_ends_like_the_signature_is_signed_all_the_same(settings):
    body = S.choose(settings, "work", "I am Jo at home", "Standard")
    assert S.change_mailbox(settings, "work", "home", body) == "I am Jo at home\n\n-- \nJo at home"


def test_signatures_survive_the_config_file(settings, tmp_path):
    import tomllib

    saved = tomllib.loads(settings.save(tmp_path / "c.toml").read_text(encoding="utf-8"))
    again = IMAPAccount(**saved["imap_accounts"][0])
    assert [s.name for s in again.signatures] == ["Short", "Japanese", "Empty"]
    assert (again.signature_new, again.signature_reply) == ("", "Short")
