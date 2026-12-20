"""Run the eval tasks: `uv run python evals/run_evals.py [--tasks ID,ID] [--repeat N] [--yes]`.

All logic lives in `agent.evals`. A real run calls the API and costs money, so it needs `--yes`.
"""

import sys

from agent.evals.cli import main

sys.exit(main())
