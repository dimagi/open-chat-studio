import pytest

from apps.evaluations.models import Evaluator
from apps.evaluations.result_columns import (
    DATASET_INPUT,
    DATASET_OUTPUT,
    FALLBACK_COLUMNS,
    GENERATED_RESPONSE,
    SESSION_PREVIEW,
    EvaluatorReads,
    evaluators_reads,
    prompt_reads,
    python_code_reads,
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
        pytest.param("{full_history}", EvaluatorReads(frozenset({SESSION_PREVIEW})), id="history"),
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
    ("code", "expected"),
    [
        pytest.param(
            "def main(input, output, context, full_history, generated_response, **kwargs):\n"
            "    return {'length': len(generated_response)}\n",
            EvaluatorReads(frozenset({GENERATED_RESPONSE})),
            id="generated-only",
        ),
        pytest.param(
            "def main(input, output, context, full_history, generated_response, **kwargs):\n"
            "    return {'same': input['content'] == output['content']}\n",
            EvaluatorReads(frozenset({DATASET_INPUT, DATASET_OUTPUT})),
            id="input-and-output",
        ),
        pytest.param(
            "def main(input, output, context, full_history, generated_response, **kwargs):\n"
            "    return {'topic': context['topic'], 'locale': context.get('locale')}\n",
            EvaluatorReads(context_keys=frozenset({"topic", "locale"})),
            id="context-keys",
        ),
        pytest.param(
            "def main(input, output, context, full_history, generated_response, **kwargs):\n"
            "    return {'topic': context['topic'], 'n': len(context)}\n",
            EvaluatorReads(context_keys=frozenset({"topic"}), all_context=True),
            id="whole-context",
        ),
        pytest.param(
            "def main(input, output, context, full_history, generated_response, **kwargs):\n"
            "    key = 'topic'\n"
            "    return {'topic': context.get(key)}\n",
            EvaluatorReads(all_context=True),
            id="context-by-variable-key",
        ),
    ],
)
def test_python_code_reads(code, expected):
    assert python_code_reads(code) == expected


@pytest.mark.parametrize(
    "code",
    [
        pytest.param("def main(:\n", id="syntax-error"),
        pytest.param("def other(input):\n    return {}\n", id="no-main"),
        pytest.param("def main(input):\n    return " + "-" * 200_000 + "1\n", id="too-deeply-nested"),
    ],
)
def test_unreadable_python_code_is_unknown(code):
    assert python_code_reads(code) is None


def test_evaluators_reads_falls_back_for_unknown_evaluators():
    readable = Evaluator(type="LlmEvaluator", params={"prompt": "{output.content} {context.topic}"})
    unreadable = Evaluator(type="LlmEvaluator", params={})

    reads = evaluators_reads([readable, unreadable])

    assert reads == EvaluatorReads(FALLBACK_COLUMNS | {DATASET_OUTPUT}, frozenset({"topic"}))
