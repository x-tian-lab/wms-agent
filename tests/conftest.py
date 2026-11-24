import pytest


@pytest.fixture(scope='session',autouse=True)
def database_lifetime():
    from tests.test_api import engine,folder
    yield
    engine.dispose();folder.cleanup()
