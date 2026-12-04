"""Which message data the results table shows by default, inferred from the variables LLM evaluator prompts use."""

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

# Prompt variable -> the results table column showing that data.
_VARIABLE_COLUMNS = {
    "input": DATASET_INPUT,
    "output": DATASET_OUTPUT,
    "generated_response": GENERATED_RESPONSE,
}

# Shown for an evaluator whose reads cannot be worked out, including every Python evaluator.
FALLBACK_COLUMNS = frozenset({DATASET_INPUT, GENERATED_RESPONSE})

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


def evaluator_reads(evaluator: "Evaluator") -> EvaluatorReads | None:
    """What *evaluator* reads of each message, or None when that cannot be worked out."""
    params = evaluator.params or {}
    if evaluator.type == "LlmEvaluator" and isinstance(params.get("prompt"), str):
        return prompt_reads(params["prompt"])
    return None


def evaluators_reads(evaluators: "list[Evaluator]") -> EvaluatorReads:
    """The union of what *evaluators* read, with the fallback columns for any that cannot be worked out."""
    combined = EvaluatorReads()
    for evaluator in evaluators:
        combined |= evaluator_reads(evaluator) or EvaluatorReads(columns=FALLBACK_COLUMNS)
    return combined
