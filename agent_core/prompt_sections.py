"""Text formatting shared by system prompts and per-request context."""

import re
from html import escape
from typing import Callable, Iterable, TypeAlias, TypeVar


_T = TypeVar("_T")
SectionContributor: TypeAlias = Callable[[_T], str | None]


def prompt_entry(tag: str, text: str, **attributes: str) -> str:
    """Keep Markdown and code literal except for a closing delimiter of this scope."""
    attrs = "".join(f' {key}="{escape(value)}"' for key, value in attributes.items())
    body = re.sub(rf"</{tag}(?=\s*>)", f"&lt;/{tag}", text)
    return f"<{tag}{attrs}>{body}</{tag}>"


def prompt_block(
    tag: str, text: str, entries: Iterable[str] = (), **attributes: str,
) -> str:
    # Check the outer delimiter after joining so it is protected inside entries too.
    body = "\n".join((text, *entries))
    return prompt_entry(tag, f"\n{body}\n", **attributes)


def render_sections(contributors: tuple[SectionContributor[_T], ...], context: _T) -> str | None:
    sections = (contribute(context) for contribute in contributors)
    return "\n\n".join(section for section in sections if section) or None
