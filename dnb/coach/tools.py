"""Tools the chat coach can call to look up facts about one finished game.

The LLM never works out the board itself. It picks a tool, our code computes the answer with the
engine, the review and the minimax coach bot, and the LLM puts the result into words.

Moves are numbered like in the review screen: move 1 is the player's own first move. Lines are
given by their top or left dot, counting dots from 1 at the top left, as in `describe_edge`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from dnb.coach.explain import describe_edge
from dnb.coach.hints import TIE_TOLERANCE, coach_bot, dangerous_moves, is_dangerous
from dnb.coach.review import MoveReview
from dnb.engine import GameState, h_edge, v_edge

MAX_LINES_LISTED = 8  # a 7x7 board has 112 lines; the model only needs a few examples


class ToolError(ValueError):
    """Bad arguments from the LLM. The message goes back to it, so it can correct itself."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema


_MOVE_NUMBER = {
    "type": "integer",
    "description": "The player's own move number, starting at 1.",
}

TOOL_SPECS = (
    ToolSpec(
        "get_game_summary",
        "Final score, result, and a label (good, okay or mistake) for every move the player made. "
        "Use it for questions about the whole game, such as the biggest mistake.",
        {"type": "object", "properties": {}},
    ),
    ToolSpec(
        "review_move",
        "What one of the player's moves did, how good it was, and the better move if there was "
        "one. Use it for questions such as 'why was move 7 bad?'.",
        {
            "type": "object",
            "properties": {"move_number": _MOVE_NUMBER},
            "required": ["move_number"],
        },
    ),
    ToolSpec(
        "try_line",
        "What would have happened if the player had drawn a different line at one of their moves. "
        "Use it for every 'what if' question.",
        {
            "type": "object",
            "properties": {
                "move_number": _MOVE_NUMBER,
                "orientation": {"type": "string", "enum": ["horizontal", "vertical"]},
                "dot_row": {
                    "type": "integer",
                    "description": "Row of the line's left dot (horizontal) or top dot (vertical). "
                    "The top row is 1.",
                },
                "dot_column": {
                    "type": "integer",
                    "description": "Column of the line's left dot (horizontal) or top dot "
                    "(vertical). The leftmost column is 1.",
                },
            },
            "required": ["move_number", "orientation", "dot_row", "dot_column"],
        },
    ),
    ToolSpec(
        "get_safe_lines",
        "Which lines were safe and which were risky just before one of the player's moves. A risky "
        "line leaves a box with three sides, which the opponent can take.",
        {
            "type": "object",
            "properties": {"move_number": _MOVE_NUMBER},
            "required": ["move_number"],
        },
    ),
)


class GameTools:
    """The tools for one finished game. Read-only, so it is safe to share between requests."""

    def __init__(
        self,
        rows: int,
        cols: int,
        moves: list[tuple[int, int]],
        human: int,
        reviews: list[MoveReview],
    ) -> None:
        self.rows, self.cols, self.human = rows, cols, human
        self.reviews = reviews  # the player's moves only, in order
        self.states = [GameState.new(rows, cols)]  # states[i] is the position before moves[i]
        for _, edge in moves:
            self.states.append(self.states[-1].apply(edge))
        self._tools: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "get_game_summary": self._summary,
            "review_move": self._review_move,
            "try_line": self._try_line,
            "get_safe_lines": self._safe_lines,
        }

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run a tool. Mistakes by the LLM come back as {"error": ...} instead of raising."""
        try:
            if name not in self._tools:
                raise ToolError(f"unknown tool {name!r}; known: {sorted(self._tools)}")
            return self._tools[name](args)
        except ToolError as e:
            return {"error": str(e)}

    # --- tools ---

    def _summary(self, args: dict[str, Any]) -> dict[str, Any]:
        final = self.states[-1]
        you, bot = final.scores[self.human], final.scores[1 - self.human]
        # Compare whole boxes: equal mistakes can differ by a rounding error in the raw scores.
        mistakes = {n: self._margin(r.gap) for n, r in self._numbered() if r.label == "mistake"}
        worst = [n for n, lost in mistakes.items() if lost == max(mistakes.values())]
        return {
            "board": f"{self.rows} x {self.cols} boxes",
            "your_boxes": you,
            "bot_boxes": bot,
            "result": "you won" if you > bot else "you lost" if you < bot else "draw",
            "who_moved_first": "you" if self.human == 0 else "bot",
            "biggest_mistake_move_numbers": worst,  # several if they were equally bad
            "your_moves": [
                {
                    "move_number": n,
                    "label": r.label,
                    "boxes_you_completed": r.boxes_taken,
                    "boxes_bot_took_next_turn": r.boxes_given_away,
                }
                for n, r in self._numbered()
            ],
        }

    def _review_move(self, args: dict[str, Any]) -> dict[str, Any]:
        number, review = self._move(args)
        after = self.states[review.ply + 1]
        was_best = review.best_move == review.move
        return {
            "move_number": number,
            "label": review.label,
            "you_drew": self._describe(review.move),
            "better_move": None if was_best else self._describe(review.best_move),
            "compared_with_best_move": self._lead(-self._margin(review.gap)),
            "boxes_you_completed": review.boxes_taken,
            "opened_a_box_for_the_bot": review.left_three_sided,
            **self._what_is_left(after),
            "boxes_bot_took_next_turn": review.boxes_given_away,
            "score_after_your_move": {
                "you": after.scores[self.human],
                "bot": after.scores[1 - self.human],
            },
        }

    def _try_line(self, args: dict[str, Any]) -> dict[str, Any]:
        number, review = self._move(args)
        before = self.states[review.ply]
        edge = self._edge(args)
        if before.is_drawn(edge):
            raise ToolError(f"{self._describe(edge)} was already drawn before move {number}")
        scores = coach_bot(before).evaluate_moves(before)
        change = self._margin(scores[edge] - scores[review.move])
        after = before.apply(edge)
        return {
            "move_number": number,
            "line": self._describe(edge),
            "is_the_line_you_actually_drew": edge == review.move,
            "boxes_you_would_complete": before.boxes_completed_by(edge),
            "would_open_a_box_for_the_bot": is_dangerous(before, edge),
            **self._what_is_left(after),
            "boxes_bot_would_take_next_turn_playing_well": self._bot_reply(after),
            "compared_with_your_move": self._lead(change),
            "is_a_best_move": scores[edge] >= max(scores.values()) - TIE_TOLERANCE,
        }

    def _safe_lines(self, args: dict[str, Any]) -> dict[str, Any]:
        number, review = self._move(args)
        before = self.states[review.ply]
        risky = set(dangerous_moves(before))
        safe = [e for e in before.legal_moves() if e not in risky]
        completing = [e for e in safe if before.boxes_completed_by(e)]
        return {
            "move_number": number,
            "safe_line_count": len(safe),
            "risky_line_count": len(risky),
            "your_line_was_risky": review.move in risky,
            "lines_that_complete_a_box": [self._describe(e) for e in completing],
            "examples_of_safe_lines": [self._describe(e) for e in safe[:MAX_LINES_LISTED]],
        }

    # --- helpers ---

    def _numbered(self) -> list[tuple[int, MoveReview]]:
        return list(enumerate(self.reviews, start=1))

    def _describe(self, edge: int) -> str:
        return describe_edge(self.rows, self.cols, edge)

    def _margin(self, score_difference: float) -> int:
        """Bot scores are margins (my boxes - their boxes) divided by the board's boxes."""
        return round(score_difference * self.rows * self.cols)

    @staticmethod
    def _lead(change: int) -> str:
        """In words, because the LLM reads a bare number as boxes won or lost."""
        if change == 0:
            return "equally good"
        return f"{'better' if change > 0 else 'worse'}: your lead would be about {abs(change)} " + (
            "higher" if change > 0 else "lower"
        )

    def _what_is_left(self, after: GameState) -> dict[str, Any]:
        """A three-sided box is a gift to whoever moves next, which may be the player."""
        boxes = range(after.layout.num_boxes)
        next_player = "you" if after.current_player == self.human else "bot"
        return {
            "three_sided_boxes_on_the_board_afterwards": sum(after.sides(b) == 3 for b in boxes),
            "who_moves_next": "nobody, the game is over" if after.is_over() else next_player,
        }

    def _bot_reply(self, state: GameState) -> int:
        """Boxes the bot takes on its next turn if it follows the coach bot's best moves."""
        bot = 1 - self.human
        before = state.scores[bot]
        while not state.is_over() and state.current_player == bot:
            state = state.apply(coach_bot(state).choose_move(state).move)
        return state.scores[bot] - before

    def _move(self, args: dict[str, Any]) -> tuple[int, MoveReview]:
        number = _integer(args, "move_number")
        if not 1 <= number <= len(self.reviews):
            raise ToolError(f"move_number must be from 1 to {len(self.reviews)}, got {number}")
        return number, self.reviews[number - 1]

    def _edge(self, args: dict[str, Any]) -> int:
        orientation = args.get("orientation")
        if orientation not in ("horizontal", "vertical"):
            raise ToolError("orientation must be 'horizontal' or 'vertical'")
        row, col = _integer(args, "dot_row"), _integer(args, "dot_column")
        # A line starts at its left or top dot, so the last column (or row) can't start one.
        horizontal = orientation == "horizontal"
        max_row = self.rows + 1 if horizontal else self.rows
        max_col = self.cols if horizontal else self.cols + 1
        if not (1 <= row <= max_row and 1 <= col <= max_col):
            raise ToolError(
                f"for a {orientation} line, dot_row must be from 1 to {max_row} "
                f"and dot_column from 1 to {max_col}"
            )
        to_edge = h_edge if horizontal else v_edge
        return to_edge(self.rows, self.cols, row - 1, col - 1)


def _integer(args: dict[str, Any], name: str) -> int:
    value = args.get(name)
    # JSON from an LLM may say 7.0 for 7.
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{name} must be a whole number")
    return value
