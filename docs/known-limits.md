# Known limits

- **After a UIDVALIDITY reset, a few mails may appear twice.** The folder is matched
  again by Message-ID, and mail without one by sender and date; two such mails from
  one sender in the same second cannot be told apart.
- **"No answer yet" knows only mail sent from MailForge**, not mail you wrote in
  another program, and any later mail from the same company counts as an answer.
- **Only the first configured folder is watched** per account (`folders[0]`). The others are under
  Folders; their mail is not sorted, screened or given to a model until you move it to the Inbox.
- **The reply under a mail goes to one address.** Add people opens it in the full editor, with
  To, Cc and Bcc.
- **Files you can send.** A draft carries at most 10 files, 18 MB together. A forwarded
  mail's files are added only when you press Attach them.
- **Drafts stay on this computer.** They are not copied to the mail server's Drafts folder. The other
  way works: Continue writing, on a draft under Folders.
- **Sent reaches back twelve months** for mail sent from other programs. Older mail is in the
  Sent folder under Folders.
- **Files on a draft are not scanned** by the checks. Look at them before you send.
- Files of a sent or discarded draft are kept 7 days, then removed.
- **A star on mail that is already filed** in another folder stays in MailForge; the server's flag
  is kept in step in the watched folder only.
- **Previews** are for PDF, PNG, JPEG, GIF, WebP and plain text. Other files can be
  downloaded. A picture over 50 megapixels is not previewed, and a long PDF is drawn a
  few pages at a time, the ones in view.
- **Mail answered in another program is noticed only when that program marks it
  answered on the server** (most do), in the watched folder.
- **Agents cannot send.** The bridge has no send action; every email is sent by
  a person in the web UI.
- Attachments are stored and downloadable but are never read by any model.
- **In the Formatted view a mail's own styling can still clip the "(host)" label**
  after a link. The warning shown before links are turned on lists every address.
- Threading is heuristic (`In-Reply-To`/`References`, then normalized subject).
- **Retrieval covers your documents, not yet past mail.** The vector store and
  its thread-scoped search are in place, but nothing indexes thread history
  yet, so drafts draw on the site's style guides, context docs and Knowledge
  library only.

---

