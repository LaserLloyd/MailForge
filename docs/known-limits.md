# Known limits

- **A UIDVALIDITY reset is detected, not repaired.** If the server renumbers
  UIDs, the sync chip says so and new mail in that folder may be missed until you
  re-sync it (delete the account's rows and re-backfill).
- **Only the first configured folder is watched** per account (`folders[0]`).
- **Reply-all, forward and Cc are not implemented** — replies go to the sender
  through the receiving mailbox.
- **Agents cannot send.** The bridge has no send action; every email is sent by
  a person in the web UI.
- Attachments are stored and downloadable but are never read by any model.
- Threading is heuristic (`In-Reply-To`/`References`, then normalized subject).
- **Retrieval covers your documents, not yet past mail.** The vector store and
  its thread-scoped search are in place, but nothing indexes thread history
  yet, so drafts draw on the site's style guides, context docs and Knowledge
  library only.

---

