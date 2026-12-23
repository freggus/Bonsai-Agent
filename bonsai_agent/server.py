"""Locate and manage a llama-server process.

llama.cpp ships a program called `llama-server` that loads a GGUF model and exposes it
over HTTP with an OpenAI-compatible API (/v1/chat/completions). This module:

  1. finds the llama-server executable and the Bonsai model file on disk,
  2. starts llama-server as a background process with settings that work on this PC,
  3. waits until the model has finished loading,
  4. stops the process again when we are done.

Everything else in the framework only talks to the server over HTTP (see client.py),
so you can also skip this module entirely and point the client at a server you started
yourself (the CLI's --url flag).
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path


def find_llama_server() -> str:
    """Find llama-server: $LLAMA_SERVER, then PATH, then the winget install dir."""
    # 1. An explicit environment variable always wins, so you can pin a specific build.
    env = os.environ.get("LLAMA_SERVER")
    if env and Path(env).exists():
        return env

    # 2. Anything on PATH (e.g. if you built llama.cpp yourself and added it).
    on_path = shutil.which("llama-server")
    if on_path:
        return on_path

    # 3. `winget install ggml.llamacpp` unpacks into a versioned folder under
    #    %LOCALAPPDATA%\Microsoft\WinGet\Packages\ggml.llamacpp_<source-id>\ and does not
    #    always add it to PATH, so we search for it there with a wildcard.
    local = os.environ.get("LOCALAPPDATA", "")
    hits = glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "ggml.llamacpp*", "llama-server.exe"))
    if hits:
        return hits[0]

    raise FileNotFoundError("llama-server not found. Set LLAMA_SERVER or pass --server.")


def find_model() -> str:
    """Find a Bonsai GGUF: $BONSAI_MODEL, then the Hugging Face cache."""
    # 1. Explicit environment variable.
    env = os.environ.get("BONSAI_MODEL")
    if env and Path(env).exists():
        return env

    # 2. Files downloaded with huggingface-cli / huggingface_hub live in
    #    <HF_HOME>/hub/models--<org>--<repo>/snapshots/<commit-hash>/<file>.gguf
    #    HF_HOME defaults to ~/.cache/huggingface. The glob matches any repo with
    #    "Bonsai"/"bonsai" in its name, e.g. models--prism-ml--Ternary-Bonsai-2-9B-gguf.
    hf = os.environ.get("HF_HOME", os.path.join(Path.home(), ".cache", "huggingface"))
    hits = [p for p in glob.glob(os.path.join(hf, "hub", "models--*[Bb]onsai*", "snapshots", "*", "*.gguf"))
            # The repo also contains an "mmproj" file: that is the vision projector used
            # for image input, not the language model itself, so it must be skipped.
            if "mmproj" not in os.path.basename(p).lower()]
    if hits:
        # Sort so the choice is deterministic if several snapshots/quantisations exist.
        return sorted(hits)[0]

    raise FileNotFoundError("No Bonsai .gguf found. Set BONSAI_MODEL or pass --model.")


def _healthy(url: str) -> bool:
    """True once llama-server is up AND the model is loaded.

    llama-server's /health endpoint returns 503 while the model is still loading and
    200 when it is ready. urlopen raises on a 503 (and on "connection refused" before
    the process is listening at all), so any exception simply means "not ready yet".
    """
    try:
        with urllib.request.urlopen(url + "/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


@dataclass
class LlamaServer:
    """Starts llama-server (or reuses one already listening) and stops it on exit.

    Usage:
        with LlamaServer() as srv:
            client = ChatClient(srv.base_url)

    Every field below maps onto a llama-server command-line flag. Leave a field as
    None to let llama.cpp pick its own default.
    """
    model: str | None = None               # path to the .gguf; None -> find_model()
    server_bin: str | None = None          # path to llama-server; None -> find_llama_server()
    host: str = "127.0.0.1"                # only listen locally; nothing outside this PC can connect
    port: int = 8089                       # arbitrary port, chosen to avoid llama.cpp's default 8080
    # Context window in tokens: the system prompt, tool definitions, the whole
    # conversation and all tool results must fit in this. 8192 crashed the AMD iGPU
    # (Vulkan out of memory); 4096 fits.
    ctx_size: int = 4096
    gpu_layers: str | None = None          # e.g. "99" to offload everything, "0" for CPU only
    threads: int | None = None             # CPU threads; None -> llama.cpp uses the physical core count
    # Small batches keep Vulkan buffers small; llama.cpp's default (512) runs out of
    # memory on integrated GPUs like the AMD Radeon iGPU.
    batch_size: int = 256
    extra_args: list[str] = field(default_factory=list)  # any other flags, passed through verbatim
    log_file: str | None = None            # where llama-server's output goes; None -> discarded
    startup_timeout: float = 300.0         # seconds to wait for the model to load before giving up

    # Internal state, not constructor arguments (init=False) and hidden from repr().
    _proc: subprocess.Popen | None = field(default=None, init=False, repr=False)  # the running process
    _log: object = field(default=None, init=False, repr=False)                     # open log file handle

    @property
    def base_url(self) -> str:
        """The root URL the HTTP client should talk to."""
        return f"http://{self.host}:{self.port}"

    def start(self) -> "LlamaServer":
        """Launch llama-server and block until the model is loaded. Returns self."""
        if _healthy(self.base_url):
            return self  # someone already runs a server on this port: reuse it

        # Resolve paths lazily so a missing model only errors if we actually need it.
        model = self.model or find_model()
        binary = self.server_bin or find_llama_server()

        cmd = [binary, "-m", model, "--host", self.host, "--port", str(self.port),
               # --jinja makes llama-server render prompts with the chat template stored
               # inside the GGUF and, crucially, parse the model's tool calls out of its
               # output into structured `tool_calls`. Without it, tools don't work.
               "-c", str(self.ctx_size), "--jinja", "-np", "1",  # one agent -> one slot, less memory
               # -b is the logical batch size, -ub the physical (micro-)batch actually sent
               # to the GPU in one go. Keeping both small is what stopped the iGPU crashing.
               "-b", str(self.batch_size), "-ub", str(self.batch_size)]
        if self.gpu_layers is not None:
            cmd += ["-ngl", str(self.gpu_layers)]
        if self.threads:
            cmd += ["-t", str(self.threads)]
        cmd += self.extra_args  # e.g. ["--device", "none"] for pure CPU

        # llama-server is very chatty; send its output to a file if asked, else discard it.
        if self.log_file:
            Path(self.log_file).parent.mkdir(parents=True, exist_ok=True)
            # Append, so a restart after a crash doesn't wipe the crash's output.
            self._log = open(self.log_file, "a", encoding="utf-8")
        else:
            self._log = subprocess.DEVNULL

        # On Windows, CREATE_NO_WINDOW stops a console window popping up for the server.
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self._proc = subprocess.Popen(cmd, stdout=self._log, stderr=self._log, creationflags=flags)

        # Poll once a second until the model is loaded, the process dies, or we time out.
        # Loading the 2.5 GB model takes roughly 10 seconds on this machine.
        deadline = time.time() + self.startup_timeout
        while time.time() < deadline:
            if self._proc.poll() is not None:
                # poll() returns the exit code once the process has ended: it crashed
                # (bad flags, unreadable model, out of memory, port already in use...).
                raise RuntimeError(f"llama-server exited with code {self._proc.returncode}"
                                   + (f"; see {self.log_file}" if self.log_file else "; rerun with --log to see why"))
            if _healthy(self.base_url):
                return self
            time.sleep(1)

        # Timed out: don't leave a half-started server running in the background.
        self.stop()
        raise TimeoutError("llama-server did not become ready in time")

    @property
    def alive(self) -> bool:
        """True while the server process we started is still running."""
        return self._proc is not None and self._proc.poll() is None

    def restart(self) -> "LlamaServer":
        """Stop (if still running) and start again, e.g. after a crash."""
        self.stop()
        return self.start()

    def stop(self) -> None:
        """Shut the server down (only if we started it) and close the log file."""
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()          # polite request to exit
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()           # it ignored us: force it
        self._proc = None
        if self._log not in (None, subprocess.DEVNULL):
            self._log.close()
        self._log = None

    # Context-manager support, so `with LlamaServer() as srv:` always stops the server,
    # even if the code inside the block raises an exception.
    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
