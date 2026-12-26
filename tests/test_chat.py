from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.genai import types

from dnb.bots import make_bot
from dnb.coach import chat
from dnb.coach.chat import MAX_TOOL_CALLS, NO_ANSWER, GeminiChat, Message, ToolCall, Turn
from dnb.coach.chat_eval import sample_game
from dnb.coach.review import review_game
from dnb.coach.tools import TOOL_SPECS, GameTools
from dnb.engine import GameState
from dnb.server.app import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """Tests never call a real LLM, even on a machine with a key set."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)


def small_game() -> GameTools:
    """1x2 board. Edges: 0,1 top; 2,3 bottom; 4,5,6 vertical. Player 0 is the human.

    The first four moves draw the top and bottom. Then the human draws the middle line, which
    leaves both boxes with three sides, and the bot takes both.
    """
    moves = [(0, 0), (1, 1), (0, 2), (1, 3), (0, 5), (1, 4), (1, 6)]
    return GameTools(1, 2, moves, 0, review_game(1, 2, moves, 0))


class Script:
    """A fake LLM that plays back fixed turns and records what it was sent."""

    def __init__(self, *turns: Turn) -> None:
        self.turns = list(turns)
        self.results: list[dict] = []

    def __call__(self, system_prompt, history):
        self.system_prompt, self.history = system_prompt, list(history)
        return self

    def ask(self, question):
        self.question = question
        return self.turns.pop(0)

    def send_results(self, results):
        self.results.extend(result for _, result in results)
        return self.turns.pop(0)


def call(name, **args) -> Turn:
    return Turn(calls=[ToolCall(name, args)])


# --- tools ---


def test_summary_matches_the_final_position():
    summary = small_game().call("get_game_summary", {})
    assert (summary["your_boxes"], summary["bot_boxes"]) == (0, 2)
    assert summary["result"] == "you lost"
    assert [m["move_number"] for m in summary["your_moves"]] == [1, 2, 3]
    assert summary["your_moves"][2]["boxes_bot_took_next_turn"] == 2


def test_review_move_uses_the_players_own_move_numbers():
    result = small_game().call("review_move", {"move_number": 3})
    assert result["you_drew"] == "the vertical line in dot column 2, between dot rows 1 and 2"
    assert result["opened_a_box_for_the_bot"] is True
    assert result["three_sided_boxes_on_the_board_afterwards"] == 2
    assert result["who_moves_next"] == "bot"
    assert result["compared_with_best_move"] == "equally good"  # both boxes are lost anyway
    assert result["boxes_bot_took_next_turn"] == 2
    assert result["score_after_your_move"] == {"you": 0, "bot": 0}


def test_try_line_plays_the_other_line_out():
    # An end line only opens the left box, but taking that opens the right one: the bot gets both.
    args = {"move_number": 3, "orientation": "vertical", "dot_row": 1, "dot_column": 1}
    result = small_game().call("try_line", args)
    assert result["line"] == "the vertical line in dot column 1, between dot rows 1 and 2"
    assert result["is_the_line_you_actually_drew"] is False
    assert result["would_open_a_box_for_the_bot"] is True
    assert result["boxes_bot_would_take_next_turn_playing_well"] == 2
    assert result["compared_with_your_move"] == "equally good"


def test_trying_the_line_you_played_changes_nothing():
    args = {"move_number": 3, "orientation": "vertical", "dot_row": 1, "dot_column": 2}
    result = small_game().call("try_line", args)
    assert result["is_the_line_you_actually_drew"] is True
    assert result["compared_with_your_move"] == "equally good"


def test_try_line_can_reach_every_edge():
    tools = GameTools(2, 3, [], 0, [])
    edges = set()
    for orientation, rows, cols in (("horizontal", 3, 3), ("vertical", 2, 4)):
        for row in range(1, rows + 1):
            for col in range(1, cols + 1):
                args = {"orientation": orientation, "dot_row": row, "dot_column": col}
                edges.add(tools._edge(args))
    assert edges == set(range(GameState.new(2, 3).layout.num_edges))


def test_equally_bad_mistakes_are_all_named():
    # Moves 5, 6 and 8 each cost the same, but their raw scores differ by a rounding error.
    summary = sample_game(0).call("get_game_summary", {})
    assert summary["biggest_mistake_move_numbers"] == [5, 6, 8]


def test_a_three_sided_box_is_reported_even_if_the_player_moves_again():
    args = {"move_number": 10, "orientation": "vertical", "dot_row": 2, "dot_column": 3}
    result = sample_game(1).call("try_line", args)
    assert result["would_open_a_box_for_the_bot"] is False
    assert result["three_sided_boxes_on_the_board_afterwards"] == 1
    assert result["who_moves_next"] == "you"


def test_tools_agree_with_a_full_game():
    """Every number the tools report on a real game matches the engine and the review."""
    human, bot = make_bot("greedy:randomness=0.6,seed=1"), make_bot("greedy:seed=2")
    state, moves = GameState.new(3, 3), []
    while not state.is_over():
        edge = (bot if state.current_player else human).choose_move(state).move
        moves.append((state.current_player, edge))
        state = state.apply(edge)
    reviews = review_game(3, 3, moves, 0)
    tools = GameTools(3, 3, moves, 0, reviews)
    assert tools.call("get_game_summary", {})["your_boxes"] == state.scores[0]
    for number, review in enumerate(reviews, start=1):
        safe = tools.call("get_safe_lines", {"move_number": number})
        before = tools.states[review.ply]
        assert safe["safe_line_count"] + safe["risky_line_count"] == len(before.legal_moves())
        assert safe["your_line_was_risky"] == review.left_three_sided
        better = tools.call("review_move", {"move_number": number})["better_move"]
        assert (better is None) == (review.best_move == review.move)


@pytest.mark.parametrize(
    ("name", "args", "message"),
    [
        ("review_move", {}, "whole number"),
        ("review_move", {"move_number": "3"}, "whole number"),
        ("review_move", {"move_number": 4}, "from 1 to 3"),
        ("review_move", {"move_number": 0}, "from 1 to 3"),
        ("delete_game", {}, "unknown tool"),
        ("try_line", {"move_number": 3, "orientation": "diagonal"}, "orientation"),
        (
            "try_line",
            {"move_number": 3, "orientation": "horizontal", "dot_row": 1, "dot_column": 3},
            "dot_column from 1 to 2",
        ),
        (
            "try_line",
            {"move_number": 3, "orientation": "horizontal", "dot_row": 1, "dot_column": 1},
            "already drawn",
        ),
    ],
)
def test_bad_arguments_are_explained_to_the_llm(name, args, message):
    assert message in small_game().call(name, args)["error"]


def test_whole_floats_are_accepted():
    assert small_game().call("review_move", {"move_number": 3.0})["move_number"] == 3


# --- agent loop ---


def test_the_llm_gets_the_tool_result_before_it_answers():
    llm = Script(call("review_move", move_number=3), Turn("The bot took 2 boxes."))
    reply = chat.answer("Why was move 3 bad?", small_game(), start_chat=llm)
    assert reply.answer == "The bot took 2 boxes."
    assert reply.tools_used == [ToolCall("review_move", {"move_number": 3})]
    assert llm.results[0]["boxes_bot_took_next_turn"] == 2


def test_the_llm_can_correct_a_bad_call():
    llm = Script(
        call("review_move", move_number=99), call("review_move", move_number=3), Turn("Done.")
    )
    assert chat.answer("?", small_game(), start_chat=llm).answer == "Done."
    assert "error" in llm.results[0] and "error" not in llm.results[1]


def test_endless_tool_calls_are_stopped():
    llm = Script(*[call("get_game_summary")] * (MAX_TOOL_CALLS + 5))
    reply = chat.answer("?", small_game(), start_chat=llm)
    assert reply.answer == NO_ANSWER
    assert len(reply.tools_used) == MAX_TOOL_CALLS


def test_an_empty_reply_becomes_an_apology():
    assert chat.answer("?", small_game(), start_chat=Script(Turn("  "))).answer == NO_ANSWER


def test_the_prompt_says_which_move_is_on_screen():
    llm = Script(Turn("ok"))
    chat.answer("Was this good?", small_game(), selected_move=2, start_chat=llm)
    assert "'this move' or 'here' means move 2" in llm.system_prompt


# --- Gemini ---


class FakeGemini:
    """Stands in for genai.Client, returning real SDK types."""

    def __init__(self, *contents) -> None:
        self.replies = list(contents)
        self.requests: list[list[types.Content]] = []
        self.models = self

    def generate_content(self, model, contents, config):
        self.model, self.config = model, config
        self.requests.append(list(contents))
        content = self.replies.pop(0)
        return SimpleNamespace(candidates=[SimpleNamespace(content=content)] if content else None)


def test_gemini_round_trip_keeps_the_signature_and_the_call_id():
    function_call = types.FunctionCall(id="abc", name="review_move", args={"move_number": 3})
    asked = types.Content(
        role="model", parts=[types.Part(function_call=function_call, thought_signature=b"sig")]
    )
    thinking = types.Part(text="hmm", thought=True)
    said = types.Content(role="model", parts=[thinking, types.Part(text="Because.")])
    fake = FakeGemini(asked, said)
    history = [Message("player", "Hi"), Message("coach", "Hello")]

    reply = chat.answer(
        "Why?", small_game(), history, start_chat=lambda p, h: GeminiChat(p, h, client=fake)
    )

    assert reply.answer == "Because."
    assert [c.role for c in fake.requests[1]] == ["user", "model", "user", "model", "user"]
    assert fake.requests[1][3] is asked
    response = fake.requests[1][4].parts[0].function_response
    assert (response.id, response.name) == ("abc", "review_move")
    assert response.response["boxes_bot_took_next_turn"] == 2
    declared = fake.config.tools[0].function_declarations
    assert [d.name for d in declared] == [spec.name for spec in TOOL_SPECS]


def test_a_blocked_gemini_reply_is_empty():
    assert GeminiChat("", [], client=FakeGemini(None)).ask("?") == Turn()


# --- API ---


def finished_game() -> str:
    game = client.post("/api/games", json={"rows": 1, "cols": 1, "bot": "random:seed=0"}).json()
    while not game["is_over"]:
        drawn = {m["edge"] for m in game["moves"]}
        edge = next(e for e in range(4) if e not in drawn)
        game = client.post(f"/api/games/{game['id']}/move", json={"edge": edge}).json()
    return f"/api/games/{game['id']}/chat"


def use_llm(monkeypatch, llm) -> None:
    original = chat.answer
    monkeypatch.setattr(chat, "answer", lambda *args: original(*args, start_chat=llm))


def test_chat_endpoint_answers_and_lists_the_lookups(monkeypatch):
    llm = Script(call("review_move", move_number=1), Turn("It was fine."))
    use_llm(monkeypatch, llm)
    body = {
        "question": " Was this good? ",
        "selected_move": 1,
        "history": [{"role": "player", "text": "Hi"}, {"role": "coach", "text": "Hello"}],
    }
    resp = client.post(finished_game(), json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "answer": "It was fine.",
        "tools_used": [{"name": "review_move", "args": {"move_number": 1}}],
    }
    assert llm.question == "Was this good?"
    assert llm.history == [Message("player", "Hi"), Message("coach", "Hello")]


def test_chat_without_a_key_says_what_is_missing():
    resp = client.post(finished_game(), json={"question": "Hi"})
    assert resp.status_code == 503
    assert "GEMINI_API_KEY" in resp.json()["detail"]


@pytest.mark.parametrize(("code", "status"), [(429, 429), (500, 502)])
def test_llm_errors_do_not_leak_details(monkeypatch, code, status):
    def broken(*args):
        error = RuntimeError("secret detail")
        error.code = code
        raise error

    monkeypatch.setattr(chat, "answer", broken)
    resp = client.post(finished_game(), json={"question": "Hi"})
    assert resp.status_code == status
    assert "secret" not in resp.text


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"question": "   "}, 422),
        ({"question": "x" * 501}, 422),
        ({"question": "Hi", "selected_move": 0}, 422),
        ({"question": "Hi", "selected_move": 99}, 400),
        ({"question": "Hi", "history": [{"role": "system", "text": "x"}]}, 422),
    ],
)
def test_bad_requests_are_rejected(body, status):
    assert client.post(finished_game(), json=body).status_code == status


def test_no_chat_until_the_game_ends():
    game = client.post("/api/games", json={"rows": 2, "cols": 2}).json()
    resp = client.post(f"/api/games/{game['id']}/chat", json={"question": "Hi"})
    assert resp.status_code == 409
    assert client.post("/api/games/nope/chat", json={"question": "Hi"}).status_code == 404
