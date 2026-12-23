"""The agent loop: ask the model, run any tools it calls, feed results back, repeat.

A language model on its own can only produce text. An "agent" wraps it in a loop:

    user: "what's 1234 * 5678?"
      -> model replies with a tool call:  calculator({"expression": "1234 * 5678"})
      -> we run the tool and append its result ("7006652") to the conversation
      -> model is called again, now sees the result, and answers: "7,006,652"

The loop ends when the model replies with plain text and no tool calls (it considers
the task done), or when max_steps is reached (a safety net against a model stuck
calling tools forever).

The conversation is kept in self.messages, in the OpenAI chat format:
    {"role": "system",    "content": ...}   instructions, always first
    {"role": "user",      "content": ...}   what you typed
    {"role": "assistant", "content": ..., "tool_calls": [...]}   the model's turns
    {"role": "tool",      "tool_call_id": ..., "content": ...}   tool results
The full list is re-sent on every call; the model itself has no memory between calls.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Callable

from .client import ChatClient, Reply, ToolCall
from .tools import Tool, ToolRegistry

# The system prompt is sent at the start of every conversation. Small models follow
# short, explicit rules best, so it's kept to a few concrete instructions about when to
# use tools and how to recover from errors.
DEFAULT_SYSTEM_PROMPT = """You are a helpful assistant running locally on the user's Windows PC.
You can call tools to act on the computer. Work step by step:
- Use a tool whenever it gives a more reliable answer than guessing (math, files, dates, commands).
- After each tool result, decide whether you need another tool or can answer.
- If a tool returns an error, read it and try a corrected call instead of giving up.
- When the task is done, reply to the user with a short, direct answer and no tool call."""

# Used when tools are disabled (--no-tools, and the no-tools baseline in run_eval.py), so
# the model isn't told about tools it doesn't have.
NO_TOOLS_SYSTEM_PROMPT = """You are a helpful assistant running locally on the user's Windows PC.
Think step by step, then reply to the user with a short, direct answer."""

# Fallback for when the server's template parser misses a call and it lands in plain text.
# Qwen-style models (which Bonsai is built on) are trained to write tool calls as
#   <tool_call>{"name": "...", "arguments": {...}}</tool_call>
# llama-server normally converts that into structured tool_calls, but if the model
# formats it slightly wrong, the raw tag ends up in the answer text. re.S lets `.` match
# newlines, and `.*?` is non-greedy so two calls in a row are matched separately.
_TEXT_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


@dataclass
class AgentEvents:
    """Hooks for showing progress. All optional.

    The Agent itself never prints anything; it reports what's happening through these
    callbacks. The CLI uses them to print coloured output, but a GUI, a logger or a
    test could plug in different ones, or none at all.
    """
    on_content: Callable[[str], None] | None = None          # each fragment of answer text
    on_reasoning: Callable[[str], None] | None = None        # each fragment of "thinking" text
    on_reply: Callable[[Reply], None] | None = None          # each complete model reply
    on_tool_call: Callable[[ToolCall], None] | None = None   # just before a tool runs
    on_tool_result: Callable[[ToolCall, str], None] | None = None  # just after it returns
    approve: Callable[[Tool, dict], bool] | None = None  # for tools registered with confirm=True
    # Note: if approve is None, confirm=True tools run without asking.


@dataclass
class Agent:
    client: ChatClient           # talks to llama-server
    tools: ToolRegistry          # what the model is allowed to call
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    max_steps: int = 15          # max model calls per user turn
    events: AgentEvents = field(default_factory=AgentEvents)
    messages: list[dict] = field(default_factory=list)  # the conversation so far

    def __post_init__(self):
        # Start with just the system prompt, unless a saved conversation was passed in.
        if not self.messages:
            self.reset()

    def reset(self) -> None:
        """Forget the conversation (the CLI's /reset command)."""
        self.messages = [{"role": "system", "content": self.system_prompt}]

    def run(self, user_input: str) -> str:
        """Process one user turn to completion and return the final answer.

        Calling run() again continues the same conversation, so follow-up questions
        like "now read that file" work.
        """
        self.messages.append({"role": "user", "content": user_input})
        ev = self.events
        for _ in range(self.max_steps):
            # 1. Ask the model what to do next, given the whole conversation so far.
            #    (`or None` avoids sending an empty tools list when tools are disabled.)
            reply = self.client.chat(self.messages, tools=self.tools.schemas() or None,
                                     on_content=ev.on_content, on_reasoning=ev.on_reasoning)
            self._recover_text_tool_calls(reply)
            if ev.on_reply:
                ev.on_reply(reply)
            self.messages.append(reply.to_message())

            # 2. No tool calls means the model has given its final answer.
            if not reply.tool_calls:
                return reply.content.strip()

            # 3. Run every tool it asked for (there can be several in one reply) and add
            #    each result to the conversation. The tool_call_id links each result to
            #    the call it answers, so the model knows which output belongs to which call.
            for call in reply.tool_calls:
                if ev.on_tool_call:
                    ev.on_tool_call(call)
                result = self.tools.call(call.name, call.arguments, approve=ev.approve)
                if ev.on_tool_result:
                    ev.on_tool_result(call, result)
                self.messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": result})
            # ...then loop back to step 1 so the model can read the results.

        # Hit the step limit. Record it in the history so the conversation stays valid
        # (a user message must follow an assistant message) and the model knows on the
        # next turn that it was cut off.
        note = f"[stopped after {self.max_steps} steps without a final answer]"
        self.messages.append({"role": "assistant", "content": note})
        return note

    @staticmethod
    def _recover_text_tool_calls(reply: Reply) -> None:
        """If tool calls ended up as <tool_call> text in the answer, turn them into real ones.

        Modifies `reply` in place. Does nothing if the server already parsed the calls
        or there's no <tool_call> tag in the text.
        """
        if reply.tool_calls or "<tool_call>" not in reply.content:
            return
        for m in _TEXT_CALL.finditer(reply.content):
            try:
                obj = json.loads(m.group(1))
            except json.JSONDecodeError:
                continue  # garbled JSON: skip this one rather than crash
            # Models use either "arguments" or "parameters" for the argument object.
            args = obj.get("arguments", obj.get("parameters", {}))
            # Invent an id (the text form has none), and store arguments as a JSON string
            # to match what the server would have produced.
            reply.tool_calls.append(ToolCall(id=f"call_{uuid.uuid4().hex[:8]}", name=obj.get("name", ""),
                                             arguments=args if isinstance(args, str) else json.dumps(args)))
        if reply.tool_calls:
            # Remove the raw tags so they don't also appear as part of the answer text.
            reply.content = _TEXT_CALL.sub("", reply.content).strip()
