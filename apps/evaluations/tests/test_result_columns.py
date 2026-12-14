import pytest

from apps.evaluations.models import Evaluator
from apps.evaluations.result_columns import (
    DATASET_INPUT,
    DATASET_OUTPUT,
    FALLBACK_COLUMNS,
    GENERATED_RESPONSE,
    EvaluatorReads,
    evaluators_reads,
    prompt_reads,
)


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        pytest.param("Was {input.content} answered?", EvaluatorReads(frozenset({DATASET_INPUT})), id="input"),
        pytest.param(
            "Compare {output.content} with {generated_response}",
            EvaluatorReads(frozenset({DATASET_OUTPUT, GENERATED_RESPONSE})),
            id="output-and-generated",
        ),
        pytest.param("{full_history}", EvaluatorReads(), id="history-is-not-a-default-column"),
        pytest.param(
            "{context.topic} {context[locale]}",
            EvaluatorReads(context_keys=frozenset({"topic", "locale"})),
            id="context-keys",
        ),
        pytest.param("{context}", EvaluatorReads(all_context=True), id="whole-context"),
        pytest.param("{participant_data.name} {span.output}", EvaluatorReads(), id="no-table-columns"),
        pytest.param("literal {{input}}", EvaluatorReads(), id="escaped-braces"),
    ],
)
def test_prompt_reads(prompt, expected):
    assert prompt_reads(prompt) == expected


def test_malformed_prompt_is_unknown():
    assert prompt_reads("{input") is None


@pytest.mark.parametrize(
    "unreadable",
    [
        pytest.param(Evaluator(type="LlmEvaluator", params={}), id="llm-without-prompt"),
        pytest.param(
            Evaluator(type="PythonEvaluator", params={"code": "def main(input, **kwargs):\n    return {}\n"}),
            id="python",
        ),
    ],
)
def test_evaluators_reads_falls_back_for_unknown_evaluators(unreadable):
    readable = Evaluator(type="LlmEvaluator", params={"prompt": "{output.content} {context.topic}"})

    reads = evaluators_reads([readable, unreadable])

    assert reads == EvaluatorReads(FALLBACK_COLUMNS | {DATASET_OUTPUT}, frozenset({"topic"}))
