"""HTML escaping and safe embedding of data in a served page.

Not one of the 3,580 own-code functions called ``html.escape``.  Every app that
rendered a model name, a filename or an LLM reply into HTML interpolated it raw, and
every app that put JSON in a ``<script>`` block pasted ``json.dumps`` output there —
which breaks the page the moment the data contains ``</script>``.

Four functions cover it:

    from applib.html import escape, attr, json_script, render

    page = f"<h1>{escape(title)}</h1><img src='{attr(url)}'>"
    html = render("<li>{{ name }}</li>", name=user_text)      # escaped
    html = render("<b>{{{ raw_html }}}</b>", raw_html=widget)  # opt-in raw

:func:`render` is deliberately a placeholder substitution, not a template engine:
no loops, no conditionals, no includes.  Anything more is Jinja's job.
"""
from __future__ import annotations

import html as _html
import json
import re
from typing import Any, Mapping

__all__ = ["escape", "attr", "json_script", "render"]

_PLACEHOLDER = re.compile(r"\{\{\{\s*([A-Za-z0-9_.]+)\s*\}\}\}|\{\{\s*([A-Za-z0-9_.]+)\s*\}\}")
_JSON_UNSAFE = (
    ("<", "\\u003c"),      # "</script>" and "<!--" must not terminate the block
    (">", "\\u003e"),
    ("&", "\\u0026"),
    ("\u2028", "\\u2028"),  # line/paragraph separators are newlines to a JS parser
    ("\u2029", "\\u2029"),
)


def escape(value: Any) -> str:
    """Escape text for element content: ``&``, ``<``, ``>``, ``"``, ``'``.

    >>> escape("<b>Cats & dogs</b>")
    '&lt;b&gt;Cats &amp; dogs&lt;/b&gt;'
    >>> escape(None)
    ''
    """
    if value is None:
        return ""
    return _html.escape(str(value), quote=True)


def attr(value: Any) -> str:
    """Escape text for a quoted attribute value (same rules as :func:`escape`).

    Kept separate because the intent differs at the call site, and because the one
    thing an attribute must never contain — an unescaped quote — is exactly what a
    filename or URL tends to carry.
    """
    return escape(value).replace("`", "&#96;")


def json_script(data: Any, *, element_id: str | None = None) -> str:
    """Embed ``data`` as JSON in a ``<script type="application/json">`` block.

    ``json.dumps`` output is not safe inside ``<script>``: a ``</script>`` anywhere in
    the data ends the block and hands the rest to the HTML parser.  This escapes
    ``<``, ``>``, ``&`` and U+2028/9, leaving the JSON valid for ``JSON.parse``.

    The browser reads it with
    ``JSON.parse(document.getElementById("data").textContent)``.

    >>> json_script({"q": "</script>"}, element_id="data")
    '<script type="application/json" id="data">{"q": "\\\\u003c/script\\\\u003e"}</script>'
    """
    payload = json.dumps(data, ensure_ascii=False, default=str)
    for needle, replacement in _JSON_UNSAFE:
        payload = payload.replace(needle, replacement)
    id_attr = f' id="{attr(element_id)}"' if element_id else ""
    return f'<script type="application/json"{id_attr}>{payload}</script>'


def _lookup(context: Mapping[str, Any], path: str) -> Any:
    """Walk ``a.b.c`` through dicts, returning None when a step is missing."""
    current: Any = context
    for part in path.split("."):
        if isinstance(current, Mapping):
            current = current.get(part)
        else:
            current = getattr(current, part, None)
        if current is None:
            return None
    return current


def render(template: str, context: Mapping[str, Any] | None = None, /, **values: Any) -> str:
    """Substitute ``{{ name }}`` (escaped) and ``{{{ name }}}`` (raw) in ``template``.

    Context keys may be dotted (``{{ user.name }}``); a missing key renders as an
    empty string rather than raising or printing "undefined".  Values are escaped
    unless you ask for raw, which is the whole point: the default must be safe.

    >>> render("<li>{{ item }}</li>", item="<b>hi</b>")
    '<li>&lt;b&gt;hi&lt;/b&gt;</li>'
    >>> render("<div>{{{ block }}}</div>", block="<b>hi</b>")
    '<div><b>hi</b></div>'
    """
    merged: dict[str, Any] = dict(context or {})
    merged.update(values)

    def replace(match: re.Match[str]) -> str:
        raw_name, escaped_name = match.group(1), match.group(2)
        if raw_name:
            return str(_lookup(merged, raw_name) or "")
        return escape(_lookup(merged, escaped_name))

    return _PLACEHOLDER.sub(replace, template)
