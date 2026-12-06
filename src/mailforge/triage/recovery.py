"""Find deleted money mail (receipts, payments, invoices, tax) and bring it back.

Two places can hold it:

1. **The provider's Trash** of each mailbox (mail deleted on a phone, and mail
   MailForge's own retention sweep moved there). Scanned read-only by
   :func:`mailforge.mail.folders.scan_trash`.
2. **MailForge's own Trash**: deleted here and still inside the holding period
   (the provider copy is still in the INBOX until the sweep).

Rule-level confident finds are restored by :func:`mailforge.mail.folders.restore_from_trash` (Receipt ->
Receipts folder, Payment -> Payments, Invoice/Tax -> Inbox); uncertain ones
are listed under "Found in Trash" for a one-tap Restore / Leave. Every server
move is logged to a JSONL file and can be reversed (``undo_restore``).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..mail import folders as F
from .tags import CONFIDENT, MONEY_TAGS

LOCAL_FILE_ROLE = {"receipt": "receipts", "payment": "payments"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_ingester(store: Any, settings: Any, account: Any) -> Callable[[Any, Any, str], int | None]:
    """Store one fetched message the way the listener does (screening,
    quarantine, attachments, tags), without drafting. Mail stored from the
    provider's Trash is marked "found in Trash": it is listed only in that
    review view, and deleting it here never reaches the server again."""
    from ..mail.imap_listener import IMAPListener
    from ..mail.sync_state import SyncRegistry
    from ..runtime import _brand_terms, _site_terms

    listener = IMAPListener(
        account,
        store,
        lambda _pk: None,
        security=settings.security,
        screening_mode=settings.site_screening_mode(account.site_id),
        site_terms=_site_terms(settings, account.site_id),
        brand_terms=_brand_terms(settings, account.site_id),
        category_rules=settings.category_rules,
        sync=SyncRegistry(),
    )
    account_id = listener._account_id

    def ingest(_mailbox: Any, msg: Any, folder: str) -> int | None:
        listener._ingest_one(msg, folder, notify=False)
        pk = store.message_pk_for_uid(account_id, folder, int(msg.uid))
        if pk is None:
            return None
        trash_like = folder.lower().split(".")[-1].split("/")[-1] in {
            "trash", "deleted items", "deleted messages"}
        if trash_like:
            store.conn.execute(
                "UPDATE messages SET found_in_trash=1, server_deleted_at=COALESCE(server_deleted_at,?), "
                "triage_state='later' WHERE id=?",
                (_now(), pk),
            )
        else:
            store.conn.execute(
                "UPDATE messages SET archived=1, triage_state='done', state_at=? WHERE id=?",
                (_now(), pk),
            )
        store.conn.commit()
        return pk

    return ingest


def local_trash_candidates(store: Any) -> list[dict[str, Any]]:
    """Money-tagged mail in MailForge's own Trash that still has its content
    (tags an agent added do not count: an agent cannot pull mail out of Trash by tagging it, and may restore only mail it trashed itself)."""
    rows = store.conn.execute(
        "SELECT m.id, a.name AS account, m.received_at, m.from_addr, m.subject, m.trashed_at, "
        "t.tag, t.confidence, t.source FROM messages m JOIN accounts a ON a.id=m.account_id "
        "JOIN message_tags t ON t.message_id=m.id WHERE m.trashed=1 AND m.purged_at IS NULL "
        "AND m.found_in_trash=0 AND t.removed=0 AND t.source NOT LIKE 'agent:%' "
        "AND t.tag IN ('receipt','payment','invoice','tax','statement') ORDER BY m.id"
    ).fetchall()
    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        d = out.setdefault(int(r["id"]), {
            "id": int(r["id"]), "account": r["account"], "date": r["received_at"],
            "from_domain": str(r["from_addr"] or "").rsplit("@", 1)[-1].lower(),
            "subject30": " ".join(str(r["subject"] or "").split())[:30],
            "trashed_at": r["trashed_at"], "tags": {},
        })
        d["tags"][str(r["tag"])] = float(r["confidence"])
    return list(out.values())


def gone_from_provider(store: Any, reports: list[F.TrashReport]) -> dict[str, dict[str, Any]]:
    """Per mailbox: mail MailForge shredded and moved to the provider's Trash
    that is no longer there (the provider purged it). Only subject and sender
    survive locally, so "looks like money mail" is judged from those alone."""
    from ..mail.server_delete import _norm_msgid
    from .tags import tag_message

    out: dict[str, dict[str, Any]] = {}
    for r in reports:
        if r.error:
            continue
        rows = store.conn.execute(
            "SELECT m.message_id, m.received_at, m.server_deleted_at, m.subject, m.from_addr "
            "FROM messages m JOIN accounts a ON a.id=m.account_id WHERE a.name=? "
            "AND m.purged_at IS NOT NULL AND m.server_deleted_at IS NOT NULL AND m.found_in_trash=0",
            (r.account,),
        ).fetchall()
        gone = [x for x in rows if _norm_msgid(x["message_id"]) not in r.message_ids]
        still = len(rows) - len(gone)
        money = [x for x in gone if tag_message(subject=x["subject"] or "", text="",
                                                from_addr=x["from_addr"] or "").hits.keys()
                 & MONEY_TAGS]
        dates = sorted(str(x["received_at"] or "")[:10] for x in gone if x["received_at"])
        moved = sorted(str(x["server_deleted_at"] or "")[:10] for x in gone)
        out[r.account] = {
            "shredded_here_and_sent_to_trash": len(rows),
            "still_in_provider_trash": still,
            "gone": len(gone),
            "gone_received_from": dates[0] if dates else "",
            "gone_received_to": dates[-1] if dates else "",
            "gone_trashed_from": moved[0] if moved else "",
            "gone_trashed_to": moved[-1] if moved else "",
            "gone_money_by_subject": len(money),
        }
    return out


def classify_local(c: dict[str, Any]) -> str:
    for tag in ("receipt", "payment", "invoice", "tax"):
        if c["tags"].get(tag, 0.0) >= CONFIDENT:
            return tag
    return ""


def restore_local(store: Any, candidates: list[dict[str, Any]], *, log_path: Path,
                  delay_s: float = 0.0) -> dict[str, int]:
    """Bring confident local-Trash finds back: out of Trash, and Receipt/Payment
    mail filed into its folder (queued server move). Logged per message."""
    stats = {"restored": 0, "filed": 0, "review": 0}
    for c in candidates:
        tag = classify_local(c)
        if not tag:
            stats["review"] += 1
            continue
        store.set_messages_trashed([c["id"]], False)
        role = LOCAL_FILE_ROLE.get(tag)
        move_id = None
        if role:
            move_id = F.file_message(store, c["id"], role, delay_s=delay_s)
            stats["filed"] += 1
        stats["restored"] += 1
        F._log_line(log_path, {
            "at": _now(), "kind": "local", "account": c["account"], "message": c["id"],
            "date": c["date"], "tag": tag, "from_domain": c["from_domain"],
            "was_trashed_at": c["trashed_at"], "queued_move": move_id, "to_role": role or "inbox",
        })
    return stats


def undo_local(store: Any, log_path: Path) -> int:
    """Put local restores back in MailForge's Trash (with their old clock) and
    cancel moves not yet run. Moves already run are reversed with
    ``trash-restore-undo``'s server half (see the NOTES)."""
    n = 0
    for line in Path(log_path).read_text(encoding="utf-8").splitlines():
        rec = json.loads(line) if line.strip() else {}
        if rec.get("kind") != "local" or rec.get("undo"):
            continue
        store.conn.execute(
            "UPDATE server_moves SET status='cancelled' WHERE id=? AND status='pending'",
            (rec.get("queued_move"),),
        )
        store.conn.execute(
            "UPDATE messages SET trashed=1, archived=0, trashed_at=?, triage_state='done' WHERE id=?",
            (rec.get("was_trashed_at") or _now(), int(rec["message"])),
        )
        n += 1
    store.conn.commit()
    return n


def summarize(report: F.TrashReport) -> dict[str, Any]:
    by_tag: dict[str, int] = {}
    confident = 0
    dates = []
    for f in report.finds:
        by_tag[f.best()] = by_tag.get(f.best(), 0) + 1
        if f.confident_restore_tag(CONFIDENT):
            confident += 1
        if f.date:
            dates.append(f.date)
    return {
        "account": report.account,
        "trash_folder": report.folder,
        "trash_total": report.total,
        "trash_oldest": report.oldest[:10],
        "trash_newest": report.newest[:10],
        "junk_folder": report.junk_folder,
        "junk_total": report.junk_total,
        "money_finds": len(report.finds),
        "by_tag": by_tag,
        "confident": confident,
        "uncertain": len(report.finds) - confident,
        "finds_from": min(dates)[:10] if dates else "",
        "finds_to": max(dates)[:10] if dates else "",
        "in_store": {k: sum(1 for f in report.finds if f.in_store == k)
                     for k in ("", "live", "local-trash", "purged")},
        "error": report.error,
    }


def money_tags() -> frozenset[str]:
    return frozenset(MONEY_TAGS)
