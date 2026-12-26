import pytest

from dnb.coach.chat import ToolCall, Turn
from dnb.coach.chat_eval import QUESTION_SETS, ask_all, cases_for, read_rows, summarize


class Perfect:
    """A fake LLM that always makes the expected call."""

    def __init__(self, cases):
        self.cases = {(c.question, c.selected_move): c for c in cases}
        self.asked = 0

    def __call__(self, system_prompt, history):
        self.prompt = system_prompt
        return self

    def ask(self, question):
        self.asked += 1
        case = next(
            c
            for (q, selected), c in self.cases.items()
            if q == question and (selected is None or f"their move {selected}," in self.prompt)
        )
        return Turn(calls=[ToolCall(case.tool, case.args)])

    def send_results(self, results):
        return Turn("An answer – with a dash.")


@pytest.fixture(scope="module")
def all_cases():
    return [c for seeds in QUESTION_SETS.values() for seed in seeds for c in cases_for(seed)]


def test_there_are_30_distinct_questions_per_set_with_facts(all_cases):
    assert len({c.id for c in all_cases}) == 60
    for case in all_cases:
        assert "error" not in case.tools.call(case.tool, case.args), case.id


def test_why_questions_are_about_real_mistakes(all_cases):
    for case in all_cases:
        if case.id.endswith("-why"):
            assert case.tools.call(case.tool, case.args)["label"] == "mistake", case.id


def test_an_interrupted_run_carries_on(tmp_path):
    path, llm = tmp_path / "out" / "eval.csv", Perfect(cases_for(0))
    ask_all(path, range(1), 2, 0, llm)
    ask_all(path, range(1), None, 0, llm)
    rows = read_rows(path)
    assert llm.asked == 6
    assert [r["id"] for r in rows] == [c.id for c in cases_for(0)]
    assert {r["right_tool"] for r in rows} == {"y"}
    assert rows[0]["answer"] == "An answer – with a dash."


def test_a_limit_stops_the_run_without_a_row(tmp_path):
    def over_limit(system_prompt, history):
        error = RuntimeError()
        error.code = 429
        raise error

    with pytest.raises(SystemExit, match="limit was reached"):
        ask_all(tmp_path / "eval.csv", range(1), None, 0, over_limit)
    assert read_rows(tmp_path / "eval.csv") == []


def test_summary_counts_only_judged_answers():
    row = {"right_tool": "y", "correct": "y", "seconds": "1.0", "model": "m"}
    rows = [row, row | {"correct": "N ", "seconds": "3"}, row | {"right_tool": "n", "correct": ""}]
    text = summarize(rows)
    assert "2/3 (67%)" in text
    assert "1/2 (50%)" in text
    assert "Not judged yet: 1" in text
