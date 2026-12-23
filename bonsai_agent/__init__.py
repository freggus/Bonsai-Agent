"""Run a Bonsai GGUF model through llama.cpp as a tool-using agent.

Package layout (each module only depends on the ones above it):

    server.py         LlamaServer   - find, start and stop the llama-server process
    client.py         ChatClient    - send a conversation over HTTP, stream back the reply
    tools.py          ToolRegistry  - turn Python functions into tools the model can call
    builtin_tools.py  register_builtin_tools - every tool: calculator, files, shell, web fetch, ...
    agent.py          Agent         - the loop: model -> tools -> model -> ... -> answer
    cli.py            main()        - the command-line program that wires it all together

The names below are re-exported so you can write
    from bonsai_agent import Agent, ChatClient, LlamaServer, ToolRegistry
instead of importing from each module separately.
"""
from .agent import Agent, AgentEvents
from .builtin_tools import register_builtin_tools
from .client import ChatClient
from .server import LlamaServer
from .tools import ToolRegistry

# __all__ defines what `from bonsai_agent import *` brings in: the public API.
__all__ = ["Agent", "AgentEvents", "ChatClient", "LlamaServer", "ToolRegistry", "register_builtin_tools"]
