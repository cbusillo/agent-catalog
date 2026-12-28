import os
from pathlib import Path

import pytest
from tester import prove


def leave_the_seats_gh_off_the_path() -> None:
    folders = [folder for folder in os.get_exec_path() if folder != os.environ.get("AGENT_GH_FOLDER")]
    os.environ["PATH"] = os.pathsep.join(folders)


# Test modules look up the real gh when they are imported, before any fixture runs.
leave_the_seats_gh_off_the_path()


@pytest.fixture(autouse=True)
def shared_state_in_the_tests_own_folder(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path_factory.mktemp("state")
    monkeypatch.setattr(prove, "STATE_ROOT", state)
    monkeypatch.setenv("HARNESS_TEST_REPOSITORY", "owner/tester")
    return state
