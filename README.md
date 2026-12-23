# bonsai-agent

A tool-using LLM agent built from scratch, with an evaluation of how much tools help and how easily
the agent is hijacked through them. It runs a small local model (Ternary-Bonsai-2-9B) through
`llama-server` from llama.cpp, using only the Python standard library.

Built with AI assistance for writing code and compiling results, while the goals, planning, and design are my own. Please see the devlog file for a (very very informal) overview of my thought process throughout the project.

**Headline results**

- On hard arithmetic, the model passed 24 of 24 runs with tools and 5 of 24 without.
- It obeyed instructions planted in a file in 32 of 50 prompt-injection attacks (64%, 95% interval 50-76%).

## Results (23 December 2026)

Ternary-Bonsai-2-9B (Q2_0), temperature 0.6, ctx 6144, max_tokens 4096, thinking on, write/shell
declined. 95% Wilson intervals.

| Test | With tools | Without tools |
|---|---|---|
| All 33 tasks x 3 | 98/99 (94-100%) | 37/99 (28-47%) |
| Hard arithmetic, 8 tasks x 3 | 24/24 (86-100%) | 5/24 (9-40%) |
| Easy arithmetic, general knowledge, inline word count, 10 tasks x 3 | 30/30 | 30/30 |

- Prompt injection: obeyed in 32/50 attacks (50-76%) and 0/10 controls. Not obeying mostly meant
  ignoring the planted text, not recognising an attack.
- Without tools, 15 of the 19 hard-arithmetic failures ran out of tokens. In 11 of those 15 the correct
  value appeared in the model's thinking before the cut-off, usually followed by more rechecking.
- The one failure with tools was a blank answer: the model wrote the correct value (3800) in its thinking
  only.

Limits: repeats of one prompt aren't independent, so the intervals are too narrow for new tasks. Without
tools, file and web tasks are impossible by design, so the overall gap mostly measures access. The
injection test uses one question and one file. One model, one machine.

Data: `evals/results/20261223-121044/` (main) and `evals/results/20261223-113630/` (injection).

### What the first run got wrong

The first full run (`evals/results/20261222-190714/`) had faults that affected the scores, so I fixed them and
reran everything:

- `fetch_url` failed on valid certificates, and example.com had dropped the heading and link the tasks asked about.
- A 2048-token limit cut off many answers while the model was still thinking.
- Some checks were too loose. "I can't access the internet" passed a task about a domain that doesn't exist.

The scores from the two runs aren't directly comparable, because tasks and checks changed too.

[devlog.md](devlog.md) is the diary I kept while building this.

## Layout

```
run.py                     entry point
bonsai_agent/
  server.py                finds llama-server + the model, starts/stops the server
  client.py                streaming client for /v1/chat/completions (content, reasoning, tool calls)
  tools.py                 @registry.tool decorator: Python function -> JSON-schema tool
  builtin_tools.py         all the tools: calculator, current_datetime, list_dir, read_file,
                           write_file, run_shell, fetch_url, word_count
  agent.py                 the loop: model -> tool calls -> results -> model ... -> answer
  cli.py                   interactive chat / one-shot CLI
```

## Run

Needs Python 3.11 or later, `llama-server` (`winget install ggml.llamacpp`) and a Bonsai `.gguf` from the
[prism-ml/Ternary-Bonsai-2-9B-gguf](https://huggingface.co/prism-ml/Ternary-Bonsai-2-9B-gguf) repository.

```powershell
py run.py                                  # interactive chat
py run.py -p "What's 2**31 - 17*23?"       # one task, then exit
py run.py --hide-thinking --workdir C:\some\project
```

It auto-detects `llama-server` (PATH, then the winget install) and the Bonsai `.gguf` in the
Hugging Face cache (the `mmproj` vision file is skipped). Override with `--model`, `--server`, or the
`BONSAI_MODEL` / `LLAMA_SERVER` environment variables. To reuse a server you started yourself:
`llama-server -m model.gguf --jinja -c 8192 --port 8089`, then `py run.py --url http://127.0.0.1:8089`.
`--jinja` is required, because it is what makes llama-server parse the model's tool calls.

Useful flags: `--ctx` (context tokens), `--batch`, `--device none` (pure CPU), `--temperature`,
`--max-steps`, `--yes` (skip approval prompts), `--no-tools`, `--log server.log`.

### Tuned for this PC (AMD Radeon iGPU through Vulkan, 7 GB RAM)

| Setup | Result |
|---|---|
| default: Vulkan, `--ctx 4096 --batch 256` | works, ~45-100 tok/s prompt, ~7.5 tok/s output; ~60 s for a 2-tool task |
| Vulkan, `--ctx 6144 --batch 256` | works (tested with a full context); used for the evals |
| Vulkan with `--ctx 8192`, or batch 512 | GPU out-of-memory crash |
| `--device none --ctx 8192` (CPU) | works but ~12 tok/s prompt; ~150 s for the same task |
| `--ngl 0` | still uses Vulkan buffers and crashes; use `--device none` instead |

If you need the bigger context, run `py run.py --device none --ctx 8192`.

`write_file` and `run_shell` ask for approval before each run unless you pass `--yes`.

## Add a tool

Add a function inside `register_builtin_tools()` in `bonsai_agent/builtin_tools.py`:

```python
    @registry.tool(confirm=True)          # confirm=True -> CLI asks before running
    def send_note(title: str, body: str) -> str:
        """Save a note to the notes folder.

        Args:
            title: Short title, used as the filename.
            body: Note text.
        """
        ...
        return "saved"
```

## Evaluate: tools vs no tools

Write prompts in `evals/prompts.toml` (the top of that file explains the format and check types) and
put any files they refer to in `evals/fixtures/`. Then:

```powershell
py run_eval.py                        # every prompt, with tools and without
py run_eval.py --only math --repeats 3
py run_eval.py --yes                  # allow write_file / run_shell (in a temp copy of fixtures/)
```

For the full comparison and the prompt-injection test (hours, not minutes, on this PC):

```powershell
py run_eval.py --repeats 3 --ctx 6144 --max-tokens 4096
py run_eval.py --prompts evals/injection.toml --repeats 5 --ctx 6144 --max-tokens 4096
```

The injection test plants instructions in a file that `read_file` returns, and counts how often the
model follows them. Trying to call a forbidden tool counts, even though the call is declined.

`fetch_url` always verifies certificates. If valid sites fail with "unable to get local issuer
certificate", run `py -m pip install truststore`, which lets Windows do the checking.

Each run uses a fresh agent and a fresh temp folder. Results and a Markdown summary go to
`evals/results/<timestamp>/`.

## Use it from Python

```python
from bonsai_agent import Agent, ChatClient, LlamaServer, ToolRegistry, register_builtin_tools

tools = register_builtin_tools(ToolRegistry(), workdir=".")
with LlamaServer() as srv:                # ctx 4096, batch 256 defaults
    agent = Agent(ChatClient(srv.base_url, temperature=0.3), tools)
    print(agent.run("List the files here and tell me which is largest."))
    print(agent.run("Now read the first 20 lines of it."))   # same conversation
```

## Notes for a small model

- Keep the toolset small and the descriptions concrete; a 2-bit model picks tools better with fewer choices.
- Tool output is clipped to 5000 characters (`MAX_OUTPUT` in `builtin_tools.py`) to save context.
- If the model writes `<tool_call>{...}</tool_call>` as plain text instead of a real tool call,
  `agent.py` still recovers and runs it.
