import io
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest
import questions
from stand_in_launchplane import Launchplane, running

KEY: Final = "made-up-key-of-the-example-seat"
SUBJECT: Final = "Should the example shop keep the old checkout page?"
QUESTION: Final[dict[str, Any]] = {
    "subject": SUBJECT,
    "why": "Two pages take orders.",
    "choices": [
        {"label": "Keep", "outcome": "Both stay.", "recommended": False},
        {"label": "Drop", "outcome": "Only the new page is left.", "recommended": True, "reason": "Nobody uses the old one."},
    ],
    "senior": "Bookmarks to the old page break.",
    "step": "checkout",
}
WHOLE_QUESTION: Final = f"""Q14: {SUBJECT}
Two pages take orders.
- Keep: Both stay.
- Drop (recommended): Only the new page is left. Nobody uses the old one.
The catch: Bookmarks to the old page break.
"""


@pytest.fixture
def launchplane() -> Iterator[Launchplane]:
    with running(KEY) as stand_in:
        yield stand_in


@dataclass(frozen=True)
class Desk:
    home: Path
    said: pytest.CaptureFixture[str]

    @property
    def key(self) -> Path:
        return self.home / ".config/agent-catalog/launchplane/Code/example-shop.key"

    def file(self, content: object) -> str:
        file = self.home / "given"
        file.write_text(content if isinstance(content, str) else json.dumps(content))
        return str(file)

    def run(self, *arguments: str) -> tuple[int, str]:
        code = questions.main(list(arguments))
        shown = self.said.readouterr()
        assert KEY not in shown.out + shown.err
        return code, shown.out

    def ask(self, **changed: object) -> tuple[int, str]:
        return self.run("ask", self.file(QUESTION | changed))

    def glance(self) -> dict[str, Any]:
        return json.loads(self.run("read", "--for-look")[1])


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launchplane: Launchplane, capsys: pytest.CaptureFixture[str]) -> Desk:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_SEAT", str(tmp_path / "Code/example-shop"))
    monkeypatch.setattr(questions, "SECONDS_BEFORE_EACH_LOOK_FOR_A_LOST_ONE", (0, 0))
    made = Desk(tmp_path, capsys)
    made.key.parent.mkdir(parents=True)
    made.key.write_text(KEY)
    made.key.chmod(0o600)
    (made.home / ".config/agent-catalog/launchplane/address").write_text(launchplane.address)
    return made


def test_a_filed_question_gives_its_number_first_and_arrives_as_the_seat_wrote_it(desk: Desk, launchplane: Launchplane) -> None:
    code, said = desk.ask()

    assert (code, said.splitlines()[0]) == (questions.DONE, "Q14")
    assert said.endswith(f"\n{WHOLE_QUESTION}")
    assert launchplane.calls[-1] == ("/json/2/launchplane.question/create", {"vals_list": [QUESTION]})


@pytest.mark.parametrize("call", ["ask", "read", "reply"])
def test_the_question_keeps_the_action_date_supporting_link_and_reason_for_replacing_it(
    desk: Desk, launchplane: Launchplane, call: str
) -> None:
    if call == "reply":
        launchplane.asks("Which logo?")
    code, said = desk.ask(
        choices=[QUESTION["choices"][0] | {"keeps": True}, QUESTION["choices"][1]],
        you_do="If keeping it, inform the shop.",
        due="2027-01-08",
        checked="Order counts at https://example.com/orders",
        replaces_id=5,
        replaces_why="The old page now takes orders again.",
    )
    if call == "read":
        code, said = desk.run("read")
    elif call == "reply":
        launchplane.chris_presses(14, "Keep")
        code, said = desk.run("reply", "Q14", desk.file("Kept the logo."))

    assert code == questions.DONE
    assert "You do: If keeping it, inform the shop." in said
    assert "By when: 2027-01-08" in said
    assert "What I checked: Order counts at https://example.com/orders" in said
    assert "What changed: The old page now takes orders again." in said


def test_a_refusal_shows_every_problem_and_not_only_the_first(desk: Desk) -> None:
    code, said = desk.ask(why="", senior="", choices=[])

    assert code == questions.REFUSED
    assert said.startswith("REFUSED")
    assert "\n  senior (text, required): " in said
    assert all(problem in said for problem in ("why is required.", "senior is required.", "choices has 0", "Mark exactly one"))


@pytest.mark.parametrize("content", [[QUESTION, QUESTION], "not JSON", ""])
def test_two_questions_in_one_file_or_none_are_not_filed(desk: Desk, launchplane: Launchplane, content: object) -> None:
    code, _ = desk.run("ask", desk.file(content))

    assert code == questions.REFUSED
    assert not launchplane.rows


@pytest.mark.parametrize("subject", [SUBJECT, f"  {SUBJECT} "])
def test_a_question_already_open_is_not_filed_twice(desk: Desk, launchplane: Launchplane, subject: str) -> None:
    desk.ask()

    code, said = desk.ask(subject=subject)

    assert (code, said.splitlines()[0]) == (questions.DONE, "Q14")
    assert "nothing was filed now" in said
    assert len(launchplane.rows) == 1


def test_a_question_chris_answered_before_the_seat_ran_the_ask_again_is_not_filed_twice(
    desk: Desk, launchplane: Launchplane
) -> None:
    desk.ask()
    launchplane.chris_presses(14, "Drop")

    assert "Drop" in desk.ask()[1]
    assert len(launchplane.rows) == 1


def test_what_chris_answered_another_seat_is_not_taken_for_an_answer_to_this_one(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()
    launchplane.chris_presses(14, "Drop")
    launchplane.rows[14]["mine"] = False

    assert "Q14" not in desk.run("read")[1]
    assert desk.ask()[1].splitlines()[0] == "Q15"


def test_a_withdrawn_question_lets_the_next_one_reach_chris_and_an_answered_one_stays(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()
    why = desk.file("The shop closed.")

    assert desk.run("withdraw", "Q14", why)[0] == questions.DONE
    assert desk.run("withdraw", "Q14", why)[0] == questions.DONE
    assert "Put this one to Chris" in desk.ask(subject="Which color?")[1]

    launchplane.chris_presses(15, "Drop")
    desk.run("reply", "Q15", desk.file("Dropped."))
    code, said = desk.run("withdraw", "Q15", why)
    assert (code, "already has an answer" in said) == (questions.REFUSED, True)


def test_a_question_chris_answered_in_the_terminal_is_never_withdrawn_but_closed_with_his_words(desk: Desk) -> None:
    desk.ask()
    desk.run("reply", "Q14", desk.file("only in june"), "--said", "--answer", "Open in June only.")

    code, said = desk.run("withdraw", "Q14", desk.file("Answered."))

    assert (code, "still wait for you" in said) == (questions.REFUSED, True)
    desk.run("reply", "Q14", desk.file("Set for June."))
    code, said = desk.run("withdraw", "Q14", desk.file("Answered."))
    assert (code, "--answer" in said) == (questions.REFUSED, True)


def test_his_own_words_close_the_question_and_it_waits_for_the_seats_report(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()
    launchplane.typed.append("works in Safari and PWA")
    closing = ("reply", "Q14", desk.file("works in Safari"), "--said", "--answer", "It works in both.")

    assert "Q14 is closed" in desk.run(*closing)[1]
    assert (len(launchplane.decided), launchplane.posts) == (1, [])
    assert "It works in both." in desk.run("read")[1]
    assert desk.run("reply", "Q14", desk.file("Kept both."))[0] == questions.DONE
    assert desk.glance() == {"lines": [], "for_chris": []}


def test_a_change_of_mind_in_the_terminal_counts_at_once_over_the_answer_he_pressed(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()
    launchplane.chris_presses(14, "Keep")
    desk.run("reply", "Q14", desk.file("Kept."))

    said = desk.run("reply", "Q14", desk.file("keep, but only until june"), "--said", "--answer", "Keep")[1]

    assert "already has an answer: Keep" in said
    assert "His words count at once: act on them" in said
    assert "still shows the answer before it" in said
    assert "keep, but only until june" in desk.run("read")[1]


def test_words_launchplane_does_not_count_are_kept_and_the_seat_is_told_the_question_is_open(
    desk: Desk, launchplane: Launchplane
) -> None:
    desk.ask()

    code, said = desk.run("reply", "Q14", desk.file("only in june"), "--said", "--answer", "Open in June only.")

    assert code == questions.DONE
    assert "Nothing counted: the Director wrote no line with these words" in said
    assert "This did not close Q14" in said
    assert "His words count at once" in said
    assert "only in june" in launchplane.posts[0][1]
    assert desk.glance()["for_chris"] == []


def test_a_refused_retry_after_a_retraction_keeps_the_words_and_the_question_waits(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()
    launchplane.chris_writes(14, "only in june")
    closing = ("reply", "Q14", desk.file("only in june"), "--said", "--answer", "Open in June only.")
    assert "Q14 is closed" in desk.run(*closing)[1]
    launchplane.chris_retracts(14)

    code, said = desk.run(*closing)

    assert code == questions.DONE
    assert "His words are kept. The question still waits for him." in said
    assert "act on them" not in said
    assert "only in june" in launchplane.posts[-1][1]
    assert desk.glance()["for_chris"] == [14]
    launchplane.chris_writes(14, "make that july")
    said = desk.run("reply", "Q14", desk.file("make that july"), "--said", "--answer", "Open in July only.")[1]
    assert "Q14 is closed" in said


@pytest.mark.parametrize("replaces", [True, False, None])
def test_his_words_close_a_replacement_question_with_the_choice_launchplane_expects(
    desk: Desk, launchplane: Launchplane, *, replaces: bool | None
) -> None:
    launchplane.asks("Which color?", replaces_id=1, older_id=False if replaces is None else [1, "Use green."])
    words = "keep green" if replaces is False else "use blue"
    launchplane.chris_writes(14, words)
    given = ("reply", "Q14", desk.file(words), "--said", "--answer", "Set the color.")
    flags = () if replaces is None else ("--replaces", str(replaces).lower())

    code, said = desk.run(*given, *flags)

    assert code == questions.DONE
    assert "Q14 is closed" in said
    [sent] = [body["vals_list"][0] for path, body in launchplane.calls if path.endswith("decision/create")]
    assert ("replaces" in sent, sent.get("replaces")) == (replaces is not None, replaces)


@pytest.mark.parametrize(
    ("older_id", "flags", "prompt"),
    [([1, "Use green."], (), "Add --replaces true"), (False, ("--replaces", "false"), "Run again without --replaces")],
)
def test_the_replacement_choice_is_required_only_while_an_older_decision_stands(
    desk: Desk, launchplane: Launchplane, older_id: object, flags: tuple[str, ...], prompt: str
) -> None:
    launchplane.asks("Which color?", replaces_id=1, older_id=older_id)

    code, said = desk.run("reply", "Q14", desk.file("use blue"), "--said", "--answer", "Use blue.", *flags)

    assert code == questions.REFUSED
    assert prompt in said
    assert not launchplane.decided
    assert not launchplane.posts
    assert not any(path.endswith("decision/create") for path, _ in launchplane.calls)


def test_words_given_on_standard_input_are_kept_when_launchplane_does_not_count_them(
    desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.ask()
    monkeypatch.setattr("sys.stdin", io.StringIO("only in june"))

    desk.run("reply", "Q14", "-", "--said", "--answer", "Open in June only.")

    assert "only in june" in launchplane.posts[0][1]


def test_a_blank_sentence_closes_nothing(desk: Desk) -> None:
    desk.ask()

    assert "is closed" not in desk.run("reply", "Q14", desk.file("only in june"), "--said", "--answer", " ")[1]


def test_a_lost_answer_to_closing_a_question_is_looked_for(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()
    launchplane.typed.append("yes, both")
    launchplane.loses_answers_to = {"create"}

    assert "Q14 is closed" in desk.run("reply", "Q14", desk.file("yes, both"), "--said", "--answer", "Keep both.")[1]


def test_withdrawing_the_first_question_brings_the_next(desk: Desk) -> None:
    desk.ask()
    desk.ask(subject="Which color?")

    assert "Which color?" in desk.run("withdraw", "Q14", desk.file("The shop closed."))[1]


def test_a_second_question_is_filed_and_the_seat_is_told_to_keep_it_from_chris_for_now(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()

    code, said = desk.ask(subject="Which color?")

    assert (code, said.splitlines()[0]) == (questions.DONE, "Q15")
    assert launchplane.rows[15]["subject"] == "Which color?"
    assert "waits its turn behind Q14" in said
    assert SUBJECT not in said
    assert "color" not in said


def test_read_gives_the_next_question_to_bring_whole_once_the_one_before_it_is_answered(
    desk: Desk, launchplane: Launchplane
) -> None:
    launchplane.asks("Which color?")
    desk.ask()
    next_one = WHOLE_QUESTION.replace("Q14", "Q15")
    assert next_one not in desk.run("read")[1]

    launchplane.chris_presses(14, "Keep")
    assert next_one in desk.run("read")[1]


def test_what_waits_for_chris_is_listed_oldest_first(desk: Desk, launchplane: Launchplane) -> None:
    for subject in ("One?", "Two?"):
        launchplane.asks(subject)

    said = desk.run("read")[1]

    assert said.index("One?") < said.index("Two?")
    assert desk.glance()["for_chris"] == [14, 15]


def test_a_question_chris_wrote_back_on_does_not_make_another_wait_its_turn(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()
    launchplane.chris_writes(14, "Later")

    assert desk.ask(subject="Which color?")[1].endswith(WHOLE_QUESTION.replace(f"Q14: {SUBJECT}", "Q15: Which color?"))


def test_a_settled_question_can_be_asked_anew(desk: Desk, launchplane: Launchplane) -> None:
    desk.ask()
    launchplane.chris_presses(14, "Drop")
    desk.run("reply", "14", desk.file("Dropped it."))

    assert desk.ask()[1].startswith("Q15\n")


def test_a_lost_answer_is_looked_for_and_gives_the_number_of_the_one_question(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.loses_answers_to = {"create"}

    code, said = desk.ask()

    assert (code, said.splitlines()[0]) == (questions.DONE, "Q14")
    assert len(launchplane.rows) == 1


def test_when_nothing_answers_after_a_lost_answer_the_next_run_finds_the_question(
    desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch
) -> None:
    launchplane.loses_answers_to = {"create"}
    monkeypatch.setattr(questions, "SECONDS_BEFORE_EACH_LOOK_FOR_A_LOST_ONE", ())

    code, said = desk.ask()

    assert code == questions.NO_ANSWER
    assert "it looks first" in said
    assert desk.ask()[1].startswith("Q14\n")
    assert len(launchplane.rows) == 1


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "does not accept this seat's key"),
        (403, "may not do that"),
        (429, "asked too often"),
        (503, "being updated"),
        (500, "500"),
    ],
)
def test_a_launchplane_that_refuses_the_call_is_never_taken_for_no_questions(
    desk: Desk, launchplane: Launchplane, status: int, reason: str
) -> None:
    launchplane.refuses_with = (status, {"error": f"refused {KEY}"})

    for call in (desk.ask(), desk.run("read")):
        assert call[0] == questions.NO_ANSWER
        assert reason in call[1]
    assert reason in desk.glance()["unknown"]


def test_a_wrong_key_is_told_apart_from_no_key(desk: Desk, launchplane: Launchplane) -> None:
    desk.key.write_text("another-key")

    assert "does not accept this seat's key" in desk.ask()[1]
    assert "does not accept this seat's key" in desk.glance()["unknown"]
    assert not launchplane.rows


def test_a_seat_without_a_login_is_sent_to_the_issue_and_look_hears_that_it_has_none(desk: Desk, launchplane: Launchplane) -> None:
    desk.key.unlink()

    code, said = desk.ask()

    assert code == questions.NO_ANSWER
    assert said.startswith("NO LOGIN")
    assert "on its issue" in said
    assert "Nothing goes on a public issue that a public place must not show, in the question" in said
    assert desk.glance() == {"no_login": True}
    assert launchplane.calls == []


def test_an_answer_is_shown_word_for_word_with_what_it_means_until_the_seat_replies(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Drop")

    for _ in range(2):
        said = desk.run("read")[1]
        assert "Q14 ANSWERED, Dec 30, 12:05 PM ET: Which one?\n    Drop\n  Which means: It is gone for good." in said
    desk.run("reply", "Q14", desk.file("Dropped it.\n"))

    assert launchplane.posts == [(14, "Dropped it.")]
    assert "No question" in desk.run("read")[1]


def test_a_changed_answer_is_shown_again(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Drop")
    desk.run("reply", "14", desk.file("Dropped it."))
    launchplane.chris_presses(14, "Keep")

    assert desk.glance()["lines"] == ["Q14 ANSWERED, Dec 30, 12:05 PM ET: Which one? Keep Which means: Nothing changes."]


def test_a_retraction_asks_again_and_stays_visible_until_a_fresh_report(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    desk.run("reply", "Q14", desk.file("the old one please"), "--said")
    launchplane.chris_presses(14, "Keep")
    receipt = "The old one is still here."
    report = ("reply", "Q14", desk.file(receipt))
    desk.run(*report)
    launchplane.chris_retracts(14)

    waiting = desk.glance()
    assert waiting["for_chris"] == [14]
    assert "Retracted: Keep" in waiting["lines"][0]
    assert "the old one please" not in desk.run("read")[1]
    desk.run(*report)
    assert launchplane.posts[-2:] == [(14, receipt)] * 2
    assert desk.glance() == {"lines": [], "for_chris": [14]}


def test_a_rejected_chat_answer_does_not_hide_the_one_he_pressed(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Keep")
    launchplane.chris_types(14, "Drop")

    assert desk.glance()["lines"] == ["Q14 ANSWERED, Dec 30, 12:05 PM ET: Which one? Keep Which means: Nothing changes."]


def test_one_report_is_enough_after_he_answers_in_chat(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_types(14, "Keep")

    assert "Keep" in desk.glance()["lines"][0]
    desk.run("reply", "Q14", desk.file("Kept it."))
    assert desk.glance() == {"lines": [], "for_chris": []}


def test_an_answer_he_confirmed_from_a_reading_is_not_taken_for_one_the_seat_replied_to(
    desk: Desk, launchplane: Launchplane
) -> None:
    launchplane.asks("Which one?")
    launchplane.proposes(14, "Drop the old one")
    desk.run("reply", "14", desk.file("I will wait for your confirmation."))
    launchplane.chris_presses(14, "Drop the old one")

    assert "Drop the old one" in desk.run("read")[1]
    desk.run("reply", "14", desk.file("Dropped it."))
    assert "No question" in desk.run("read")[1]


def test_a_reading_or_a_notice_is_not_taken_for_his_answer(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.proposes(14, "Drop the old one")
    assert desk.glance() == {"lines": [], "for_chris": [14]}

    launchplane.chris_presses(14, "Keep")
    desk.run("reply", "14", desk.file("Kept it."))
    launchplane.chris_types(14, "Drop")
    assert desk.glance() == {"lines": [], "for_chris": []}


def test_everything_he_wrote_since_the_seats_last_message_is_shown_and_not_called_an_answer(
    desk: Desk, launchplane: Launchplane
) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_writes(14, "What is it for?")
    desk.run("reply", "14", desk.file("For orders."))
    launchplane.chris_writes(14, "And who  uses it?\nReally?")
    launchplane.chris_writes(14, "Never mind the second")

    said = desk.run("read")[1]

    assert "no answer, Dec 30, 12:05 PM ET: Which one?\n    And who  uses it?\n    Really?\n    Never mind the second" in said
    assert "What is it for?" not in said
    assert "ANSWERED" not in said


def test_what_he_wrote_before_he_pressed_an_answer_is_shown_with_it(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_writes(14, "But keep the photos")
    launchplane.chris_presses(14, "Drop")

    assert "\n    Drop\n  Which means: It is gone for good.\n  He also wrote:\n    But keep the photos\n" in desk.run("read")[1]
    assert desk.glance()["lines"][0].endswith("He also wrote: But keep the photos")


def test_a_reply_tells_the_seat_that_he_changed_his_answer_while_it_acted(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Drop")
    launchplane.chris_writes(14, "Wait")
    launchplane.chris_presses(14, "Keep")

    said = desk.run("reply", "14", desk.file("Dropped it."))[1]

    assert "His answer as it stands:\n    Keep\n" in said
    assert "Before that it was:\n    Drop\n" in said
    assert said.count("reply Q14 FILE\n") == 1
    assert "He also wrote since your last message:\n    Wait\n" in said


def test_an_answer_he_took_back_is_not_called_the_one_before_it(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Drop")
    launchplane.chris_retracts(14)
    launchplane.chris_presses(14, "Keep")

    said = desk.run("reply", "14", desk.file("Kept it."))[1]

    assert "His answer as it stands:\n    Keep\nRetracted: Drop" in said
    assert "He changed it" not in said


def test_a_changed_answer_is_told_even_when_the_one_before_it_cannot_be_read(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Drop")
    launchplane.chris_presses(14, "Keep")
    for decision in launchplane.decided:
        del decision["reading"]

    said = desk.run("reply", "14", desk.file("Dropped it."))[1]

    assert "His answer as it stands:\n    Keep\n" in said
    assert "He changed it since your last message." in said
    assert "not known" in said


def test_a_reply_to_an_answer_that_did_not_change_says_so_little_that_no_change_is_suspected(
    desk: Desk, launchplane: Launchplane
) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Drop")
    desk.run("reply", "14", desk.file("Dropped it."))
    launchplane.chris_presses(14, "Keep")

    assert desk.run("reply", "14", desk.file("Put it back."))[1] == "It is on Q14.\nHis answer as it stands:\n    Keep\n"


def test_look_gets_what_waits_for_the_seat_as_lines_and_what_waits_for_chris_as_a_count(
    desk: Desk, launchplane: Launchplane
) -> None:
    for subject in ("One?", "Two?", "Three?"):
        launchplane.asks(subject)
    launchplane.chris_writes(15, "Say\nmore")

    assert desk.glance() == {
        "lines": ["Q15 Chris wrote back, which is no answer, Dec 30, 12:05 PM ET: Two? Say more"],
        "for_chris": [14, 16],
    }


def test_a_terminal_remark_is_kept_whole_and_the_question_still_waits_for_an_answer(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")

    code, said = desk.run("reply", "14", desk.file("ya drop it, i gues\n"), "--said")

    assert code == questions.DONE
    assert launchplane.posts == [(14, "Chris's words, recorded as a remark:\nya drop it, i gues")]
    assert launchplane.rows[14]["waiting_on"] == "you"
    assert not any(path.endswith("decision/create") for path, _ in launchplane.calls)
    assert "His words are kept. The question still waits for him." in said
    assert "act on them" not in said
    assert desk.glance()["for_chris"] == [14]


def test_a_question_he_answered_here_gives_the_next_one_its_turn(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which color?")
    launchplane.asks("Which size?")
    launchplane.post(14, "Chris said in the terminal, word for word:\nkeep it")
    assert "\nQ15: Which size?\nIt matters.\n" in desk.run("reply", "14", desk.file("Kept it."))[1]

    said = desk.run("read")[1]

    assert "FOR CHRIS, the one to bring him now unless he already has it:\nQ15: Which size?" in said
    assert "\nQ14 ANSWERED in the terminal, still open in Launchplane, " in said
    assert desk.glance() == {"lines": [], "for_chris": [15]}
    desk.run("reply", "15", desk.file("the big one"), "--said", "--answer", "Use the big one.")
    assert desk.ask()[1].endswith(WHOLE_QUESTION.replace("Q14", "Q16"))


def test_a_question_he_answered_here_and_then_wrote_on_waits_for_the_seat_and_then_for_him_again(
    desk: Desk, launchplane: Launchplane
) -> None:
    launchplane.asks("Which color?")
    desk.run("reply", "14", desk.file("keep it"), "--said", "--answer", "Keep it.")
    launchplane.chris_writes(14, "No, which colors are there?")

    assert desk.glance()["for_chris"] == []
    assert "Chris wrote back, which is no answer" in desk.glance()["lines"][0]
    desk.run("reply", "14", desk.file("Blue and red."))
    assert desk.glance() == {"lines": [], "for_chris": [14]}


def test_an_answer_kept_from_the_terminal_is_not_lost_when_the_session_ends_before_it_acts(
    desk: Desk, launchplane: Launchplane
) -> None:
    launchplane.asks("Which color?")
    launchplane.asks("Which size?")
    words = desk.file('keep "it" & <the> rest\n\n\n  50% of it')
    desk.run("reply", "14", words, "--said", "--answer", "Keep half of it.")

    assert "FOR YOU" in (said := desk.run("read")[1])
    assert 'still open in Launchplane, Dec 30, 12:05 PM ET: Which color?\n    keep "it" & <the> rest\n' in said
    assert desk.glance()["for_chris"] == [15]
    assert 'keep "it" & <the> rest 50% of it' in desk.glance()["lines"][0]

    desk.run("reply", "14", desk.file("Kept it."))
    assert desk.glance() == {"lines": [], "for_chris": [15]}


def test_a_conversation_with_a_line_that_lacks_its_text_sends_the_seat_to_its_page(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which color?")
    desk.run("reply", "14", desk.file("blue"), "--said")
    launchplane.next_line(14, "launchplane", "note", "Something happened.")
    del launchplane.rows[14]["lines"][-1]["text"]

    code, said = desk.run("read")
    assert code == questions.DONE
    assert "Q14: its conversation holds a line this command does not know; look at its page" in said
    assert "blue" not in said


def test_an_unknown_line_leaves_other_questions_and_their_replies_available(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Keep")
    launchplane.next_line(14, "launchplane", "new-kind-of-line", "Something happened.")
    launchplane.asks("Which size?")
    launchplane.chris_presses(15, "Drop")
    launchplane.asks("Which color?")

    code, said = desk.run("read")
    page = "Q14: its conversation holds a line this command does not know; look at its page"
    assert code == questions.DONE
    assert "FOR YOU" in said
    assert page in said
    assert "Q15 ANSWERED" in said
    assert "Q16: Which color?" in said
    waiting = desk.glance()
    assert waiting["lines"][0] == page
    assert waiting["lines"][1].startswith("Q15 ANSWERED")
    assert waiting["for_chris"] == [16]
    assert desk.run("reply", "Q15", desk.file("Dropped it."))[0] == questions.DONE
    assert desk.glance() == {"lines": [page], "for_chris": [16]}


@pytest.mark.parametrize("answered", [False, True])
def test_ask_holds_its_turn_for_an_unreadable_question_only_while_it_lacks_an_answer(
    desk: Desk, launchplane: Launchplane, *, answered: bool
) -> None:
    launchplane.asks("Which one?")
    if answered:
        launchplane.chris_presses(14, "Keep")
    launchplane.next_line(14, "launchplane", "new-kind-of-line", "Something happened.")

    code, said = desk.ask()

    assert code == questions.DONE
    assert ("waits its turn behind Q14" in said) is not answered
    assert ("Put this one to Chris" in said) is answered


def test_what_launchplane_adds_to_a_line_does_not_hide_an_answer_or_the_report_on_it(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.chris_presses(14, "Keep")
    launchplane.chris_writes(14, "Leave the photos too.")
    for line in launchplane.rows[14]["lines"]:
        line["new_field"] = "new"

    assert desk.glance()["lines"][0].endswith("He also wrote: Leave the photos too.")
    assert desk.run("reply", "Q14", desk.file("Kept both."))[0] == questions.DONE
    launchplane.rows[14]["lines"][-1]["new_field"] = "new"
    assert desk.glance() == {"lines": [], "for_chris": []}


def test_an_answer_in_the_terminal_is_not_lost_when_the_seat_spoke_last_in_launchplane(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which color?")
    launchplane.chris_writes(14, "Which are there?")
    desk.run("reply", "14", desk.file("Blue and red."))
    desk.run("reply", "14", desk.file("blue"), "--said", "--answer", "Use blue.")

    assert launchplane.posts[-1] == (14, "Chris said in the terminal, word for word:\nblue")
    assert desk.glance()["for_chris"] == []


def test_an_ordinary_reply_of_the_seat_is_not_taken_for_his_answer(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which color?")
    launchplane.chris_writes(14, "Which are there?")
    desk.run("reply", "14", desk.file("Blue and red."))

    assert desk.glance()["for_chris"] == [14]


def test_a_question_he_answered_here_is_not_filed_again_while_launchplane_shows_it_open(
    desk: Desk, launchplane: Launchplane
) -> None:
    desk.ask()
    desk.run("reply", "14", desk.file("drop it"), "--said", "--answer", "Drop it.")

    assert "already asked" in desk.ask()[1]
    assert len(launchplane.rows) == 1


def test_the_same_message_run_twice_is_on_the_question_once_until_he_says_something_else(
    desk: Desk, launchplane: Launchplane
) -> None:
    launchplane.asks("Which one?")
    for text, flags in (("drop\n\n\n it & <go>", ["--said"]), ("Done.", []), ("no, keep it", ["--said"]), ("Done.", [])):
        for _ in range(2):
            desk.run("reply", "14", desk.file(text), *flags)

    mark = "Chris's words, recorded as a remark:\n"
    assert [body for _, body in launchplane.posts] == [f"{mark}drop\n\n\n it & <go>", "Done.", f"{mark}no, keep it", "Done."]


def test_a_lost_answer_to_a_message_does_not_send_it_twice(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")
    launchplane.loses_answers_to = {"message_post"}

    assert desk.run("reply", "14", desk.file("drop it"), "--said")[0] == questions.DONE
    assert len(launchplane.posts) == 1


def test_words_given_in_place_of_a_file_are_refused_with_the_way_to_send_them(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.asks("Which one?")

    code, said = desk.run("reply", "14", "ya drop it", "--said")

    assert code == questions.REFUSED
    assert "Write the text to a file" in said
    assert launchplane.posts == []


def test_a_message_that_never_arrived_is_not_taken_for_sent_because_he_pressed_meanwhile(
    desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch
) -> None:
    launchplane.asks("Which one?")

    def lose_it_while_he_presses(number: int, _: str) -> int:
        launchplane.chris_presses(number, "Keep")
        return 0

    launchplane.loses_answers_to = {"message_post"}
    monkeypatch.setattr(launchplane, "post", lose_it_while_he_presses)

    code, said = desk.run("reply", "14", desk.file("drop it"), "--said")

    assert code == questions.NO_ANSWER
    assert "Nothing shows that it arrived" in said


def test_the_same_words_from_before_he_wrote_are_not_taken_for_a_message_that_never_arrived(
    desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch
) -> None:
    launchplane.asks("Which one?")
    desk.run("reply", "14", desk.file("Done."))
    launchplane.chris_writes(14, "Really?")
    launchplane.loses_answers_to = {"message_post"}

    def lose_it(_number: int, _body: str) -> int:
        return 0

    monkeypatch.setattr(launchplane, "post", lose_it)

    assert desk.run("reply", "14", desk.file("Done."))[0] == questions.NO_ANSWER


def test_a_number_that_is_not_this_seats_question_is_refused_and_gets_no_message(desk: Desk, launchplane: Launchplane) -> None:
    code, said = desk.run("reply", "Q99", desk.file("Done."))

    assert code == questions.REFUSED
    assert "Q99 is not a question this seat has asked" in said
    assert launchplane.posts == []


def test_the_form_is_what_launchplane_says_and_leaves_out_what_a_seat_does_not_send(desk: Desk) -> None:
    said = desk.run("ask")[1]

    assert re.findall(r"^ {2}(\w+) \(", said, re.MULTILINE) == [
        *("subject", "why", "choices", "senior", "you_do", "due", "checked", "product_id", "step", "replaces_id", "replaces_why")
    ]
    assert "subject (char, required): The decision in one plain sentence." in said
