"""Chat coach: an LLM agent that answers questions about a finished game.

The loop in `answer`:
  1. Send the player's question and the list of tools to the LLM.
  2. The LLM either answers, or asks for tool calls such as review_move(move_number=7).
  3. We run those tools (dnb/coach/tools.py) and send the facts back. Repeat from 2.

The loop is written out here rather than left to the SDK, so tests can drive it with a scripted
model and the web app can show which facts each answer is based on.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from dnb.coach.tools import TOOL_SPECS, GameTools

DEFAULT_MODEL = "gemini-3.5-flash-lite"
REQUEST_TIMEOUT_MS = 20_000
MAX_TOOL_CALLS = 6  # stops a confused model from calling tools forever

NO_ANSWER = "Sorry, I couldn't work that out. Try asking about one specific move."


class ChatUnavailableError(RuntimeError):
    """The chat coach has no LLM to talk to (no API key or SDK)."""


@dataclass
class ToolCall:
    name: str
    args: dict[str, Any]
    id: str | None = None


@dataclass
class Turn:
    """One reply from the LLM: a final text, or tools it wants us to run first."""

    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)


@dataclass
class Message:
    role: Literal["player", "coach"]
    text: str


@dataclass
class ChatReply:
    answer: str
    tools_used: list[ToolCall]


class ChatModel(Protocol):
    """One conversation with an LLM. It remembers everything sent to it."""

    def ask(self, question: str) -> Turn: ...

    def send_results(self, results: list[tuple[ToolCall, dict[str, Any]]]) -> Turn: ...


StartChat = Callable[[str, Sequence[Message]], ChatModel]


class GeminiChat:
    def __init__(self, system_prompt: str, history: Sequence[Message], client: Any = None) -> None:
        if client is None:
            client = _gemini_client()
        from google.genai import types

        self.client = client
        self.types = types
        self.model = os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL
        self.config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=[
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name=spec.name,
                            description=spec.description,
                            parameters_json_schema=spec.parameters,
                        )
                        for spec in TOOL_SPECS
                    ]
                )
            ],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        self.contents = [
            types.Content(
                role="user" if m.role == "player" else "model", parts=[types.Part(text=m.text)]
            )
            for m in history
        ]

    def ask(self, question: str) -> Turn:
        return self._send([self.types.Part(text=question)])

    def send_results(self, results: list[tuple[ToolCall, dict[str, Any]]]) -> Turn:
        return self._send(
            [
                self.types.Part(
                    function_response=self.types.FunctionResponse(
                        id=call.id, name=call.name, response=result
                    )
                )
                for call, result in results
            ]
        )

    def _send(self, parts: list[Any]) -> Turn:
        self.contents.append(self.types.Content(role="user", parts=parts))
        response = self.client.models.generate_content(
            model=self.model, contents=self.contents, config=self.config
        )
        content = response.candidates[0].content if response.candidates else None
        if content is None or not content.parts:  # blocked or empty reply
            return Turn()
        # Send the reply back unchanged next time: Gemini rejects tool results if the "thought
        # signature" it attached to the call is missing.
        self.contents.append(content)
        return Turn(
            text="".join(p.text for p in content.parts if p.text and not p.thought),
            calls=[
                ToolCall(p.function_call.name, dict(p.function_call.args or {}), p.function_call.id)
                for p in content.parts
                if p.function_call
            ],
        )


def _gemini_client() -> Any:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ChatUnavailableError("The chat coach needs a GEMINI_API_KEY in .env (see the README)")
    try:
        from google import genai  # optional dependency: `uv sync --extra llm`
    except ImportError as e:
        raise ChatUnavailableError("The chat coach needs `uv sync --extra llm`") from e
    return genai.Client(api_key=api_key, http_options={"timeout": REQUEST_TIMEOUT_MS})


def build_system_prompt(tools: GameTools, selected_move: int | None = None) -> str:
    prompt = (
        "You are a friendly Dots and Boxes coach. The player has just finished a game against a "
        "bot and asks you about it.\n"
        "Rules of the game: players take turns drawing a line between two neighbouring dots. "
        "Whoever draws the fourth side of a box gets the box and must move again. Most boxes "
        "wins.\n\n"
        "How to answer:\n"
        "- Look up every fact about this game with the tools. Never work out the board, a score "
        "or a better move yourself, and never guess. If the tools can't tell, say so.\n"
        "- If a tool returns an error, fix the arguments and try again, or ask the player what "
        "they mean.\n"
        "- If it isn't clear which move or line the player means, ask them.\n"
        "- 'Lead' means the player's boxes minus the bot's boxes. It is not a number of boxes: "
        "one box going to the bot instead of the player changes the lead by 2. Say 'your lead "
        "would be about 4 higher', never 'it cost you 4 boxes' or '4 points'.\n"
        "- Say only what the tool results say. Don't turn a fact about one line into one about "
        "all lines, and don't add opinions, reasons or predictions of your own.\n"
        "- If several moves tie for biggest mistake, name all of them.\n"
        "- Answer in one to three short, plain sentences without markdown. Call the player "
        "'you'.\n"
        "- Only talk about this game and Dots and Boxes. Politely decline anything else.\n\n"
        f"The board has {tools.rows} x {tools.cols} boxes, so {tools.rows + 1} rows and "
        f"{tools.cols + 1} columns of dots, counted from 1 at the top left. "
        f"The player made {len(tools.reviews)} moves, numbered from 1."
    )
    if selected_move is not None:
        prompt += (
            f"\nThe player is looking at their move {selected_move}, so 'this move' or 'here' "
            f"means move {selected_move}."
        )
    return prompt


def answer(
    question: str,
    tools: GameTools,
    history: Sequence[Message] = (),
    selected_move: int | None = None,
    start_chat: StartChat = GeminiChat,
) -> ChatReply:
    """Answer one question, letting the LLM call tools until it has the facts it needs."""
    chat = start_chat(build_system_prompt(tools, selected_move), history)
    used: list[ToolCall] = []
    turn = chat.ask(question)
    while turn.calls and len(used) < MAX_TOOL_CALLS:
        used.extend(turn.calls)
        turn = chat.send_results([(c, tools.call(c.name, c.args)) for c in turn.calls])
    text = "" if turn.calls else turn.text.strip()
    return ChatReply(text or NO_ANSWER, used)
