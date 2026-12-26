"""Judge the chat coach's answers one at a time: read the answer and the facts, press y or n.

    uv run python -m dnb.coach.chat_label [--set new]

Each choice is saved straight away in the CSV written by chat_eval, so you can stop at any time.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import textwrap
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any

from dnb.coach.chat_eval import (
    FIELDS,
    QUESTION_SETS,
    default_output,
    read_rows,
    sample_game,
    summarize,
)
from dnb.coach.tools import GameTools

HELP = "y = all true   n = something is false or not in the facts   b = back   q = quit"


LEAD = "(lead = your boxes minus the bot's)"


def what_is_left(f: dict[str, Any]) -> list[str]:
    return [
        f"Boxes with three sides afterwards: {f['three_sided_boxes_on_the_board_afterwards']}",
        f"Who moves next: {f['who_moves_next']}",
    ]


def yes_no(value: bool) -> str:
    return "yes" if value else "no"


def facts_in_words(tool: str, f: dict[str, Any]) -> list[str]:
    """A tool result as short lines a person can check an answer against."""
    if "error" in f:
        return [f"The lookup failed: {f['error']}"]
    if tool == "get_game_summary":
        bad = [m for m in f["your_moves"] if m["label"] == "mistake"]
        return [
            f"Final score: you {f['your_boxes']}, bot {f['bot_boxes']} ({f['result']})",
            "Biggest mistake: "
            + (" and ".join(f"move {n}" for n in f["biggest_mistake_move_numbers"]) or "none"),
            "All mistakes: " + (", ".join(f"move {m['move_number']}" for m in bad) or "none"),
        ]
    if tool == "review_move":
        return [
            f"Move {f['move_number']} was: {f['label'].upper()}",
            f"You drew: {f['you_drew']}",
            f"Better move: {f['better_move'] or 'none, this was a best move'}",
            f"Boxes you completed: {f['boxes_you_completed']}",
            f"Opened a box for the bot: {yes_no(f['opened_a_box_for_the_bot'])}",
            *what_is_left(f),
            f"Boxes the bot took next turn: {f['boxes_bot_took_next_turn']}",
            f"Compared with the best move: {f['compared_with_best_move']} {LEAD}",
            "Score after the move: you {you}, bot {bot}".format(**f["score_after_your_move"]),
        ]
    if tool == "try_line":
        return [
            f"Instead at move {f['move_number']}: {f['line']}",
            f"Compared with your real move: {f['compared_with_your_move']} {LEAD}",
            f"Boxes you would complete: {f['boxes_you_would_complete']}",
            f"Would open a box for the bot: {yes_no(f['would_open_a_box_for_the_bot'])}",
            *what_is_left(f),
            f"Boxes the bot would take next: {f['boxes_bot_would_take_next_turn_playing_well']}",
            f"One of the best moves: {yes_no(f['is_a_best_move'])}",
        ]
    return [
        f"At move {f['move_number']}: {f['safe_line_count']} safe lines, "
        f"{f['risky_line_count']} risky lines",
        f"The line you drew was risky: {yes_no(f['your_line_was_risky'])}",
        "Some safe lines:",
        *(f"  {line}" for line in f["examples_of_safe_lines"]),
    ]


@cache
def _game(seed: int) -> GameTools:
    return sample_game(seed)


def lookups(row: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
    """Everything the coach looked up for this answer, looked up again."""
    tools = _game(int(row["id"].removeprefix("game").split("-")[0]))
    calls = [c.split(" ", 1) for c in row["tools_used"].split("; ") if c]
    # An answer given without any lookup still needs facts to be judged against.
    calls = calls or [row["expected_call"].split(" ", 1)]
    return [(name, tools.call(name, json.loads(args))) for name, args in calls]


def show(row: dict[str, str], position: str) -> str:
    lines = ["", "=" * 78, position, ""]
    question = row["question"]
    if row["selected_move"]:
        question += f"  (looking at move {row['selected_move']})"
    lines += textwrap.wrap(question, 76, initial_indent="QUESTION  ", subsequent_indent=" " * 10)
    lines.append("")
    lines += textwrap.wrap(
        row["answer"], 76, initial_indent="COACH     ", subsequent_indent=" " * 10
    )
    lines += ["", "TRUE FACTS"]
    for tool, facts in lookups(row):
        lines += [f"  - {line}" for line in facts_in_words(tool, facts)]
    return "\n".join(lines)


def save(path: Path, rows: list[dict[str, str]]) -> None:
    """Write a new file, then swap it in, so an interruption can't lose the labels."""
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)


def label(path: Path, ask: Callable[[str], str] = input) -> None:
    rows = read_rows(path)
    todo = [i for i, r in enumerate(rows) if r["correct"].strip().lower() not in ("y", "n")]
    at = 0
    while at < len(todo):
        row = rows[todo[at]]
        print(show(row, f"{at + 1} of {len(todo)}   [{row['id']}]"))
        print(f"\n{HELP}")
        key = ""
        while key not in ("y", "n", "b", "q"):
            key = ask("Is everything the coach said true? ").strip().lower()
        if key == "q":
            break
        if key == "b":
            at = max(at - 1, 0)
            continue
        row["correct"] = key
        try:
            save(path, rows)
        except PermissionError:
            print("\nCould not save: close the CSV in Excel, then answer again.")
            row["correct"] = ""
            continue
        at += 1
    print(f"\n{summarize(rows)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Judge the chat coach's answers.")
    parser.add_argument("--set", choices=QUESTION_SETS, default="original")
    label(default_output(parser.parse_args().set))
