"""Keep the backend integration fixtures out of operation unit tests."""

import pytest


@pytest.fixture
def setup_database():
    pass


@pytest.fixture
def drain_workspace_executors():
    pass


@pytest.fixture
def inline_conversation_effects():
    pass


@pytest.fixture
def _restore_session_secret():
    pass
