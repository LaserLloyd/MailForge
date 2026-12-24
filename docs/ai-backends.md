# AI backends: from no AI to any AI

MailForge works with no AI at all. You choose how much a model does, and where your mail text
goes, in one place: **Settings, AI** (or `[ai]` in `config.toml`).

| Level | `[ai] backend` | What reads your mail | Where mail text goes |
|---|---|---|---|
| No AI | `none` | Rules only | Nowhere. Tags, needs labels, search, filing, Undo and the dashboard all work. |
| Local model | `local` | A model server on your computer or network (any OpenAI-compatible server, such as LM Studio, Ollama or llama.cpp) | Stays with you. |
| Hosted service | `hosted` | A provider's API you pay or subscribe to (MiniMax, DeepSeek, OpenAI, OpenRouter, Anthropic or another compatible one) | To the provider. |
| Platform | `platform` | An agent platform's OpenAI-compatible endpoint | To the platform, where it may stay in session memory. |

Quarantined mail, mail private to you, spam and filed mail are never given to a model unasked, at any
level (you can press Translate on spam or filed mail with a local model). Mail held for review is not
either, unless you switch on "Also translate mail held for review" (`translation.held_mail`, off by
default): then your own local model may translate it for you, never a hosted one. Whatever the level, a
model can only propose: labels, summaries, drafts. A person approves and sends.

A hosted service or platform gets less than a local model: of arriving mail, only what the screening
recognised as about your site (`CONTENT`). On a site with `standard` screening most ordinary mail has no
such mark, so the rules handle it alone until you switch on "Let a hosted service read all ordinary
mail" (`hosted_unscreened`, off by default). When you ask for a draft or a translation of one mail
yourself, that mail goes to the model you chose.

## What a model does

Each of these is a switch under `[ai.features]` and works without a model, by rules:

| Feature | Without a model | With one |
|---|---|---|
| (always, when a level is chosen) | The rules' labels | A category and priority for each arriving mail, one call a mail |
| `tags` | Rule tags (receipt, payment, tax and others) | Sorts mail the rules were unsure about |
| `needs` | A Reply / Pay / File / FYI / Junk label from rules | Labels only unsure mail, up to 8 mails a request |
| `summaries` (off by default) | The extracted fact or first sentence | A one-line summary |
| `auto_drafts` (off by default) | You start drafts yourself | A reply is prepared for new mail that needs one (two more calls a mail) |
| `learning` | Style notes from your edits by rules | Also a batched pass over short pieces of your edits |
| `translation` | Not translated | Non-English mail shown translated under the original |

Daily caps stop a hosted or platform model from running up a bill: `needs_daily_cap`,
`summaries_daily_cap`, `arrival_daily_cap` and `learning_daily_cap`. At a cap the rules carry on
alone. A model of your own is not counted.

## Choosing and testing

- Local: give the server's address and model id. `mailforge llm-check` says whether the server
  answers and serves that model.
- A local server that asks for a key: Settings > Passwords and keys, or `mailforge keys set model:local`.
- Hosted and platform: the key is kept in the OS keyring (entries `llm/api` and `llm/platform`),
  or in the environment variable named by `key_env`. It is never written to `config.toml` and
  never shown again on the page. A hosted or platform choice can only be saved after the Test
  button passes for exactly those settings and you confirm a dialog that lists what would leave
  your computer. The Test sends one fictional mail, never yours.
- `fallback = "local"` tries your local model when the chosen service fails (for example when
  a plan window is spent). When nothing answers, the header says "AI unavailable, using rules"
  and mail keeps working.
- `timeout_s` sets how long one request may take before it counts as unavailable.

```toml
[ai]
backend = "hosted"
fallback = "local"

[ai.hosted]
preset = "minimax"          # or deepseek, openai, openrouter, anthropic, custom
model = "your-model-id"

[ai.local]
base_url = "http://localhost:1234/v1"
model = "your-local-model"

[ai.features]
needs_daily_cap = 100
```

An older config with `[llm]` keeps working; `mailforge migrate --dry-run` shows what it would
write to `[ai]`, and `mailforge migrate` writes it (stop the service first).
