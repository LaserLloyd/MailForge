# MailForge — UI Style Guide

Canonical style guide for the NiceGUI frontend in `src/mailforge/ui/`.
Colours come from the shared theme folder `src/mailforge/ui/static/ui-theme/`
(see §2); layout and component CSS live in `src/mailforge/ui/theme.py` —
this document explains how to use both.
If code and this guide disagree, fix whichever one is wrong.

---

## 1. Principles

- **Local-first, always.** This app runs fully offline. No CDN scripts, no
  remote fonts, no remote images, no analytics. `--font-sans`/`--font-mono`
  are stacks with system fallbacks (`'Inter', -apple-system,
  BlinkMacSystemFont, 'Segoe UI', sans-serif` / `'JetBrains Mono', 'Fira
  Code', ui-monospace, monospace`) — if those fonts aren't installed
  locally, the browser falls back silently. Never add a `@font-face` that
  points at a URL.
- **Themes are picked, not coded.** The user picks a theme in the sidebar
  (dark and light ones); Quasar's dark mode follows it. Never assume a dark
  background.
- **One accent color.** `--accent` (whatever the theme makes it) is the only
  brand hue. Status colours are reserved for state only — never
  decorative. Reuse `--accent` for new features instead of adding a color.
- **Flat cards, 1px borders.** `.bb-card` uses `box-shadow: none`; depth
  comes from a 1px `var(--border)` line plus `var(--surface-2)` on
  `var(--surface-0)`, not shadows or gradients.
- **Security states are always visually loud.** Quarantine and
  blocked/rejected states use the danger (`--danger*`) family with an icon
  (`gpp_maybe`) — never a quiet gray badge.
- **Human-approval messaging stays visible.** `theme.shell()` renders
  "Human approval: nothing sends without you" in the header on every page
  (below 1100px it is in the menu drawer, where it is always shown).
  Any new send/approve flow must keep restating what the AI can and
  cannot do (§8).

- **One obvious next step.** One filled button in a view; the rest are outlined,
  plain words, or under a **More** menu. No place or action is shown twice.
- **Text is high on the screen.** One row of controls above a list, two short lines
  above a mail. A bar that stays in view never covers what is under it.

---

## 2. Themes and design tokens

MailForge does not define colours. They come from the **shared theme
folder** `src/mailforge/ui/static/ui-theme/`, the **ForgeUI** (ThemeForge) drop-in
bundle every app uses: the theme runtime, the tokens for every theme, the
NiceGUI/Quasar adapter, the component layer, and `VERSION` (`ThemeForge <version>
<digest>`) plus `files.json` (a sha256 for every file). **Never edit a file in that
folder.** The folder is written whole by `python -m forgeui vendor`, driven by the
manifest `forgeui.json` at the repository root (it names the folder, the accepted
version `2.1`, the adapter `quasar`, and the app's theme settings). Nothing else
changes: the folder is served at `/mf-theme/` with `no-cache`, so a new copy is live on
the next page load.

To update the bundle (no private registry, no copy-paste):

```bash
uv pip install "forgeui @ git+https://github.com/LaserLloyd/ThemeForge@v2.1.0"   # the release forgeui.json accepts (not PyPI)  # scrub-check: allow (public repo URL)
python -m forgeui vendor            # replace the folder, verified against files.json, VERSION last
python -m forgeui vendor --check    # exit 1 on drift (CI and tests/unit/test_forgeui_vendor.py run this)
# offline: python -m forgeui vendor --source <ThemeForge checkout, ui-theme folder, zip or wheel>
```

`forgeui` is a development tool, not a dependency of MailForge. A hand-edited bundle file
is refused unless you pass `--force`; MailForge's own CSS belongs in `theme.py`, not in the
bundle (an app-owned overlay file would go under `extra_files` in `forgeui.json`, never
appended into a bundle file).

MailForge's own settings are in **one place**, `forgeui.json` `settings`: the picker's
themes and order (the six original core themes, the new Slate, High Contrast and High
Contrast Light, then Night Red), the default for a new browser (`midnight-gold`) and the
storage key (`mailforge.theme`). `theme.THEME_SETTINGS` reads them and writes them onto the
runtime's `<script>` tag. The package carries a byte copy of the manifest,
`src/mailforge/ui/forgeui.json` (the wheel, the container image and the frozen build have
no repository root); after editing `forgeui.json`, run
`cp forgeui.json src/mailforge/ui/forgeui.json` (a test fails if they differ). A theme added
to the list needs a service restart. Opt-in themes (`electric-yellow`, `laserlloyd*`) are <!-- scrub-check: allow (public theme id) -->
offered only if listed there.

Component CSS in `theme.py` and inline styles in page files read **contract
tokens only**, never a literal colour:

| Token | Usage |
|---|---|
| `--surface-0` | Page/body background, full-window reader background. |
| `--surface-1` | Header, sidebar drawer, AI drawer, reader sticky header, metric cells. |
| `--surface-2` | Cards (`.bb-card`), rows (`.bb-row`), stat chips, sync chip. |
| `--surface-3` | Hover state for nav buttons/rows; badge default background. |
| `--surface-sunken` | Quasar outlined-field background, theme picker. |
| `--text-primary` / `--text-secondary` / `--text-tertiary` | Body copy / metadata and labels / timestamps and muted icons. Make text quieter with a lower tier, never with opacity. |
| `--text-link` | Links, accent-tinted text and icons. |
| `--accent`, `--accent-subtle` | Active-nav and selected-row borders, `color=primary` / their wash backgrounds. |
| `--border`, `--border-strong` | Default 1px border / hover border, badge border, dividers. |
| `--bubble-user-*`, `--bubble-assistant-*` | Chat bubbles (bg, text, border). |
| `--success*`, `--warning*`, `--danger*`, `--info*` | State colours: the bare token is a fill, `-text` is for text and icons, `-subtle` a background, `-border` an edge. |
| `--radius-sm` / `--radius-md` / `--radius-lg` | Radii; `--radius-md` is the standard. |
| `--font-sans` / `--font-mono` | UI text / code blocks, `.bb-mono`, `<code>`/`<pre>`. |

The settings and setup pages also load the bundle's component layer (`ui-components.css`):
`.ui-settings-page`, `.ui-setting` rows, `.ui-savebar`. The bundle's `ui-components.js` is not
loaded: NiceGUI owns the DOM, so `settings_kit.py` writes the same markup and does the
behaviour in Python.

An outlined or text button uses `color=positive|negative|warning` as usual; `theme.py` gives
it the `-text` shade there, because the fill shade is too light on Paper and Daylight.

Pages that pass a status tone by name (`"warning"`, `"error"`, `"success"`,
`"accent-hover"`, ...) resolve it with `theme.tone_text(tone)` for text or an
icon and `theme.tone_border(tone)` for an edge, so light themes stay readable.

---

## 3. Typography

Two stacks, no others: `var(--font-sans)` (Inter) for chrome/prose,
`var(--font-mono)` (JetBrains Mono) for anything that reads as *data* —
guardrail-flag JSON, provenance/thread rows (`.bb-mono` in `detail.py`,
`activity.py`), raw audit fields. There's no type-scale variable; sizes are
inline `.style("font-size: …")` — match these rather than inventing new
ones:

| Size | Weight | Where |
|---|---|---|
| `18px`–`20px` | `700`–`800` | The subject of an open mail (`subject_label(..., full=True)`), the page's most important line. |
| `16px`–`17px` | `700`–`800` | Dashboard card-section titles ("Needs a reply", etc.), empty-state headlines. |
| `13px`–`13.5px` | `400`–`700` | Body: list-row subjects (`.bb-subject`), message body (`markdown.plain_text`), row sender names. |
| `12px`–`12.5px` | `400`–`600` | Secondary descriptive text: reader notes, provenance rows, sender/time lines. |
| `11px`–`11.5px` | `400`–`600` | Metadata: snippets, `.bb-badge` text (`11.5px`), stat-chip labels. |
| `10.5px` | `400` | Smallest text in the system: row timestamps in the dense mail list. |

Never go below 10.5px, and keep sub-12px sizes for timestamps/badges/
snippets only — never a subject or primary label.

---

## 4. Layout

### `theme.shell()`

Every page wraps its content in `theme.shell(active, title, bridge=None,
store=None, max_width=1280)`:

```python
with theme.shell("mail", title="Inbox", bridge=bridge, store=store):
    ...page content...
```

It applies the palette, builds the left drawer (from the module-level `NAV`
list), builds the header (title, the approval note, when mail was last checked, a
button to check now, whether the AI answers), then yields the content column
(`bb-main-column`). The column is `PAGE_WIDTH` (1500px) on **every** page, so all pages
start at the same left edge; `max_width` only narrows what is in it. Page code only
fills that column, and sets no width of its own.

### Sidebar

`ui.left_drawer(value=None, fixed=True).props(":breakpoint=1100 :width=210")`
— below 1100px it is an overlay, toggled by the menu button (`.bb-menu-btn`). It is the
only place that lists the pages. Add pages to `NAV` in `theme.py`, not by hand-building
a nav button in a page file.

### Content column and card grid

Cards use a flex-wrap row with `flex: 1 1 400px` so 1–3 columns reflow as
the window narrows:

```python
with ui.row().classes("w-full items-stretch").style("gap: 14px; flex-wrap: wrap"):
    with ui.card().classes("bb-card").style("padding: 14px; flex: 1 1 400px; min-width: 0"):
        ...
```

Always pair `flex: 1 1 400px` with `min-width: 0` — otherwise long
unbroken text (an address, a subject) can force the item wider than its
basis and break the wrap.

### Mail workspace (split pane)

`.bb-mail-workspace` is one bordered grid (`minmax(300px, 400px) minmax(0, 1fr)`): the
list column `.mf-listcol` with its selection bar and `.bb-mail-list`, and the reader
`.bb-mail-pane`. Each scrolls on its own. When the page has less than 780px it becomes one
pane: `mail.py` adds `.has-selection` when a mail is open, and CSS shows the list or the
mail, never both. Whatever belongs to the list (`mf-listchrome`) goes with it.

### Widths

- **1100px**: the sidebar becomes a drawer; every target is at least 44px high.
- **Container widths** (`@container page`, 899px and 779px): the control row wraps, the
  split pane becomes one pane. Prefer these to screen widths.
- **760px**: list rows keep one action and **More**; the open mail's buttons become a bar at
  the bottom edge (`.mf-reader-actions`), after the text in the page and never over it.

---

## 5. Components

**`.bb-card`** — base surface (`var(--surface-2)`, 1px border, 12px
radius, no shadow). Use for any self-contained block.

```python
with ui.card().classes("w-full bb-card").style("padding: 12px; gap: 6px"):
    ui.label("Attachments (2)").style("font-weight: 700")
```

**List rows stay quiet.** In `.bb-mail-list` a row is text first: sender, reason and time on one line, subject,
one line of content. Its actions are plain words (`triage_view.action_button(..., quiet=True)`), shown under the
pointer or the focus on a desktop and as one 44 px line on a phone. Only one button in a view is filled (Done in the
reader). A tone (`mf-why--late`) is used only for something past its date, always with the word that says so.
Whatever hides behind an open mail on a phone carries `mf-listchrome`.

**`.bb-row`** — clickable list row (inbox rows, dashboard mini-rows). Same
surface as a card plus pointer cursor and hover (`--surface-3` /
`--border-light`). Add `.bb-row--selected` for the open row (accent border
+ tinted background). Build on `ui.element("div")`, not `ui.card()` — cards
carry Quasar shadow/ripple assumptions that fight the flat style.

```python
with ui.element("div").classes("bb-row w-full").on(
    "click", lambda _e, i=message_id: ui.navigate.to(f"/mail?message_id={i}")
):
    ...
```

**One control row (`triage_view.view_tabs`, `tab_row`).** New mail, the tabs with their
counts, **Filter**, search. A narrower view is picked in Filter and shown as a chip that
can be closed. Other pages use `tab_row(name, options, current, url)` for their own tabs.

**Open mail (`mail.py`, `_reader_triage`).** Reply, AI draft, Done, Until and **More**, then
one quiet line (`.mf-quiet`) with what the mail needs and its tags. Entries of a menu are
`TV.menu_entry(label, icon, on_click, hint=...)`, with the key on the right. Deleting always
shows the Undo bar.

**Page parts for the other pages** (all in `theme.py`):

| Part | Use |
|---|---|
| `theme.note(text)` | One quiet line that explains a page. |
| `theme.empty(icon, title, text)` | A page or list with nothing in it: say what will appear. |
| `.mf-h`, `.mf-bar`, `.mf-bar__end` | A heading in a page; a row of controls, its end aligned right. |
| `.mf-counts` | Numbers about a page on one quiet line, not as tiles. |
| `.mf-list` with `.bb-row--still` | A plain list in one card, for rows that open nothing. |
| `.mf-editor` | The reply being written: head, text, checks, one foot with its actions. |

**`.bb-badge`** (+ `theme.badge()`, `theme.state_badge()`,
`theme.risk_badge()`, `theme.quarantine_badge()`,
`theme.screening_badge()`) — never hand-write a badge
span. `kind` is one of `""` / `"accent"` / `"success"` / `"error"` /
`"warning"`, each an `.bb-badge--{kind}` modifier tinting bg+border+text
together.

```python
theme.badge("shop", "accent")
theme.state_badge(draft["state"])   # PENDING/APPROVED/SENT/... -> colored pill
theme.risk_badge(injection_score)   # "risk 0.42" green/amber/red, or None
theme.quarantine_badge()            # always "Quarantined", error kind
theme.screening_badge(status)        # content / questionable / spam state
```

`risk_badge` returns `None` (renders nothing) for a missing score — no
placeholder badge, no `if` guard needed at the call site.

**`.bb-bubble`** — the original mail on the draft-detail page
(`bb-bubble--bot`). The reply is not a bubble but the editor card.

```python
with ui.element("div").classes("bb-bubble bb-bubble--bot w-full"):
    markdown_ui.plain_text(sanitized_body)
```

The AI assistant drawer (`assistant.py`) has its own pair,
`.bb-chat-message` / `--user` / `--assistant`, inside `.bb-chat-scroll`.

**`.bb-sticky-actions`** — keeps the last row of a long editor in view, on its own ground.
Only on the draft's own page; inside the reader the foot scrolls with the text.

**Header status** — `_sync_widget` (mail) and `_health_dot` (AI) are a dot with words
("Mail checked 2 min ago", "AI ready"); on a phone the dot alone, with its name for a
screen reader. A press opens the full sentence. Pages get them by passing `bridge` and
`store` to `shell()`.

### Settings

`settings_kit.py` holds the parts; `pages/settings/` one file per section; the section list,
its icons, hints and the search entries are in `pages/settings/__init__.py`. Rules:

- **A row is a name, one line of help and one control.** Use the kit's rows
  (`switch_row`, `select_row`, `text_row`, `number_row`, `textarea_row`, `choices`).
- **Switches and menus save at once** and say *Saved*. Text saves when the field is left.
- **A refused value stays in the field**, with the reason under it and *Put back the saved
  value*. The stored setting is not touched.
- **Values that only work together are one group** (`kit.SaveGroup`): *Test connection*,
  *Discard changes*, *Save changes*. Nothing is stored before Save.
- **Facts are facts** (`kit.facts()`), not switched-off controls; a command to run is
  `kit.command()`, with Copy.
- **Adding something is behind its button** (`kit.add_panel`). Removing asks first or gives Undo.
- A new setting needs a search entry in `INDEX`; `tests/unit/test_settings_standard.py`
  checks the list.
- Styles go in `static/mf-settings.css`, every selector under `#mf-settings`, tokens only.
- A starting value goes in `defaultValue`: Vue puts a bound `value` back on every update and
  would undo what is being typed.

---

## 6. Subjects (IMPORTANT)

**Email subjects are never single-line-ellipsized.** A truncated subject
can hide the one word that changes an email's meaning ("URGENT", "NOT", a
reference number). Always render subjects through `theme.subject_label()`
or `theme.clean_subject()` — never a raw `ui.label` with
`nowrap`/ellipsis.

```python
def subject_label(subject: Any, *, full: bool = False, style: str = "") -> ui.label:
    """Render an email subject that is never silently truncated.

    Lists get a 2-line clamp with the full subject in a tooltip; readers
    (``full=True``) wrap without limit.
    """
```

- **Lists** (`subject_label(subject)`, `full=False`, default) — applies
  `.bb-subject` (`-webkit-line-clamp: 2`, `overflow: hidden`) and attaches
  a `ui.tooltip(text)` with the complete subject. Nothing is lost, just
  deferred to hover.
- **Readers** (`subject_label(subject, full=True)`) — applies
  `.bb-subject--full` (`white-space: normal`, no clamp): the subject wraps
  onto as many lines as it needs. Used for the full-window reader title and
  the draft-detail header.
- **`clean_subject(subject)`** is the string-only half: unfolds header line
  breaks, collapses whitespace, returns `"(no subject)"` for empty input.
  `subject_label` calls it internally — call it directly only when you need
  the plain string (e.g. building a reply subject).

| Class | Behavior | Use for |
|---|---|---|
| `.bb-subject` | 2-line clamp, wraps, `overflow-wrap: anywhere` | List-row subjects (paired with a tooltip via `subject_label`) |
| `.bb-subject--full` | No clamp, wraps freely | Reader/detail-page subjects (`subject_label(..., full=True)`) |
| `.bb-clip-1` | Single line, ellipsis | **Senders and snippets only** — from-name, body snippets, filenames, "→ recipient" lines. **Never a subject.** |

If a tight layout tempts you to write
`ui.label(subject).classes("bb-clip-1")` — that's the bug this section
exists to prevent. Use `theme.subject_label()` instead.

---

## 7. State colors

`theme.state_badge()` is the one place the draft-state → color mapping
lives:

```python
kinds = {
    "PENDING": "accent", "APPROVED": "success", "SENT": "success",
    "REJECTED": "error", "BLOCKED": "error",
    "DEFERRED_NO_LLM": "warning", "DRAFT": "",
}
```

(States are shown in sentence case; `DEFERRED_NO_LLM` displays as "Deferred".) Pending work is accent
("needs you"); anything sent or explicitly approved is `--success`;
anything that cannot proceed (rejected, or blocked by a guardrail) is
`--danger`; anything waiting on an unavailable resource is `--warning`. `DRAFT` (untouched) gets the neutral badge — it hasn't earned a
color yet.

### Quarantine

Always the error family, always paired with the `gpp_maybe` icon and an
explanation — never a silent badge:

```python
with ui.card().classes("w-full bb-card").style("padding: 12px; border-color: var(--danger-border)"):
    ui.icon("gpp_maybe", size="22px").style("color: var(--danger-text)")
    ui.label("Quarantined: it tries to give orders to an AI").style(
        "font-weight: 800; color: var(--danger-text)"
    )
```

`theme.quarantine_badge()` (`"Quarantined"`, error kind) is the compact
list-row form; the full card treatment (reason + "Release" button) belongs
in the message reader.

### Injection-risk thresholds

`theme.risk_badge(risk)` renders `"risk {v:.2f}"`, bucketed inline:

| Score | Kind | Color |
|---|---|---|
| `< 0.5` | `success` | green |
| `0.5 – 0.85` | `warning` | amber |
| `>= 0.85` | `error` | red |

`None`/non-numeric returns `None` (nothing rendered) — don't add a
placeholder badge for a missing score; its absence already communicates
"not scored."

### Inbound screening and links

Potential spam uses the warning family; Potential issue and Spam use the
error family. In the full reader each gets an icon, reason, explicit statement
that no AI can read it, and alignment actions. `CONTENT` is success-colored.

Inbound email must call `markdown_ui.reader(..., allow_links=False)`. Do not
resolve `[link_N]` targets or create an anchor in any inbound-mail view. Always
show the direct-site instruction: for login, account, payment, renewal, or
security actions, the user opens the provider's known site independently.

---

## 8. Voice & microcopy

- **Sentence case everywhere**: headings, buttons, badges, table heads. No capitals for
  weight.
- **Buttons are verbs**: `"Reply"`, `"Release"`, `"Save changes"`, `"Change password"`.
  A button that opens a dialog before it acts ends in "…" (`"Send…"`, `"Until…"`).
- **Plain words.** Name what a person sees ("Incoming mail server"), not the config key.
- **Security copy is short, factual, and names the mechanism**, not just
  the conclusion:
  - `"No AI (local, hosted or an agent) can read this message until you
    release it. Reading it here is safe."`
  - `"Links shown as RESOLVED targets (you see real URLs; the LLM never
    did)."`
  - `"Sanitized content. Remote images, scripts, and active content are
    never loaded."`
  - `"Attachments are stored locally and are never read by any AI. Open
    them only if you trust the sender."`
- **Always state what the AI can/cannot do.** The permanent header note
  (`"Human approval: nothing sends without you"`) is the anchor, and success states echo it (`"Draft saved; guardrails
  passed. Nothing was sent."`).
- **Errors state the resulting state, not just failure**:
  `"Send failed after approval: {e}. The draft is back in Pending for
  review/retry."` — never leave the user unsure whether something sent.
- **Pluralize numbers where cheap**:
  `f"Review {pending} AI draft{'s' if pending != 1 else ''}"`.

---

## 9. Accessibility

- **Contrast comes from the theme, not from this app.** Every theme's text
  tiers are contrast-checked on its surfaces by the theme repository, so use
  the tiers as meant: `--text-secondary` on `--surface-2` is the standard
  body/card pairing; `--text-tertiary` is for genuinely secondary decoration
  only (timestamps, muted icons, disabled affordances) — never the sole copy
  of an important fact. State text uses the `-text` tier (`theme.tone_text`).
- **Tooltips carry the full content whenever something is clamped.** This
  is load-bearing for `.bb-subject`'s 2-line clamp: `subject_label()`
  always attaches a `ui.tooltip(text)` with the untruncated subject in list
  form. Give any new clamped/truncated element the same treatment —
  clamping is a layout affordance, not a way to drop information. The
  header's status follows the same idea.
- **Icon-only buttons always get a `.tooltip(...)`** (e.g.
  `ui.button(icon="download", ...)`, `ui.button(icon="mark_email_unread",
  ...)`) — never ship an icon-only control without a hover/focus label.
- **Keyboard/focus rides on Quasar's defaults** — buttons, inputs, tabs,
  the drawer toggle keep native focus rings and `Enter`/`Space`
  activation; don't add `outline: none` when reskinning a component. The
  mail page has keys of its own (`?` lists them; `/` is the search there and in
  Settings). Escape closes what is on top first: a menu, a dialog, then the mail.
- **Color is never the only signal.** `state_badge` always renders the
  state name as text alongside its color; quarantine always pairs red with
  the `gpp_maybe` icon and a sentence; unread mail pairs the accent color
  with an icon change (`mark_email_unread` vs `mail`, or a filled vs
  transparent `circle` in `mail.py` rows).
