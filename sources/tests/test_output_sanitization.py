from langchain_core.messages import AIMessage

from nerdush.agent.output_sanitization import (
    sanitize_ai_message,
    sanitize_model_output,
)


# Regression case: reasoning blocks are removed without changing final answer.
def test_reasoning_blocks_are_removed_without_changing_final_answer() -> None:
    assert sanitize_model_output("<think>private</think>\nFinal answer") == "Final answer"
    assert (
        sanitize_model_output("<reasoning>private</reasoning>\nОтвет")
        == "Ответ"
    )
    assert (
        sanitize_model_output("<thinking>private</thinking>\nRespuesta")
        == "Respuesta"
    )


# Regression case: multiple and unclosed reasoning blocks are removed.
def test_multiple_and_unclosed_reasoning_blocks_are_removed() -> None:
    assert (
        sanitize_model_output(
            "<think>first</think>Answer<thinking>second</thinking>"
        )
        == "Answer"
    )
    assert sanitize_model_output("Answer\n<think>unfinished") == "Answer"


# Regression case: reasoning label is removed without rejecting the text.
def test_reasoning_label_is_removed_without_rejecting_the_text() -> None:
    assert (
        sanitize_model_output("Here's my thinking process:\nUseful response")
        == "Useful response"
    )


# Regression case: ai message metadata and identity are preserved.
def test_ai_message_metadata_and_identity_are_preserved() -> None:
    message = AIMessage(
        content="<think>private</think>Visible",
        additional_kwargs={"model": "primary"},
        id="answer-1",
    )

    sanitized = sanitize_ai_message(message)

    assert sanitized.text == "Visible"
    assert sanitized.additional_kwargs == {"model": "primary"}
    assert sanitized.id == "answer-1"
