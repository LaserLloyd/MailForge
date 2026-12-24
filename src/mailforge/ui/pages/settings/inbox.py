"""Settings > Inbox: the buttons on each mail, what happens after one is used, and filing."""

from __future__ import annotations

from . import filing, triage
from ._ctx import Ctx

TITLE = "Inbox"
ICON = "inbox"
HINT = "Buttons on each mail, filing, taxes"
INTRO = ("How you work through your mail. Tags such as Receipt, To pay, Tax and People are set on this "
         "computer by fixed rules as mail arrives; no AI is involved.")


def render(ctx: Ctx) -> None:
    triage.render(ctx)
    filing.render(ctx)
