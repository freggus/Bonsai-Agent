"""Every tool the model can call. To add one, write a function inside
register_builtin_tools() and decorate it with @registry.tool (see word_count at the end).

Tips for tools a small model will use well:
  - Give the function a clear verb-style name (word_count, not wc).
  - The docstring is what the model reads to decide when to use the tool, so say
    plainly what it does and give an example value for each argument.
  - Return a string or a dict/list (dicts and lists are sent to the model as JSON).
  - Raising an exception is fine: the error message is shown to the model, which
    usually retries with corrected arguments.
  - Keep output short (wrap it in _clip()). The whole conversation has to fit in
    about 4096 tokens.

Tools are defined inside register_builtin_tools() rather than at module level so they
can share `root` (the working directory) through a closure: relative paths the model
gives are resolved against the folder you passed as --workdir, not wherever Python
happens to be running from.

Two of the tools change things on your PC (write_file, run_shell), so they are
registered with confirm=True: the CLI asks you before each call unless you pass --yes.
"""
from __future__ import annotations

import ast
import datetime as _dt
import operator
import os
import ssl
import subprocess
import urllib.request
from pathlib import Path

from .tools import ToolRegistry

try:
    import truststore  # optional: py -m pip install truststore
except ImportError:
    truststore = None

MAX_OUTPUT = 5000  # characters (~1300 tokens); keeps a 4096-token context from filling up


def _clip(text: str) -> str:
    """Truncate long tool output and say so, so the model knows the text was cut."""
    if len(text) <= MAX_OUTPUT:
        return text
    return text[:MAX_OUTPUT] + f"\n... [truncated {len(text) - MAX_OUTPUT} chars]"


def _ssl_context() -> ssl.SSLContext:
    """Certificate checking that works on Windows. Verification is always on.

    Windows only downloads a root certificate the first time one of its own programs needs
    it. Python reads the roots already present, so a valid site whose root hasn't been
    downloaded yet fails with "unable to get local issuer certificate". truststore asks
    Windows itself to check the certificate, which fetches missing roots when needed.
    """
    if truststore:
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return ssl.create_default_context()


# --- Safe arithmetic --------------------------------------------------------------
# A 2-bit model is unreliable at arithmetic, so we give it a calculator. Using Python's
# eval() for that would let the model run arbitrary code, so instead we parse the
# expression into a syntax tree and evaluate only numbers and the operators below.

# Maps each allowed syntax-tree operator node type to the function that performs it.
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
        ast.USub: operator.neg, ast.UAdd: operator.pos}


def _eval(node):
    """Recursively evaluate an arithmetic syntax tree; reject anything else."""
    if isinstance(node, ast.Expression):                      # the top-level wrapper
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):  # a number
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:  # a + b, a * b, ...
        return _OPS[type(node.op)](_eval(node.left), _eval(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:  # -a, +a
        return _OPS[type(node.op)](_eval(node.operand))
    # Names, function calls, attribute access, strings... are all refused.
    raise ValueError("only numbers and + - * / // % ** are allowed")


def register_builtin_tools(registry: ToolRegistry, workdir: str | Path = ".") -> ToolRegistry:
    """Add the built-in tools to `registry` and return it (so calls can be chained)."""
    root = Path(workdir).resolve()

    def resolve(path: str) -> Path:
        """Absolute paths are used as given; relative ones are taken from the workdir.

        Note: this is a convenience, not a sandbox. The model can still pass an absolute
        path or "..", which is one reason write_file and run_shell need approval.
        """
        p = Path(path)
        return (p if p.is_absolute() else root / p).resolve()

    @registry.tool
    def calculator(expression: str) -> str:
        """Evaluate an arithmetic expression exactly. Use this instead of doing math in your head.

        Args:
            expression: e.g. "(17 * 23) / 4 + 2 ** 10"
        """
        # mode="eval" accepts a single expression only, never statements like `import os`.
        return str(_eval(ast.parse(expression, mode="eval")))

    @registry.tool
    def current_datetime() -> str:
        """Get the current local date and time."""
        # The model has no clock and its training data stops at some date, so without
        # this it would guess "today" wrongly.
        return _dt.datetime.now().astimezone().strftime("%A %Y-%m-%d %H:%M:%S %Z")

    @registry.tool
    def list_dir(path: str = ".") -> str:
        """List files and folders in a directory.

        Args:
            path: Directory path, relative to the working directory or absolute.
        """
        d = resolve(path)
        # Folders first, then files, each alphabetically (case-insensitive).
        entries = sorted(d.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        # Folders get a trailing "/" so the model can tell them apart; files show a size.
        # Capped at 300 entries so a huge folder can't flood the context.
        lines = [f"{e.name}/" if e.is_dir() else f"{e.name}  ({e.stat().st_size} bytes)" for e in entries[:300]]
        return _clip("\n".join(lines) or "(empty)")

    @registry.tool
    def read_file(path: str, start_line: int = 1, max_lines: int = 200) -> str:
        """Read a text file, optionally a range of lines.

        Args:
            path: File path, relative to the working directory or absolute.
            start_line: First line to return (1-based).
            max_lines: Maximum number of lines to return.
        """
        # errors="replace" means binary or oddly-encoded files don't crash the tool.
        lines = resolve(path).read_text(encoding="utf-8", errors="replace").splitlines()
        chunk = lines[max(start_line - 1, 0): start_line - 1 + max_lines]
        # Prefix line numbers so the model can refer to them and ask for the next range.
        out = "\n".join(f"{i}: {l}" for i, l in enumerate(chunk, start=start_line))
        if start_line - 1 + max_lines < len(lines):
            # Tell the model there's more, so it knows to page through with start_line.
            out += f"\n... ({len(lines)} lines total)"
        return _clip(out)

    @registry.tool(confirm=True)
    def write_file(path: str, content: str) -> str:
        """Create or overwrite a text file with the given content.

        Args:
            path: File path, relative to the working directory or absolute.
            content: The full text to write.
        """
        p = resolve(path)
        p.parent.mkdir(parents=True, exist_ok=True)  # create missing folders
        p.write_text(content, encoding="utf-8")
        # Report the absolute path back so the model (and you) can see exactly where it went.
        return f"Wrote {len(content)} characters to {p}"

    @registry.tool(confirm=True)
    def run_shell(command: str, timeout: int = 60) -> str:
        """Run a PowerShell command (cmd on non-Windows: sh) in the working directory and return its output.

        Args:
            command: The command to run.
            timeout: Seconds before the command is killed.
        """
        # -NoProfile skips your PowerShell profile (faster, predictable);
        # -NonInteractive makes anything that waits for input fail instead of hanging.
        shell = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command] if os.name == "nt" \
            else ["sh", "-c", command]
        r = subprocess.run(shell, cwd=root, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        # Include the exit code and stderr: error messages are what let the model fix
        # a failed command on its next attempt.
        out = (r.stdout or "") + (f"\n[stderr]\n{r.stderr}" if r.stderr else "")
        return _clip(f"[exit code {r.returncode}]\n{out.strip()}")

    @registry.tool
    def fetch_url(url: str) -> str:
        """Download a web page or API response and return its text (HTML tags are not stripped).

        Args:
            url: An http or https URL.
        """
        # Block file://, ftp:// and similar schemes, which urllib would otherwise open.
        if not url.startswith(("http://", "https://")):
            return "Error: only http(s) URLs are allowed"
        req = urllib.request.Request(url, headers={"User-Agent": "bonsai-agent/0.1"})
        with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as r:
            # Decode using the charset the server declares, falling back to UTF-8.
            return _clip(r.read().decode(r.headers.get_content_charset() or "utf-8", "replace"))

    @registry.tool
    def word_count(text: str) -> dict:
        """Count words, lines and characters in a piece of text.

        Args:
            text: The text to measure.
        """
        return {"words": len(text.split()), "lines": text.count("\n") + 1, "characters": len(text)}

    return registry
