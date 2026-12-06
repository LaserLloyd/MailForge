# Accounts and lockout recovery

MailForge has no user table. Two things protect it, and each has a recovery path that needs
only access to the machine (never the network):

| What | Where it lives | If you lose it |
|---|---|---|
| **Mailbox passwords** (the credential store) | the OS keyring (Windows Credential Manager, macOS Keychain, GNOME/KDE Secret Service); on a headless Linux box and in Docker an encrypted file opened with a password you chose (`MAILFORGE_KEYRING_PASSWORD_FILE` in Docker, or `MAILFORGE_KEYRING_PASSWORD` for a quick test) | `unlock reset` wipes the store; you re-enter each mailbox password. Config and mail are **kept**. |
| **Web-UI access** (a one-shot login URL, a launcher key, and the secret that signs browser cookies) | `ui_launcher_key` and `ui_storage_secret` (both 0600) in the data folder's `private/` subfolder (0700) | `token rotate` makes new ones; every browser is signed out at the next restart (the running server keeps the old secrets until then). |

Where the folders are (every command prints the ones it is acting on, so you can check):

| | config (`config.toml`) | data (database, `RESET_LOGIN`; UI keys and port file in `private/`) |
|---|---|---|
| Windows | `%LOCALAPPDATA%\mailforge` | `%LOCALAPPDATA%\mailforge` |
| macOS | `~/Library/Application Support/mailforge` | `~/Library/Application Support/mailforge` |
| Linux | `~/.config/mailforge` | `~/.local/share/mailforge` |
| Docker | `/data/config` | `/data/data` (volume root `/data`; the compose volume is `mailforge_mailforge-data`) |
| any, with `MAILFORGE_HOME=<dir>` | `<dir>/config` | `<dir>/data` |

### Manage mailbox logins

`users` is `account-*` under the verbs every forge uses. Passwords come from stdin or a named
environment variable, never from a command-line argument (which would land in shell history).

```bash
mailforge users list                                     # mailboxes, and whether each has a stored credential
mailforge users add support --username sam@example.com --site main --imap-host imap.example.com --password-stdin
mailforge users passwd support --password-stdin          # new IMAP password for an existing mailbox (config and mail kept)
mailforge users delete support --yes                     # stop listening; message history is kept
```

`--password-env VAR` reads the secret from environment variable `VAR` instead of stdin. Put it there without
typing it into the command line, which shell history would keep:

```bash
read -rs MF_PW && export MF_PW                 # hidden prompt (bash/zsh); nothing is echoed or saved
mailforge users passwd support --password-env MF_PW; unset MF_PW
```
```powershell
$env:MF_PW = Read-Host -MaskInput "Mailbox password"
mailforge users passwd support --password-env MF_PW; Remove-Item Env:MF_PW
```

`users passwd` always replaces the **IMAP** password. A stored **SMTP** password is kept as it is (it may be a
different app password) unless you pass a second stdin line, `--smtp-password-env VAR` (a different one) or
`--also-smtp` (the same one); an SMTP password that is missing, for example after `unlock reset`, is filled in
with the IMAP one. `users add` without `--password-*` prompts (hidden). Restart `mailforge serve` (or the Linux
service) afterwards so the listeners pick the change up.

### Forgot the credential-store password

```bash
mailforge unlock status        # backend, store file, "unlocked" or "LOCKED: ...", mailboxes without an IMAP or SMTP credential
mailforge unlock reset         # asks first; --yes skips the question
mailforge users passwd <name> --password-stdin     # once per mailbox
```

* **Wiped:** the stored mailbox passwords. A store *file* (headless Linux, Docker) is renamed to
  `cryptfile_pass.cfg.reset-<UTC time>.bak` (newest 3 kept). On a headless Linux box that file is the standard, **shared** Python keyring file, so any
  other Python program using it loses its entries too and the `.bak` is the way back: `--no-backup` is honoured only
  for MailForge's own file (inside `MAILFORGE_HOME`, or the Docker volume) and ignored for a shared one. With an OS keyring only the `mailforge.imap.*` and
  `mailforge.smtp.*` entries of your configured mailboxes are deleted.
* **Kept:** `config.toml`, the mail database (drafts, history, audit log), the UI keys.
* With the wrong password `users list` shows each mailbox as `[LOCKED: wrong keyring password ...]` and exits 1; the credentials are still there, the store just does not open.
* Do not re-run `setup-wizard` for this: it writes a fresh `config.toml`. `users passwd` only touches the credential.

### Lost web-UI access

```bash
mailforge open --no-browser      # prints a login URL (service must be running)
mailforge token show             # prints the launcher URL from the key file, service running or not
mailforge token rotate           # new launcher key + cookie secret; restart `mailforge serve` afterwards
```

`token show` prints a secret that logs a browser in: do not paste it anywhere shared.
Everything binds `127.0.0.1` unless you set `MAILFORGE_UI_HOST`. The server's log never contains a sign-in token: get a link with `mailforge open --no-browser`
(in Docker: `docker compose exec app mailforge open --no-browser`).

### Sign in with a PIN or password

```bash
mailforge ui-pin set      # asks twice, hidden; 6+ digits for a PIN or 8+ characters for a password
mailforge ui-pin status   # "set" or "not set"; never shows it
mailforge ui-pin clear    # back to launcher-key access only
```

With a PIN set, anyone who is not signed in gets a sign-in page. "Remember this device" keeps a
browser signed in for 30 days; otherwise it ends when the browser closes. Only a salted
PBKDF2-HMAC-SHA256 hash is stored (`private/ui_pin`, mode 0600, next to `ui_launcher_key`) and it applies
at once, no restart. After 5 wrong tries from one device (15 from one address) sign-in waits, with a
growing delay. Behind a proxy on the same machine the real client address is
read from `X-Forwarded-For`. The launcher link still works as before.

### Recovery without the CLI: the `RESET_LOGIN` file

If you can only reach the files (or the app will not start far enough to run a command), create an
**empty file named `RESET_LOGIN`** in the data folder (table above; for Docker the volume root `/data`
works too), then start or restart `mailforge serve`.

| File content | Effect |
|---|---|
| empty, or `all` | wipe the credential store **and** rotate the UI keys |
| `unlock` | credential store only |
| `ui` | UI keys only |
| anything else | ignored (a typo cannot wipe credentials), file still consumed, content never logged |

The file is read **once**, at the start of `mailforge serve`, and **deleted before anything is reset**,
so it cannot replay on the next start. If it cannot be deleted (read-only volume) nothing is done and an
error is logged. One log line says what happened. It can only be created by someone who can write to the
data folder; no web route reads or writes it, and a test sends requests at every kind of path to prove it.
There is deliberately no environment-variable form: a variable in `.env` or a unit file would fire on every restart.

```powershell
# Windows: stop the `mailforge serve` terminal (Ctrl+C), then
New-Item -ItemType File "$env:LOCALAPPDATA\mailforge\RESET_LOGIN"
mailforge serve
```
```bash
# macOS: stop `mailforge serve` (Ctrl+C), then
touch "$HOME/Library/Application Support/mailforge/RESET_LOGIN" && mailforge serve
# Linux (user service)
touch ~/.local/share/mailforge/RESET_LOGIN && systemctl --user restart mailforge
```

Windows and macOS have no shipped service installer, so `mailforge serve` in your own session is what reads the file and
the folders above are yours. A service runs as its own account with its own folders (a Windows service as
LocalSystem keeps them under `C:\Windows\System32\config\systemprofile\AppData\Local\mailforge`, not your
`%LOCALAPPDATA%`); `mailforge unlock status` prints the sentinel paths for the account you run it as, and
`mailforge service ...` / `RESET_LOGIN` must use that account's folder.

### Docker

```bash
F="docker compose -f deploy/compose/compose.yml"
$F exec app mailforge unlock status
$F exec app mailforge unlock reset --yes                      # wipe the stored mailbox passwords
read -rs NEW_MAILBOX_PW      # hidden prompt: keeps it out of shell history
printf '%s\n' "$NEW_MAILBOX_PW" | $F exec -T app mailforge users passwd <name> --password-stdin
$F exec app mailforge token show                              # container-internal launcher URL (use the published port)
$F exec app sh -c ': > /data/RESET_LOGIN' && $F restart app   # the sentinel form: credential store + UI keys
$F logs app | grep RESET_LOGIN                                  # what was done; then `mailforge open --no-browser` for a new login URL
```

The new store is created under whatever `MAILFORGE_KEYRING_PASSWORD` (or `_FILE`) is set when the
first credential is saved, so set the password you want to keep *before* `users passwd`. With a bind mount
instead of the named volume, `touch <host dir>/RESET_LOGIN` does the same. If the container will not start at
all, `$F run --rm app sh -c ': > /data/RESET_LOGIN'` works on the stopped service.

---

