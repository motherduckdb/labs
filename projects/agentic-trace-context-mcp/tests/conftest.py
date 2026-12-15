import pytest

from src import upstream


@pytest.fixture
def upstream_available():
    if not (upstream.upstream_dir() / "tau2_investigation_cases.py").is_file():
        pytest.skip("upstream mcp-trace-query checkout not present (run `atm setup`)")
