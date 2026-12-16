"""Deterministic env loading for the test suite.

`.env` used to be loaded only as an import side effect of `cli.py`, which made
the live-test skip conditions depend on collection order. Load it here so every
test file sees the same environment.

Live tests (real OpenRouter calls) additionally require SIM_LIVE_TESTS=1 so a
routine full-suite run never spends API credits by surprise.
"""

from dotenv import load_dotenv

load_dotenv()
