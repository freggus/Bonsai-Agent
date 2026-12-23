# Entry point: `py run.py [flags]`. All the logic lives in bonsai_agent/cli.py.
# (`py -m bonsai_agent.cli` does the same thing.)
from bonsai_agent.cli import main

if __name__ == "__main__":  # only run when executed directly, not when imported
    main()
