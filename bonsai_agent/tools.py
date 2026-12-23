"""Tool registry: turn plain Python functions into model-callable tools.

    registry = ToolRegistry()

    @registry.tool
    def get_weather(city: str, units: str = "metric") -> str:
        '''Get the current weather for a city.

        Args:
            city: City name, e.g. "Paris".
            units: "metric" or "imperial".
        '''
        ...

The JSON schema is built from the type hints, and descriptions from the docstring.

Why this exists: to offer the model a tool, the API needs a JSON Schema describing the
tool's name, purpose and parameters. Writing those by hand is tedious and easy to get
out of sync with the code, so the decorator generates it. For the function above it
produces:

    {"type": "function",
     "function": {"name": "get_weather",
                  "description": "Get the current weather for a city.",
                  "parameters": {"type": "object",
                                 "properties": {"city":  {"type": "string", "description": "City name, e.g. \\"Paris\\"."},
                                                "units": {"type": "string", "description": "\\"metric\\" or \\"imperial\\"."}},
                                 "required": ["city"]}}}

The model only ever sees that schema, so the docstring is effectively the tool's
instructions: write it for the model, and be concrete.
"""
from __future__ import annotations

import inspect
import json
import re
import typing
from dataclasses import dataclass
from typing import Callable

# Python type -> JSON Schema type name. Anything not listed falls back to "string".
_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array", dict: "object"}


def _json_type(annotation) -> dict:
    """Convert one type hint into a JSON Schema fragment."""
    origin = typing.get_origin(annotation)  # e.g. list[int] -> list, Optional[str] -> Union

    # Optional[X] / X | None: the model just needs to know the underlying type X.
    # (The second test catches the `X | None` syntax, whose origin is types.UnionType.)
    if origin is typing.Union or str(origin) == "<class 'types.UnionType'>":
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        return _json_type(args[0]) if args else {"type": "string"}

    # Literal["a", "b"]: a fixed set of allowed values. Enums help small models a lot,
    # because they don't have to guess the exact spelling.
    if origin is typing.Literal:
        return {"type": "string", "enum": list(typing.get_args(annotation))}

    # list[X] / tuple[X, ...]: an array, with item type if one was given.
    if origin in (list, tuple):
        args = typing.get_args(annotation)
        return {"type": "array", "items": _json_type(args[0]) if args else {}}

    # Plain types (str, int, ...) or bare generics like dict[str, int] -> look up the base.
    return {"type": _JSON_TYPES.get(origin or annotation, "string")}


def _parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    """Split a Google-style docstring into (summary, {param_name: description}).

    Everything before "Args:" becomes the tool description (whitespace collapsed to one
    line). Under "Args:", each "name: text" or "name (type): text" line starts a param;
    indented continuation lines are joined onto the previous param's description.
    """
    doc = inspect.cleandoc(doc or "")  # strip the common leading indentation
    summary, _, rest = doc.partition("Args:")
    params = {}
    # Regex, piece by piece:
    #   ^\s*(\w+)                 the parameter name at the start of a line
    #   \s*(?:\([^)]*\))?:        an optional "(type)" and then the colon
    #   \s*(.+                    the description's first line...
    #   (?:\n(?!...).+)*)         ...plus any following lines that do NOT themselves look
    #                             like the start of another "name:" entry
    for m in re.finditer(r"^\s*(\w+)\s*(?:\([^)]*\))?:\s*(.+(?:\n(?!\s*\w+\s*(?:\([^)]*\))?:).+)*)", rest, re.M):
        params[m.group(1)] = " ".join(m.group(2).split())
    return " ".join(summary.split()), params


@dataclass
class Tool:
    """A registered tool: its schema pieces plus the Python function that implements it."""
    name: str
    description: str
    parameters: dict       # JSON Schema object describing the arguments
    func: Callable         # the function to call with the parsed arguments
    confirm: bool = False  # ask the user before running

    def schema(self) -> dict:
        """The tool definition in the OpenAI "tools" format that llama-server accepts."""
        return {"type": "function",
                "function": {"name": self.name, "description": self.description, "parameters": self.parameters}}


class ToolRegistry:
    """Holds all tools available to the agent, keyed by name."""

    def __init__(self):
        self.tools: dict[str, Tool] = {}

    def tool(self, func: Callable | None = None, *, name: str | None = None, confirm: bool = False):
        """Decorator. Use bare (@registry.tool) or with options (@registry.tool(confirm=True)).

        The function itself is returned unchanged, so it can still be called normally.
        """
        def register(f: Callable) -> Callable:
            # get_type_hints resolves string annotations (we use `from __future__ import
            # annotations`, which turns every hint into a string) into real types.
            hints = typing.get_type_hints(f)
            summary, param_docs = _parse_docstring(f.__doc__)
            props, required = {}, []
            for pname, p in inspect.signature(f).parameters.items():
                prop = _json_type(hints.get(pname, str))  # un-annotated params default to string
                if pname in param_docs:
                    prop["description"] = param_docs[pname]
                props[pname] = prop
                # Parameters without a default value must be supplied by the model.
                if p.default is inspect.Parameter.empty:
                    required.append(pname)
            tname = name or f.__name__
            self.tools[tname] = Tool(tname, summary or tname,
                                     {"type": "object", "properties": props, "required": required}, f, confirm)
            return f

        # Support both forms:
        #   @registry.tool          -> Python calls tool(func): register it right away
        #   @registry.tool(...)     -> Python calls tool(confirm=...) first, which must
        #                              return the real decorator to apply to the function
        return register(func) if func else register

    def schemas(self) -> list[dict]:
        """All tool definitions, ready to send with every chat request."""
        return [t.schema() for t in self.tools.values()]

    def call(self, name: str, arguments: str | dict,
             approve: Callable[[Tool, dict], bool] | None = None) -> str:
        """Run a tool and return its result as a string. Errors are returned, not raised,
        so the model can see them and recover.

        Small models make mistakes: wrong tool names, malformed JSON, missing arguments.
        Instead of crashing, each failure is reported back as the tool's "result", and
        the model usually corrects itself on its next try.
        """
        tool = self.tools.get(name)
        if tool is None:
            return f"Error: unknown tool '{name}'. Available: {', '.join(self.tools)}"

        # The model sends arguments as a JSON string; parse it into a dict of kwargs.
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments)
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except Exception as e:
            return f"Error: could not parse arguments as JSON ({e}). Got: {arguments!r}"

        # Side-effecting tools (writing files, running commands) go through the
        # approval callback first; the CLI uses it to show a y/N prompt.
        if tool.confirm and approve and not approve(tool, args):
            return "The user declined to run this tool call."

        try:
            result = tool.func(**args)
        except TypeError as e:
            # Usually a missing or unexpected argument name, e.g. {"file": ...} instead of {"path": ...}.
            return f"Error: bad arguments for {name}: {e}"
        except Exception as e:
            return f"Error: {type(e).__name__}: {e}"

        # The model can only read text, so dicts/lists/numbers are turned into JSON.
        # default=str handles anything json can't serialise (dates, Paths, ...).
        if not isinstance(result, str):
            result = json.dumps(result, default=str, indent=2)
        return result
