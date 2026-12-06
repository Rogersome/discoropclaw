"""Two-speed crypto trading agent: slow research and review, fast typed decisions, hard risk in code.

Paper trading only. See docs/SPEC.md.
"""
import sys

if sys.version_info < (3, 10):
    raise SystemExit(
        f"tradeagent needs Python 3.10 or newer; this is {sys.version.split()[0]}. "
        "On Windows: winget install Python.Python.3.12, then use py -3.12"
    )
