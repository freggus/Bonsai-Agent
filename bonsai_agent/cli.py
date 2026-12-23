"""Command-line interface: interactive chat, or a single prompt with -p.

This is the glue that wires the other modules together:

    parse flags -> build the tool registry -> start llama-server (server.py)
      -> create a ChatClient (client.py) and an Agent (agent.py)
      -> either run one prompt (-p) or loop reading what you type
      -> stop llama-server on exit

It's also where all printing happens: the Agent reports progress through the
AgentEvents callbacks built in make_events(), and those callbacks print to the console.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .agent import DEFAULT_SYSTEM_PROMPT, NO_TOOLS_SYSTEM_PROMPT, Agent, AgentEvents
from .builtin_tools import register_builtin_tools
from .client import ChatClient
from .server import LlamaServer
from .tools import ToolRegistry

# --- Console setup (runs once, when the module is imported) -------------------------
if os.name == "nt":
    # Calling os.system with any command switches the Windows console into a mode that
    # understands ANSI colour codes; without it they'd print as junk like "←[36m".
    os.system("")  # enable ANSI colours in the Windows console
for stream in (sys.stdout, sys.stderr):
    try:
        # The Windows console defaults to a legacy code page; force UTF-8 so model output
        # containing non-ASCII characters (and the "→" below) doesn't crash print().
        stream.reconfigure(encoding="utf-8")
    except Exception:
        pass  # e.g. output redirected to something that can't be reconfigured

# ANSI escape codes: DIM = faint text (reasoning, tool output), CYAN = tool calls,
# YELLOW = approval prompts and errors, GREEN = prompts. RESET returns to normal.
DIM, CYAN, YELLOW, GREEN, RESET = "\033[2m", "\033[36m", "\033[33m", "\033[32m", "\033[0m"


def build_parser() -> argparse.ArgumentParser:
    """Define every command-line flag. Run `py run.py --help` to see them."""
    p = argparse.ArgumentParser(prog="bonsai-agent", description="Run a Bonsai GGUF model as a tool-using agent via llama.cpp.")

    # What to do
    p.add_argument("-p", "--prompt", help="Run one task and exit instead of starting a chat.")
    add_model_args(p)
    p.add_argument("--workdir", default=os.getcwd(), help="Folder the file and shell tools operate in.")
    p.add_argument("--no-tools", action="store_true", help="Plain chat, no tools.")
    p.add_argument("--yes", action="store_true", help="Run write_file / run_shell without asking.")
    p.add_argument("--hide-thinking", action="store_true", help="Don't print the model's reasoning.")
    return p


def add_model_args(p: argparse.ArgumentParser) -> None:
    """Flags for the server, sampling and agent loop. Shared with run_eval.py."""
    # Where the model and server are
    p.add_argument("--model", help="Path to the .gguf (default: $BONSAI_MODEL or auto-detect in the HF cache).")
    p.add_argument("--server", help="Path to llama-server (default: $LLAMA_SERVER, PATH, or the winget install).")
    p.add_argument("--url", help="Use an already running server at this URL instead of starting one.")
    p.add_argument("--port", type=int, default=8089)

    # llama-server performance/memory settings (see LlamaServer in server.py)
    p.add_argument("--ctx", type=int, default=4096,
                   help="Context size in tokens. 8192 runs out of memory on the AMD iGPU; works with --device none.")
    p.add_argument("--ngl", help="GPU layers to offload (llama.cpp -ngl). Default: llama.cpp decides.")
    p.add_argument("--device", help="llama.cpp --device, e.g. 'none' for pure CPU or 'Vulkan0' for the GPU.")
    p.add_argument("--threads", type=int)
    p.add_argument("--batch", type=int, default=256, help="Prompt batch size; lower it if the GPU runs out of memory.")

    # Sampling (see ChatClient in client.py)
    p.add_argument("--temperature", type=float, default=0.6)
    p.add_argument("--max-tokens", type=int, default=2048)

    # Agent behaviour
    p.add_argument("--max-steps", type=int, default=15, help="Max model calls per user turn.")
    p.add_argument("--log", help="Write llama-server output to this file.")


def start_server(args) -> tuple[LlamaServer | None, str]:
    """Return (server we started or None, base URL). Uses --url if given."""
    if args.url:
        return None, args.url
    print(f"{DIM}Starting llama-server (first load can take a minute)...{RESET}", flush=True)
    server = LlamaServer(model=args.model, server_bin=args.server, port=args.port, ctx_size=args.ctx,
                         gpu_layers=args.ngl, threads=args.threads, log_file=args.log, batch_size=args.batch,
                         extra_args=["--device", args.device] if args.device else []).start()
    return server, server.base_url


def make_events(args) -> AgentEvents:
    """Build the callbacks that turn agent activity into console output.

    They're defined as nested functions so they can read `args` (e.g. --hide-thinking,
    --yes) without needing globals.
    """
    def on_reasoning(text):
        # Thinking text streams in faintly, so it's easy to tell apart from the answer.
        if not args.hide_thinking:
            print(f"{DIM}{text}{RESET}", end="", flush=True)

    def on_content(text):
        # end="" because fragments arrive mid-word; flush=True so each appears immediately.
        print(text, end="", flush=True)

    def on_tool_call(call):
        print(f"\n{CYAN}→ {call.name}({call.arguments}){RESET}", flush=True)

    def on_tool_result(call, result):
        # Show only the start of long results on screen; the model still gets the full text.
        preview = result if len(result) < 600 else result[:600] + " …"
        print(f"{DIM}{preview}{RESET}\n", flush=True)

    def approve(tool, tool_args):
        """Ask before running a tool registered with confirm=True."""
        if args.yes:
            return True
        # If input isn't a terminal (piped, or run from a script), we can't ask anyone,
        # so refuse: it's safer to decline than to run a command silently.
        if not sys.stdin.isatty():
            return False
        # Show the arguments (capped at 500 chars) so you can see exactly what will run.
        print(f"{YELLOW}Allow {tool.name} with {json.dumps(tool_args, ensure_ascii=False)[:500]}? [y/N] {RESET}", end="", flush=True)
        # Anything other than y/yes, including just pressing Enter, counts as "no".
        return input().strip().lower() in ("y", "yes")

    return AgentEvents(on_content=on_content, on_reasoning=on_reasoning,
                       on_tool_call=on_tool_call, on_tool_result=on_tool_result, approve=approve)


def chat_loop(agent: Agent) -> None:
    """Interactive mode: read a line, run the agent on it, repeat until /exit."""
    print(f"{GREEN}Bonsai agent ready.{RESET} Commands: /reset  /tools  /exit")
    while True:
        try:
            line = input(f"\n{GREEN}you> {RESET}").strip()
        except (EOFError, KeyboardInterrupt):
            # Ctrl+Z/Ctrl+D (end of input) or Ctrl+C at the prompt: quit cleanly.
            print()
            return
        if not line:
            continue

        # Slash commands are handled here and never sent to the model.
        if line in ("/exit", "/quit"):
            return
        if line == "/reset":
            agent.reset()
            print("(conversation cleared)")
            continue
        if line == "/tools":
            for t in agent.tools.tools.values():
                print(f"  {t.name}{' (asks first)' if t.confirm else ''}: {t.description}")
            continue

        # Anything else is a task for the agent. Its reply is printed live by the
        # callbacks, so the return value of run() isn't needed here.
        print(f"{GREEN}bonsai> {RESET}", end="", flush=True)
        try:
            agent.run(line)
        except KeyboardInterrupt:
            # Ctrl+C while the model is working cancels just this turn, not the program.
            # Adding an assistant message keeps the history valid for the next turn.
            print("\n(interrupted)")
            agent.messages.append({"role": "assistant", "content": "[interrupted by user]"})
        print()


def main(argv=None) -> None:
    """Entry point. `argv` lets tests pass flags directly instead of using sys.argv."""
    args = build_parser().parse_args(argv)

    # 1. Collect the tools the model may call.
    registry = ToolRegistry()
    if not args.no_tools:
        register_builtin_tools(registry, args.workdir)

    # 2. Get a server to talk to: either one you're already running (--url), or start one.
    server, base_url = start_server(args)

    # 3. Run the agent. The `finally` makes sure a server we started is always shut down,
    #    however we leave: normal exit, error, or Ctrl+C.
    try:
        client = ChatClient(base_url, temperature=args.temperature, max_tokens=args.max_tokens)
        prompt = NO_TOOLS_SYSTEM_PROMPT if args.no_tools else DEFAULT_SYSTEM_PROMPT
        agent = Agent(client, registry, system_prompt=prompt, max_steps=args.max_steps, events=make_events(args))
        if args.prompt:
            agent.run(args.prompt)
            print()
        else:
            chat_loop(agent)
    except (ConnectionError, RuntimeError) as e:
        # ConnectionError: llama-server died mid-reply (the connection was reset).
        # RuntimeError: llama-server reported an error in the stream (see client.py).
        # On this PC the cause has always been the iGPU running out of memory, so say
        # what to try instead of showing a Python traceback.
        print(f"\n{YELLOW}llama-server failed: {e}\nThis is usually the GPU running out of memory. "
              f"Try a smaller --ctx or --batch, or --device none (CPU only). Add --log server.log for details.{RESET}")
        sys.exit(1)
    finally:
        if server:
            server.stop()


if __name__ == "__main__":
    main()
