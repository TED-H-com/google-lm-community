import random

import pytest

from glm.llm.reply_gate import HOLD, MARK, RULE, SHORT, ReplyGate


def run(pieces: list[str | tuple[str, str]]) -> tuple[str, bool]:
    """Feed text pieces and ("block", kind) markers; return what was shown and the verdict."""
    gate, shown = ReplyGate(), ""
    for piece in pieces:
        if isinstance(piece, tuple):
            gate.block(piece[1])
        else:
            shown += gate.feed(piece)
    tail, malformed = gate.close()
    return shown + tail, malformed


ANSWER = "筆記本中的來源沒有說明 Cedar 簽章金鑰的輪替頻率。🌿𠮷\n\n第二段。"


def test_the_rule_names_the_marker() -> None:
    assert MARK in RULE


@pytest.mark.parametrize(
    "noise",
    [
        "",
        "@@",
        "���",
        "쳐",
        "<reasoning_effort>5</reasoning_effort>\n\n",
        "件ಠ<thinking_mode>\nThe output starts with the " + MARK + " line.\n</thinking_mode>\n\n",
        "Sources don't state frequency.\n\n",
        "Rotate only after readers accept the new key.",
    ],
)
def test_everything_up_to_the_start_line_is_cut_off(noise: str) -> None:
    assert run([noise + MARK + "\n" + ANSWER]) == (ANSWER, False)
    assert run([noise + MARK + " \r\n\r\n" + ANSWER]) == (ANSWER, False)


def test_the_result_does_not_depend_on_how_the_stream_is_cut() -> None:
    stream = "@@" + MARK + "\n\n" + ANSWER
    rng = random.Random(7)
    for _ in range(300):
        cuts = sorted(rng.sample(range(1, len(stream)), k=rng.randint(1, 12)))
        pieces = [stream[a:b] for a, b in zip([0, *cuts], [*cuts, len(stream)], strict=True)]
        assert run(list(pieces)) == (ANSWER, False)


def test_text_is_shown_as_it_arrives_once_the_reply_has_started() -> None:
    gate = ReplyGate()
    assert gate.feed("@@" + MARK) == ""
    assert gate.feed("\n") == ""
    assert not gate.open
    assert gate.feed("\nfirst") == "first"
    assert gate.open
    assert gate.feed(" second\n\n") == " second\n\n"
    assert gate.close() == ("", False)


def test_a_mention_of_the_marker_inside_a_sentence_is_not_the_start_line() -> None:
    leaked = f"The reply must begin with {MARK} on its own line, so I will do that. "
    assert run([leaked + "\n" + MARK + "\n" + ANSWER]) == (ANSWER, False)
    # Without a start line the text is long enough to be a reply and is shown whole.
    long = leaked * 7
    assert len(long) > HOLD
    assert run([long]) == (long, False)


def test_text_before_a_thinking_block_is_dropped() -> None:
    shown = run(
        [("block", "text"), "th", ("block", "thinking"), ("block", "text"), MARK + "\n" + ANSWER]
    )
    assert shown == (ANSWER, False)
    # Also when the model then forgets the line: the reply is what follows the thinking.
    body = ANSWER * 8
    assert run(
        [("block", "text"), "軟體與開源授權 — ok", ("block", "thinking"), ("block", "text"), body]
    ) == (body, False)


def test_a_thinking_block_after_the_start_line_drops_nothing() -> None:
    assert run([MARK + "\n", ("block", "thinking"), ("block", "text"), "short"]) == ("short", False)
    shown = run([MARK + "\nfirst part. ", ("block", "thinking"), ("block", "text"), "second part."])
    assert shown == ("first part. second part.", False)


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "啊<br>",
        "_e9cc2d4c-0c72-4b79-bbd1-2d7bb2e7155b",
        "明 Wednesday, November 25, 2026",
        "元件 answer: no frequency given.",
        MARK,
        "@@" + MARK + "\n",
        MARK + "\n \n\n",
    ],
)
def test_a_reply_that_never_gets_going_is_malformed(reply: str) -> None:
    shown, malformed = run([reply])
    assert malformed
    assert MARK not in shown
    assert run(list(reply)) == (shown, malformed)


def test_a_reply_without_the_line_is_shown_when_it_is_long_enough_to_be_one() -> None:
    assert run(["A" * SHORT]) == ("A" * SHORT, False)
    assert run(["A" * (SHORT - 1)]) == ("A" * (SHORT - 1), True)
    # Held text is released as soon as it is clear that no start line is coming.
    gate = ReplyGate()
    assert gate.feed("B" * HOLD) == ""
    assert gate.feed("C") == "B" * HOLD + "C"
    assert gate.feed("D") == "D"


def test_the_line_written_as_an_opening_tag_is_accepted() -> None:
    assert run(["@@<glm-reply>\n" + ANSWER]) == (ANSWER, False)
    assert run(["<glm-reply />\n" + ANSWER]) == (ANSWER, False)
    assert run(["<glm-reply>"]) == ("", True)


def test_a_short_reply_with_the_line_is_a_reply() -> None:
    assert run([MARK + "\npage"]) == ("page", False)
    assert run([MARK + "\n" + '{"queries": []}']) == ('{"queries": []}', False)


def test_start_line_split_at_the_hold_boundary_never_leaks() -> None:
    noise = "x" * (HOLD - 2)
    for cut in range(1, len(MARK)):
        assert run([noise + MARK[:cut], MARK[cut:] + "\n" + ANSWER]) == (ANSWER, False)


def test_late_start_line_after_unmarked_fallback_is_not_shown() -> None:
    body = "A" * (HOLD + 1)
    for cut in range(1, len(MARK)):
        assert run([body, MARK[:cut], MARK[cut:] + "\n" + ANSWER]) == (body + ANSWER, False)
