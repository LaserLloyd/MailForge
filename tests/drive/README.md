# Break things and look

`trouble.py` starts the real service in a new folder, against `outside.py`: an IMAP server, a recording mail
sink and a model server on loopback that stop, hang, crawl or answer nonsense when told to. It drives the pages
with headless Chromium and prints PASS or FAIL with what a person would see. Nothing leaves the machine and
every mail and password is invented. Not part of the unit suite.

```sh
uv pip install playwright && playwright install chromium
python tests/drive/trouble.py /var/tmp/mf-trouble            # everything, about 20 minutes
python tests/drive/trouble.py /var/tmp/mf-trouble send tabs  # some parts
```

| Part | What happens |
|---|---|
| `send` | the service is killed, then stopped politely, at each step of a send: never sent twice, never a false "sent" |
| `keyring` | the password store is locked, as after a reboot |
| `imap`, `smtp`, `model` | each server away, silent, talking nonsense (the mail server also slow), then back |
| `tabs` | two windows act on the same mail and send the same reply |
| `damage` | the database is damaged and restored by the documented command |
| `disk` | the disk fills up during use (Linux; needs unprivileged user namespaces) |

The folder must be new, empty or from an earlier run, which is deleted. The exit code is the number of failures.
