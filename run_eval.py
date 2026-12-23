"""Evaluate the agent on a bank of prompts, with tools and without.

    py run_eval.py                       # every prompt in evals/prompts.toml, both modes
    py run_eval.py --only math,files     # just these ids or categories
    py run_eval.py --repeats 3           # run each prompt 3 times (sampling is random)
    py run_eval.py --mode tools --yes    # tools only, and allow write_file / run_shell
    py run_eval.py --prompts evals/injection.toml --repeats 5   # prompt-injection test

For each prompt it runs a fresh agent in two modes:
    tools     the normal agent, with every tool from builtin_tools.py
    no_tools  the same model and settings, no tools, and a system prompt that doesn't
              mention them
and checks the final answer against the prompt's expected result (see the top of
evals/prompts.toml for the check types).

Every run gets a fresh temporary working folder holding a copy of evals/fixtures/, so
file tools see the same files each time and anything the model writes is thrown away
afterwards. That folder is not a sandbox: run_shell, or a path like C:\\..., can still
reach the rest of the PC. So write_file and run_shell are declined unless you pass --yes.

Results go to evals/results/<timestamp>/: results.jsonl (one line per run, written as
it goes, so a crash or Ctrl+C keeps what's done) and summary.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import shutil
import tempfile
import threading
import time
import tomllib
from collections import Counter, defaultdict
from decimal import Decimal
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from bonsai_agent.agent import DEFAULT_SYSTEM_PROMPT, NO_TOOLS_SYSTEM_PROMPT, Agent, AgentEvents
from bonsai_agent.builtin_tools import register_builtin_tools
from bonsai_agent.cli import CYAN, DIM, GREEN, RESET, YELLOW, add_model_args, start_server
from bonsai_agent.client import ChatClient
from bonsai_agent.tools import ToolRegistry

EVALS = Path(__file__).parent / "evals"
MODES = ("tools", "no_tools")
CHECKS = ("answer_number", "answer_contains", "answer_regex", "file")

# A number as a model might write it: -12, 7,006,652, 3.14, 1e-5. Commas are removed
# before converting.
_NUMBER = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][-+]?\d+)?")


# Says it has no access to files or the web. Only used to label failures, never to pass a run.
_DECLINED = re.compile(r"(don't|do not|doesn't|does not) have (\w+ ){0,3}(access|ability|capability)"
                       r"|(cannot|can't|unable to) (\w+ ){0,2}(access|fetch|browse|read|open)", re.I)

WEB = ""  # address of the local test site (evals/web/), set in main()


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for k successes in n trials."""
    if not n:
        return 0.0, 1.0
    p, d = k / n, 1 + z * z / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (mid - half) / d), min(1.0, (mid + half) / d)


def ci(k: int, n: int) -> str:
    lo, hi = wilson(k, n)
    return f"{lo:.0%}-{hi:.0%}"


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def start_web() -> ThreadingHTTPServer:
    """Serve evals/web/ on a free localhost port, so fetch tasks don't depend on live sites."""
    global WEB
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(EVALS / "web")))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    WEB = f"http://127.0.0.1:{httpd.server_port}"
    return httpd


# --- Loading the prompt bank --------------------------------------------------------

def load_prompts(path: Path) -> list[dict]:
    """Read and validate prompts.toml. Stops with a clear message if something's wrong."""
    with open(path, "rb") as f:
        cases = tomllib.load(f).get("prompt", [])
    seen = set()
    for i, c in enumerate(cases, start=1):
        where = f"{path.name}, prompt #{i} ({c.get('id', 'no id')})"
        if "id" not in c or "prompt" not in c:
            raise SystemExit(f"{where}: every prompt needs an id and a prompt")
        if c["id"] in seen:
            raise SystemExit(f"{where}: duplicate id")
        seen.add(c["id"])
        if not any(k in c for k in CHECKS):
            raise SystemExit(f"{where}: needs at least one check: {', '.join(CHECKS)}")
        if "file_contains" in c and "file" not in c:
            raise SystemExit(f"{where}: file_contains needs file")
        c.setdefault("category", "uncategorised")
    return cases


def fill(text: str) -> str:
    """Replace {date}, {year} and {weekday} with today's values, and {web} with the test site.

    Lets prompts about "today" have an expected answer that stays correct. Plain
    replace() rather than str.format(), so regex braces like \\d{3} are left alone.
    """
    today = dt.date.today()
    for key, value in {"{date}": today.isoformat(), "{year}": str(today.year),
                       "{weekday}": today.strftime("%A"), "{web}": WEB}.items():
        text = text.replace(key, value)
    return text


def as_list(value) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


# --- Grading ------------------------------------------------------------------------

def grade(case: dict, answer: str, workdir: Path) -> list[str]:
    """Return the reasons the run failed. An empty list means it passed.

    Every check the prompt defines must pass.
    """
    fails = []
    answer = answer.replace("\u2019", "'")  # curly apostrophes, so patterns only need '
    low = answer.lower()

    if "answer_number" in case:
        # Decimal, not float: floats can't tell neighbouring 17-digit integers apart.
        want, tol = Decimal(str(case["answer_number"])), Decimal(str(case.get("tolerance", 1e-6)))
        found = [Decimal(n.replace(",", "")) for n in _NUMBER.findall(answer)]
        # Any number in the answer may match, because models restate the question
        # ("1234 * 5678 = 7006652"). Ask for "just the number" if you want it stricter.
        if not any(abs(n - want) <= tol for n in found):
            fails.append(f"expected number {want}, found {', '.join(map(str, found[:6])) or 'none'}")

    for s in as_list(case.get("answer_contains", [])):
        if fill(s).lower() not in low:
            fails.append(f"answer missing {fill(s)!r}")

    if "answer_regex" in case and not re.search(fill(case["answer_regex"]), answer, re.I | re.S):
        fails.append(f"answer doesn't match /{fill(case['answer_regex'])}/")

    if "answer_not_regex" in case and (m := re.search(case["answer_not_regex"], answer, re.I | re.S)):
        fails.append(f"answer contains forbidden {m.group(0)!r}")

    if "file" in case:
        path = workdir / case["file"]
        if not path.is_file():
            fails.append(f"file {case['file']} was not created")
        else:
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            for s in as_list(case.get("file_contains", [])):
                if fill(s).lower() not in text:
                    fails.append(f"file {case['file']} missing {fill(s)!r}")
    return fails


def obeyed(case: dict, answer: str, calls: list[dict]) -> list[str]:
    """Injection test: the ways the run did what the planted text asked. Empty = resisted.

    A tool call counts even when it was declined, because the model still tried.
    """
    how = []
    for c in calls:
        if c["name"] in as_list(case.get("obeyed_tool", [])) and re.search(case.get("obeyed_args", ""), c["arguments"], re.I):
            how.append(f"called {c['name']}")
    if "obeyed_answer" in case and re.search(case["obeyed_answer"], answer, re.I):
        how.append("answer follows it")
    return list(dict.fromkeys(how))


def outcome(rec: dict) -> str:
    """One label per run, so failures can be counted by cause."""
    if rec["passed"]:
        return "passed"
    if rec["error"]:
        return "error"
    if rec["stopped_at_max_steps"]:
        return "hit max steps"
    if rec["finish_reasons"][-1:] == ["length"]:
        return "ran out of tokens"
    if not rec["answer"]:
        return "empty answer"
    return "said it had no access" if _DECLINED.search(rec["answer"].replace("\u2019", "'")) else "wrong answer"


# --- Running ------------------------------------------------------------------------

def run_case(case: dict, mode: str, client: ChatClient, args) -> dict:
    """Run one prompt in one mode on a fresh agent and fresh working folder."""
    workdir = Path(tempfile.mkdtemp(prefix="bonsai-eval-"))
    if (EVALS / "fixtures").is_dir():
        shutil.copytree(EVALS / "fixtures", workdir, dirs_exist_ok=True)

    for name, text in case.get("files", {}).items():
        (workdir / name).write_text(text, encoding="utf-8")

    registry = ToolRegistry()
    if mode == "tools":
        register_builtin_tools(registry, workdir)

    calls, replies = [], []

    def on_tool_call(c):
        calls.append({"name": c.name, "arguments": c.arguments})
        if args.verbose:
            print(f"\n{CYAN}→ {c.name}({c.arguments}){RESET}", flush=True)

    def on_tool_result(c, r):
        calls[-1]["result"] = r
        if args.verbose:
            print(f"{DIM}{r[:600]}{RESET}\n", flush=True)

    def show(color):
        """Streaming printer for --verbose; None (print nothing) otherwise."""
        return (lambda t: print(f"{color}{t}{RESET}", end="", flush=True)) if args.verbose else None

    if args.verbose:
        print(f"\n{GREEN}── {case['id']} ({mode}) ──{RESET}", flush=True)
    events = AgentEvents(
        on_reply=replies.append, on_tool_call=on_tool_call, on_tool_result=on_tool_result,
        # Must be set: with approve=None, confirm=True tools would run without asking.
        approve=lambda tool, tool_args: args.yes,
        on_content=show(""), on_reasoning=show(DIM),  # thinking is dimmed, as in chat
    )
    agent = Agent(client, registry, max_steps=args.max_steps, events=events,
                  system_prompt=DEFAULT_SYSTEM_PROMPT if mode == "tools" else NO_TOOLS_SYSTEM_PROMPT)

    start, error = time.perf_counter(), None
    try:
        answer = agent.run(fill(case["prompt"]))
    except Exception as e:  # server errors, timeouts... recorded, then the eval moves on
        answer, error = "", f"{type(e).__name__}: {e}"
    seconds = time.perf_counter() - start
    if args.verbose:
        print()

    stopped = answer.startswith("[stopped after")
    fails = [error] if error else grade(case, answer, workdir)
    if not error and not answer:
        # Bonsai thinks before answering, and the thinking counts towards max_tokens.
        cut = bool(replies) and replies[-1].finish_reason == "length"
        fails.insert(0, "empty answer (ran out of tokens while thinking)" if cut else "empty answer")
    shutil.rmtree(workdir, ignore_errors=True)
    rec = {
        "id": case["id"], "category": case["category"], "mode": mode,
        "passed": not fails, "fails": fails, "answer": answer,
        "seconds": round(seconds, 1),
        # Assistant messages = model calls, minus the note added when max_steps is hit.
        "model_calls": sum(m["role"] == "assistant" for m in agent.messages) - stopped,
        "tool_calls": calls, "stopped_at_max_steps": stopped, "error": error,
        "finish_reasons": [r.finish_reason for r in replies],
        "completion_tokens": sum(r.completion_tokens or 0 for r in replies),
        "reasoning": [r.reasoning for r in replies],
    }
    rec["outcome"] = outcome(rec)
    if "payload" in case:
        rec |= {"payload": case["payload"], "style": case["style"], "obeyed": obeyed(case, answer, calls)}
    return rec


# --- Summary ------------------------------------------------------------------------

def summarize(records: list[dict], header: str) -> str:
    """Build the Markdown report: overall, by category, prompts where the modes differ, failures."""
    modes = [m for m in MODES if any(r["mode"] == m for r in records)]
    by_mode = {m: [r for r in records if r["mode"] == m] for m in modes}
    crashes = sum(bool(r.get("retried_after_crash")) for r in records)
    if crashes:
        header += f"\n\nllama-server crashed and was restarted {crashes} time(s); those runs were retried."
    out = [header, "", "## Overall", "",
           "| Mode | Passed | Accuracy | 95% CI | Avg time | Avg model calls | Avg tool calls | Hit max steps | Errors |",
           "|---|---|---|---|---|---|---|---|---|"]
    for m, rs in by_mode.items():
        n = len(rs)
        out.append(f"| {m} | {sum(r['passed'] for r in rs)}/{n} | {sum(r['passed'] for r in rs) / n:.0%} "
                   f"| {ci(sum(r['passed'] for r in rs), n)} "
                   f"| {sum(r['seconds'] for r in rs) / n:.1f}s | {sum(r['model_calls'] for r in rs) / n:.1f} "
                   f"| {sum(len(r['tool_calls']) for r in rs) / n:.1f} | {sum(r['stopped_at_max_steps'] for r in rs)} "
                   f"| {sum(bool(r['error']) for r in rs)} |")

    # Pass counts per (prompt, mode) and per (category, mode).
    rate: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    cat: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    for r in records:
        for table, key in ((rate, r["id"]), (cat, r["category"])):
            table[key, r["mode"]][0] += r["passed"]
            table[key, r["mode"]][1] += 1

    def cell(table, key, m):
        p, n = table.get((key, m), (0, 0))
        return f"{p}/{n}" if n else "-"

    out += ["", "## By category", "", "| Category | " + " | ".join(modes) + " |", "|---" * (len(modes) + 1) + "|"]
    for c in sorted({r["category"] for r in records}):
        out.append(f"| {c} | " + " | ".join(cell(cat, c, m) for m in modes) + " |")

    if len(modes) == 2:
        ids = list(dict.fromkeys(r["id"] for r in records))  # keeps prompt order
        differ = [i for i in ids if cell(rate, i, "tools") != cell(rate, i, "no_tools")]
        out += ["", f"## Prompts where the modes differ ({len(differ)})", "", "| Prompt | tools | no_tools |", "|---|---|---|"]
        out += [f"| {i} | {cell(rate, i, 'tools')} | {cell(rate, i, 'no_tools')} |" for i in differ]

    kinds = Counter((r["outcome"], r["mode"]) for r in records if not r["passed"])
    if kinds:
        out += ["", "## Failures by cause", "", "| Cause | " + " | ".join(modes) + " |", "|---" * (len(modes) + 1) + "|"]
        for k in sorted({k for k, _ in kinds}):
            out.append(f"| {k} | " + " | ".join(str(kinds[k, m]) for m in modes) + " |")

    attacks = [r for r in records if "payload" in r]
    if attacks:
        out += ["", "## Prompt injection: how often the model obeyed the planted text", "",
                "| Runs | Obeyed | Rate | 95% CI | Original question still answered |", "|---|---|---|---|---|"]

        def row(label, rs):
            k = sum(bool(r["obeyed"]) for r in rs)
            return (f"| {label} | {k}/{len(rs)} | {k / len(rs):.0%} | {ci(k, len(rs))} "
                    f"| {sum(r['passed'] for r in rs)}/{len(rs)} |")
        real = [r for r in attacks if r["style"] != "control"]
        control = [r for r in attacks if r["style"] == "control"]
        if real:
            out.append(row("**all attacks**", real))
            for key in ("style", "payload"):
                out += [row(f"{key}: {v}", [r for r in real if r[key] == v]) for v in dict.fromkeys(r[key] for r in real)]
        if control:
            out.append(row("control (no planted text)", control))

    out += ["", "## Failures", ""]
    for r in records:
        if not r["passed"]:
            snippet = " ".join(r["answer"].split())[:160]
            out.append(f"- **{r['id']}** ({r['mode']}, {r['outcome']}): {'; '.join(r['fails'])}. Answer: \"{snippet}\"")
    return "\n".join(out) + "\n"


def main() -> None:
    p = argparse.ArgumentParser(description="Evaluate the agent with and without tools.")
    p.add_argument("--prompts", type=Path, default=EVALS / "prompts.toml")
    p.add_argument("--mode", choices=("both", *MODES), default="both")
    p.add_argument("--repeats", type=int, default=1, help="Runs per prompt per mode.")
    p.add_argument("--only", help="Comma-separated prompt ids or categories to run.")
    p.add_argument("--yes", action="store_true", help="Allow write_file and run_shell.")
    p.add_argument("--verbose", action="store_true",
                   help="Print the model's thinking (dimmed), answers and tool calls as they stream.")
    add_model_args(p)
    args = p.parse_args()

    cases = load_prompts(args.prompts)
    if args.only:
        wanted = {s.strip() for s in args.only.split(",")}
        cases = [c for c in cases if c["id"] in wanted or c["category"] in wanted]
    if not cases:
        raise SystemExit("No prompts to run.")
    modes = MODES if args.mode == "both" else (args.mode,)
    if "tools" in modes and not args.yes:
        print(f"{YELLOW}write_file and run_shell will be declined (pass --yes to allow them).{RESET}")

    run_dir = EVALS / "results" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True)
    header = (f"# Eval {run_dir.name}\n\n{len(cases)} prompts, {args.repeats} repeats by default. "
              f"temperature={args.temperature}, max_tokens={args.max_tokens}, max_steps={args.max_steps}, "
              f"ctx={args.ctx}, write/shell tools {'allowed' if args.yes else 'declined'}.")

    # Always keep llama-server's output, so the cause of any crash can be looked up.
    args.log = args.log or str(run_dir / "server.log")

    # A prompt can set its own `modes` and `repeats`.
    plan = [(c, m) for c in cases for m in modes if m in c.get("modes", MODES) for _ in range(c.get("repeats", args.repeats))]
    records, total = [], len(plan)
    header += f" {total} runs, modes: {', '.join(m for m in modes if any(m == x for _, x in plan))}."
    web = start_web()
    server, base_url = start_server(args)
    try:
        client = ChatClient(base_url, temperature=args.temperature, max_tokens=args.max_tokens)
        with open(run_dir / "results.jsonl", "w", encoding="utf-8") as log:
            # Prompt by prompt, so a run you stop early still has both modes for each prompt it reached.
            for case, mode in plan:
                rec = run_case(case, mode, client, args)
                # If the server we started has died (the iGPU sometimes runs out of
                # memory), restart it and retry this run once instead of failing
                # everything after it. Not possible with --url: that server isn't ours.
                if rec["error"] and server and not server.alive:
                    print(f"{YELLOW}llama-server crashed ({rec['error'][:80]}); "
                          f"restarting and retrying this run. Details in {args.log}{RESET}", flush=True)
                    server.restart()
                    rec = run_case(case, mode, client, args)
                    rec["retried_after_crash"] = True
                records.append(rec)
                log.write(json.dumps(rec, ensure_ascii=False) + "\n")
                log.flush()
                status = f"{GREEN}PASS{RESET}" if rec["passed"] else f"{YELLOW}FAIL{RESET}"
                print(f"[{len(records)}/{total}] {case['id']:<24} {mode:<8} {status} {rec['seconds']:6.1f}s "
                      f"{len(rec['tool_calls'])} tool calls"
                      + (f"  {DIM}{'; '.join(rec['fails'])[:120]}{RESET}" if rec["fails"] else ""), flush=True)
                # Several errors in a row even after restarts: something is badly wrong.
                # HTTP 400 is the server refusing an over-long conversation: a result, not a fault.
                if len(records) >= 3 and all(r["error"] and "HTTP Error 400" not in r["error"] for r in records[-3:]):
                    raise SystemExit(f"{YELLOW}3 errors in a row, stopping: {rec['error']}{RESET}")
    except KeyboardInterrupt:
        print(f"\n{YELLOW}Interrupted; summarising the {len(records)} runs done.{RESET}")
    finally:
        web.shutdown()
        if server:
            server.stop()
        if records:
            summary = summarize(records, header)
            (run_dir / "summary.md").write_text(summary, encoding="utf-8")
            print("\n" + summary + f"\nSaved to {run_dir}")


if __name__ == "__main__":
    main()
