import json

from django import template
from django.core.serializers.json import DjangoJSONEncoder
from django.http import QueryDict
from django.utils.safestring import mark_safe
from pygments import highlight as _pygments_highlight
from pygments.formatters import HtmlFormatter  # ty: ignore[missing-module-member]
from pygments.lexers import JsonLexer  # ty: ignore[missing-module-member]

register = template.Library()

# Pre-computed at import time — cheap to generate, reused on every trace page load.
_PYGMENTS_JSON_CSS = mark_safe(
    ".highlight-json { background: transparent; line-height: 1.5; }\n"
    + "\n".join(
        line
        for line in HtmlFormatter(style="default").get_style_defs(".highlight-json").splitlines()
        if not line.startswith("pre {")
    )
    + "\n[data-theme='dark'] .highlight-json { background: transparent; }\n"
    + "\n".join(
        line
        for line in HtmlFormatter(style="github-dark")
        .get_style_defs("[data-theme='dark'] .highlight-json")
        .splitlines()
        if not line.startswith("pre {")
    )
)


@register.simple_tag
def pygments_json_css() -> str:
    """Return the pre-computed Pygments CSS for JSON syntax highlighting."""
    return _PYGMENTS_JSON_CSS


@register.filter
def to_json(obj):
    """Render a Python value as indented JSON text.

    The returned string is deliberately *not* marked safe: the data may contain
    attacker-controlled values (e.g. participant data or session state supplied
    through the API), so Django's autoescaping must run over the JSON to prevent
    stored HTML from being parsed by the browser.
    """
    # json.dumps does not properly convert QueryDict array parameter to json
    if isinstance(obj, QueryDict):
        obj = dict(obj)
    try:
        return json.dumps(obj, indent=2, cls=DjangoJSONEncoder)
    except (TypeError, ValueError):
        # TypeError: value is not serializable; ValueError: circular reference
        return "Unable to encode JSON data"


@register.filter
def highlight_json(value) -> str:
    """Render a Python value as Pygments syntax-highlighted JSON HTML.

    Returns mark_safe HTML with <span> tags for token colours.  Place inside
    a <pre class="highlight-json ..."> so that the pygments-json.css rules apply.
    """
    if isinstance(value, QueryDict):
        value = dict(value)
    try:
        json_str = json.dumps(value, indent=2, cls=DjangoJSONEncoder)
    except (TypeError, ValueError):
        return mark_safe("Unable to encode JSON data")
    formatter = HtmlFormatter(nowrap=True)
    return mark_safe(_pygments_highlight(json_str, JsonLexer(), formatter))


def format_participant_data_diff(diff_list):
    """Transform a dictdiffer-style diff list into a template-friendly list of dicts.

    Each dict has: type ("add"/"remove"/"change"), path, and value/old/new.
    """
    result = []
    for change_type, path, details in diff_list:
        if isinstance(path, list):
            path = ".".join(str(p) for p in path)
        if change_type in ("add", "remove"):
            for key, value in details:
                full_path = f"{path}.{key}" if path else str(key)
                result.append({"type": change_type, "path": full_path, "value": repr(value)})
        elif change_type == "change":
            old, new = details
            result.append({"type": "change", "path": path, "old": repr(old), "new": repr(new)})
    return result


@register.filter
def participant_data_diff_display(diff_list):
    """Filter for use in templates: {{ trace.participant_data_diff|participant_data_diff_display }}"""
    return format_participant_data_diff(diff_list)


def _extract_text(content) -> str | None:
    """Extract plain text (and tool calls) from a string or list of content blocks.

    Handles text blocks ({type: "text", text: "..."}) and function_call blocks
    ({type: "function_call", name: "...", args: {...}}). Returns None if the input
    is neither a string nor a recognisable list of content blocks.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = block.get("text", "")
                if text:
                    parts.append(text)
            elif block.get("type") == "function_call":
                name = block.get("name", "?")
                args = block.get("args", {})
                args_str = ", ".join(f"{k}={v!r}" for k, v in args.items()) if isinstance(args, dict) else repr(args)
                parts.append(f"→ {name}({args_str})")
            elif block.get("type") == "tool_use":
                name = block.get("name", "?")
                input_ = block.get("input", {})
                args_str = (
                    ", ".join(f"{k}={v!r}" for k, v in input_.items()) if isinstance(input_, dict) else repr(input_)
                )
                parts.append(f"→ {name}({args_str})")
            elif block.get("type") == "tool_result":
                result_content = block.get("content", "")
                if isinstance(result_content, str):
                    result_text = result_content
                elif isinstance(result_content, list):
                    result_text = _extract_text(result_content) or ""
                else:
                    result_text = repr(result_content)
                parts.append(f"← tool_result: {result_text}" if result_text else "← tool_result")
        return "\n".join(filter(None, parts)) or None
    return None


@register.filter
def readable_value(value) -> str | None:
    """Extract a human-readable string from a Langfuse observation input/output value.

    Returns None when no readable form can be extracted; the caller should
    fall back to displaying raw JSON.
    """
    if value is None:
        return None

    # Plain string (e.g. TOOL input which arrives as a Python repr string)
    if isinstance(value, str):
        return value

    # List of message dicts — OpenAI chat format used by GENERATION observations
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, dict) and "role" in item:
                text = _extract_text(item.get("content", ""))
                if text:
                    lines.append(f"{item['role']}: {text}")
        return "\n\n".join(lines) or None

    if isinstance(value, dict):
        # Single message dict (e.g. GENERATION output: {role, content})
        if "role" in value and "content" in value:
            text = _extract_text(value["content"])
            if text:
                return f"{value['role']}: {text}"

        # Dict with a well-known simple-text key
        for key in ("response", "content", "input", "bot_message", "text"):
            v = value.get(key)
            if isinstance(v, str) and v:
                return v

        # OCS span input shape: {"input": {"message_text": "...", ...}}
        nested = value.get("input")
        if isinstance(nested, dict):
            msg_text = nested.get("message_text")
            if isinstance(msg_text, str) and msg_text:
                return msg_text

    return None
