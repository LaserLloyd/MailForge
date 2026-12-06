"""Configuration schema (build spec §8).

Layered precedence via pydantic-settings: defaults < TOML < env < CLI.
Secrets (passwords/tokens) are NEVER stored here — they live in the OS
keyring (see ``secrets.py``) under service names derived from the account
``name``. In-memory secrets are ``SecretStr`` and never serialised.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import tomli_w
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from .paths import config_file, default_db_path

_SITE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


class SiteConfig(BaseModel):
    """One business/brand ("site"). Every mailbox belongs to exactly one site;
    RAG retrieval, response templates, and the OpenClaw bridge are site-scoped.
    New sites need only a ``[sites.<id>]`` entry here — the DB migrates itself."""

    name: str
    # Site-specific hard rule injected into the worker drafting prompts
    # ({{SITE_RULE}}). Keep it short and factual — it is a guardrail, not lore.
    guidance: str = "Do not invent business facts; if context is missing, say so."
    # ``content_only`` is a deterministic pre-AI gate for public creator
    # inboxes: messages default to review unless related to expected content.
    # ``standard`` preserves the original classification workflow.
    screening_mode: Literal["standard", "content_only"] = "standard"
    triage_guidance: str = ""
    # content_only screening vocabulary: regex fragments for mail that IS about
    # this site (content_terms) and for the site's own brand names (brand_terms,
    # used to catch forged "from ourselves" mail). Both extend the packaged
    # generic vocabulary; empty lists mean "generic only".
    content_terms: list[str] = Field(default_factory=list)
    brand_terms: list[str] = Field(default_factory=list)

    # --- managed site knowledge (knowledge/handbooks.py) ---------------------
    # Local folder holding this site's canonical public copy: either an
    # ``llms.txt`` + ``llms-full.txt`` pair, or HTML/Markdown pages. Empty =>
    # the site has no managed handbook and is skipped by knowledge refreshes.
    knowledge_root: str | None = None
    # Markdown policy header prepended to both generated documents. It is the
    # bot's non-negotiable rule sheet; ``{source_digest}`` is substituted with
    # the digest of the canonical sources. Required to generate a handbook.
    policy_file: str | None = None
    # Explicit page allowlist (relative paths, in output order). Empty =>
    # auto-discover every .html/.htm/.md file under ``knowledge_root``.
    knowledge_pages: list[str] = Field(default_factory=list)
    # Fail closed: generation aborts when any of these pages is missing.
    knowledge_required_pages: list[str] = Field(default_factory=list)
    # Case-insensitive regexes; ANY match drops that block from the full text.
    # This is how a site keeps facts the bot must not resolve autonomously
    # (placeholders, exact digests, disputed deadlines) out of bot knowledge.
    knowledge_exclude_patterns: list[str] = Field(default_factory=list)
    # Optional override for the sentence introducing the full-text section.
    knowledge_intro: str = ""
    # Agent workspace folder receiving SITE-HANDBOOK.md (absolute or ~-relative).
    # Empty => the handbook is not copied anywhere.
    openclaw_workspace: str | None = None
    # Public base URL, used for "Public URL:" lines in page mode.
    site_url: str = ""


DEFAULT_SITES: dict[str, SiteConfig] = {
    "main": SiteConfig(
        name="Main",
        guidance=(
            "Do not invent prices, stock, availability, delivery dates, "
            "technical tolerances, licensing terms, or commitments. If the "
            "answer is not in the provided context, say that human review is "
            "needed."
        ),
    ),
}


class IMAPAccount(BaseModel):
    name: str
    site_id: str = "main"
    host: str
    port: int = 993
    username: str
    auth_method: Literal["password", "xoauth2"] = "xoauth2"
    folders: list[str] = Field(default_factory=lambda: ["INBOX"])
    poll_interval_s: int = 30
    # Optional per-account SMTP override for mailboxes on a different provider
    # than the global [smtp] relay. Empty host => use the global relay.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True
    # Optional signature for this mailbox; empty => the global one is used.
    signature: str = ""

    @field_validator("site_id")
    @classmethod
    def _site_shape(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if not _SITE_ID_RE.match(v):
            raise ValueError("site_id must be a short lowercase slug (a-z, 0-9, -, _)")
        return v


class SMTPAccount(BaseModel):
    host: str
    port: int = 587
    username: str
    starttls: bool = True


class LLMSettings(BaseModel):
    # Any local OpenAI-compatible server (LM Studio's default port shown).
    # For a StudioForge gateway use ``127.0.0.1:1234`` (the OpenAI API); the
    # StudioForge *panel* is a different port and does not serve ``/v1``.
    #
    # MODEL IDS. The defaults below are LM Studio catalogue ids. A StudioForge
    # server names its models ``publisher/repo/stem`` (three path segments, e.g.
    # ``unsloth/Qwen3.8-27B-GGUF/Qwen3.8-27B-Q5_K_S``) and answers an id it does
    # not know with HTTP 404, so against StudioForge you MUST set ``chat_model``
    # (and ``embedding_model``) to ids it lists. ``mailforge llm-check`` and the
    # Models page say so explicitly when the configured id is not served.
    lm_studio_host: str = "localhost:1234"
    chat_model: str = "qwen/qwen3.6-35b-a3b"
    embedding_model: str = "text-embedding-nomic-embed-text-v1.5"
    ttl_seconds: int = 1800
    context_length: int = 8192
    # Name of the environment variable holding the server's API key. When that
    # variable is set the key is sent as ``Authorization: Bearer <key>`` on every
    # request to ``lm_studio_host`` (probe, model list, chat, embeddings). The
    # key itself is never stored in config.toml, logged, or shown. The shared
    # name ``STUDIOFORGE_API_KEY`` is also honoured as a fallback.
    api_key_env: str = "MAILFORGE_LLM_API_KEY"

    # --- API model (optional; see llm/providers.py) ---------------------------
    # "local" = the server above does all chat work. "api" = a hosted
    # OpenAI-compatible model does it (triage, drafts, revisions, translation),
    # with the local server as fallback when ``fallback_to_local`` is on.
    # Embeddings always use the local server. The API key lives in the OS
    # keyring (Settings → AI model); ``cloud_key_env`` may override it.
    primary: Literal["local", "api"] = "local"
    api_preset: str = ""
    api_base_url: str = ""
    api_model: str = ""
    api_extra_body: dict[str, Any] = Field(default_factory=dict)
    cloud_key_env: str = "MAILFORGE_CLOUD_API_KEY"
    fallback_to_local: bool = True


class SecuritySettings(BaseModel):
    recipient_allowlist_domains: set[str] = Field(default_factory=set)
    recipient_block_domains: set[str] = Field(default_factory=set)
    link_allowlist_domains: set[str] = Field(default_factory=set)
    require_human_approval: bool = True  # MUST be True (invariant)
    autosend_allowed: bool = False  # MUST be False (invariant)
    prompt_guard_threshold: float = 0.85
    pii_block_categories: list[str] = Field(
        default_factory=lambda: ["US_SSN", "CREDIT_CARD", "IBAN_CODE"]
    )
    crossthread_ngram_n: int = 6
    crossthread_embedding_threshold: float = 0.85
    approvals_per_hour: int = 60  # UI rate-limit (§9)
    # --- inbound quarantine (prompt-injection containment) -------------------
    # Messages whose ingest-time injection score >= threshold are QUARANTINED:
    # no LLM (classify/draft/revise) ever sees their content, and the OpenClaw
    # bridge returns metadata only (never the body) until a human releases the
    # message in the local UI. 0 disables scoring-based quarantine.
    quarantine_enabled: bool = True
    quarantine_threshold: float = 0.85
    # --- attachment ingest caps ----------------------------------------------
    attachment_max_bytes: int = 15 * 1024 * 1024  # per file
    attachment_max_count: int = 25  # per message
    # --- deleting mail at the provider ---------------------------------------
    # A UI delete always moves the message to the LOCAL, reversible Trash. This
    # setting decides what additionally happens on the IMAP server:
    #   "trash"   — MOVE the message to the account's Trash/Deleted folder. The
    #               provider copy is recoverable from there. Falls back to
    #               "expunge" only when the server exposes no such folder.
    #   "expunge" — flag \\Deleted and EXPUNGE. NOT recoverable.
    #   "off"     — never touch the provider mailbox (pre-0.4 behaviour).
    server_delete_mode: Literal["off", "trash", "expunge"] = "trash"
    # Local Trash is a holding box, not a graveyard: spam/scam mail is deleted
    # on the next sweep with no holding period, everything else after this many
    # days — locally AND at the provider, per server_delete_mode above.
    trash_retention_days: int = 60
    # --- phishing: display-name brand impersonation --------------------------
    # Extra brands (hosting provider, registrar, bank...) whose name in a
    # display name is only genuine from the listed domains (or subdomains).
    # Merged with the packaged list (PayPal, DocuSign, GitHub, ...); an empty
    # domain list marks a role name no real sender uses ("voicemail").
    #   [security.impersonated_brands]
    #   "example hosting" = ["examplehost.com"]
    impersonated_brands: dict[str, list[str]] = Field(default_factory=dict)


# Subject lines GitHub uses for account/credential/security events. These are
# the mails that signal a compromised account, so the GitHub rule must never
# file them away with CI noise: they go to POTENTIAL_ISSUE instead.
GITHUB_SECURITY_SUBJECTS = (
    r"(?i)^\s*\[github\]\s+(?:a\s+(?:new\s+)?(?:public|ssh|gpg|deploy)\s+key|"
    r".*(?:personal\s+access\s+token|oauth\s+app(?:lication)?|github\s+app|"
    r"two-factor|2fa|recovery\s+codes?|password|sign[ -]?in|verify\s+your\s+device|"
    r"requesting\s+updated\s+permissions|security\s+(?:advisory|alert|key)|"
    r"email\s+address|third-party|sudo|authenticat))|"
    r"\b(?:dependabot\s+alert|security\s+advisory|secret\s+scanning|"
    r"vulnerabilit(?:y|ies)\s+(?:found|alert))"
)


class CategoryRule(BaseModel):
    """A deterministic sender rule that files mail into its own category.

    Matching mail is stored with screening status FILED (kept out of the
    Inbox, withheld from every AI path, never sent to the model) and a rule
    classification with ``category``, which the Mail page lists as its own
    View/Tag entry. Subjects matching ``exempt_subject_regex`` (security and
    account notices) are NOT filed: they get ``exempt_status`` instead so a
    human sees them. Mail whose provider authentication contradicts the
    sender domain never matches. A ``[[category_rules]]`` table in config.toml
    REPLACES the default list (GitHub, receipts, payments, site logins).

    ``match_any_sender`` rules match on the subject alone, for any sender
    whose own domain authenticated, and only after the forgery, phishing,
    learned-label and spam checks found nothing.
    """

    name: str
    label: str
    category: str
    from_domains: list[str] = Field(default_factory=list)
    from_addrs: list[str] = Field(default_factory=list)
    list_id_suffixes: list[str] = Field(default_factory=list)
    subject_regex: str = ""
    exempt_subject_regex: str = ""
    # X-GitHub-Reason values that are always exempt (e.g. security_alert).
    exempt_reasons: list[str] = Field(default_factory=list)
    exempt_status: Literal["POTENTIAL_ISSUE", "POTENTIAL_SPAM"] = "POTENTIAL_ISSUE"
    priority: int = Field(default=1, ge=0, le=5)
    require_authenticated: bool = True
    sites: list[str] = Field(default_factory=list)  # empty = every site
    enabled: bool = True
    # Subject rules (receipts, payments, logins) match ANY sender by
    # ``subject_regex``. They are weaker evidence than a sender rule, so they
    # only file mail that already passed the forgery, phishing and spam checks
    # and whose sender domain authenticated (SPF/DKIM/DMARC pass).
    match_any_sender: bool = False

    @model_validator(mode="after")
    def _any_sender_needs_subject(self) -> "CategoryRule":
        if self.match_any_sender and not self.subject_regex:
            raise ValueError("a match_any_sender rule needs a subject_regex")
        return self

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = str(value or "").strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value):
            raise ValueError("category rule name must be a short lowercase identifier")
        return value

    @field_validator("category")
    @classmethod
    def _category(cls, value: str) -> str:
        value = str(value or "").strip().upper()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,31}", value):
            raise ValueError("category must be an upper-case identifier")
        if value == "SPAM":
            raise ValueError("use spam screening, not a category rule, for SPAM")
        return value

    @field_validator("from_domains", "from_addrs", "list_id_suffixes", "sites", "exempt_reasons")
    @classmethod
    def _lower_list(cls, value: list[str]) -> list[str]:
        return [str(v).strip().lower() for v in value or () if str(v).strip()]

    @field_validator("subject_regex", "exempt_subject_regex")
    @classmethod
    def _regex(cls, value: str) -> str:
        value = str(value or "")
        if value:
            try:
                re.compile(value)  # fail at load, not at ingest
            except re.error as e:
                raise ValueError(f"invalid regex: {e}") from e
        return value


GITHUB_RULE = CategoryRule(
    name="github",
    label="GitHub",
    category="GITHUB",
    from_domains=["github.com"],
    list_id_suffixes=["github.com"],
    exempt_subject_regex=GITHUB_SECURITY_SUBJECTS,
    exempt_reasons=["security_alert"],
    priority=1,
)


#: Never file a reply or forward someone wrote to you.
_NOT_A_REPLY = r"(?i)^(?!\s*(?:re|fw|fwd|aw|wg|回复|答复|転送)\s*[:：])"

RECEIPTS_RULE = CategoryRule(
    name="receipts",
    label="Receipts",
    category="RECEIPTS",
    match_any_sender=True,
    subject_regex=_NOT_A_REPLY + (
        r".*\b(?:receipt|invoice|order\s+(?:confirm(?:ed|ation)|#|no\.?|number|received"
        r"|shipped|has\s+shipped)|your\s+order|purchase\s+confirm(?:ed|ation)"
        r"|thanks?\s+(?:you\s+)?for\s+your\s+(?:order|purchase))"
    ),
    priority=1,
)
PAYMENTS_RULE = CategoryRule(
    name="payments",
    label="Payments",
    category="PAYMENTS",
    match_any_sender=True,
    subject_regex=_NOT_A_REPLY + (
        r".*\b(?:payments?\s+(?:received|sent|confirm(?:ed|ation)|successful|processed"
        r"|failed|declined|due|reminder|scheduled|method)|you(?:'ve|\s+have)?\s+(?:been\s+)?paid"
        r"|payout|refund(?:ed)?|you(?:r)?\s+(?:were|was|have\s+been)\s+charged|billing"
        r"|subscription\s+(?:renew|confirm|cancel|receipt)|auto-?renew|upcoming\s+(?:charge|renewal)"
        r"|direct\s+debit|bank\s+transfer)"
    ),
    priority=2,
)
LOGINS_RULE = CategoryRule(
    name="logins",
    label="Site logins",
    category="LOGINS",
    match_any_sender=True,
    subject_regex=_NOT_A_REPLY + (
        r".*(?:\bsign(?:ed)?[ -]?in\b|\blog(?:ged)?[ -]?in\b|verification\s+code"
        r"|verify\s+your\s+(?:email|e-mail|account|device|identity|address)"
        r"|confirm\s+your\s+(?:email|e-mail|account|address)|one[- ]time\s+(?:code|pass)"
        r"|security\s+code|\bOTP\b|\b2FA\b|two[- ]factor|password\s+reset"
        r"|reset\s+your\s+password|magic\s+link|new\s+device|\buse\s+\d{4,8}\s+to\b"
        r"|login\s+code|access\s+code)"
    ),
    priority=3,
)


def default_category_rules() -> list[CategoryRule]:
    return [
        rule.model_copy(deep=True)
        for rule in (GITHUB_RULE, RECEIPTS_RULE, PAYMENTS_RULE, LOGINS_RULE)
    ]


class StyleSettings(BaseModel):
    style_guide_paths: list[str] = Field(default_factory=list)
    context_doc_paths: list[str] = Field(default_factory=list)
    signature: str = ""
    tone: str = "professional"


class ComposeSettings(BaseModel):
    """Composer defaults. ``signature`` is the name that fills the
    ``{{signature}}`` placeholder in response templates and the composer;
    empty (the default) leaves the placeholder for the user to fill in."""

    signature: str = ""


class OpenClawSettings(BaseModel):
    """Optional 'OpenClaw link'. The app is a free-standing LM Studio client;
    everything here is additive and OFF/empty by default.

    OpenClaw (which runs the overall system) plugs in two ways:

    * **Prompt updates** — drop updated ``<name>.txt`` templates into
      ``prompt_override_dir`` (see :func:`paths.prompt_override_dir`); they win
      over the packaged defaults with no restart. ``enabled=False`` ignores the
      override dir entirely.
    * **Heavy lifting when online** — point ``heavy_lift_base_url`` at any
      OpenAI-compatible endpoint OpenClaw exposes (a cloud model it has keys
      for). When set AND reachable, the *draft* step uses it; on any error it
      falls back to the local LM Studio model, so a missing/offline link never
      breaks the app. The API key is read from the env var named by
      ``heavy_lift_key_env`` (kept out of config/keyring so OpenClaw owns it).

    Empty ``heavy_lift_base_url`` => pure standalone on local LM Studio.
    """

    enabled: bool = True
    prompt_override_dir: str = ""  # "" => paths.prompt_override_dir() default
    heavy_lift_base_url: str = ""  # e.g. "http://127.0.0.1:1234/v1"; "" => local only
    heavy_lift_model: str = ""
    heavy_lift_key_env: str = "MAILFORGE_HEAVY_KEY"
    # --- agent-relayed send: REMOVED. The bridge has no send action any more; these
    # three keys are only read so older config files still load. They do nothing.
    agent_send_enabled: bool = False
    agent_send_per_hour: int = 10
    agent_send_token_ttl_s: int = 900
    # New emails an agent may save as drafts per rolling 24 h (bridge ``compose``).
    # Drafts only — a human sends them from Compose. 0 turns agent compose off.
    agent_compose_per_day: int = Field(default=20, ge=0)


class TranslationSettings(BaseModel):
    """Automatic translation of incoming mail that is not in English.

    Runs on the AI model chosen under ``[llm]`` (local, or the API provider set
    as primary; ``local_only`` pins it to the local server), never the OpenClaw
    heavy-lift link. The output
    is display-only: it is stored apart from the message, shown to the person
    as plain text under the original, and never handed to drafting, triage,
    knowledge search or the agent bridge. Quarantined mail is never translated.
    """

    enabled: bool = True
    # Mail held for human review (potential spam / potential issue) is withheld
    # from every AI that can act. The translator cannot act — no tools, its only
    # reader is the person — so it may translate those too, unless this is off.
    include_held: bool = True
    # Only mail received this many days back is translated automatically
    # (older mail can still be translated on demand from the message view).
    backfill_days: int = Field(default=14, ge=0, le=365)
    # Longer bodies are translated up to this many characters (and say so).
    max_chars: int = Field(default=4000, ge=500, le=20000)
    # With an API provider as the primary AI model, keep translation on the
    # local server anyway (mail text is not sent to the provider for it).
    local_only: bool = False


class TaggingSettings(BaseModel):
    """Automatic tags, quick picks and filing (see mailforge/triage/).

    The rule tagger always runs (local, no model). A model is asked only about
    mail the rules leave uncertain, and only when ``model_enabled`` is on:
    it then receives the sender, the subject, a short body excerpt and the
    attachment file names (never attachments, never held or quarantined mail).
    """

    model_enabled: bool = False
    #: "local" = the configured local server at background priority (free);
    #: "api" = the configured API model (billed by the provider).
    model_route: Literal["local", "api"] = "local"
    #: File Receipt/Payment mail into the mailbox folders by itself (rule-level
    #: confidence only). Off: the tag is shown with a one-tap "File" pick.
    auto_file: bool = False
    receipts_folder: str = "Receipts"
    payments_folder: str = "Payments"
    #: One-tap actions on every row, in order.
    quick_picks: list[str] = Field(
        default_factory=lambda: ["later", "done", "archive", "spam", "delete"]
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MAILFORGE_",
        env_file=".env",
        env_nested_delimiter="__",
        toml_file=str(config_file()),
        extra="ignore",
    )

    imap_accounts: list[IMAPAccount] = Field(default_factory=list)
    smtp: SMTPAccount | None = None
    sites: dict[str, SiteConfig] = Field(
        default_factory=lambda: dict(DEFAULT_SITES)
    )
    llm: LLMSettings = Field(default_factory=LLMSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    style: StyleSettings = Field(default_factory=StyleSettings)
    compose: ComposeSettings = Field(default_factory=ComposeSettings)
    openclaw: OpenClawSettings = Field(default_factory=OpenClawSettings)
    translation: TranslationSettings = Field(default_factory=TranslationSettings)
    tagging: TaggingSettings = Field(default_factory=TaggingSettings)
    category_rules: list[CategoryRule] = Field(default_factory=default_category_rules)
    db_path: str = Field(default_factory=lambda: str(default_db_path()))

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Precedence (first wins): init/CLI > env > dotenv > TOML > defaults.
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls),
        )

    # ----- enforcement of non-negotiable invariants (spec §0) -----
    def assert_invariants(self) -> None:
        if self.security.autosend_allowed:
            raise ValueError("INVARIANT VIOLATION: security.autosend_allowed must be False")
        if not self.security.require_human_approval:
            raise ValueError(
                "INVARIANT VIOLATION: security.require_human_approval must be True"
            )
        for account in self.imap_accounts:
            if account.site_id not in self.sites:
                raise ValueError(
                    f"Account '{account.name}' references unknown site "
                    f"'{account.site_id}'; add a [sites.{account.site_id}] entry."
                )

    def site_name(self, site_id: str) -> str:
        site = self.sites.get(str(site_id or "").lower())
        return site.name if site else str(site_id or "unassigned")

    def site_guidance(self, site_id: str) -> str:
        site = self.sites.get(str(site_id or "").lower())
        if site and site.guidance.strip():
            return site.guidance.strip()
        return "No additional site rule is available; do not invent business facts."

    def site_screening_mode(self, site_id: str) -> str:
        site = self.sites.get(str(site_id or "").lower())
        return site.screening_mode if site else "standard"

    def site_triage_guidance(self, site_id: str) -> str:
        site = self.sites.get(str(site_id or "").lower())
        return site.triage_guidance.strip() if site else ""

    def smtp_for_account(self, account: IMAPAccount) -> "SMTPAccount | None":
        """Effective SMTP settings for one mailbox: per-account override when
        set, else the global relay with the mailbox's own username."""
        if account.smtp_host.strip():
            return SMTPAccount(
                host=account.smtp_host.strip(),
                port=account.smtp_port,
                username=account.username,
                starttls=account.smtp_starttls,
            )
        if self.smtp is None:
            return None
        return SMTPAccount(
            host=self.smtp.host,
            port=self.smtp.port,
            username=account.username,
            starttls=self.smtp.starttls,
        )

    def resolved_db_path(self) -> Path:
        import os

        return Path(os.path.expanduser(os.path.expandvars(self.db_path))).resolve()

    def category_label(self, category: str) -> str:
        """Display label for a rule category (``GITHUB`` -> ``GitHub``)."""
        wanted = str(category or "").strip().upper()
        for rule in self.category_rules:
            if rule.category == wanted:
                return rule.label
        return ""

    def to_toml(self) -> str:
        data = self.model_dump(mode="json", exclude_none=True)
        # Keep the packaged default rules out of the file so later releases can
        # improve them; only a customised list is written.
        if data.get("category_rules") == [
            r.model_dump(mode="json", exclude_none=True) for r in default_category_rules()
        ]:
            data.pop("category_rules", None)
        return tomli_w.dumps(data)

    def save_added_account(
        self,
        account: IMAPAccount,
        relay: SMTPAccount | None = None,
        path: Path | None = None,
    ) -> Path:
        """Persist one new mailbox without writing env-derived settings.

        :meth:`save` dumps the merged settings (environment variables, ``.env``
        and defaults included), so adding a mailbox used to freeze e.g. an
        exported LLM host into ``config.toml``. This re-reads the file, appends
        only ``account`` (and ``relay`` when it seeds the global ``[smtp]``
        table), and keeps everything else as the file already had it.
        """
        import tomllib

        target = path or config_file()
        try:
            data = tomllib.loads(target.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        accounts = data.get("imap_accounts")
        if not isinstance(accounts, list):
            accounts = []
        accounts.append(account.model_dump(mode="json", exclude_none=True))
        data["imap_accounts"] = accounts
        if relay is not None and "smtp" not in data:
            data["smtp"] = relay.model_dump(mode="json", exclude_none=True)
        return self._write_text(target, tomli_w.dumps(data))

    def save_removed_account(self, name: str, path: Path | None = None) -> Path:
        """Drop one mailbox from ``config.toml`` and leave every other key as it was.

        Like :meth:`save_added_account`: re-reads the file instead of dumping the
        merged (env-derived) settings.
        """
        import tomllib

        target = path or config_file()
        try:
            data = tomllib.loads(target.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        accounts = data.get("imap_accounts")
        if isinstance(accounts, list):
            keep = [
                a for a in accounts
                if not (isinstance(a, dict) and str(a.get("name", "")).lower() == name.lower())
            ]
            if keep:
                data["imap_accounts"] = keep
            else:
                data.pop("imap_accounts", None)
        return self._write_text(target, tomli_w.dumps(data))

    def save(self, path: Path | None = None) -> Path:
        return self._write_text(path or config_file(), self.to_toml())

    @staticmethod
    def _write_text(target: Path, text: str) -> Path:
        import os
        import stat

        target.parent.mkdir(parents=True, exist_ok=True)
        mode = stat.S_IRUSR | stat.S_IWUSR
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            # Config contains mailbox identities, local document paths and the
            # user's signature. It is not a password store, but it is private.
            os.chmod(target, mode)
        finally:
            temporary.unlink(missing_ok=True)
        return target


def load_settings() -> Settings:
    """Load and validate settings, enforcing invariants."""
    s = Settings()
    s.assert_invariants()
    # The store's site validation follows the configured registry (the
    # single default site applies when the config has no [sites] table).
    from .db.store import register_sites

    register_sites(s.sites.keys())
    return s
