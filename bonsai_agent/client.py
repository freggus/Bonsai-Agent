"""Minimal streaming client for llama-server's OpenAI-compatible chat endpoint.

We send the whole conversation (a list of {"role": ..., "content": ...} messages) plus
the tool definitions, and llama-server streams the reply back token by token using
Server-Sent Events (SSE): a series of lines like

    data: {"choices":[{"delta":{"content":"Hel"}}]}
    data: {"choices":[{"delta":{"content":"lo"}}]}
    data: [DONE]

Each "delta" holds only the *new* piece of text. We glue the pieces together and, as
they arrive, pass them to callbacks so the CLI can print them live. That matters on
this hardware: a reply can take 20+ seconds, and watching it appear is much nicer
than staring at a blank screen.

Only the Python standard library is used (urllib), so there is nothing to pip install.
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class ToolCall:
    """One request from the model to run a tool."""
    id: str         # unique id; the tool's result must be sent back with the same id
    name: str       # which tool, e.g. "calculator"
    arguments: str  # raw JSON string as produced by the model, e.g. '{"expression": "2+2"}'


@dataclass
class Reply:
    """Everything the model produced in one response."""
    content: str = ""         # the visible answer text
    reasoning: str = ""       # "thinking" text (Bonsai is a reasoning model; llama-server
                              # splits the <think>...</think> part out into its own field)
    tool_calls: list[ToolCall] = field(default_factory=list)  # empty -> the model is done
    finish_reason: str | None = None  # "stop", "tool_calls", or "length" (hit max_tokens or ctx)
    completion_tokens: int | None = None  # tokens generated, thinking included (from the server)

    def to_message(self) -> dict:
        """The assistant message to append to the conversation history.

        The reasoning text is deliberately left out: the model doesn't need to re-read
        its old thoughts, and dropping them saves a lot of the small context window.
        """
        msg: dict = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            # OpenAI message format for tool calls. The chat template in the GGUF turns
            # this back into whatever text format the model was trained on.
            msg["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                for c in self.tool_calls
            ]
        return msg


class ChatClient:
    def __init__(self, base_url: str, timeout: float = 600.0, **sampling):
        self.url = base_url.rstrip("/") + "/v1/chat/completions"
        # Generous timeout: prompt processing on CPU can take well over a minute.
        self.timeout = timeout
        # Sampling defaults; override with e.g. ChatClient(url, temperature=0.2).
        #   temperature: randomness. Lower = more deterministic, usually better for tool use.
        #   top_p:       only sample from the most likely tokens covering 95% of probability.
        #   max_tokens:  cap on reply length (reasoning counts too), so a rambling model
        #                can't run forever.
        # Any other OpenAI/llama.cpp parameter (top_k, min_p, repeat_penalty, ...) can be
        # passed the same way and is forwarded as-is.
        self.sampling = {"temperature": 0.6, "top_p": 0.95, "max_tokens": 2048, **sampling}

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             on_content: Callable[[str], None] | None = None,
             on_reasoning: Callable[[str], None] | None = None) -> Reply:
        """Send the conversation, stream the reply, and return it fully assembled.

        on_content / on_reasoning are called with each new fragment of text as it
        arrives (for live display). Tool calls are only returned at the end, once
        their JSON arguments are complete.
        """
        body = {"messages": messages, "stream": True, "stream_options": {"include_usage": True}, **self.sampling}
        if tools:
            body["tools"] = tools
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        reply = Reply()

        # Tool calls also arrive in fragments: the first chunk for a call carries its
        # id and name, and later chunks carry slices of the arguments JSON. Each
        # fragment says which call it belongs to via "index" (the model can request
        # several tools at once), so we accumulate them per index here.
        partial: dict[int, dict] = {}  # tool-call index -> accumulated fields

        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            # Iterating over the response yields it one line at a time as it streams in.
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue  # blank separator lines between SSE events
                data = line[5:].strip()
                if data == "[DONE]":
                    break     # end-of-stream marker
                chunk = json.loads(data)
                if "error" in chunk:
                    # The server reports failures mid-stream this way, e.g. GPU out of memory.
                    raise RuntimeError(chunk["error"])
                if chunk.get("usage"):  # sent once, in the last chunk
                    reply.completion_tokens = chunk["usage"].get("completion_tokens")
                for choice in chunk.get("choices", []):
                    delta = choice.get("delta") or {}

                    # Thinking text: shown dimmed by the CLI.
                    if delta.get("reasoning_content"):
                        reply.reasoning += delta["reasoning_content"]
                        if on_reasoning:
                            on_reasoning(delta["reasoning_content"])

                    # The actual answer text.
                    if delta.get("content"):
                        reply.content += delta["content"]
                        if on_content:
                            on_content(delta["content"])

                    # Fragments of tool calls: append each piece to the right call.
                    for tc in delta.get("tool_calls") or []:
                        slot = partial.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                        slot["id"] = tc.get("id") or slot["id"]   # id is sent once; keep it
                        fn = tc.get("function") or {}
                        slot["name"] += fn.get("name") or ""
                        slot["arguments"] += fn.get("arguments") or ""

                    if choice.get("finish_reason"):
                        reply.finish_reason = choice["finish_reason"]

        # Turn the accumulated fragments into ToolCall objects, in the order the model
        # made them. Fill in an id or empty arguments if the model left them out, so
        # the rest of the code never has to deal with missing values.
        for i in sorted(partial):
            p = partial[i]
            reply.tool_calls.append(ToolCall(id=p["id"] or f"call_{i}", name=p["name"], arguments=p["arguments"] or "{}"))
        return reply
