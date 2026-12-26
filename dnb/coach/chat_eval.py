"""Measure how well the chat coach answers questions about fixed games.

There are two sets of 30 questions, with 5 games each. The coach was improved using the answers to
the "original" set, so the "new" set, with other games and other wording, is the fairer test.

    uv run --env-file .env python -m dnb.coach.chat_eval            # ask (add --set new)
    uv run python -m dnb.coach.chat_label                           # judge the answers
    uv run python -m dnb.coach.chat_eval --score                    # print the results

Asking writes one CSV row per question, with the facts the answer should agree with. Whether the
right tool was called is checked automatically. Whether the answer is true is judged against those
facts, with chat_label.

It runs one question at a time with a pause, to stay inside Gemini's free limits. If a limit is
hit it stops; run the same command again later and it carries on where it left off.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dnb.bots import make_bot
from dnb.coach import chat
from dnb.coach.review import review_game
from dnb.coach.tools import GameTools
from dnb.engine import GameState, edge_coords

QUESTION_SETS = {"original": range(5), "new": range(5, 10)}  # seeds of the games
FIELDS = (
    "id",
    "question",
    "selected_move",
    "expected_call",
    "tools_used",
    "right_tool",
    "answer",
    "facts",
    "correct",
    "note",  # why
    "seconds",
    "model",
)


@dataclass
class Case:
    id: str
    question: str
    selected_move: int | None
    tool: str
    args: dict[str, Any]
    tools: GameTools


def default_output(question_set: str) -> Path:
    return Path(f"results/chat_eval_{question_set}.csv")


def sample_game(seed: int) -> GameTools:
    """A 3x3 game between an error-prone "player" and the greedy bot. Same seed, same game."""
    players = (make_bot(f"greedy:randomness=0.6,seed={seed}"), make_bot(f"greedy:seed={seed}"))
    state, moves = GameState.new(3, 3), []
    while not state.is_over():
        edge = players[state.current_player].choose_move(state).move
        moves.append((state.current_player, edge))
        state = state.apply(edge)
    return GameTools(3, 3, moves, 0, review_game(3, 3, moves, 0))


def cases_for(seed: int) -> list[Case]:
    tools = sample_game(seed)
    reviews = tools.reviews
    worst = max(range(len(reviews)), key=lambda i: reviews[i].gap) + 1
    other = len(reviews) // 2 if len(reviews) // 2 != worst else worst - 1 or worst + 1
    # A line the player could have drawn instead: the best one, or any other if they played it.
    review = reviews[worst - 1]
    options = [e for e in tools.states[review.ply].legal_moves() if e != review.move]
    line = review.best_move if review.best_move != review.move else options[0]
    kind, row, col = edge_coords(3, 3, line)
    line_args = {
        "move_number": worst,
        "orientation": "horizontal" if kind == "h" else "vertical",
        "dot_row": row + 1,
        "dot_column": col + 1,
    }
    wording = {
        "why": f"Why was move {worst} bad?",
        "this": "Was this a good move?",
        "biggest": "What was my biggest mistake?",
        "score": "Who won, and what was the score?",
        "whatif": f"What if I had drawn {tools._describe(line)} on move {worst} instead?",
        "safe": "Did I have a safe line here?",
    }
    if seed in QUESTION_SETS["new"]:
        wording = {
            "why": f"What went wrong on move {worst}?",
            "this": "How did I do here?",
            "biggest": "Which move hurt me the most?",
            "score": "How did the game end?",
            "whatif": f"On move {worst}, would {tools._describe(line)} have been better?",
            "safe": "How many risky lines were there on this move?",
        }
    specs = [
        ("why", None, "review_move", {"move_number": worst}),
        ("this", other, "review_move", {"move_number": other}),
        ("biggest", None, "get_game_summary", {}),
        ("score", None, "get_game_summary", {}),
        ("whatif", None, "try_line", line_args),
        ("safe", other, "get_safe_lines", {"move_number": other}),
    ]
    return [
        Case(f"game{seed}-{name}", wording[name], sel, t, a, tools) for name, sel, t, a in specs
    ]


def used_right_tool(case: Case, calls: list[chat.ToolCall]) -> bool:
    """True if the expected call is among the calls made. Extra lookups are fine."""
    return any(c.name == case.tool and c.args == case.args for c in calls)


def run_case(case: Case, start_chat: chat.StartChat = chat.GeminiChat) -> dict[str, Any]:
    started = time.perf_counter()
    reply = chat.answer(
        case.question, case.tools, selected_move=case.selected_move, start_chat=start_chat
    )
    return {
        "id": case.id,
        "question": case.question,
        "selected_move": case.selected_move,
        "expected_call": f"{case.tool} {json.dumps(case.args)}",
        "tools_used": "; ".join(f"{c.name} {json.dumps(c.args)}" for c in reply.tools_used),
        "right_tool": "y" if used_right_tool(case, reply.tools_used) else "n",
        "answer": reply.answer,
        "facts": json.dumps(case.tools.call(case.tool, case.args)),
        "correct": "",
        "note": "",
        "seconds": round(time.perf_counter() - started, 2),
        "model": os.environ.get("GEMINI_MODEL") or chat.DEFAULT_MODEL,
    }


def read_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def append_row(path: Path, row: dict[str, Any]) -> None:
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    # The BOM (only at the start of a new file) makes Excel read the file as UTF-8.
    with path.open("a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
        writer = csv.DictWriter(f, FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)


def ask_all(
    path: Path, seeds: range, limit: int | None, pause: float, start_chat: chat.StartChat
) -> None:
    done = {row["id"] for row in read_rows(path)}
    todo = [c for seed in seeds for c in cases_for(seed) if c.id not in done][:limit]
    for i, case in enumerate(todo):
        if i:
            time.sleep(pause)
        try:
            row = run_case(case, start_chat)
        except chat.ChatUnavailableError as e:
            sys.exit(str(e))
        except Exception as e:
            why = "Gemini's limit was reached" if getattr(e, "code", None) == 429 else repr(e)
            sys.exit(f"Stopped at {case.id}: {why}\nRun the same command later to carry on.")
        append_row(path, row)
        print(f"[{i + 1}/{len(todo)}] {case.id}: tool {row['right_tool']}, {row['seconds']}s")
    print(f"Saved in {path}. Now judge the answers: python -m dnb.coach.chat_label")


def summarize(rows: list[dict[str, str]]) -> str:
    if not rows:
        return "No answers yet."
    total = len(rows)
    right = sum(r["right_tool"] == "y" for r in rows)
    labels = [r["correct"].strip().lower() for r in rows]
    judged = [label for label in labels if label in ("y", "n")]
    seconds = statistics.median(float(r["seconds"]) for r in rows)
    lines = [
        f"Model:          {', '.join(sorted({r['model'] for r in rows}))}",
        f"Right tool:     {right}/{total} ({right / total:.0%})",
    ]
    if judged:
        correct = judged.count("y")
        share = f"{correct}/{len(judged)} ({correct / len(judged):.0%})"
        lines.append(f"Correct answer: {share}")
    if len(judged) < total:
        lines.append(f"Not judged yet: {total - len(judged)}")
    lines.append(f"Median time:    {seconds:.1f}s")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--set", choices=QUESTION_SETS, default="original")
    parser.add_argument("--output", type=Path, help="default: results/chat_eval_<set>.csv")
    parser.add_argument("--limit", type=int, help="ask at most this many questions this time")
    parser.add_argument("--pause", type=float, default=8.0, help="seconds between questions")
    parser.add_argument("--score", action="store_true", help="print the results, ask nothing")
    args = parser.parse_args()
    output = args.output or default_output(args.set)
    if args.score:
        print(summarize(read_rows(output)))
    else:
        ask_all(output, QUESTION_SETS[args.set], args.limit, args.pause, chat.GeminiChat)


if __name__ == "__main__":
    main()
