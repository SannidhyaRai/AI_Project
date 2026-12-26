import pytest

from dnb.coach import chat_label
from dnb.coach.chat import ToolCall, Turn
from dnb.coach.chat_eval import append_row, cases_for, read_rows, run_case
from dnb.coach.chat_label import label, show


class Direct:
    """A fake LLM that makes the expected call for one case."""

    def __init__(self, case):
        self.case = case

    def __call__(self, system_prompt, history):
        return self

    def ask(self, question):
        return Turn(calls=[ToolCall(self.case.tool, self.case.args)])

    def send_results(self, results):
        return Turn("Said the coach.")


@pytest.fixture(scope="module")
def answers():
    return [run_case(c, Direct(c)) for c in cases_for(1)]


@pytest.fixture
def path(tmp_path, answers):
    for row in answers:
        append_row(tmp_path / "eval.csv", row)
    return tmp_path / "eval.csv"


def keys(*pressed):
    left = list(pressed)
    return lambda prompt: left.pop(0)


def labels(path):
    return [r["correct"] for r in read_rows(path)]


def test_every_kind_of_question_is_shown_with_its_facts(path):
    text = "\n".join(show(row, "") for row in read_rows(path))
    assert "Said the coach." in text
    assert "Final score: you 2, bot 7 (you lost)" in text
    assert "Move 10 was: MISTAKE" in text
    assert "Boxes the bot took next turn: 4" in text
    assert "better: your lead would be about 4 higher" in text
    assert "7 safe lines, 9 risky lines" in text


def test_labels_are_saved_and_a_second_run_carries_on(path):
    label(path, keys("y", "what", "N", "q"))
    assert labels(path) == ["y", "n", "", "", "", ""]
    label(path, keys("y", "y", "y", "y"))
    assert labels(path) == ["y", "n", "y", "y", "y", "y"]


def test_going_back_changes_the_previous_label(path):
    label(path, keys("y", "b", "n", "q"))
    assert labels(path) == ["n", "", "", "", "", ""]


def test_nothing_is_lost_when_the_file_is_open_in_excel(path, monkeypatch, capsys):
    def locked(*args):
        raise PermissionError

    monkeypatch.setattr(chat_label.os, "replace", locked)
    label(path, keys("y", "q"))
    assert "close the CSV in Excel" in capsys.readouterr().out
    assert labels(path) == [""] * 6
