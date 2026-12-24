"""Every credential MailForge needs, by name and status; never a value.

One list for Settings > Passwords and keys and ``mailforge keys``. A credential lives in one of two places:

* the system keyring (mailbox passwords and the model keys: hosted, platform, local server):
  set, replaced, tested and removed here;
* an environment variable of the service (a key another program manages; it wins over the
  keyring): shown, tested, but changed where that variable is set.

Agent keys are the other way round (MailForge issues them and stores only a hash), so they are
listed with their state and managed under Settings > Agents.

Statuses: ``present``, ``missing``, ``refused`` (the server said no, and nothing newer worked),
``locked`` (the password store does not answer), ``off`` (not needed as things are set up).
Nothing in this module returns, logs or formats a secret.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)

STATUS_WORDS = {"present": "Saved", "missing": "Missing", "refused": "Refused",
                "locked": "Store locked", "off": "Not needed"}


class KeyProblem(ValueError):
    """A key could not be set, tested or removed. The message is safe to show. ``refused``:
    the server looked at the key and said no (as opposed to not being reachable);
    ``untestable``: this kind of key can only be tried by using it."""

    def __init__(self, message: str, *, refused: bool = False, untestable: bool = False) -> None:
        super().__init__(message)
        self.refused, self.untestable = refused, untestable


@dataclass(frozen=True)
class KeyRow:
    id: str  # imap:<account> | smtp:<username> | model:hosted | model:platform | model:local | agent:<id>
    name: str
    used_for: str
    status: str
    where: str
    last_ok: str = ""
    last_refused: str = ""
    editable: bool = True
    testable: bool = True
    note: str = ""


# --------------------------------------------------------------------------- outcomes
def note(store: Any, key_id: str, ok: bool) -> None:
    """Remember when a key last worked or was refused (a date, nothing else)."""
    try:
        store.set_triage_meta(f"key:{key_id}:{'ok' if ok else 'refused'}",
                              datetime.now(timezone.utc).isoformat(timespec="seconds"))
    except Exception:  # noqa: BLE001 - a status note must never break mail
        log.debug("could not record the key outcome", exc_info=True)


def _outcome(store: Any, key_id: str) -> tuple[str, str]:
    try:
        return (store.triage_meta(f"key:{key_id}:ok") or "", store.triage_meta(f"key:{key_id}:refused") or "")
    except Exception:  # noqa: BLE001
        return "", ""


def forget(store: Any, key_id: str) -> None:
    for what in ("ok", "refused"):
        store.conn.execute("DELETE FROM triage_meta WHERE key=?", (f"key:{key_id}:{what}",))
    store.conn.commit()


def _stored(kind: str, account: str) -> str:
    """``present``, ``missing`` or ``locked`` for a keyring entry (never waits long)."""
    from .secrets import credential_state

    return credential_state(kind, account)


# --------------------------------------------------------------------------- the list
def _row(store: Any, key_id: str, status: str, **kw: Any) -> KeyRow:
    ok, refused = _outcome(store, key_id)
    if status == "present" and refused and refused > ok:
        status = "refused"
    return KeyRow(id=key_id, status=status, last_ok=ok, last_refused=refused, **kw)


def inventory(store: Any, settings: Any) -> list[KeyRow]:
    """Every key, in the order a person would look for it. Keyring reads are bounded."""
    rows: list[KeyRow] = []
    seen: set[str] = set()
    for a in getattr(settings, "imap_accounts", None) or []:
        rows.append(_row(store, f"imap:{a.name}", _stored("imap", a.name), name=f"{a.username}: incoming mail",
                         used_for=f"Collecting mail from {a.host}", where="System keyring"))
        if a.username not in seen:
            seen.add(a.username)
            rows.append(_row(store, f"smtp:{a.username}", _stored("smtp", a.username),
                             name=f"{a.username}: outgoing mail",
                             used_for="Sending what you approved", where="System keyring"))
    smtp = getattr(settings, "smtp", None)
    if smtp is not None and smtp.username and smtp.username not in seen:
        rows.append(_row(store, f"smtp:{smtp.username}", _stored("smtp", smtp.username),
                         name=f"{smtp.username}: outgoing mail", used_for=f"Sending through {smtp.host}",
                         where="System keyring"))
    rows += _model_rows(store, settings)
    rows += _agent_rows(store)
    return rows


def _env_set(name: str) -> bool:
    return bool(name and (os.environ.get(name) or "").strip())


def _model_rows(store: Any, settings: Any) -> list[KeyRow]:
    from .ai.registry import effective_ai

    ai = effective_ai(settings)
    out: list[KeyRow] = []
    for level, env, label in (("hosted", ai.hosted.key_env, "Hosted model service"),
                              ("platform", ai.platform.key_env, "Agent platform")):
        chosen = ai.backend == level
        by_env = _env_set(env)
        status = "present" if by_env else _stored("llm", "api" if level == "hosted" else "platform")
        if status == "missing" and not chosen:
            continue  # neither used nor saved: not worth a line
        out.append(_row(
            store, f"model:{level}", status, name=label,
            used_for="The AI level in use" if chosen else "Not in use: the AI level is " + ai.backend,
            where=f"Environment variable {env}" if by_env else "System keyring", editable=not by_env,
            note="Change it where the service's environment is set." if by_env else ""))
    from .llm.bridge import SHARED_API_KEY_ENV

    env = ai.local.key_env or "MAILFORGE_LLM_API_KEY"
    names = [n for n in (env, SHARED_API_KEY_ENV) if _env_set(n)]
    status = "present" if names else _stored("llm", "local")
    if status == "present" or ai.backend == "local" or ai.fallback == "local":
        out.append(_row(
            store, "model:local", "off" if status == "missing" else status, name="Local model server",
            used_for="Your own server, if it asks for a key",
            where=f"Environment variable {names[0]}" if names else "System keyring", editable=not names,
            note="Change it where the service's environment is set, then restart MailForge." if names
            else "No key is set. That is fine for a server that does not ask for one." if status == "missing"
            else ""))
    return out


def _agent_rows(store: Any) -> list[KeyRow]:
    try:
        from .agents import store as astore
        from .agents.keys import key_state, key_working, list_keys

        agents = astore.list_agents(store)
    except Exception:  # noqa: BLE001 - agents are optional
        log.debug("agent keys not listed", exc_info=True)
        return []
    out = []
    for a in agents:
        keys = list_keys(store, a["id"])
        live = [k for k in keys if key_working(k)]
        last = max((str(k.get("last_used_at") or "") for k in keys), default="")
        state = "present" if live else "missing"
        why = "" if live or not keys else f"The last key is {key_state(keys[-1]).replace('_', ' ')}."
        out.append(KeyRow(id=f"agent:{a['id']}", name=f"Agent {a['display_name'] or a['id']}",
                          used_for="Reading mail through the agent API", status=state,
                          where="Issued here, stored as a hash", last_ok=last, editable=False,
                          testable=False, note=why))
    return out


# --------------------------------------------------------------------------- change and test
def _find(settings: Any, key_id: str) -> tuple[str, Any]:
    kind, _sep, name = str(key_id).partition(":")
    accounts = getattr(settings, "imap_accounts", None) or []
    if kind == "imap":
        acct = next((a for a in accounts if a.name == name), None)
        if acct is not None:
            return kind, acct
    elif kind == "smtp":
        acct = next((a for a in accounts if a.username == name), None)
        smtp = getattr(settings, "smtp", None)
        if acct is not None or (smtp is not None and smtp.username == name):
            return kind, acct if acct is not None else smtp
    elif kind == "model" and name in {"hosted", "platform", "local"}:
        return kind, name
    raise KeyProblem(f"there is no key called {key_id}")


def check(settings: Any, key_id: str, value: str | None = None) -> None:
    """Try the key against its own server; raises :class:`KeyProblem` with the reason. ``value``
    None = the saved one. No mail is sent and no mail text leaves. Blocking."""
    from . import secrets as S
    from .accounts import AccountError, test_imap_login, test_smtp_login

    kind, target = _find(settings, key_id)
    if kind == "model":
        _check_model(settings, target, value)
        return
    account = target.name if kind == "imap" else target.username
    if value is None:
        got = S.get_secret(kind, account)
        if got is None:
            raise KeyProblem("the password store is locked" if S.store_locked(kind, account)
                            else "nothing is saved yet")
        value = got.get_secret_value()
    try:
        if kind == "imap":
            test_imap_login(target.host, target.port, target.username, value, target.auth_method)
        else:
            host, port, tls = _smtp_of(settings, target)
            if getattr(target, "auth_method", "password") == "xoauth2":
                raise KeyProblem("an OAuth2 token for outgoing mail can only be tried by sending", untestable=True)
            test_smtp_login(host, port, target.username, value, tls)
    except AccountError as e:
        from .mail.problems import explain

        raise KeyProblem(str(e), refused=explain(str(e)).kind == "refused") from None


def _smtp_of(settings: Any, target: Any) -> tuple[str, int, bool]:
    if hasattr(target, "smtp_host"):  # a mailbox: its own server, else the shared one
        eff = settings.smtp_for_account(target)
    else:
        eff = target
    if eff is None:
        raise KeyProblem("no outgoing server is set up")
    return eff.host, int(eff.port), bool(eff.starttls)


def _check_model(settings: Any, level: str, value: str | None) -> None:
    """Is the key accepted? Asks for the model list with it. Some services answer that list for
    any key, so a list that also answers a made-up key proves nothing: a hosted service then gets
    one made-up request of a single word (no mail text), and a local server is said to be
    unconfirmed. Raises :class:`KeyProblem` unless the key was really accepted."""
    import secrets as pysecrets

    from .ai.registry import default_key_for, effective_ai, hosted_preset

    ai = effective_ai(settings)
    anthropic = level == "hosted" and ai.hosted.kind == "anthropic"
    key = value if value is not None else default_key_for(level, ai)
    if level == "local":
        url, model = ai.local.base_url, ai.local.model
    elif level == "hosted":
        url, model = hosted_preset(ai)
    else:
        url, model = ai.platform.base_url, ai.platform.model
    if not url and level != "local":
        raise KeyProblem("choose the service under Settings, AI first")
    if not key and level != "local":
        raise KeyProblem("nothing is saved yet")
    if not key.isascii() or not key.isprintable():
        raise KeyProblem("that is not a key: it holds a character no key has (a pasted quote mark?)")
    url = url.rstrip("/")
    if not url.endswith("/v1") and (level == "local" or anthropic):
        url += "/v1"

    def headers(k: str) -> dict[str, str]:
        if anthropic:
            return {"x-api-key": k, "anthropic-version": "2023-06-01"}
        return {"Authorization": f"Bearer {k}"} if k else {}

    r = _ask("GET", f"{url}/models", headers(key))
    if r.status_code in (401, 403):
        raise KeyProblem(f"the server refused the key (HTTP {r.status_code})", refused=True)
    if r.status_code == 404 and level == "local":
        raise KeyProblem("the server has no model list at that address, so the key could not be confirmed; check "
                         "the address under Settings, AI", untestable=True)
    if r.status_code not in (200, 404):
        raise KeyProblem(f"the server answered HTTP {r.status_code}; the key was neither accepted nor refused")
    if not key:
        return  # a local server that asks for none
    if r.status_code == 200:
        wrong = _ask("GET", f"{url}/models", headers("not-a-key-" + pysecrets.token_hex(12)))
        if wrong.status_code in (401, 403):
            return  # the list is only for real keys, and this one got it
    if level == "local":
        raise KeyProblem("the server answers without checking the key, so it could not be confirmed", untestable=True)
    _made_up_request(url, headers(key), model, anthropic)


def _ask(method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None = None) -> Any:
    import httpx

    try:
        return httpx.request(method, url, headers=headers, json=body, timeout=20, follow_redirects=False)
    except httpx.HTTPError as e:
        raise KeyProblem(f"the server could not be reached ({type(e).__name__})") from None


def _made_up_request(url: str, headers: dict[str, str], model: str, anthropic: bool) -> None:
    """One word to the chosen model, one token back: the only proof some services give."""
    if not model:
        raise KeyProblem("choose the model under Settings, AI first: the key could not be confirmed", untestable=True)
    r = _ask("POST", f"{url}/{'messages' if anthropic else 'chat/completions'}", headers,
             {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "Hello"}]})
    try:
        data = r.json()
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    own = data.get("base_resp") if isinstance(data.get("base_resp"), dict) else {}  # "no" inside an HTTP 200
    if r.status_code in (401, 403) or own.get("status_code") in (1004, 2049):
        raise KeyProblem("the server refused the key", refused=True)
    if r.status_code != 200 or not (data.get("choices") or data.get("content")):
        raise KeyProblem(f"the server did not answer a test request (HTTP {r.status_code}), so the key could not "
                         "be confirmed", untestable=True)


def write_value(settings: Any, key_id: str, value: str | None) -> None:
    """Put ``value`` into the system keyring (None = delete it). Blocking while the store is
    locked: the UI calls it in a thread. Touches no database."""
    from . import secrets as S

    kind, target = _find(settings, key_id)
    skind, account = {"imap": ("imap", getattr(target, "name", "")),
                      "smtp": ("smtp", getattr(target, "username", "")),
                      "model": ("llm", "api" if target == "hosted" else str(target))}[kind]
    try:
        if value is None:
            S.delete_secret(skind, account)
        else:
            S.set_secret(skind, account, value)
    except Exception as e:  # noqa: BLE001 - keyring backends raise many types
        raise KeyProblem(f"the system keyring did not accept it ({type(e).__name__})") from None


def editable(store: Any, settings: Any, key_id: str) -> None:
    """Raise when this key is not ours to change (it comes from the environment)."""
    kind, target = _find(settings, key_id)
    if kind == "model":
        row = next((r for r in _model_rows(store, settings) if r.id == key_id), None)
        if row is not None and not row.editable:
            raise KeyProblem("this key comes from the service's environment; change it there")


def record_change(store: Any, settings: Any, key_id: str, *, worked: bool, removed: bool = False) -> None:
    forget(store, key_id)
    if worked:
        note(store, key_id, True)
    _audit(store, "key_removed" if removed else "key_replaced", key_id)
    kind, target = _find(settings, key_id)
    if kind == "imap" and not removed:
        from .mail.sync_state import registry

        registry.request_refresh(target.name)  # a listener waiting out a failure tries again now


def replace(store: Any, settings: Any, key_id: str, value: str, *, test: bool = True) -> str:
    """Save a new value (into the system keyring only), after it worked. Returns what happened.
    With ``test`` a value the server refuses, or that could not be tried, is not saved."""
    value = str(value or "").strip()
    if not value:
        raise KeyProblem("enter the new value")
    editable(store, settings, key_id)
    if test:
        try:
            check(settings, key_id, value)
        except KeyProblem as e:
            if not e.untestable:
                raise KeyProblem(f"Not saved: {e}", refused=e.refused) from None
            test = False
    try:
        write_value(settings, key_id, value)
    except KeyProblem as e:
        raise KeyProblem(f"Not saved: {e}") from None
    record_change(store, settings, key_id, worked=test)
    return "Saved. It works." if test else "Saved, not tested."


def remove(store: Any, settings: Any, key_id: str) -> None:
    """Forget the saved value. The mailbox or service stays set up and says the key is missing."""
    editable(store, settings, key_id)
    write_value(settings, key_id, None)
    record_change(store, settings, key_id, worked=False, removed=True)


def test_saved(store: Any, settings: Any, key_id: str) -> None:
    """:func:`check` on the saved value, with the outcome remembered."""
    try:
        check(settings, key_id)
    except KeyProblem as e:
        if e.refused:
            note(store, key_id, False)
        raise
    note(store, key_id, True)


def _audit(store: Any, action: str, key_id: str) -> None:
    try:
        from .audit.log import AuditLog

        AuditLog(store).record(actor="user", event="approval", subject_table="keys", subject_id=None,
                               detail={"action": action, "key": key_id})
    except Exception:  # noqa: BLE001
        log.exception("audit append failed for a key change")
