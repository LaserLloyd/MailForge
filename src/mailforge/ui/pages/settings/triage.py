"""Settings > Tags and quick picks: the one-tap buttons on every message."""

from __future__ import annotations


from ... import settings_kit as kit
from ._ctx import Ctx

TITLE = "Tags and quick picks"
ICON = "sell"
INTRO = ("Tags such as Receipt, Payment, To pay, Tax, Compliance and People are set on this computer "
         "by fixed rules as mail arrives. No AI is involved.")


def render(ctx: Ctx) -> None:
    from ....triage import actions as quick

    settings = ctx.settings
    tg = getattr(settings, "tagging", None)
    with kit.section("Quick picks", "The one-tap buttons shown on every message row. Every tap can be "
                                    "undone.", id="triage-quickpicks"):
        if tg is None:
            kit.empty("Not available")
            return

        def save(values: list[str]) -> None:
            old = list(tg.quick_picks)
            try:
                kit.persist(settings, lambda: setattr(tg, "quick_picks", quick.picks(values)),
                            lambda: setattr(tg, "quick_picks", old))
            except kit.SaveError as err:
                kit.say(res, f"Not saved: {err}", False)
                return
            kit.say(res, kit.SAVED_WORDS, True, clear_after=3.0)

        with kit.row("Buttons on a message row", "Tick the ones you want. They save as you tick.",
                     id="triage-picks", block=True) as p:
            res = p.result
            kit.checks("quickpick", "Quick pick buttons",
                       {k: quick.ACTIONS[k][0] for k in quick.CONFIGURABLE},
                       set(quick.picks(tg.quick_picks)), save)

    with kit.section("After you deal with a mail", "", id="triage-after"):
        def set_after(v: str) -> None:
            if v not in {"next", "list"}:
                raise ValueError(f"unknown choice: {v}")
            old = tg.after_action
            kit.persist(settings, lambda: setattr(tg, "after_action", v),
                        lambda: setattr(tg, "after_action", old))

        with kit.card():
            kit.select_row("Done, Later, Save, Spam, Delete", "What happens to the open mail's place.",
                           id="triage-after-action", options={"next": "Open the next mail",
                                                              "list": "Go back to the list"},
                           value=str(tg.after_action), on_save=set_after)
