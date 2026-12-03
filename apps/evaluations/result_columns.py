"""Which message data the results table shows by default, inferred from what each evaluator reads."""

import ast
import re
from dataclasses import dataclass
from string import Formatter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from apps.evaluations.models import Evaluator

DATASET_INPUT = "Dataset Input"
DATASET_OUTPUT = "Dataset Output"
GENERATED_RESPONSE = "Generated Response"
SESSION_PREVIEW = "Session Preview"
LINKS = "Links"

# Prompt variable / Python argument -> the results table column showing that data.
_VARIABLE_COLUMNS = {
    "input": DATASET_INPUT,
    "output": DATASET_OUTPUT,
    "generated_response": GENERATED_RESPONSE,
    "full_history": SESSION_PREVIEW,
}

# Shown for an evaluator whose reads cannot be worked out.
FALLBACK_COLUMNS = frozenset({DATASET_INPUT, GENERATED_RESPONSE, SESSION_PREVIEW})

_CONTEXT_FIELD = re.compile(r"^context(?:\.([^.\[]+)|\[([^\]]+)\])")


@dataclass(frozen=True)
class EvaluatorReads:
    """The results-table columns and message context keys an evaluator reads."""

    columns: frozenset[str] = frozenset()
    context_keys: frozenset[str] = frozenset()

    def __or__(self, other: "EvaluatorReads") -> "EvaluatorReads":
        return EvaluatorReads(self.columns | other.columns, self.context_keys | other.context_keys)


def prompt_reads(prompt: str) -> EvaluatorReads | None:
    """What an LLM evaluator prompt interpolates; None for a malformed template."""
    try:
        fields = [field for _, field, _, _ in Formatter().parse(prompt) if field]
    except ValueError:
        return None
    columns = set()
    context_keys = set()
    for field in fields:
        root = re.split(r"[.\[]", field, maxsplit=1)[0]
        if root in _VARIABLE_COLUMNS:
            columns.add(_VARIABLE_COLUMNS[root])
        elif match := _CONTEXT_FIELD.match(field):
            context_keys.add(match.group(1) or match.group(2))
    return EvaluatorReads(frozenset(columns), frozenset(context_keys))


def python_code_reads(code: str) -> EvaluatorReads | None:
    """What a Python evaluator's ``main`` function reads of its arguments; None if it cannot be parsed."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    functions = (node for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef))
    main = next((node for node in functions if node.name == "main"), None)
    if main is None:
        return None

    columns = set()
    context_keys = set()
    for node in ast.walk(main):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in _VARIABLE_COLUMNS:
            columns.add(_VARIABLE_COLUMNS[node.id])
        elif key := _context_key_access(node):
            context_keys.add(key)
    return EvaluatorReads(frozenset(columns), frozenset(context_keys))


def _context_key_access(node: ast.AST) -> str | None:
    """The key of a ``context["key"]`` or ``context.get("key")`` expression."""
    if isinstance(node, ast.Subscript) and _is_context(node.value):
        key = node.slice
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and _is_context(node.func.value)
        and node.args
    ):
        key = node.args[0]
    else:
        return None
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value
    return None


def _is_context(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "context"


def evaluator_reads(evaluator: "Evaluator") -> EvaluatorReads | None:
    """What *evaluator* reads of each message, or None when that cannot be worked out."""
    params = evaluator.params or {}
    if evaluator.type == "LlmEvaluator" and isinstance(params.get("prompt"), str):
        return prompt_reads(params["prompt"])
    if evaluator.type == "PythonEvaluator" and isinstance(params.get("code"), str):
        return python_code_reads(params["code"])
    return None


def evaluators_reads(evaluators: "list[Evaluator]") -> EvaluatorReads:
    """The union of what *evaluators* read, with the fallback columns for any that cannot be worked out."""
    combined = EvaluatorReads()
    for evaluator in evaluators:
        combined |= evaluator_reads(evaluator) or EvaluatorReads(columns=FALLBACK_COLUMNS)
    return combined
