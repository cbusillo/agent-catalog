from pathlib import Path

import pytest
from tester import prove


@pytest.fixture(autouse=True)
def shared_state_in_the_tests_own_folder(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path_factory.mktemp("state")
    monkeypatch.setattr(prove, "STATE_ROOT", state)
    monkeypatch.setenv("HARNESS_TEST_REPOSITORY", "owner/tester")
    return state
