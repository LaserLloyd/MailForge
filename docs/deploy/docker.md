# Running MailForge in Docker

MailForge watches your mailboxes over IMAP, screens what arrives and writes
**draft** replies with a model running on your own LLM server. It never sends
without a human click in its web UI. The image runs the listener, the agent and
the UI in one process; all state is in one volume, `/data`. No GPU is needed.

```bash
git clone https://github.com/LaserLloyd/MailForge.git && cd MailForge          # scrub-check: allow (public repo URL)  (or: git pull)
cp deploy/compose/.env.example deploy/compose/.env && chmod 0600 deploy/compose/.env
$EDITOR deploy/compose/.env        # set MAILFORGE_KEYRING_PASSWORD_FILE (see "Credentials"; a quick test can set MAILFORGE_KEYRING_PASSWORD)
docker compose -f deploy/compose/compose.yml up -d
docker compose -f deploy/compose/compose.yml exec app mailforge open --no-browser   # prints the login URL (it is never written to the log)
```

Open the printed `http://127.0.0.1:8090/launch?k=...` URL; the key is
swapped for a signed session cookie. If you changed `HOST_PORT`, use that port
in the URL. Need a fresh link?

```bash
docker compose -f deploy/compose/compose.yml exec app mailforge open --no-browser   # prints a fresh login URL
```

Next, add a real mailbox (interactive; see "Credentials"), or look around first
with fictional data and no mailbox:

```bash
docker compose -f deploy/compose/compose.yml run --rm -it app setup-wizard
docker compose -f deploy/compose/compose.yml run --rm -p 127.0.0.1:8091:8091 -e MAILFORGE_UI_PORT=8091 app demo --no-browser
```

## Ports

| Port | Where | What |
|---|---|---|
| 8090 | container, published as `${BIND_ADDR:-127.0.0.1}:${HOST_PORT:-8090}` | the approval UI and `/healthz` |

MailForge is a localhost-only app by design (one-shot login token, signed
cookie, Host/Origin guard). The compose file keeps that: it publishes the port
on the host's loopback. Setting `BIND_ADDR=0.0.0.0` exposes the UI to your
network; do that only behind a reverse proxy that authenticates users and, if
the proxy's name differs, list it in `UI_EXTRA_HOSTS`.

### Binding inside the container (the three variables)

Natively the UI binds `127.0.0.1` on a random persisted port and answers only
`Host: 127.0.0.1:PORT` / `localhost:PORT`. A container cannot be reached that
way, so the image sets three environment variables that relax exactly those
three things (unset, behaviour is unchanged):

| Variable | Image default | Meaning |
|---|---|---|
| `MAILFORGE_UI_HOST` | `0.0.0.0` | interface the UI binds (native default `127.0.0.1`) |
| `MAILFORGE_UI_PORT` | `8090` | fixed UI port instead of a random persisted one |
| `MAILFORGE_UI_ALLOWED_HOSTS` | set by compose | extra `Host` header values to accept, comma-separated `host:port` (or a bare `host`: browsers omit :443/:80, so `name:443` also accepts `name`). The browser's `Host` carries the **published** port, so compose sets `localhost:${HOST_PORT}` and `127.0.0.1:${HOST_PORT}`; without this every page answers 403 whenever `HOST_PORT` is not 8090 |

## Configuration

`deploy/compose/.env` (copy `.env.example`; **never commit it**, keep it `0600`;
it is git-ignored and excluded from the build context, so it cannot end up in an image):

| Variable | Default | Meaning |
|---|---|---|
| `MAILFORGE_KEYRING_PASSWORD_FILE` | empty | **Recommended.** Unlocks the encrypted credential store, read from a file (a Docker/compose secret at `/run/secrets/...`). Wins over the plain variable. See "Credentials". |
| `MAILFORGE_KEYRING_PASSWORD_FILE` note | | Secret files must end lines with LF, not CRLF: the entrypoint keeps a trailing `\r`, so a CRLF file derives a different password. |
| `MAILFORGE_KEYRING_PASSWORD` | empty | Quick test only: the password itself in `.env`. It is visible in `docker inspect` and `docker compose config`, so do not use it for real mail. |
| `LLM_BASE_URL` | `http://host.docker.internal:1234/v1` | Your local LLM server **as the container sees it**. Reduced to `host:port` (`https://host:port` for an `https://` URL, so TLS and the API key are kept) and exported as `MAILFORGE_LLM__LM_STUDIO_HOST` (MailForge talks to LM Studio / StudioForge over their OpenAI-compatible HTTP API; the LM Studio SDK is only used for optional just-in-time model loading). The environment beats `config.toml`, and compose always sets `LLM_BASE_URL` (an empty value falls back to the default), so in the container `[llm] lm_studio_host` in the file is overridden: change the server here, or set `MAILFORGE_LLM__LM_STUDIO_HOST` in `.env` (it wins over `LLM_BASE_URL`). |
| `BIND_ADDR` / `HOST_PORT` / `UI_EXTRA_HOSTS` | `127.0.0.1` / `8090` / empty | Host side of the port mapping, as above. |
| `MAILFORGE_*` | | Any MailForge setting: `MAILFORGE_SECURITY__QUARANTINE_THRESHOLD=0.9` and so on. |
| `DATA_PATH` | named volume `mailforge-data` | A host directory (owned by UID 1000) to browse and back up. |
| `EXTRAS` | `llm rag` | Build-time extras. Add `security-ml` for the heavy guardrail models (torch; several GB). |
| `MEM_LIMIT` / `CPU_LIMIT` | `1g` / `2.0` | Resource limits. |

`config.toml` lives in the volume at `/data/config/config.toml`; create or edit
it with `setup-wizard` / `account-add`, or copy a file in:
`docker compose -f deploy/compose/compose.yml cp ./config.toml app:/data/config/config.toml`.

### Pointing it at StudioForge or LM Studio on the host

Inside a container `localhost` is the container. The compose file maps
`host.docker.internal` to the Docker host (Docker Desktop provides it; on Linux
engines the `host-gateway` entry does), and `LLM_BASE_URL` defaults to port
1234 there. The host's server must listen on an address the container can
reach, not only on the host's `127.0.0.1`. With the LLM unreachable MailForge
keeps running and parks new drafts as `DEFERRED_NO_LLM` until it returns.

## Credentials

Nothing secret is in the image, the compose file or the build context.

Mailbox passwords are stored by MailForge in an **encrypted file**
(`keyrings.cryptfile`: Argon2 + AES-GCM) at
`/data/xdg/python_keyring/cryptfile_pass.cfg` in the volume. A headless
container has no desktop keyring, so that file is unlocked with a password you
provide at run time:

* `MAILFORGE_KEYRING_PASSWORD_FILE` pointing at a mounted secret (**recommended**), or
* `MAILFORGE_KEYRING_PASSWORD` in `deploy/compose/.env` (`chmod 0600`) for a quick test only: the
  value is visible in `docker inspect` and `docker compose config`.

Recommended setup with a file secret (the password never appears in `.env` or in the compose config):

```bash
umask 077                                                                          # the file is readable by you only
head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' > deploy/compose/keyring-password.txt   # keep out of git
```

```yaml
# deploy/compose/compose.secret.yml  (your own file; do not commit it)
services:
  app:
    environment:
      MAILFORGE_KEYRING_PASSWORD_FILE: /run/secrets/mailforge_keyring
    secrets: [mailforge_keyring]
secrets:
  mailforge_keyring:
    file: ./keyring-password.txt
```

```bash
docker compose -f deploy/compose/compose.yml -f deploy/compose/compose.secret.yml up -d
```

Choose a long random value and keep a copy in your password manager. It is
**not recoverable**: lose it and the stored mailbox passwords are unreadable.
Wipe the store with `unlock reset` and re-enter each password with `users passwd`
(see "Lost the credential password" below; `setup-wizard` would rewrite your
`config.toml`, so do not use it for this). A wrong password fails with "the
credential store ... did not unlock ... wrong password?"; no password and no
terminal fails with a clear "credential store is locked" error instead of
hanging. Commands started with `docker compose exec` skip the entrypoint but read
the same two variables, so they unlock the store too.

The image selects the keyring backend through `PYTHON_KEYRING_BACKEND` and a
small module, `deploy/container_keyring.py`, because `keyrings.cryptfile` can
only ask for its password interactively. Application code is unchanged.

Add a mailbox:

```bash
docker compose -f deploy/compose/compose.yml run --rm -it app setup-wizard      # prompts; password typed hidden
docker compose -f deploy/compose/compose.yml run --rm -T app account-add ... --password-stdin   # scripted
docker compose -f deploy/compose/compose.yml restart app                          # listeners start at boot
```

### Lost the credential password, or locked out of the UI

Everything below needs shell access to the Docker host; nothing can be triggered over the network.
`F` is `docker compose -f deploy/compose/compose.yml`.

```bash
$F exec app mailforge unlock status                    # LOCKED: ... wrong password? / unlocked
$F exec app mailforge unlock reset --yes               # store file -> cryptfile_pass.cfg.reset-<time>.bak; mail DB and config.toml kept
# put the password you want to keep in place (the _FILE secret; or .env for a quick test) and `$F up -d` first, then:
read -rs MAILBOX_PW      # hidden prompt: keeps it out of shell history
printf '%s\n' "$MAILBOX_PW" | $F exec -T app mailforge users passwd <name> --password-stdin
$F restart app
$F exec app mailforge users list                       # also: users add | delete
$F exec app mailforge token show                       # launcher URL (published port instead of the container's)
$F exec app mailforge token rotate --yes               # sign every browser out; restart afterwards
```

Without the CLI: an empty file `RESET_LOGIN` in the volume root (`/data/RESET_LOGIN`, or `<bind dir>/RESET_LOGIN`)
is consumed once at the next start, deleted before anything is reset, and wipes the credential store and
rotates the UI keys (`unlock` / `ui` in the file limit it to one of the two). Create it with
`$F exec app sh -c ': > /data/RESET_LOGIN' && $F restart app`, or on a stopped service with
`$F run --rm app sh -c ': > /data/RESET_LOGIN'`. The container log shows one `RESET_LOGIN consumed` line; get the new
login URL with `mailforge open --no-browser`. There is no environment-variable form on purpose: it would replay on every restart.

## Health

`GET /healthz` (inside the container, as `127.0.0.1:8090`) returns `200` when
every mailbox listener is healthy and `503` "degraded" otherwise, including on
a fresh install with no mailbox. The image's `HEALTHCHECK` treats both as up
and fails only when the server is unreachable or the database errors; use the
JSON (`docker compose exec app mailforge health`) for per-mailbox monitoring.

## Your data, upgrades, backups

**All state is in the `/data` volume** (`mailforge-data`, or the host directory in
`DATA_PATH`): the SQLite database `data/agent.db` (mail, drafts, audit chain, and
the sqlite-vec index), `config/config.toml`, and the encrypted credential store
`xdg/python_keyring/cryptfile_pass.cfg`. Nothing stateful is written inside the
image: its root filesystem is mounted read-only (`/tmp` is a tmpfs), so a stray
write fails loudly instead of disappearing on the next update.

| Command | Effect on your data |
|---|---|
| `docker compose ... down` | stops and removes the container; **the volume is kept** |
| `docker compose ... down -v` | **also deletes the volume: mail database, config and stored mailbox credentials are gone** |
| `docker compose ... up -d --build` after `git pull` | new image, same volume: data intact, the DB migrates itself |

The container gets 60 s to stop (`stop_grace_period`). SQLite runs in WAL mode:
after a stop, `agent.db-wal` and `agent.db-shm` sit beside `agent.db` and are part
of the database (MailForge exits on SIGTERM without truncating the WAL; SQLite
recovers it on the next open). Always copy all three together; the backup commands
below copy the whole directory.

### Upgrades

```bash
git pull
docker compose -f deploy/compose/compose.yml up -d --build
```

On the first start of a new image version, **before** the app (and so any schema
migration) starts, the entrypoint copies the database (with its `-wal`/`-shm`),
`config.toml`, the credential store and the UI session secret to
`/data/backups/<old>-to-<new>-<timestamp>/` (mode 0700, last 5 kept). The version
compared is `<package version>-<VERSION build arg>`; release images set `VERSION`,
so pass `--build-arg VERSION=...` (or `VERSION=` in `.env`) when building locally
if you want a backup on every rebuild.

### Back up and restore the volume

Stop the app first so the database copy is consistent. The volume is named
`<project>_<volume>` = `mailforge_mailforge-data` (`docker volume ls`).

```bash
docker compose -f deploy/compose/compose.yml stop app
docker run --rm -v mailforge_mailforge-data:/data:ro -v "$PWD":/backup alpine \
    tar czf /backup/mailforge-data-$(date +%F).tgz -C /data .
docker compose -f deploy/compose/compose.yml start app
```

Restore (replaces the volume's contents; the app must be down):

```bash
docker compose -f deploy/compose/compose.yml down
docker run --rm -v mailforge_mailforge-data:/data -v "$PWD":/backup alpine \
    sh -c 'rm -rf /data/* /data/.[!.]* && tar xzf /backup/mailforge-data-YYYY-MM-DD.tgz -C /data'
docker compose -f deploy/compose/compose.yml up -d
```

The archive contains your mail and the encrypted credential file: store it like
the mailbox itself. The credentials inside are useless without
the keyring password (the `_FILE` secret or `MAILFORGE_KEYRING_PASSWORD`), which is **not** in the archive; keep that
separately (password manager). Back up and restore them as a pair. (With no
password the credentials read as missing: `mailforge account-list` shows
`[MISSING CREDENTIAL]`. With a wrong password the store reports "did not
unlock ... wrong password?"; correct the keyring password (`MAILFORGE_KEYRING_PASSWORD_FILE` or `MAILFORGE_KEYRING_PASSWORD`) and retry.)

### Volume permissions (bind mounts)

The image runs as UID/GID 1000. A named volume just works. A bind-mounted
`DATA_PATH` must be writable by that user; if it is owned by someone else the
container stops at once with a message saying so. Either `chown 1000:1000` it, or
let the container fix it and run as your user:

```bash
PUID=$(id -u) PGID=$(id -g) docker compose \
    -f deploy/compose/compose.yml -f deploy/compose/compose.puid.yml up -d
```

That override starts the container as root only to `chown` the data directory and
drop to `PUID:PGID` (`setpriv`); the app process runs with no capabilities.

## Image

Built `FROM ghcr.io/astral-sh/uv:python3.12-trixie-slim` and run on
`python:3.12-slim-trixie` (same interpreter at the same path, uv not in the
runtime image), non-root UID 1000, `/data` volume, tini via `init: true`,
`HEALTHCHECK`. sqlite-vec is verified to load at build time. Tagged releases
are published as `ghcr.io/laserlloyd/mailforge:<version>` with a CycloneDX SBOM, <!-- scrub-check: allow (public image name) -->
SHA256SUMS, a cosign keyless signature and build-provenance attestation (see
`.github/workflows/containers.yml`).
