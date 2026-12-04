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
    """The results-table columns and message context keys an evaluator reads.

    `all_context` is set when the evaluator reads the context as a whole rather than by key.
    """

    columns: frozenset[str] = frozenset()
    context_keys: frozenset[str] = frozenset()
    all_context: bool = False

    def __or__(self, other: "EvaluatorReads") -> "EvaluatorReads":
        return EvaluatorReads(
            self.columns | other.columns,
            self.context_keys | other.context_keys,
            self.all_context or other.all_context,
        )

    def reads_context_key(self, key: str) -> bool:
        return self.all_context or key in self.context_keys


def prompt_reads(prompt: str) -> EvaluatorReads | None:
    """What an LLM evaluator prompt interpolates; None for a malformed template."""
    try:
        fields = [field for _, field, _, _ in Formatter().parse(prompt) if field]
    except ValueError:
        return None
    columns = set()
    context_keys = set()
    all_context = False
    for field in fields:
        root = re.split(r"[.\[]", field, maxsplit=1)[0]
        if root in _VARIABLE_COLUMNS:
            columns.add(_VARIABLE_COLUMNS[root])
        elif match := _CONTEXT_FIELD.match(field):
            context_keys.add(match.group(1) or match.group(2))
        elif root == "context":
            all_context = True
    return EvaluatorReads(frozenset(columns), frozenset(context_keys), all_context)


def python_code_reads(code: str) -> EvaluatorReads | None:
    """What a Python evaluator's ``main`` function reads of its arguments; None if it cannot be parsed."""
    try:
        tree = ast.parse(code)
    # Deeply nested code exhausts the parser rather than raising a SyntaxError.
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    functions = (node for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef))
    main = next((node for node in functions if node.name == "main"), None)
    if main is None:
        return None

    columns = set()
    context_keys = set()
    keyed_context_names = set()
    context_names = []
    for node in ast.walk(main):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in _VARIABLE_COLUMNS:
                columns.add(_VARIABLE_COLUMNS[node.id])
            elif node.id == "context":
                context_names.append(node)
        elif access := _context_key_access(node):
            name, key = access
            keyed_context_names.add(id(name))
            context_keys.add(key)
    all_context = any(id(name) not in keyed_context_names for name in context_names)
    return EvaluatorReads(frozenset(columns), frozenset(context_keys), all_context)


def _context_key_access(node: ast.AST) -> tuple[ast.Name, str] | None:
    """The ``context`` name and constant key of a ``context["key"]`` or ``context.get("key")`` expression."""
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "context":
        name, key = node.value, node.slice
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "context"
        and node.args
    ):
        name, key = node.func.value, node.args[0]
    else:
        return None
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return name, key.value
    return None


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
