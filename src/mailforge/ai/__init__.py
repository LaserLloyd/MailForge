"""The AI backend ladder: none, local, hosted, platform.

One interface (:class:`~mailforge.ai.base.Backend`), a few implementations
(none, OpenAI-compatible, Anthropic-compatible) and a registry that turns the
``[ai]`` settings into a backend plus an optional fallback. MailForge works with
no backend at all; every task degrades to its rule-based path.
"""
