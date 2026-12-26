# Install

Every install path for MailForge, and what happens the first time you open it. The short version is in the [README](../README.md#quick-start).

MailForge needs Python 3.12 or newer (the `uv` methods fetch it for you). **It does not need an AI.** Without one, rules sort your mail and
nothing is ever sent to a model; add a model later if you want one.

## First run

1. Install it (pick your platform below) and start it: `mailforge serve`.
2. Open it: `mailforge open` opens your browser signed in (or `mailforge open --no-browser` prints the link; the link is a one-time sign-in, keep it out of chats).
3. With no mailbox yet, MailForge opens a short setup (`/setup`):
   - **Your mailbox.** Pick your provider (Gmail, iCloud Mail, Fastmail, Yahoo Mail or any IMAP server), type your address and an app password. The
     servers fill in. MailForge logs in to your mail server and its outgoing server first; if the password is wrong it says so and **saves nothing**. Outlook.com and
     Microsoft 365 are not supported yet (Microsoft no longer accepts a password over IMAP).
   - **AI.** Choose how much AI to use (below). The default is **No AI**.
   - **PIN.** A PIN (6+ digits) or password (8+ characters) for signing in from a browser. You may skip it only when MailForge is reachable from this computer alone.
   - Then your mail starts arriving. MailForge never sends anything by itself: every message waits for your approval, and no agent has access until you give one a key.
4. Prefer to look around first? `mailforge demo` starts a throwaway copy with fictional mail (nothing is sent; Ctrl+C removes it).

Your passwords live in the system keyring (the encrypted file fallback in containers), never in the settings file.

## The four AI levels

Settings > AI (and the setup) offer one choice with four levels. Each says where your mail text goes.

| Level | What it is | Where mail text goes |
|---|---|---|
| **No AI** (default) | Rules sort your mail. Everything keeps working. | Nowhere. |
| **Local model** | A model server on your own computer or network: LM Studio, Ollama, llama.cpp's server, vLLM. MailForge suggests one it finds on this computer. | Stays on your network. |
| **Hosted service** | A provider you pay or subscribe to (MiniMax, DeepSeek, OpenAI, Anthropic and others). | Sent to that provider, after you pass a Test and confirm what is sent. |
| **Platform** | An agent platform's model endpoint. | Enters the platform's sessions and may stay in its memory. |

Quarantined and held mail is never given to any AI. See [Safety](safety.md).

## Agents

A program that works on your mail (a script, an assistant, another app) uses the agents API with its own key and only the permissions you tick, per mailbox, in
Settings > Agents. Nothing is given by default, and no route sends mail. See [the API](api.md) and [accounts](accounts.md).

## Ports and keys

Ports: 8090 in Docker (the approval UI and `/healthz`, published on the host's loopback only). Natively the UI binds `127.0.0.1` on a random port
that `mailforge open` uses; set `MAILFORGE_UI_PORT` to pin one.

The `[llm,rag]` extras add the LM Studio SDK bridge to a local model server (`llm`) and the sqlite-vec vector index plus the PDF/DOCX document readers
behind retrieval over your own mail and the Knowledge library (`rag`). They are the same two the Docker image installs by default (`ARG EXTRAS="llm rag"`).
Without `llm` MailForge still installs and runs (the SDK is only one way to talk to a local model); without `rag`, vector search is disabled and uploads
fall back to plain-text reading. `security-ml` is a separate optional extra (torch and model downloads, several GB) that most installs can skip: without
it the regex and heuristic guardrails still run.

**Model ids (local model).** A local server must list the model ids MailForge asks for. Settings > AI > Local model takes the server's address and the model's
name as the server lists it; `mailforge llm-check` says whether the server is reachable and the ids are served. If your server needs a key, set `MAILFORGE_LLM_API_KEY`.
Older installs may still carry the `[llm]` table in `config.toml`; `mailforge migrate` brings it up to the current `[ai]` layout (see [Configuration](configuration.md)).

### Windows

Run the blocks in PowerShell. After a `winget install`, close and reopen PowerShell. A Windows background service is not available yet (it needs the
third-party WinSW binary, which is not shipped; see [`installer/winsw/README.md`](../installer/winsw/README.md)), and no Windows installer is released.
Run `mailforge serve` in a terminal, or use Docker Desktop for something that restarts on its own.

#### 1. `uv tool install` (simplest)

Choose this to get a `mailforge` command with no clone and no venv to manage.

```powershell
winget install --id Git.Git -e --source winget
winget install --id astral-sh.uv -e --source winget
# close and reopen PowerShell, then:
uv tool install --python 3.12 "mailforge[llm,rag] @ git+https://github.com/LaserLloyd/MailForge"   # scrub-check: allow (public repo URL)
uv tool update-shell        # puts uv's tool folder on PATH; close and reopen PowerShell if it says so
mailforge version           # prints: mailforge 0.8.0
```

Then look around with fictional data (no mailbox, nothing sent), and set up your real account:

```powershell
mailforge demo                 # throwaway demo UI; Ctrl+C removes it
mailforge setup-wizard         # stores credentials in Windows Credential Manager
mailforge llm-check            # is the LLM server reachable, are the model ids served?
mailforge serve                # then, in another terminal: mailforge open
```

| Pros | Cons |
|---|---|
| One command after uv; `mailforge` is on `PATH` | No background service on Windows yet: `mailforge serve` runs in a terminal |
| Smallest footprint; uv fetches Python 3.12 itself | You manage updates (`uv tool install --reinstall ...`) |
| Credentials go to Windows Credential Manager | Needs git for the first fetch |

#### 2. Docker Desktop

Choose this for a container that restarts on its own, with your mail database on a volume that survives image updates.

```powershell
winget install --id Git.Git -e --source winget
winget install --id Docker.DockerDesktop -e --source winget
# start Docker Desktop once and wait until it says the engine is running, then:
git clone https://github.com/LaserLloyd/MailForge.git   # scrub-check: allow (public repo URL)
cd MailForge
Copy-Item deploy\compose\.env.example deploy\compose\.env
$pw = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')     # a random 64-character password
(Get-Content deploy\compose\.env) -replace '^MAILFORGE_KEYRING_PASSWORD=.*', "MAILFORGE_KEYRING_PASSWORD=$pw" | Set-Content -Encoding ascii deploy\compose\.env   # quick test only; see docs/deploy/docker.md for the _FILE form
docker compose -f deploy/compose/compose.yml up -d
docker compose -f deploy/compose/compose.yml ps                                    # STATUS: healthy
docker compose -f deploy/compose/compose.yml exec app mailforge open --no-browser   # open the printed http://127.0.0.1:8090/launch?k=... URL
```

`MAILFORGE_KEYRING_PASSWORD` (the quick-test variable above) unlocks the encrypted file that holds your mailbox passwords. It cannot be recovered: copy the value from
`deploy\compose\.env` into your password manager now. For anything beyond a quick test, use `MAILFORGE_KEYRING_PASSWORD_FILE` with a Docker secret instead, as in [`docs/deploy/docker.md`](deploy/docker.md) (the plain variable is visible in `docker inspect` and `docker compose config`). Then add your mailbox:
`docker compose -f deploy/compose/compose.yml run --rm -it app setup-wizard`. A key for the LLM server goes in the same `.env` as `MAILFORGE_LLM_API_KEY=...`.

| Pros | Cons |
|---|---|
| Nothing to install but Docker; read-only, non-root image | Docker Desktop is a large install and needs virtualisation enabled |
| Restarts on boot; data on a named volume; automatic pre-upgrade backup | You keep the keyring password safe yourself |
| Same files and steps on Linux and macOS | The LLM server on the host must accept connections from the container, not only on the host's `127.0.0.1` |

#### 3. From a clone (development)

Choose this to read or change the code, or to run the test suite.

```powershell
winget install --id Git.Git -e --source winget
winget install --id astral-sh.uv -e --source winget
# close and reopen PowerShell, then:
git clone https://github.com/LaserLloyd/MailForge.git   # scrub-check: allow (public repo URL)
cd MailForge
uv sync --python 3.12 --extra dev
uv run mailforge version
uv run mailforge demo
uv run --extra dev pytest -q          # the test suite
```

| Pros | Cons |
|---|---|
| Edit the code and re-run at once | Most steps; the command is `uv run mailforge` from the clone |
| Runs the test suite and linter | You manage updates (`git pull`, `uv sync`) |

### Linux

Blocks assume Ubuntu or Debian (apt). A bare Ubuntu image has no `curl` or `git`; without curl the uv installer line prints nothing and installs nothing,
so the first line installs them.

#### 1. `uv tool install` (simplest)

Choose this to get a `mailforge` command with no clone and no venv to manage.

```bash
sudo apt-get update && sudo apt-get install -y git curl ca-certificates
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env"       # puts uv (and mailforge) on PATH for this shell
uv tool install --python 3.12 "mailforge[llm,rag] @ git+https://github.com/LaserLloyd/MailForge"   # scrub-check: allow (public repo URL)
mailforge version                   # prints: mailforge 0.8.0
```

Then look around with fictional data (no mailbox, nothing sent), and set up your real account:

```bash
mailforge demo --no-browser    # throwaway demo UI; prints a login URL; Ctrl+C removes it
mailforge setup-wizard         # stores credentials in your OS keyring
mailforge llm-check            # is the LLM server reachable, are the model ids served?
mailforge serve                # then, in another terminal: mailforge open
```

On a desktop session the credentials go to the Secret Service keyring. On a headless server there is none, so MailForge falls back to an encrypted
file keyring that asks for its password in a terminal; for a server, use method 3 (Docker), which reads the password from `.env`.

| Pros | Cons |
|---|---|
| One command after uv; no PEP 668 error; `mailforge` is on `PATH` | Needs git and uv |
| Smallest footprint; uv fetches Python 3.12 itself, so an old system Python does not matter | You manage updates (`uv tool install --reinstall ...`) |
| `mailforge service install` can add autostart (method 2) | Credentials need a desktop keyring or a terminal (see above) |

#### 2. Background service (systemd user unit)

Choose this when method 1 is installed and you want MailForge to start at boot and survive logout. It is the same install plus one command.

```bash
mailforge service install      # writes ~/.config/systemd/user/mailforge.service, enables linger, enables and starts it
systemctl --user status mailforge --no-pager
journalctl --user -u mailforge -n 20 --no-pager
mailforge open                 # prints/opens an authenticated login URL for the running service
```

An LLM server key must reach the unit: put `MAILFORGE_LLM_API_KEY=...` in a file readable only by you and point the unit at it.

```bash
install -d -m 700 ~/.config/mailforge-service && install -m 600 /dev/null ~/.config/mailforge-service/llm.env
echo 'MAILFORGE_LLM_API_KEY=...' >> ~/.config/mailforge-service/llm.env
mkdir -p ~/.config/systemd/user/mailforge.service.d
printf '[Service]\nEnvironmentFile=%%h/.config/mailforge-service/llm.env\n' > ~/.config/systemd/user/mailforge.service.d/llm-key.conf
systemctl --user daemon-reload && systemctl --user restart mailforge
```

| Pros | Cons |
|---|---|
| Starts at boot, restarts on failure, hardened unit (`NoNewPrivileges`, `ProtectSystem`) | Less transparent than running `mailforge serve` yourself; read the journal to see it |
| No Docker needed | Needs systemd and a keyring the service can unlock (a desktop session); headless servers should use Docker |
| `service install` also adds an app-drawer launcher | There is no `service uninstall`; see Upgrade and uninstall |

#### 3. Docker Compose

Choose this for a server, or for a container that restarts on its own with your mail database on a volume that survives image updates.

```bash
sudo apt-get update && sudo apt-get install -y git docker.io docker-compose-v2
sudo usermod -aG docker $USER      # log out and in once, or prefix the docker lines below with sudo
git clone https://github.com/LaserLloyd/MailForge.git && cd MailForge   # scrub-check: allow (public repo URL)
cp deploy/compose/.env.example deploy/compose/.env && chmod 0600 deploy/compose/.env
sed -i "s|^MAILFORGE_KEYRING_PASSWORD=.*|MAILFORGE_KEYRING_PASSWORD=$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')|" deploy/compose/.env   # quick test only; see docs/deploy/docker.md for the _FILE form
docker compose -f deploy/compose/compose.yml up -d
docker compose -f deploy/compose/compose.yml ps                              # STATUS: healthy
docker compose -f deploy/compose/compose.yml exec app mailforge open --no-browser   # open the printed http://127.0.0.1:8090/launch?k=... URL
```

`MAILFORGE_KEYRING_PASSWORD_FILE` (recommended: a Docker secret, see [`docs/deploy/docker.md`](deploy/docker.md#credentials)) or `MAILFORGE_KEYRING_PASSWORD` (quick test only) unlocks the encrypted file that holds your mailbox passwords. It cannot be recovered: copy the value into your password manager now. The plain variable is visible in `docker inspect` and `docker compose config`, which is why the file form is recommended. Then add your mailbox:
`docker compose -f deploy/compose/compose.yml run --rm -it app setup-wizard`. A key for the LLM server goes in the same `.env` as `MAILFORGE_LLM_API_KEY=...`.
The log shows the container's port (8090); if you changed `HOST_PORT`, use that port in the URL. Lost the login URL? `docker compose -f deploy/compose/compose.yml exec app mailforge open --no-browser` prints a fresh one.

| Pros | Cons |
|---|---|
| Works headless: the keyring password comes from `.env`, no desktop keyring needed | Needs a Docker engine and about 600 MB of disk for the default image |
| Restarts on boot; data on a named volume; automatic pre-upgrade backup | You keep the keyring password safe yourself |
| Read-only, non-root, no capabilities, loopback-only port | The LLM server on the host must listen on an address the container can reach |

#### 4. From a clone (development)

Choose this to read or change the code, or to run the test suite.

```bash
sudo apt-get update && sudo apt-get install -y git curl ca-certificates
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env"
git clone https://github.com/LaserLloyd/MailForge.git && cd MailForge   # scrub-check: allow (public repo URL)
uv sync --python 3.12 --extra dev
uv run mailforge version
uv run mailforge demo --no-browser
uv run --extra dev pytest -q          # the test suite
uv run ruff check src tests scripts   # lint
```

| Pros | Cons |
|---|---|
| Edit the code and re-run at once | Most steps; the command is `uv run mailforge` from the clone |
| Runs the test suite and linter | You manage updates (`git pull`, `uv sync`) |

### macOS

The code is plain Python, so a native install should work as on Linux; there is no service installer for macOS (`mailforge service install` targets systemd and WinSW).

#### 1. `uv tool install` (simplest)

```bash
brew install git uv
uv tool install --python 3.12 "mailforge[llm,rag] @ git+https://github.com/LaserLloyd/MailForge"   # scrub-check: allow (public repo URL)
uv tool update-shell        # then open a new Terminal window
mailforge version           # prints: mailforge 0.8.0
mailforge demo              # look around with fictional data
```

| Pros | Cons |
|---|---|
| One command after Homebrew; credentials go to the macOS Keychain | Needs Homebrew (<https://brew.sh>); no autostart |

#### 2. Docker Desktop

Same files and steps as Linux method 3, with Docker Desktop in place of the engine:

```bash
brew install git
brew install --cask docker     # then open Docker Desktop once and wait for "Engine running"
git clone https://github.com/LaserLloyd/MailForge.git && cd MailForge   # scrub-check: allow (public repo URL)
cp deploy/compose/.env.example deploy/compose/.env && chmod 0600 deploy/compose/.env
sed -i '' "s|^MAILFORGE_KEYRING_PASSWORD=.*|MAILFORGE_KEYRING_PASSWORD=$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')|" deploy/compose/.env   # quick test only; see docs/deploy/docker.md for the _FILE form
docker compose -f deploy/compose/compose.yml up -d
docker compose -f deploy/compose/compose.yml logs app | grep "MailForge UI"
```

| Pros | Cons |
|---|---|
| Restarts with Docker; data on a named volume | Docker Desktop is a large install |

### Upgrade and uninstall

- **`uv tool` (Windows, Linux, macOS):** `uv tool install --reinstall --python 3.12 "mailforge[llm,rag] @ git+https://github.com/LaserLloyd/MailForge"`   <!-- scrub-check: allow (public repo URL) -->
  upgrades (rollback: add `@<tag or commit>` after the repository URL). `uv tool uninstall mailforge` removes the program. Your config, database and
  credentials are kept (Windows: `%LOCALAPPDATA%\mailforge`; Linux: `~/.config/mailforge` and `~/.local/share/mailforge`; macOS: `~/Library/Application Support/mailforge`); delete them yourself only if you are done with the mail.
- **Backups:** the running service snapshots its database once a day (7 kept) and before the first start of a new version (3 kept) into
  `backups/` beside the database. `mailforge backup` makes one now. To go back: stop the service, `mailforge backup --list`,
  `mailforge restore <snapshot>`, start it again. The replaced database is set aside, and mail that arrived since the snapshot is collected
  again from the server; states, tags and drafts changed since then are in the file set aside. Snapshots hold the files on drafts, but no attachments of received mail and no passwords:
  include the whole data folder in your normal backup, and keep the snapshots as private as the mail itself. After moving to another
  computer, set each password again under Settings > Passwords and keys (`mailforge keys` lists what is missing).
- **systemd service:** after upgrading the tool run `systemctl --user restart mailforge`. To remove it:
  `systemctl --user disable --now mailforge && rm ~/.config/systemd/user/mailforge.service && rm -r ~/.config/systemd/user/mailforge.service.d`
  (the `.d` folder exists only if you made the key file), then `systemctl --user daemon-reload`. `mailforge service install` also wrote an app-drawer
  entry; `rm ~/.local/share/applications/mailforge.desktop` removes it.
- **Docker:** `git pull` then `docker compose -f deploy/compose/compose.yml up -d --build`; roll back with `git checkout` of the earlier commit and the same
  command. The mail database (with its sqlite-vec index), `config.toml` and the encrypted credential store live only in the `mailforge-data` volume.
  Before a new image version starts, they are copied to `/data/backups/<old>-to-<new>-<timestamp>/` (last 5 kept) and the database migrates itself.
  `docker compose ... down` keeps the volume; **`down -v` deletes your mail database, config and stored credentials**. Back up with the app stopped
  (keep the keyring password, the `_FILE` secret or `MAILFORGE_KEYRING_PASSWORD`, separately; it is not in the archive):

  ```bash
  docker compose -f deploy/compose/compose.yml stop app
  docker run --rm -v mailforge_mailforge-data:/data:ro -v "$PWD":/backup alpine tar czf /backup/mailforge-data-$(date +%F).tgz -C /data .
  docker compose -f deploy/compose/compose.yml start app
  ```

  Restore, bind-mounted data (`PUID`/`PGID`), credentials and the full list of settings: [`docs/deploy/docker.md`](deploy/docker.md).
- **From a clone:** `git pull && uv sync --python 3.12 --extra dev`; uninstall = delete the clone.

Docker settings in `deploy/compose/.env`:

| Variable | Default | |
|---|---|---|
| `MAILFORGE_KEYRING_PASSWORD_FILE` (recommended) / `MAILFORGE_KEYRING_PASSWORD` (quick test only) | empty | unlocks the credential store; the plain value is visible in `docker inspect` |
| `MAILFORGE_LLM_API_KEY` | not set | bearer key for the LLM server; add the line to `.env` |
| `LLM_BASE_URL` | `http://host.docker.internal:1234/v1` | your local LLM server as the container sees it (host:port is used) |
| `BIND_ADDR` / `HOST_PORT` | `127.0.0.1` / `8090` | host side of the port mapping |
| `MAILFORGE_UI_HOST` / `_PORT` / `_ALLOWED_HOSTS` | `0.0.0.0` / `8090` / set by compose | bind address, fixed port and accepted `Host` headers inside the container (unset natively: unchanged `127.0.0.1`, random port) |

Run any command inside the same image and volume:

```bash
docker compose -f deploy/compose/compose.yml run --rm app account-list
docker compose -f deploy/compose/compose.yml exec app mailforge health
docker compose -f deploy/compose/compose.yml run --rm -p 127.0.0.1:8091:8091 -e MAILFORGE_UI_PORT=8091 app demo --no-browser    # demo, no mailbox
```

Then run `mailforge open`: it signs your browser in with a local key that upgrades to a signed session cookie. Review each draft and
**Approve / Edit / Reject**. Only Approve (or Edit → Approve) sends.

### Optional capability tiers

```bash
uv tool install --reinstall --python 3.12 "mailforge[llm,rag,security-ml] @ git+https://github.com/LaserLloyd/MailForge"   # scrub-check: allow (public repo URL)
```

`security-ml` adds Prompt Guard, Presidio, llm-guard and detect-secrets (torch; several GB). `policy` and `redteam` are further extras (offline flow policy,
garak/promptfoo CI). In Docker, set `EXTRAS="llm rag security-ml"` in `.env` and rebuild.

---

