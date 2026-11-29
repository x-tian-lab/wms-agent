import os
import tempfile
from pathlib import Path
import pytest

_TEST_DB_DIR = None
if "AGENT_DATABASE_URL" not in os.environ:
    _TEST_DB_DIR = tempfile.TemporaryDirectory(prefix="wms-agent-test-")
    os.environ["AGENT_DATABASE_URL"] = "sqlite:///" + str(Path(_TEST_DB_DIR.name) / "test.db").replace("\\", "/")
os.environ.setdefault("LLM_MODE", "offline")


@pytest.fixture(scope="session", autouse=True)
def database_lifetime():
    from app.storage import engine

    yield
    engine.dispose()
    if _TEST_DB_DIR is not None:
        _TEST_DB_DIR.cleanup()
