"""Bold, italic, list and link buttons for a mail's text.

They write the Markdown the text is made of, around what is selected, in the browser, so the
selection stays and nothing typed meanwhile is lost. The field then reports a change as if typed.
"""

from __future__ import annotations

from nicegui import ui

#: (icon, label, before, after, what stands there when nothing is selected)
_MARKS = [
    ("format_bold", "Bold", "**", "**", "bold text"),
    ("format_italic", "Italic", "_", "_", "italic text"),
    ("link", "Link", "[", "](https://)", "words of the link"),
]
_FIELD = "const t=document.querySelector('.%s textarea');if(!t)return;t.focus();"
_WRAP = ("()=>{" + _FIELD + "const a=t.selectionStart,b=t.selectionEnd,s=t.value.slice(a,b)||'%s';"
         "t.setRangeText('%s'+s+'%s',a,b,'end');"
         "t.setSelectionRange(a+%d,a+%d+s.length);t.dispatchEvent(new Event('input',{bubbles:true}))}")
_LIST = ("()=>{" + _FIELD + "const p=t.selectionStart,a=p?t.value.lastIndexOf('\\n',p-1)+1:0,b=t.selectionEnd,"
         "s=t.value.slice(a,b).split('\\n').map(l=>'- '+l).join('\\n');"
         "t.setRangeText(s,a,b,'end');t.dispatchEvent(new Event('input',{bubbles:true}))}")


def render(field_class: str) -> None:
    """``field_class`` is a class on the textarea these buttons write in."""
    with ui.row().classes("items-center mf-format").style("gap: 2px").props('role=toolbar aria-label="Format"'):
        for icon, label, before, after, sample in _MARKS:
            _button(icon, label, _WRAP % (field_class, sample, before, after, len(before), len(before)))
        _button("format_list_bulleted", "List", _LIST % field_class)


def _button(icon: str, label: str, script: str) -> None:
    # mousedown would take the focus, and with it the selection, from the text
    ui.button(icon=icon).props(f'flat dense color=none aria-label="{label}"').tooltip(label).on(
        "mousedown.prevent", js_handler="()=>{}").on("click", js_handler=script)
