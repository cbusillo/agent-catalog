import errno
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import threading
import time
import tomllib
import venv
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from xml.etree.ElementTree import SubElement, fromstring, parse

import pytest

from python_inspection import inspection
from python_inspection.inspection import (
    ADVISORY_INSPECTIONS,
    ADVISORY_PROOFS,
    GENERAL,
    ODOO,
    ODOO_PROOFS,
    PLANTED_FOLDER,
    PROOFS,
    RUFF_FORMAT_PROOF,
    RUFF_PROOF,
    RUFF_RULES,
    Finding,
    Inspection,
    InspectionUnknownError,
    LateStartupRefreshError,
    Removal,
    Run,
    RunFolder,
    read_findings,
    require_proofs_caught,
    require_setup_finished_before_analysis,
    unanalyzed_files,
)

MAPPER_GUARD = "io.github.mwassong.mapper-guard"
FIXTURES = Path(__file__).parent / "fixtures"
SETUP_FINISHED = FIXTURES / "setup-finished-before-analysis.log"
PACKAGE_READ_FAILED = FIXTURES / "package-read-failed.log"
MODULE_REBUILT = FIXTURES / "module-rebuilt.log"
FIXTURE_INTERPRETER = "/inspection-home/project/.venv"
REFRESH_DURING_ANALYSIS = FIXTURES / "sdk-refresh-during-analysis.log"
# CI's launch at 958e0ee whose wait ended before PyCharm's startup interpreter update began, cut to the records the checks read.
LATE_STARTUP_REFRESH = FIXTURES / "startup-refresh-after-analysis-started.log"
# The shared pool workers and process reapers of a real stalled launch, each cut to its first 31 lines.
DECLARED_PACKAGES_STALL_THREADS = FIXTURES / "declared-packages-stall-threads.txt"
IDLE_SHARED_POOL_WORKER = """"JobScheduler FJ pool 3/16" #74 [41475] daemon prio=5 waiting on condition
   java.lang.Thread.State: TIMED_WAITING (parking)
	at jdk.internal.misc.Unsafe.park(java.base@25.0.4.1/Native Method)
	- parking to wait for  <0x0000007b3c18c020> (a java.util.concurrent.ForkJoinPool)
	at java.util.concurrent.ForkJoinPool.awaitWork(java.base@25.0.4.1/ForkJoinPool.java:2109)
	at java.util.concurrent.ForkJoinPool.deactivate(java.base@25.0.4.1/ForkJoinPool.java:2063)
	at java.util.concurrent.ForkJoinPool.runWorker(java.base@25.0.4.1/ForkJoinPool.java:2027)
	at java.util.concurrent.ForkJoinWorkerThread.run(java.base@25.0.4.1/ForkJoinWorkerThread.java:187)

"""
HUNG_AFTER_SECONDS = 300
ONE_INSPECTION_INDEX = json.dumps({"groups": [{"name": "Python", "inspections": [{"shortName": "PyTypeChecker"}]}]})
FAKE_INSPECTOR = """#!{python}
import fcntl, json, os, pathlib, subprocess, sys
from xml.etree import ElementTree
tools = list(ElementTree.parse(sys.argv[2]).getroot().iter("inspection_tool"))
levels = {{tool.get("class"): tool.get("level") for tool in tools}}
turned_off = {{tool.get("class") for tool in tools if tool.get("enabled") == "false"}}
from xml.etree import ElementTree
project, output = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[3])
settings = dict(line.split("=", 1) for line in pathlib.Path(os.environ["PYCHARM_PROPERTIES"]).read_text().splitlines())
saved = pathlib.Path(settings["idea.config.path"]) / "options" / "jdk.table.xml"
table = ElementTree.parse(saved)
sdk = table.find("component/jdk")
interpreter = sdk.find("homePath").get("value")
ElementTree.SubElement(sdk, "version", value="Python 3")
site_packages = pathlib.Path(sdk.find("name").get("value")) / "lib" / "site-packages"
ElementTree.SubElement(sdk.find("roots/classPath/root"), "root", url=f"file://{{site_packages}}", type="simple")
table.write(saved)
disabled_list = pathlib.Path(settings["idea.config.path"]) / "disabled_plugins.txt"
disabled = disabled_list.read_text().split() if disabled_list.exists() else []
loaded = {{plugin.name for plugin in pathlib.Path(settings["idea.plugins.path"]).iterdir()}} - set(disabled)
lent = pathlib.Path(settings["idea.config.path"]) / {license!r}
if lent.exists():
    pathlib.Path({calls!r} + "-license").write_text(f"{{lent.stat().st_mode & 0o777:o}} {{lent.read_text()}}")
with pathlib.Path({calls!r}).open("a") as calls:
    calls.write(project.name + "\\n")
launched_here = project / ".idea" / "launched-here"
with pathlib.Path({calls!r} + "-projects").open("a") as projects:
    projects.write(f"{{project}} {{'reused' if launched_here.exists() else 'new'}}\\n")
launched_here.parent.mkdir(exist_ok=True)
launched_here.touch()
pathlib.Path({calls!r} + "-arguments").write_text(json.dumps(sys.argv[4:]))
gate = pathlib.Path(sys.argv[0]).with_name("gate")
if gate.exists():
    with gate.open() as held:
        fcntl.flock(held, fcntl.LOCK_SH)
if (project / "verify_environment.py").exists():
    subprocess.run([interpreter, "-I", "-B", project / "verify_environment.py"], check=True)
files = [file.relative_to(project).as_posix() for file in project.rglob("*")
         if file.is_file() and ".venv" not in file.parts and ".idea" not in file.parts and file.suffix != ".iml"]
unanalysed = pathlib.Path({unanalysed!r})
skipped = json.loads(unanalysed.read_text()) if unanalysed.exists() else []
arguments = sys.argv[4:]
pattern = arguments[arguments.index("-scope") + 1] if "-scope" in arguments else "!"
def from_content_root(path):
    folders = [parent for parent in pathlib.PurePosixPath(path).parents if (project / parent / "pyproject.toml").is_file()]
    return pathlib.PurePosixPath(path).relative_to(folders[0]).as_posix() if folders else path
def matches(pattern, path):
    # As PyCharm's patterns do for this tool's scopes; an absolute path stands for a file in an attached root.
    def matches_name(name, relative):
        return relative == name or (name.endswith("//*") and relative.startswith(name[:-3] + "/"))
    parts = pattern.split("||")
    return any(matches_name(part.removeprefix("projectPath:"), path) for part in parts if part.startswith("projectPath:")) or any(
        matches_name(part.removeprefix("file:"), from_content_root(path)) for part in parts if part.startswith("file:")
    )
def in_scope(path):
    return pattern.startswith("!") or path.startswith("/") or matches(pattern, path)
scopes = {{scope.get("name"): scope.get("pattern") for supplied in (project / ".idea" / "scopes").glob("*.xml")
          for scope in ElementTree.parse(supplied).getroot().iter("scope")}}
exempt = {{tool.get("class"): scopes[scope.get("name")] for tool in tools for scope in tool.iter("scope")
          if scope.get("enabled") == "false"}}
print("".join(f"Analyzing code in …/{{file}}\\n" for file in files if file not in skipped and in_scope(file)))
extra_analysis = pathlib.Path({unanalysed!r}).with_name("extra-analysis.json")
extra_names = json.loads(extra_analysis.read_text()) if extra_analysis.exists() else []
print("".join(f"Analyzing code in {{name}}\\n" for name in extra_names))
problems = [
    dict(file=path if path.startswith("/") else "file://$PROJECT_DIR$/" + path, line=line, offset=0,
         problem_class=dict(id=check, severity=levels.get(check, "WARNING")), description=(said or [check])[0])
    for path, line, check, plugin, *said in json.loads(pathlib.Path({reports!r}).read_text())
    if (path.startswith("/") or (project / path).is_file()) and (plugin is None or plugin in loaded) and in_scope(path)
    and check not in turned_off and not (check in exempt and matches(exempt[check], path))
]
(output / ".descriptions.json").write_text({index!r})
log = pathlib.Path(settings["idea.log.path"])
log.mkdir(parents=True, exist_ok=True)
queued = sorted(pathlib.Path({launch_log!r}).parent.glob("queued-launch-*.log"))
played = queued[0] if queued else pathlib.Path({launch_log!r})
(log / "idea.log").write_text(played.read_text().replace("/inspection-home", str(project.parent)))
if queued:
    played.unlink()
(output / "Reported.json").write_text(json.dumps(dict(problems=problems)))
"""


def pycharm_problem(file: str, line: int, inspection_id: str) -> dict[str, Any]:
    return {
        "file": f"file://$PROJECT_DIR$/{file}",
        "line": line,
        "offset": 0,
        "problem_class": {"name": "", "id": inspection_id, "severity": "WARNING"},
        "description": "a problem",
    }


def write_pycharm_results(output: Path, problems: list[dict[str, Any]]) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    (output / ".descriptions.json").write_text(ONE_INSPECTION_INDEX)
    for index, problem in enumerate(problems):
        (output / f"{problem['problem_class']['id']}-{index}.json").write_text(json.dumps({"problems": [problem]}))
    return output


def every_proof_caught() -> list[Finding]:
    return [Finding(f"{PLANTED_FOLDER}/{file}", line, 1, check, "caught") for file, line, check in PROOFS.values()]


def planted_reports(proofs: dict[str, tuple[str, int, str]] = PROOFS) -> list[tuple[str, int, str, str | None]]:
    return [
        (f"{PLANTED_FOLDER}/{file}", line, check, MAPPER_GUARD if check == "SqlaReference" else None)
        for file, line, check in (proofs | ADVISORY_PROOFS).values()
    ]


def planted_loop_reports() -> list[tuple[str, int, str, None, str]]:
    file, line = inspection.ODOO_IDE_LOOP_PROOF
    names = ["function _odoo_ide_template", "function _odoo_ide_foreach", "parameter items", "parameter cb"]
    names += [f"parameter row_{suffix}" for suffix in ("value", "index", "first", "last", "size")]
    return [(f"{PLANTED_FOLDER}/{file}", line, "JSUnusedLocalSymbols", None, f"Unused {name}") for name in names]


def set_reports(home: Path, reports: Sequence[tuple[str, int, str, str | None] | tuple[str, int, str, str | None, str]]) -> None:
    (home / "reports.json").write_text(json.dumps(reports))


def write_build(app: Path, build: str) -> None:
    metadata = app / "Contents" / "Resources" / "product-info.json"
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text(json.dumps({"productCode": "PY", "buildNumber": build, "dataDirectoryName": "PyCharm-under-test"}))


def install_fake_pycharm(home: Path, monkeypatch: pytest.MonkeyPatch, *, pinned: bool = False) -> Path:
    inspector_home = home / "inspector-home"
    if pinned:
        app = inspector_home / "ides" / inspection.PYCHARM_BUILD / "PyCharm.app"
        monkeypatch.delenv("INSPECT_PYTHON_PYCHARM", raising=False)
    else:
        app = home / "PyCharm.app"
        monkeypatch.setenv("INSPECT_PYTHON_PYCHARM", str(app))
    write_build(app, inspection.PYCHARM_BUILD)
    pycharm, calls = app / "Contents", home / "inspector-calls"
    (pycharm / "bin").mkdir(parents=True)
    script = FAKE_INSPECTOR.format(
        python=sys.executable,
        calls=str(calls),
        reports=str(home / "reports.json"),
        unanalysed=str(home / "unanalysed.json"),
        index=ONE_INSPECTION_INDEX,
        launch_log=str(home / "launch.log"),
        license=inspection.LICENSE,
    )
    (pycharm / "bin" / "inspect.sh").write_text(script)
    (pycharm / "bin" / "inspect.sh").chmod(0o755)
    # Dumps the threads the test left in threads.txt, and only while the launch it names is still running.
    thread_dump = pycharm / "jbr" / "Contents" / "Home" / "bin" / "jstack"
    thread_dump.parent.mkdir(parents=True)
    thread_dump.write_text(f'#!/bin/sh\nkill -0 "$1" && cat {shlex.quote(str(home / "threads.txt"))}\n')
    thread_dump.chmod(0o755)
    set_reports(home, planted_reports())
    shutil.copy(SETUP_FINISHED, home / "launch.log")
    paths = {
        "PYCHARM": app,
        "INSPECTOR": pycharm / "bin" / "inspect.sh",
        "THREAD_DUMP": thread_dump,
        "INSPECTOR_HOME": inspector_home,
    }
    for name, path in paths.items():
        monkeypatch.setattr(inspection, name, path)
    for adoption in (GENERAL, ODOO):
        (inspection.adopted_plugins(adoption) / MAPPER_GUARD).mkdir(parents=True)
    return calls


@pytest.fixture(autouse=True)
def users_jetbrains_config_outside_the_real_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "users-home"
    monkeypatch.setenv("HOME", str(home))
    config = home / "Library" / "Application Support" / "JetBrains"
    monkeypatch.setattr(inspection, "USERS_JETBRAINS_CONFIG", config)
    return config


REAL_RUFF = inspection.RUFF
FAKE_RUFF = """
import json, pathlib, re, sys
# Stands in for Ruff. Its linter reports each print as T201, and its formatter each comma without a space after it. Each
# records the files it was asked to check beside its settings.
command, files = sys.argv[1], sys.argv[sys.argv.index("--") + 1 :]
record = "ruff-checked.json" if command == "check" else "ruff-formatted.json"
pathlib.Path(sys.argv[sys.argv.index("--config") + 1]).with_name(record).write_text(json.dumps(files))
if command == "check":
    code, message, mistake = "T201", "`print` found", "print[(]"
else:
    code, message, mistake = "unformatted", "File would be reformatted", ",[^ ]"
found = [
    {"code": code, "message": message, "filename": str(pathlib.Path.cwd() / file), "location": {"row": row, "column": 1}}
    for file in files
    for row, line in enumerate(pathlib.Path(file).read_text().splitlines(), 1)
    if re.search(mistake, line)
]
print(json.dumps(found))
sys.exit(1 if found and command == "format" else 0)
"""


@pytest.fixture(autouse=True)
def ruff_reports_only_prints(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path_factory.mktemp("fake-ruff") / "ruff.py"
    fake.write_text(FAKE_RUFF)
    monkeypatch.setattr(inspection, "RUFF", (sys.executable, "-I", str(fake)))


@pytest.fixture
def real_ruff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inspection, "RUFF", REAL_RUFF)


def own_license(users_jetbrains_config: Path) -> Path:
    owned = users_jetbrains_config / "PyCharm-under-test" / inspection.LICENSE
    owned.parent.mkdir(parents=True)
    owned.write_text("licensed")
    return owned


def run_folders(home: Path) -> list[Path]:
    return [folder for folder in (home / "runs").iterdir() if folder.is_dir()]


def only_run_folder() -> Path:
    [folder] = run_folders(inspection.INSPECTOR_HOME)
    return folder


def only_kept_folder() -> Path:
    folder = only_run_folder()
    assert (folder / inspection.KEPT_MARKER).is_file()
    return folder


def made_run_folder(runs: Path, name: str) -> Path:
    (runs / name).mkdir(parents=True)
    (runs / name / inspection.MADE_MARKER).touch()
    return runs / name


def run_in(folder: Path) -> Run:
    (folder / "home").mkdir(parents=True)
    return Run(folder, folder / "plugins")


def make_repository(path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    venv.EnvBuilder(symlinks=True).create(path / ".venv")
    (path / ".gitignore").write_text(".venv/\n")
    assert inspection.run_quietly(["git", "init", "-q"], path).returncode == 0
    return path


def tree(path: Path) -> dict[str, float]:
    return {file.relative_to(path).as_posix(): file.lstat().st_mtime for file in path.rglob("*") if ".git" not in file.parts}


def answer_unknown(capsys: pytest.CaptureFixture[str]) -> str:
    exit_code = inspection.main([])
    errors = capsys.readouterr().err
    assert exit_code == inspection.UNKNOWN_EXIT
    assert any(line.startswith("UNKNOWN:") for line in errors.splitlines())
    return errors


def test_results_without_the_index_are_unknown_not_clean(tmp_path: Path) -> None:
    with pytest.raises(InspectionUnknownError):
        read_findings(tmp_path)


def test_a_results_index_listing_no_inspections_is_unknown_not_clean(tmp_path: Path) -> None:
    (tmp_path / ".descriptions.json").write_text("{}")

    with pytest.raises(InspectionUnknownError, match="lists no inspections"):
        read_findings(tmp_path)


def test_a_finding_pycharm_reports_twice_is_reported_and_counted_once(tmp_path: Path) -> None:
    file = "external_ids/models/external_id_mixin.py"
    twice = pycharm_problem(file, 250, "PyAbstractClassInspection") | {"description": "Cannot instantiate abstract class 'Element'"}
    other = pycharm_problem(file, 251, "PyAbstractClassInspection") | {"description": "Cannot instantiate abstract class 'Element'"}
    output = write_pycharm_results(tmp_path, [])
    (output / "PyAbstractClassInspection.json").write_text(json.dumps({"problems": [twice, twice, other]}))

    assert [finding.line for finding in read_findings(output)] == [250, 251]


def test_findings_print_in_the_same_order_whatever_order_pycharm_reports_them(tmp_path: Path) -> None:
    problems = [pycharm_problem("b.py", 2, "B"), pycharm_problem("a.py", 9, "A"), pycharm_problem("a.py", 1, "C")]

    forward = read_findings(write_pycharm_results(tmp_path / "forward", problems))
    backward = read_findings(write_pycharm_results(tmp_path / "backward", problems[::-1]))

    assert forward == backward
    assert [(finding.file, finding.line) for finding in forward] == [("a.py", 1), ("a.py", 9), ("b.py", 2)]


def test_two_findings_on_one_line_at_different_columns_are_both_reported(tmp_path: Path) -> None:
    file = "printnode_direct_print/models/routing.py"
    unresolved = pycharm_problem(file, 119, "PyUnresolvedReferencesInspection") | {"description": "Unresolved reference 'odoo'"}
    output = write_pycharm_results(tmp_path, [])
    report = {"problems": [unresolved | {"offset": 45}, unresolved | {"offset": 81}]}
    (output / "PyUnresolvedReferencesInspection.json").write_text(json.dumps(report))

    assert [str(finding) for finding in read_findings(output)] == [
        f"{file}:119:46: Unresolved reference 'odoo' [PyUnresolvedReferencesInspection]",
        f"{file}:119:82: Unresolved reference 'odoo' [PyUnresolvedReferencesInspection]",
    ]


def test_a_file_name_git_quotes_is_still_checked_for_coverage(tmp_path: Path) -> None:
    repository = make_repository(tmp_path, {"src/café.py": "x = 1\n"})

    assert "src/café.py" in inspection.repository_files(repository)


def test_an_unignored_environment_is_not_source_but_a_tracked_environment_file_is_reported_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repo = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    (repo / ".gitignore").unlink()
    assert inspection.inspect_repository(repo).findings == []
    calls.unlink()
    (repo / ".venv" / "pyvenv.cfg").write_text("include-system-site-packages = false\n")
    assert inspection.run_quietly(["git", "add", "-f", ".venv/pyvenv.cfg"], repo).returncode == 0

    with pytest.raises(InspectionUnknownError, match=r"\.venv/pyvenv\.cfg"):
        inspection.inspect_repository(repo)
    assert not calls.exists()


def test_shared_module_settings_reach_the_ide_and_keep_their_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    module = "packages/store/store.iml"
    content = (
        '<module type="PYTHON_MODULE" version="4"><component name="NewModuleRootManager">'
        '<orderEntry type="inheritedJdk" /></component></module>'
    )
    listed = f'<modules><module fileurl="file://$PROJECT_DIR$/{module}" filepath="$PROJECT_DIR$/{module}" /></modules>'
    repo = make_repository(
        tmp_path / "repo",
        {
            module: content,
            ".idea/modules.xml": f'<project><component name="ProjectModuleManager">{listed}</component></project>',
            ".idea/inspectionProfiles/shared.xml": '<component name="InspectionProjectProfileManager" />',
            "app.py": "x = 1\n",
        },
    )
    assert (
        inspection.run_quietly(
            ["git", "add", "-f", module, ".idea/modules.xml", ".idea/inspectionProfiles/shared.xml"], repo
        ).returncode
        == 0
    )
    set_reports(tmp_path, [*planted_reports(), (module, 1, "ExampleInspection", None)])

    assert inspection.inspect_repository(repo, keep=True).findings == [
        Finding(module, 1, 1, "ExampleInspection", "ExampleInspection")
    ]
    assert (only_run_folder() / "project" / module).read_text() == content
    (repo / ".idea" / "data.xml").write_text("<application-data />")
    assert inspection.run_quietly(["git", "add", "-f", ".idea/data.xml"], repo).returncode == 0
    with pytest.raises(InspectionUnknownError, match=r"\.idea/data\.xml"):
        inspection.inspect_repository(repo, keep=True)


def test_one_launch_inspects_the_repository_and_the_planted_mistakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    assert inspection.inspect_repository(repository).findings == []
    assert inspection.inspect_repository(repository).findings == []
    assert calls.read_text().split() == ["project", "project"]


def test_pycharm_opens_the_private_project_once_so_no_launch_reads_a_module_file_another_saved_mid_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    launcher = inspection.PYCHARM / "Contents" / "MacOS" / "pycharm"
    launcher.parent.mkdir()
    launcher.write_text(f"#!/bin/sh\necho launcher >> {calls}\n")
    launcher.chmod(0o755)

    inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert calls.read_text().split() == ["project"]


def test_a_removed_plugin_answers_unknown_naming_its_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    (inspection.adopted_plugins(GENERAL) / MAPPER_GUARD).rmdir()

    with pytest.raises(InspectionUnknownError, match="Mapper Guard"):
        inspection.inspect_repository(repository)


@pytest.mark.parametrize("found", [[], [("app.py", 1, "ExampleInspection", None)]], ids=["clean", "findings"])
def test_a_run_that_answers_leaves_no_folder_in_the_inspection_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: list[tuple[str, int, str, str | None]]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    set_reports(tmp_path, [*planted_reports(), *found])
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    assert len(inspection.inspect_repository(repository).findings) == len(found)

    assert run_folders(inspection.INSPECTOR_HOME) == []


def test_the_users_license_reaches_pycharm_readable_only_by_them_and_leaves_with_the_run_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, users_jetbrains_config_outside_the_real_home: Path
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    owned = own_license(users_jetbrains_config_outside_the_real_home)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    permissive = os.umask(0)
    try:
        assert inspection.inspect_repository(repository).findings == []
    finally:
        os.umask(permissive)

    assert Path(f"{calls}-license").read_text() == "600 licensed"
    assert run_folders(inspection.INSPECTOR_HOME) == []
    assert owned.read_text() == "licensed"


def test_a_machine_without_a_license_inspects_without_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)

    assert inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})).findings == []

    assert not Path(f"{calls}-license").exists()


def test_a_pycharm_that_does_not_name_its_config_folder_inspects_without_a_license(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, users_jetbrains_config_outside_the_real_home: Path
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    own_license(users_jetbrains_config_outside_the_real_home)
    (inspection.PYCHARM / "Contents" / "Resources" / "product-info.json").write_text("{}")

    assert inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})).findings == []

    assert not Path(f"{calls}-license").exists()


def test_a_repository_finding_cannot_satisfy_a_proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    look_alike = ("shellcheck.sh", 2, "ShellCheck", None)
    set_reports(tmp_path, [report for report in planted_reports() if report[2] != "ShellCheck"] + [look_alike])
    repository = make_repository(tmp_path / "repo", {"shellcheck.sh": "#!/bin/sh\necho $1\n"})

    with pytest.raises(InspectionUnknownError, match="ShellCheck"):
        inspection.inspect_repository(repository)


def test_a_repository_with_a_folder_named_like_the_planted_one_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {f"{PLANTED_FOLDER}/shellcheck.sh": "#!/bin/sh\n"})

    with pytest.raises(InspectionUnknownError, match=PLANTED_FOLDER):
        inspection.inspect_repository(repository)


def test_a_report_at_a_path_the_tool_did_not_ask_about_answers_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    set_reports(tmp_path, [*planted_reports(), ("/elsewhere/app.py", 1, "Stray", None)])
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    with pytest.raises(InspectionUnknownError, match="did not ask about"):
        inspection.inspect_repository(repository)


@pytest.mark.parametrize("linked_venv", [False, True])
def test_the_inspector_uses_a_private_copy_of_the_installed_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, linked_venv: bool
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    receipt = tmp_path / "dependency-path"
    settings = '<project version="4"><component name="Black"><option name="enabled" value="true" /></component></project>'
    repository = make_repository(
        tmp_path / "repo",
        {
            ".idea/misc.xml": settings,
            "verify_environment.py": (
                "import subprocess, sys\n"
                "from pathlib import Path\n"
                "import catalog_fixture_dependency as dep\n"
                "subprocess.run([Path(sys.executable).with_name('fixture-command')], check=True)\n"
                "assert dep.answer == 42\n"
                "package = Path(dep.__file__)\n"
                "package.write_text('answer = 7\\n')\n"
                f"Path({str(receipt)!r}).write_text(str(package))\n"
            ),
        },
    )
    assert inspection.run_quietly(["git", "add", "--force", ".idea/misc.xml"], repository).returncode == 0
    env = repository / ".venv"
    if linked_venv:
        env = env.rename(tmp_path / "linked-env")
        (repository / ".venv").symlink_to(env, target_is_directory=True)
    packages = Path(sysconfig.get_path("purelib", vars={"base": str(env), "platbase": str(env)}))
    package = packages / "catalog_fixture_dependency.py"
    if linked_venv:
        package.symlink_to(repository / "editable_source.py")
    package.write_text("answer = 42\n")
    (packages / "load_dependency.pth").write_text("import catalog_fixture_dependency\n")
    command = env / "bin" / "fixture-command"
    command.write_text("#!/bin/sh\nexit 0\n")
    command.chmod(0o555)
    data = packages / "fixture-data"
    data.mkdir()
    (data / "input").touch(mode=0o444)
    data.chmod(0o555)
    before = tree(repository)
    environment_before = tree(env)

    for _ in range(2):
        inspection.inspect_repository(repository, keep=True)

    inspected = Path(receipt.read_text())
    assert inspected.is_relative_to(inspection.INSPECTOR_HOME)
    assert inspected.read_text() == "answer = 7\n"
    assert package.read_text() == "answer = 42\n"
    assert data.stat().st_mode & 0o200 == 0
    assert (data / "input").stat().st_mode & 0o200 == 0
    assert tree(env) == environment_before
    assert tree(repository) == before
    last_run = inspection.INSPECTOR_HOME / "runs" / inspected.relative_to(inspection.INSPECTOR_HOME / "runs").parts[0]
    copied = parse(last_run / "project" / ".idea" / "misc.xml").getroot()  # noqa: S314 written by the code under test
    assert copied.find("component[@name='Black']/option[@value='true']") is not None


def test_a_linked_source_environment_inside_the_inspection_home_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    env = repository / ".venv"
    parent = inspection.INSPECTOR_HOME / "runs" / "finished"
    parent.mkdir(parents=True)
    stored = env.rename(parent / "source-venv")
    env.symlink_to(stored, target_is_directory=True)
    before = tree(stored)

    with pytest.raises(InspectionUnknownError):
        inspection.inspect_repository(repository)

    assert tree(stored) == before


def test_a_command_that_outlasts_the_timeout_answers_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 0.1)

    with pytest.raises(InspectionUnknownError, match="sleep did not finish"):
        inspection.run_quietly(["sleep", "60"], tmp_path)


def test_a_repository_inside_the_tool_home_is_refused_and_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(inspection.INSPECTOR_HOME / "runs" / "finished", {"uncommitted.py": "x = 1\n"})

    with pytest.raises(InspectionUnknownError, match="inside one another"):
        inspection.inspect_repository(repository)
    assert (repository / "uncommitted.py").read_text() == "x = 1\n"


def test_a_tool_home_inside_the_repository_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    monkeypatch.setattr(inspection, "INSPECTOR_HOME", repository / "home")

    with pytest.raises(InspectionUnknownError, match="inside one another"):
        inspection.inspect_repository(repository)
    assert not (repository / "home").exists()


def test_a_report_that_is_not_json_answers_unknown_naming_it(tmp_path: Path) -> None:
    write_pycharm_results(tmp_path, [])
    (tmp_path / "Broken.json").write_text("{ not json")

    with pytest.raises(InspectionUnknownError, match=r"Broken\.json"):
        read_findings(tmp_path)


def test_module_annotations_prove_only_unambiguous_files(tmp_path: Path) -> None:
    files = ["seen.py", "name [literal]", "both", "both [module]", "skipped.py"]
    for name in files:
        (tmp_path / name).touch()
    log = "\n".join(f"Analyzing code in …/{name}" for name in ("seen.py [nested [module]]", "name [literal]", "both [module]"))

    assert unanalyzed_files(files, log, tmp_path) == ["both", "both [module]", "skipped.py"]


def test_every_proof_names_a_planted_file_and_line() -> None:
    for file, line, _ in ODOO.proofs.values():
        assert len(inspection.read_stored_proofs(ODOO)[file].splitlines()) >= line


def test_every_proof_caught_as_pycharm_reports_it_passes(tmp_path: Path) -> None:
    problems = [pycharm_problem(f"{PLANTED_FOLDER}/{file}", line, check) for file, line, check in PROOFS.values()]

    require_proofs_caught(read_findings(write_pycharm_results(tmp_path, problems)), run_in(tmp_path))


def test_a_failed_proof_says_to_remove_the_shared_plugin_set_only_once_no_inspection_runs() -> None:
    findings = [finding for finding in every_proof_caught() if finding.inspection != "ShellCheck"]

    with pytest.raises(InspectionUnknownError, match="remove plugins once no inspection is running"):
        require_proofs_caught(findings, Run(Path("run"), Path("plugins")))


def test_an_unresolved_standard_library_import_does_not_pass_as_the_canary() -> None:
    canary = f"{PLANTED_FOLDER}/canary.py"
    stdlib_missing = Finding(canary, 1, 1, "PyUnresolvedReferencesInspection", "Unresolved reference 'pathlib'")
    findings = [finding for finding in every_proof_caught() if finding.file != canary] + [stdlib_missing]

    with pytest.raises(InspectionUnknownError, match="standard library"):
        require_proofs_caught(findings, Run(Path("run"), Path("plugins")))


def test_a_finding_reaches_the_output_and_fails_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mistake = Finding("src/app/mistake.py", 3, 9, "PyTypeCheckerInspection", "Expected type 'int'")

    def inspect_with_one_mistake(_repository: Path, **_options: object) -> Inspection:
        return Inspection([mistake], [], [])

    monkeypatch.setattr(inspection, "inspect_repository", inspect_with_one_mistake)

    exit_code = inspection.main([])

    assert exit_code == 1
    assert "src/app/mistake.py:3:9: Expected type 'int'" in capsys.readouterr().out


def test_missing_pycharm_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    monkeypatch.setattr(inspection, "INSPECTOR", tmp_path / "inspect.sh")
    monkeypatch.chdir(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert "INSPECT_PYTHON_PYCHARM" in answer_unknown(capsys)


@pytest.mark.parametrize(
    "arguments",
    [[], ["app.py"], ["missing.py"], ["--changed", "--base", "no-such-branch"], ["--backlog", "--base", "no-such-branch"]],
)
def test_a_repository_without_an_interpreter_or_a_preparation_answers_unknown_before_any_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    (repository / ".venv" / "bin" / "python").unlink()
    monkeypatch.chdir(repository)

    exit_code = inspection.main(arguments)

    assert exit_code == inspection.UNKNOWN_EXIT
    assert "has no interpreter at .venv/bin/python. Run `uv sync` there" in capsys.readouterr().err
    assert not (inspection.INSPECTOR_HOME / "runs").exists()


def private_interpreter_run(tmp_path: Path) -> Run:
    run = run_in(tmp_path.resolve())
    (run.project / ".idea").mkdir(parents=True)
    return run


def launch_pycharm(run: Run, *, version: str | None, site_packages: str | None, selected: str = "$PROJECT_DIR$/.venv") -> None:
    inspection.register_private_sdk(run)
    inspection.select_project_sdk(run.project)
    saved = run.options / "jdk.table.xml"
    table = parse(saved)  # noqa: S314 written by the code under test
    sdk, name = table.find("component/jdk"), table.find("component/jdk/name")
    classes = table.find("component/jdk/roots/classPath/root")
    assert sdk is not None
    assert name is not None
    assert classes is not None
    name.set("value", str(run.project / ".venv"))
    if version is not None:
        SubElement(sdk, "version", value=version)
    if site_packages is not None:
        SubElement(classes, "root", url=f"file://{site_packages}", type="simple")
    table.write(saved)
    misc = run.project / ".idea" / "misc.xml"
    settings = parse(misc)  # noqa: S314 written by the code under test
    manager = settings.find("component[@name='ProjectRootManager']")
    assert manager is not None
    manager.set("project-jdk-name", selected)
    settings.write(misc)


def test_a_launch_that_read_the_private_interpreter_passes(tmp_path: Path) -> None:
    run = private_interpreter_run(tmp_path)
    launch_pycharm(run, version="Python 3.15.2", site_packages=f"{run.project}/.venv/lib/python3.15/site-packages")

    inspection.require_private_interpreter_read(run)


@pytest.mark.parametrize(
    ("version", "site_packages"),
    [
        (None, None),
        (None, "$PROJECT_DIR$/.venv/lib/python3.15/site-packages"),
        ("Python 3.15.2", None),
        ("Python 3.15.2", "/opt/python/lib/python3.15/site-packages"),
    ],
)
def test_a_launch_that_never_ran_the_private_interpreter_answers_unknown(
    tmp_path: Path, version: str | None, site_packages: str | None
) -> None:
    run = private_interpreter_run(tmp_path)
    launch_pycharm(run, version=version, site_packages=site_packages)

    with pytest.raises(InspectionUnknownError, match="without reading the private interpreter"):
        inspection.require_private_interpreter_read(run)


def test_a_launch_that_switched_the_project_to_another_interpreter_answers_unknown(tmp_path: Path) -> None:
    run = private_interpreter_run(tmp_path)
    site_packages = f"{run.project}/.venv/lib/python3.15/site-packages"
    launch_pycharm(run, version="Python 3.15.2", site_packages=site_packages, selected="another interpreter")

    with pytest.raises(InspectionUnknownError, match="'another interpreter' selected"):
        inspection.require_private_interpreter_read(run)


def test_a_plain_projects_interpreter_is_registered_and_selected_before_the_launch_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    seen = tmp_path / "seen-at-launch"
    inspector = inspection.INSPECTOR.rename(inspection.INSPECTOR.with_name("inspector"))
    inspection.INSPECTOR.write_text(
        f"#!/bin/sh\nmkdir {seen}\nenv > {seen}/environment\ncp project/.idea/misc.xml {seen}\n"
        f'cp "$(dirname "$PYCHARM_PROPERTIES")/config/options/jdk.table.xml" {seen}\nexec {inspector} "$@"\n'
    )
    inspection.INSPECTOR.chmod(0o755)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    inspection.inspect_repository(repository, keep=True)

    environment = only_run_folder() / "project" / ".venv"
    table = parse(seen / "jdk.table.xml")  # noqa: S314 written by the code under test
    misc = parse(seen / "misc.xml")  # noqa: S314 written by the code under test
    assert table.find(f"component/jdk/homePath[@value='{environment / 'bin' / 'python'}']") is not None
    assert table.find("component/jdk/additional/setting[@value='VirtualEnvSdkFlavor']") is not None
    assert misc.find(f"component[@project-jdk-name='{environment}']") is not None
    assert "PYCHARM_PYTHON_PATH=" not in (seen / "environment").read_text()


def test_a_plain_environment_uv_made_is_registered_with_uv_because_it_has_no_pip_to_list_its_packages(tmp_path: Path) -> None:
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\nuv = 0.13.10\nversion_info = 3.14\n")

    assert inspection.private_sdk_flavor(tmp_path).name == "UvSdkFlavor"


def test_the_private_module_names_its_interpreter_since_odoo_ide_misses_addon_dependencies_through_an_inherited_one(
    tmp_path: Path,
) -> None:
    (tmp_path / ".idea").mkdir()

    inspection.configure_plain_project(tmp_path)

    [module] = (tmp_path / ".idea").glob("*.iml")
    settings = parse(module)  # noqa: S314 written by the code under test
    entries = [entry.attrib for entry in settings.iterfind("component/orderEntry")]
    assert {"type": "jdk", "jdkName": str(tmp_path / ".venv"), "jdkType": "Python SDK"} in entries
    assert {"type": "inheritedJdk"} not in entries


def pinned_module(content_url: str, sdk_type: str = "Python SDK") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE module>\n<module type="PYTHON_MODULE" version="4">\n'
        f'  <component name="NewModuleRootManager">\n    <content url="{content_url}" />\n    <!-- kept -->\n'
        f'    <orderEntry type="jdk"\n        jdkName="uv (store)" jdkType="{sdk_type}" />\n'
        '    <orderEntry type="sourceFolder" forTests="false" />\n  </component>\n</module>\n'
    )


@pytest.mark.parametrize(
    ("module", "content_url"),
    [
        (".idea/store.iml", "file://$MODULE_DIR$"),
        ("packages/store/store.iml", "file://$MODULE_DIR$/../.."),
        ("store.iml", "file://$PROJECT_DIR$"),
    ],
)
def test_a_root_module_pinning_an_interpreter_by_name_inherits_the_private_one_and_keeps_every_other_byte(
    tmp_path: Path, module: str, content_url: str
) -> None:
    (tmp_path / module).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / module).write_text(pinned_module(content_url))

    inspection.inherit_private_sdk_in_modules(tmp_path, [module])

    expected = pinned_module(content_url).replace(
        '<orderEntry type="jdk"\n        jdkName="uv (store)" jdkType="Python SDK" />', '<orderEntry type="inheritedJdk"\n />'
    )
    assert (tmp_path / module).read_text() == expected


def test_a_module_naming_another_kind_of_sdk_is_left_as_the_repository_has_it(tmp_path: Path) -> None:
    (tmp_path / "store.iml").write_text(pinned_module("file://$MODULE_DIR$", "JavaSDK"))

    inspection.inherit_private_sdk_in_modules(tmp_path, ["store.iml"])

    assert (tmp_path / "store.iml").read_text() == pinned_module("file://$MODULE_DIR$", "JavaSDK")


def test_a_subproject_module_naming_an_interpreter_the_run_lacks_answers_unknown_naming_both(tmp_path: Path) -> None:
    (tmp_path / "packages" / "store").mkdir(parents=True)
    (tmp_path / "packages" / "store" / "store.iml").write_text(pinned_module("file://$MODULE_DIR$"))

    with pytest.raises(InspectionUnknownError, match=r"packages/store/store\.iml names the interpreter 'uv \(store\)'"):
        inspection.inherit_private_sdk_in_modules(tmp_path, ["packages/store/store.iml"])


@pytest.mark.parametrize(
    "unreadable",
    [
        '<module><orderEntry type="jdk" jdkName="uv (store)" jdkType="Python SDK"></module>',
        '<?xml version="1.0" encoding="bogus"?><module><orderEntry type="jdk" jdkName="uv (store)" /></module>',
    ],
)
def test_a_module_file_that_is_not_readable_xml_reaches_pycharm_as_the_repository_has_it(tmp_path: Path, unreadable: str) -> None:
    (tmp_path / "store.iml").write_text(unreadable)

    inspection.inherit_private_sdk_in_modules(tmp_path, ["store.iml"])

    assert (tmp_path / "store.iml").read_text() == unreadable


def test_the_inspected_copy_of_a_pinned_module_inherits_the_private_interpreter_and_the_repository_keeps_its_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    pinned = pinned_module("file://$MODULE_DIR$")
    repository = make_repository(tmp_path / "repo", {".idea/store.iml": pinned, "app.py": "x = 1\n"})
    assert inspection.run_quietly(["git", "add", "-f", ".idea/store.iml"], repository).returncode == 0

    inspection.inspect_repository(repository, keep=True)

    assert '<orderEntry type="inheritedJdk"' in (only_run_folder() / "project" / ".idea" / "store.iml").read_text()
    assert (repository / ".idea" / "store.iml").read_text() == pinned


def test_a_tracked_project_misc_keeps_its_other_settings_when_the_private_interpreter_is_selected(tmp_path: Path) -> None:
    misc = tmp_path / ".idea" / "misc.xml"
    misc.parent.mkdir()
    misc.write_text(
        '<project version="4"><component name="Black"><option name="enabled" value="true" /></component>'
        '<component name="ProjectRootManager" version="2" languageLevel="JDK_21" project-jdk-name="uv (old)" '
        'project-jdk-type="Python SDK" /></project>'
    )

    inspection.select_project_sdk(tmp_path)

    settings = parse(misc).getroot()  # noqa: S314 written by the code under test
    assert settings.find("component[@name='Black']/option[@value='true']") is not None
    manager = settings.find("component[@name='ProjectRootManager']")
    assert manager is not None
    assert manager.attrib == {
        "name": "ProjectRootManager",
        "version": "2",
        "languageLevel": "JDK_21",
        "project-jdk-name": str(tmp_path / ".venv"),
        "project-jdk-type": "Python SDK",
    }


def test_personal_vm_options_and_java_settings_in_the_callers_environment_do_not_reach_pycharm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    personal = {"PYCHARM_VM_OPTIONS": "/personal/pycharm.vmoptions", "JAVA_TOOL_OPTIONS": "-Xmx16g", "HOME": "/personal"}
    for name, value in personal.items():
        monkeypatch.setenv(name, value)
    run = run_in(tmp_path)

    _, settings = inspection.write_run_settings("3.15", run, [], [])

    assert not set(settings.values()) & set(personal.values())
    assert "JAVA_TOOL_OPTIONS" not in settings
    assert Path(settings["PYCHARM_VM_OPTIONS"]).is_relative_to(run.folder)


def test_checks_that_answer_from_pypi_or_github_are_off_while_undeclared_imports_and_workflow_proofs_stay_checked(
    tmp_path: Path,
) -> None:
    profile, _ = inspection.write_run_settings("3.15", run_in(tmp_path), [], [])

    tools = {tool.get("class"): tool.get("enabled") for tool in parse(profile).iterfind(".//inspection_tool")}  # noqa: S314 written by the code under test
    assert tools["DependenciesInspection"] == "false"
    assert tools["UndefinedAction"] == "false"
    assert tools.get("PyPackageRequirementsInspection", "true") == "true"
    assert tools.get("IllegalJobDependency", "true") == "true"


def test_every_run_sets_the_security_plugins_package_scan_to_disabled(tmp_path: Path) -> None:
    run = run_in(tmp_path)

    inspection.write_run_settings("3.15", run, [], [])

    settings = parse(run.options / "python-security.xml").getroot()  # noqa: S314 written by the code under test
    scan = settings.find("component[@name='PythonSecuritySettings']/option[@name='SAFETY_DB_MODE']")
    assert scan is not None
    assert scan.get("value") == "Disabled"


def exempted_folders(project: Path, profile: str) -> dict[str, set[str]]:
    patterns: dict[str, str] = {}
    for supplied in (project / ".idea" / "scopes").glob("*.xml"):
        scope = parse(supplied).find("scope")  # noqa: S314 written by the code under test
        assert scope is not None
        patterns[scope.get("name", "")] = scope.get("pattern", "")
    exempted: dict[str, set[str]] = {}
    for tool in fromstring(profile).iterfind(".//inspection_tool"):  # noqa: S314 written by the code under test
        scope = tool.find("scope")
        if scope is not None and scope.get("enabled") == "false":
            terms = patterns[scope.get("name", "")].split("||")
            exempted[tool.get("class", "")] = {term.removeprefix("projectPath:").removesuffix("//*") for term in terms}
    return exempted


def copied_with_exceptions(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repository = make_repository(tmp_path / "repo", files | {".venv/pyvenv.cfg": ""})
    listed = sorted(file for file in files if not file.startswith(".venv/"))
    exceptions = inspection.scoped_exceptions(listed)
    inspection.copy_project(
        repository, listed, Run(tmp_path, tmp_path / "plugins", adoption=inspection.adoption_for(listed)), exceptions
    )
    return tmp_path / "project", inspection.profile_for("3.15", exceptions)


def test_asserts_stay_checked_outside_test_folders_and_unused_css_outside_odoo_addons(tmp_path: Path) -> None:
    project, profile = copied_with_exceptions(
        tmp_path,
        {
            "tests/test_app.py": "",
            "tests/helpers.py": "",
            "addons/sales/__init__.py": "",
            "addons/sales/__manifest__.py": "{}\n",
            "addons/sales/tests/test_order.py": "",
            "addons/sales/static/src/order.css": "",
            "src/tests/runner.py": "",
            "site/style.css": "",
        },
    )

    assert exempted_folders(project, profile) == {
        "AssertInspection": {"tests", "addons/sales/tests"},
        "CssUnusedSymbol": {"addons/sales"},
    }


def test_asserts_in_a_uv_workspace_members_test_folder_stay_exempt_though_pycharm_makes_the_member_a_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    workspace = '[project]\nname = "root"\n\n[tool.uv.workspace]\nmembers = ["member"]\n'
    files = {"pyproject.toml": workspace, "member/pyproject.toml": '[project]\nname = "member"\n'}
    files |= {"member/tests/test_greeting.py": "", "member/tests/helpers.py": "assert True\n"}
    monkeypatch.chdir(make_repository(tmp_path / "repo", files))
    set_reports(tmp_path, [*planted_reports(), ("member/tests/helpers.py", 1, "AssertInspection", None)])

    assert inspection.main(["member/tests/helpers.py"]) == 0
    assert capsys.readouterr().out == "clean: 1 named file of repo\n"


@pytest.mark.parametrize(
    ("files", "folders"),
    [
        (["tests/unit/test_app.py", "tests/unit/helpers.py"], ["tests"]),
        (["tests/conftest.py"], ["tests"]),
        (["addons/sales/tests/order_test.py"], ["addons/sales/tests"]),
        (["src/tests/runner.py", "src/testing/test_app.py", "test_root.py"], []),
    ],
)
def test_a_test_folder_is_the_outermost_tests_folder_holding_a_test_module(files: list[str], folders: list[str]) -> None:
    assert inspection.find_test_folders(files) == folders


def test_a_root_odoo_addon_exempts_the_whole_project_from_unused_css(tmp_path: Path) -> None:
    project, profile = copied_with_exceptions(tmp_path, {"__init__.py": "", "__manifest__.py": "{}\n"})

    assert exempted_folders(project, profile) == {"CssUnusedSymbol": {"*"}}


@pytest.mark.parametrize(
    "supplied",
    [
        {".idea/scopes/inspect_python_test_folders.xml": "<component />\n"},
        {".idea/scopes/team.xml": '<component><scope name="inspect-python test folders" pattern="file:*" /></component>\n'},
    ],
)
def test_a_supplied_scope_with_the_inspectors_name_answers_unknown_and_stays_unchanged(
    tmp_path: Path, supplied: dict[str, str]
) -> None:
    with pytest.raises(InspectionUnknownError, match="reserves for its own scopes"):
        copied_with_exceptions(tmp_path, {"tests/test_app.py": ""} | supplied)

    for file, text in supplied.items():
        assert (tmp_path / "repo" / file).read_text() == text


def test_a_test_folder_a_scope_pattern_cannot_name_answers_unknown(tmp_path: Path) -> None:
    with pytest.raises(InspectionUnknownError, match="my app/tests"):
        copied_with_exceptions(tmp_path, {"my app/tests/test_app.py": ""})


def test_pycharm_resolves_its_home_and_environment_inside_its_run_folder(tmp_path: Path) -> None:
    run = run_in(tmp_path)

    _, settings = inspection.write_run_settings("3.15", run, [], [])

    vm_options = Path(settings["PYCHARM_VM_OPTIONS"]).read_text().splitlines()
    assert f"-Duser.home={settings['HOME']}" in vm_options
    assert "-Dij.load.shell.env=false" in vm_options
    assert Path(settings["HOME"]).is_relative_to(run.folder)


def shared_pool_workers_for(python_files: int, tmp_path: Path) -> int:
    inspected = [f"module_{number}.py" for number in range(python_files)]

    _, settings = inspection.write_run_settings("3.15", run_in(tmp_path), [], inspected)

    vm_options = Path(settings["PYCHARM_VM_OPTIONS"]).read_text()
    (workers,) = re.findall(r"ForkJoinPool\.common\.parallelism=(\d+)$", vm_options, re.MULTILINE)
    return int(workers)


FEWEST = inspection.FEWEST_SHARED_POOL_WORKERS
MOST = inspection.MOST_SHARED_POOL_WORKERS
SPARE = inspection.SPARE_SHARED_POOL_WORKERS


@pytest.mark.parametrize("python_files", [1, FEWEST - SPARE])
def test_a_small_repository_gets_the_fewest_pool_workers_not_fewer(tmp_path: Path, python_files: int) -> None:
    assert shared_pool_workers_for(python_files, tmp_path) == FEWEST


@pytest.mark.parametrize("python_files", [FEWEST - SPARE + 1, FEWEST, MOST - SPARE])
def test_pycharms_shared_pool_keeps_exactly_the_spare_workers_free_while_every_python_file_waits(
    tmp_path: Path, python_files: int
) -> None:
    assert shared_pool_workers_for(python_files, tmp_path) == python_files + SPARE


@pytest.mark.parametrize("python_files", [MOST - SPARE + 1, 2100])
def test_a_repository_whose_spare_workers_would_pass_the_most_starts_no_more_pool_threads_on_the_shared_host(
    tmp_path: Path, python_files: int
) -> None:
    assert shared_pool_workers_for(python_files, tmp_path) == MOST


def test_pycharm_finds_the_pinned_shellcheck_before_any_the_caller_has(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    newer = tmp_path / "callers-tools" / "shellcheck"
    newer.parent.mkdir()
    newer.write_text("#!/bin/sh\n")
    newer.chmod(0o755)
    monkeypatch.setenv("PATH", f"{newer.parent}:{os.environ['PATH']}")

    _, settings = inspection.write_run_settings("3.15", run_in(tmp_path / "run"), [], [])

    found = shutil.which("shellcheck", path=settings["PATH"])
    assert found is not None
    assert Path(found).resolve() == inspection.SHELLCHECK.resolve()


def test_a_missing_pinned_shellcheck_answers_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inspection, "SHELLCHECK", tmp_path / "shellcheck")

    with pytest.raises(InspectionUnknownError, match="ShellCheck"):
        inspection.write_run_settings("3.15", run_in(tmp_path / "run"), [], [])


@pytest.mark.parametrize(("mode", "version"), [(0o644, "pinned"), (0o755, "9.9.9")], ids=["not executable", "another version"])
def test_an_unusable_pinned_shellcheck_answers_unknown_though_the_caller_has_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int, version: str
) -> None:
    callers, pinned = tmp_path / "callers-tools" / "shellcheck", tmp_path / "pinned" / "shellcheck"
    for place in (callers, pinned):
        place.parent.mkdir()
        shutil.copy(inspection.SHELLCHECK, place)
    if version != "pinned":
        pinned.write_text(f"#!/bin/sh\necho 'version: {version}'\n")
    pinned.chmod(mode)
    monkeypatch.setenv("PATH", f"{callers.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(inspection, "SHELLCHECK", pinned)

    with pytest.raises(InspectionUnknownError, match="ShellCheck"):
        inspection.write_run_settings("3.15", run_in(tmp_path / "run"), [], [])


def test_a_shellcheck_package_other_than_the_catalogs_pin_answers_unknown_though_its_own_tool_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other" / "shellcheck"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\necho 'version: 9.9.9'\n")
    other.chmod(0o755)
    monkeypatch.setattr(inspection, "SHELLCHECK", other)

    def another_release(_name: str) -> str:
        return "9.9.9.1"

    monkeypatch.setattr(inspection, "installed_version", another_release)

    with pytest.raises(InspectionUnknownError, match="pins shellcheck-py"):
        inspection.write_run_settings("3.15", run_in(tmp_path / "run"), [], [])


@pytest.mark.parametrize("missing", ["requires", "installed_version"])
def test_missing_package_metadata_answers_unknown_naming_the_shellcheck_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    def not_installed(name: str) -> None:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(inspection, missing, not_installed)

    with pytest.raises(InspectionUnknownError, match="ShellCheck this package pins"):
        inspection.write_run_settings("3.15", run_in(tmp_path / "run"), [], [])


def test_the_editable_install_ignores_the_callers_uv_settings_and_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = run_in(tmp_path)
    monkeypatch.setenv("HOME", "/personal")
    monkeypatch.setenv("UV_CACHE_DIR", "/personal/uv-cache")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/personal/config")
    listing = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="[]", stderr=""))
    monkeypatch.setattr(inspection, "run_quietly", listing)

    inspection.install_local_editables(tmp_path, Path("python"), run)

    environment = listing.call_args.args[2]
    assert environment["HOME"] == str(run.home)
    assert not {"UV_CACHE_DIR", "XDG_CONFIG_HOME"} & environment.keys()


def test_the_editable_reinstall_builds_offline_from_the_cache_the_callers_uv_filled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = run_in(tmp_path)
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "callers-cache"))
    editable = json.dumps([{"name": "app", "editable_project_location": str(tmp_path)}])
    uv_listing = subprocess.CompletedProcess([], 0, stdout=editable, stderr="")

    def run_listing_or_real(command: list[Any], *_: object, **__: object) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["uv", "pip"]:
            return uv_listing
        return subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603 the test's own uv command

    commands = Mock(side_effect=run_listing_or_real)
    monkeypatch.setattr(inspection, "run_quietly", commands)

    inspection.install_local_editables(tmp_path, Path("python"), run)

    install = commands.call_args.args
    assert install[0][:5] == ["uv", "pip", "install", "--offline", "--no-deps"]
    assert install[0][install[0].index("--cache-dir") + 1] == str(tmp_path / "callers-cache")
    assert install[2]["HOME"] == str(run.home)
    assert "UV_CACHE_DIR" not in install[2]


def test_an_installed_plugin_set_is_not_reinstalled_or_downloaded_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugins = tmp_path / "plugin-set"
    plugins.mkdir()
    monkeypatch.setattr(inspection, "MARKETPLACE_DOWNLOAD", "http://127.0.0.1:9/unreachable")

    inspection.install_adopted_plugins(GENERAL, plugins, tmp_path / "partial")

    assert list(plugins.iterdir()) == []


def test_a_failed_plugin_download_leaves_no_plugin_set_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugins = tmp_path / "plugin-sets" / "pinned"
    monkeypatch.setattr(inspection, "MARKETPLACE_DOWNLOAD", "http://127.0.0.1:9/unreachable")

    with pytest.raises(InspectionUnknownError, match="Could not install"):
        inspection.install_adopted_plugins(GENERAL, plugins, tmp_path / "partial")

    assert not plugins.exists()


def test_a_changed_plugin_pin_installs_a_new_set_and_leaves_the_set_in_use_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    in_use = inspection.adopted_plugins(GENERAL)
    before = tree(in_use)
    monkeypatch.setitem(inspection.PLUGINS, MAPPER_GUARD, "0.0.1")
    monkeypatch.setattr(inspection, "MARKETPLACE_DOWNLOAD", "http://127.0.0.1:9/unreachable")

    with pytest.raises(InspectionUnknownError, match=f"Could not install the PyCharm plugin {MAPPER_GUARD}"):
        inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert inspection.adopted_plugins(GENERAL) != in_use
    assert tree(in_use) == before


def test_another_projects_finding_at_the_catalogs_proof_path_reaches_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    proof = "src/python_inspection/proofs/canary.py"
    set_reports(tmp_path, [*planted_reports(), (proof, 1, "Example", None)])
    repository = make_repository(tmp_path / "other", {"app.py": "x = 1\n", proof: "x = 1\n"})

    assert inspection.inspect_repository(repository).findings == [Finding(proof, 1, 1, "Example", "Example")]


def test_a_checked_in_sql_dialect_is_kept(tmp_path: Path) -> None:
    dialects = tmp_path / ".idea" / "sqldialects.xml"
    dialects.parent.mkdir()
    dialects.write_text("<project />")

    inspection.set_sql_dialect_if_unset(tmp_path)

    assert dialects.read_text() == "<project />"


def test_a_different_build_in_the_pinned_cache_cannot_inspect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    write_build(inspection.PYCHARM, "0.0")

    with pytest.raises(InspectionUnknownError, match="build"):
        inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))


def copy_build(ides: Path, build: str) -> Path:
    app = ides / build / "PyCharm.app"
    shutil.copytree(inspection.PYCHARM, app)
    write_build(app, build)
    return app


def test_an_update_keeps_the_previous_build_until_the_new_one_catches_the_proofs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    previous = copy_build(inspection.INSPECTOR_HOME / "ides", "1.0")
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    set_reports(tmp_path, [report for report in planted_reports() if report[2] != "ShellCheck"])

    with pytest.raises(InspectionUnknownError, match="ShellCheck"):
        inspection.inspect_repository(repository)
    assert previous.is_dir()
    assert inspection.PYCHARM.is_dir()

    set_reports(tmp_path, [*planted_reports(), ("app.py", 1, "PyTypeChecker", None)])
    for _ in range(2):
        assert inspection.inspect_repository(repository).findings == [Finding("app.py", 1, 1, "PyTypeChecker", "PyTypeChecker")]
        assert not previous.exists()
        assert inspection.PYCHARM.is_dir()


def test_a_build_another_inspection_is_using_is_retired_only_after_it_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    previous = copy_build(inspection.INSPECTOR_HOME / "ides", "1.0")
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    with inspection.locked(previous.parent, fcntl.LOCK_SH):
        assert inspection.inspect_repository(repository).findings == []
        assert (previous / "Contents" / "bin" / "inspect.sh").is_file()

    assert inspection.inspect_repository(repository).findings == []
    assert not previous.exists()


def wait_until(has_happened: Callable[[], bool], event: str) -> None:
    deadline = time.monotonic() + HUNG_AFTER_SECONDS
    while not has_happened():
        assert time.monotonic() < deadline, f"{event} did not happen within {HUNG_AFTER_SECONDS} seconds"
        time.sleep(0.1)


def wait_for_exit(driver: subprocess.Popen[str]) -> int:
    try:
        return driver.wait(HUNG_AFTER_SECONDS)
    except subprocess.TimeoutExpired:
        pytest.fail(f"the inspection driver did not exit within {HUNG_AFTER_SECONDS} seconds")


def finish(thread: threading.Thread) -> None:
    thread.join(HUNG_AFTER_SECONDS)
    assert not thread.is_alive(), f"an inspection thread did not finish within {HUNG_AFTER_SECONDS} seconds"


class Inspections:
    def __init__(self) -> None:
        self.drivers: list[subprocess.Popen[str]] = []
        self.threads: list[threading.Thread] = []
        self.homes: set[Path] = set()

    def start(self, repository: Path, home: Path, pycharm: Path) -> subprocess.Popen[str]:
        # The child checks with the Ruff this test uses.
        driver = (
            f"import sys\nfrom python_inspection import inspection\ninspection.RUFF = {inspection.RUFF!r}\n"
            "sys.exit(inspection.main())"
        )
        environment = os.environ | {"INSPECT_PYTHON_HOME": str(home), "INSPECT_PYTHON_PYCHARM": str(pycharm)}
        self.homes.add(home)
        self.drivers.append(subprocess.Popen([sys.executable, "-c", driver], cwd=repository, env=environment, text=True))  # noqa: S603
        return self.drivers[-1]

    def start_in_thread(self, inspect: Callable[[Path], None], repository: Path) -> threading.Thread:
        self.threads.append(threading.Thread(target=inspect, args=(repository,)))
        self.threads[-1].start()
        return self.threads[-1]

    def stop(self) -> None:
        for driver in self.drivers:
            driver.kill()
            driver.wait()
        for thread in self.threads:
            finish(thread)
        for home in {*self.homes, inspection.INSPECTOR_HOME}:
            for run in (home / "runs").glob("*/"):
                wait_until_unused(run)


@pytest.fixture
def inspections(request: pytest.FixtureRequest) -> Generator[Inspections]:
    # The inspections run with the test's patches, so those are restored only after the inspections stop.
    request.getfixturevalue("monkeypatch")
    started = Inspections()
    yield started
    started.stop()


@contextmanager
def held_launches(pycharm: Path) -> Generator[None]:
    gate = pycharm / "Contents" / "bin" / "gate"
    gate.touch()
    with inspection.locked(gate, fcntl.LOCK_EX):
        yield


def launches(calls: Path) -> int:
    return len(calls.read_text().split()) if calls.exists() else 0


def wait_for_launches(calls: Path, count: int, is_running: Callable[[], bool]) -> None:
    wait_until(lambda: launches(calls) >= count or not is_running(), f"{count} launches or an inspection's end")
    assert launches(calls) >= count, f"the inspections ended after {launches(calls)} of {count} launches"


def wait_until_unused(folder: Path) -> None:
    wait_until(lambda: not inspection.is_in_use(folder), f"the release of {folder}")


def test_a_pycharm_that_outlives_its_killed_inspection_keeps_its_folder_and_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inspections: Inspections
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    with held_launches(inspection.PYCHARM):
        driver = inspections.start(repository, inspection.INSPECTOR_HOME, inspection.PYCHARM)
        wait_for_launches(calls, 1, lambda: driver.poll() is None)
        driver.send_signal(signal.SIGKILL)
        wait_for_exit(driver)
        orphaned = only_run_folder()

        assert inspection.is_in_use(orphaned)
        assert inspection.is_in_use(inspection.PYCHARM.parent)
        inspection.sweep_before_a_run()
        assert (orphaned / "project").is_dir()

    wait_until_unused(orphaned)
    inspection.sweep_before_a_run()
    assert not orphaned.exists()


@pytest.mark.parametrize("stopping", inspection.STOPPING_SIGNALS)
def test_a_signal_during_the_launch_answers_unknown_and_keeps_no_license_in_the_run_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    users_jetbrains_config_outside_the_real_home: Path,
    inspections: Inspections,
    stopping: int,
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    own_license(users_jetbrains_config_outside_the_real_home)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    with held_launches(inspection.PYCHARM):
        driver = inspections.start(repository, inspection.INSPECTOR_HOME, inspection.PYCHARM)
        wait_for_launches(calls, 1, lambda: driver.poll() is None)
        driver.send_signal(stopping)

    assert wait_for_exit(driver) == inspection.UNKNOWN_EXIT
    assert Path(f"{calls}-license").exists()
    assert not (only_kept_folder() / "config" / inspection.LICENSE).exists()


def test_a_launch_that_times_out_keeps_no_license_in_the_run_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, users_jetbrains_config_outside_the_real_home: Path
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    own_license(users_jetbrains_config_outside_the_real_home)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    launch = inspection.run_pycharm
    lent_at_launch: list[bool] = []

    def time_out_the_inspector(command: list[str | Path], run: Run, settings: dict[str, str]) -> subprocess.CompletedProcess[str]:
        lent_at_launch.append((run.folder / "config" / inspection.LICENSE).exists())
        monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 0.1)
        return launch(command, run, settings)

    monkeypatch.setattr(inspection, "run_pycharm", time_out_the_inspector)

    with (
        held_launches(inspection.PYCHARM),
        pytest.raises(InspectionUnknownError, match=re.escape(f"{inspection.INSPECTOR} did not finish")),
    ):
        inspection.inspect_repository(repository)

    assert lent_at_launch == [True]
    assert not (only_kept_folder() / "config" / inspection.LICENSE).exists()


def test_a_launch_that_times_out_says_where_pycharms_shared_pool_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    shutil.copy(DECLARED_PACKAGES_STALL_THREADS, tmp_path / "threads.txt")
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    launch = inspection.run_pycharm

    def time_out_the_inspector(command: list[str | Path], run: Run, settings: dict[str, str]) -> subprocess.CompletedProcess[str]:
        monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 0.1)
        return launch(command, run, settings)

    monkeypatch.setattr(inspection, "run_pycharm", time_out_the_inspector)

    with held_launches(inspection.PYCHARM), pytest.raises(InspectionUnknownError) as stopped:
        inspection.inspect_repository(repository)

    kept = only_kept_folder()
    dump = kept / "inspection-log" / inspection.THREAD_DUMP_FILE
    assert str(stopped.value) == (
        f"{inspection.INSPECTOR} did not finish within 0.1 seconds in {kept}. "
        "PyCharm's shared pool had 16 workers: 0 idle, 14 in PythonPackageManagerKt.listDeclaredPackagesAsync, "
        "2 in code outside the Python plugin. 14 of them wait for the project's declared packages and none is idle, which "
        f"matches {inspection.DECLARED_PACKAGES_STALL}: PyCharm reads them with the package manager and hands its exit back on "
        f"this same pool, so no worker may be left to finish the read. Its threads at the limit are in {dump}. "
        f"The run's folder stays in {kept} until {inspection.KEPT_RUNS} newer runs are kept."
    )
    assert dump.read_text() == DECLARED_PACKAGES_STALL_THREADS.read_text()


def test_a_declared_packages_wait_below_another_python_plugin_frame_still_matches_the_stall() -> None:
    stalled = DECLARED_PACKAGES_STALL_THREADS.read_text()
    wait_frame = f"\tat com.jetbrains.python.packaging.management.{inspection.DECLARED_PACKAGES_WAIT}("
    wrapped = stalled.replace(wait_frame, f"\tat com.jetbrains.python.packaging.Reads.await(Reads.kt:1)\n{wait_frame}")

    assert wrapped.count("Reads.await") == stalled.count(wait_frame)
    assert inspection.shared_pool_waits(wrapped).startswith(
        "PyCharm's shared pool had 16 workers: 0 idle, 14 in Reads.await, 2 in code outside the Python plugin. "
        f"14 of them wait for the project's declared packages and none is idle, which matches {inspection.DECLARED_PACKAGES_STALL}"
    )


def test_a_signal_during_the_thread_dump_still_stops_pycharm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 0.1)
    dumped: list[int] = []

    def stopped_while_dumping(pid: int, _run: Run, _settings: dict[str, str]) -> str:
        dumped.append(pid)
        signal.raise_signal(signal.SIGTERM)
        time.sleep(HUNG_AFTER_SECONDS)
        return "dumped"

    monkeypatch.setattr(inspection, "where_pycharm_waits", stopped_while_dumping)

    with (
        inspection.signals_stop_the_run(),
        pytest.raises(InspectionUnknownError, match=r"^The inspection was stopped by SIGTERM before it could answer\.$"),
    ):
        inspection.run_pycharm(["/bin/sh", "-c", "exec sleep 60"], run_in(tmp_path / "run"), {})

    with pytest.raises(ProcessLookupError):
        os.kill(dumped[0], 0)


@pytest.mark.parametrize(
    "failure",
    [UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), RuntimeError("the summary failed")],
)
def test_a_thread_dump_that_raises_still_stops_pycharm_and_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 0.1)
    dumped: list[int] = []

    def failing_dump(pid: int, _run: Run, _settings: dict[str, str]) -> str:
        dumped.append(pid)
        raise failure

    monkeypatch.setattr(inspection, "where_pycharm_waits", failing_dump)

    with pytest.raises(InspectionUnknownError) as stopped:
        inspection.run_pycharm(["/bin/sh", "-c", "exec sleep 60"], run_in(tmp_path / "run"), {})

    assert str(stopped.value) == (
        f"/bin/sh did not finish within 0.1 seconds in {tmp_path / 'run'}. Its threads could not be read: {failure!r}"
    )
    with pytest.raises(ProcessLookupError):
        os.kill(dumped[0], 0)


def recorded_dumps(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    dumped: list[int] = []

    def dump(pid: int, _run: Run, _settings: dict[str, str]) -> str:
        dumped.append(pid)
        return "dumped"

    monkeypatch.setattr(inspection, "where_pycharm_waits", dump)
    return dumped


def test_output_that_does_not_decode_leaves_the_time_limit_answer_and_its_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 0.1)
    dumped = recorded_dumps(monkeypatch)

    with pytest.raises(InspectionUnknownError, match=r"^/bin/sh did not finish within 0\.1 seconds in .*\. dumped$"):
        inspection.run_pycharm(
            ["/bin/sh", "-c", r"printf '\377\376' >&2; printf 'a\377'; exec sleep 60"], run_in(tmp_path / "run"), {}
        )

    with pytest.raises(ProcessLookupError):
        os.kill(dumped[0], 0)


def test_output_that_does_not_decode_is_read_with_replacement_characters(tmp_path: Path) -> None:
    finished = inspection.run_pycharm(["/bin/sh", "-c", r"printf 'a\377'; printf '\376b' >&2"], run_in(tmp_path / "run"), {})

    assert (finished.returncode, finished.stdout, finished.stderr) == (0, "a\ufffd", "\ufffdb")


def test_a_stop_signal_while_pycharm_is_being_stopped_leaves_the_time_limit_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 0.1)
    dumped = recorded_dumps(monkeypatch)

    def killed_and_stopped(process: subprocess.Popen[bytes]) -> None:
        process.send_signal(signal.SIGKILL)
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(subprocess.Popen, "kill", killed_and_stopped)

    with inspection.signals_stop_the_run():
        with pytest.raises(InspectionUnknownError, match=r"^/bin/sh did not finish within 0\.1 seconds in .*\. dumped$"):
            inspection.run_pycharm(["/bin/sh", "-c", "exec sleep 60"], run_in(tmp_path / "run"), {})
        time.sleep(0.1)

    with pytest.raises(ProcessLookupError):
        os.kill(dumped[0], 0)


def test_a_child_holding_pycharms_output_cannot_hold_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 0.1)
    holding_seconds = 60
    holder = tmp_path / "holder.pid"

    def dumped(_pid: int, _run: Run, _settings: dict[str, str]) -> str:
        return "dumped"

    monkeypatch.setattr(inspection, "where_pycharm_waits", dumped)
    started = time.monotonic()

    try:
        with pytest.raises(InspectionUnknownError, match=r"did not finish within 0\.1 seconds .*\. dumped$"):
            inspection.run_pycharm(
                ["/bin/sh", "-c", f"sleep {holding_seconds} & echo $! > {holder}; exec sleep 60"], run_in(tmp_path / "run"), {}
            )
    finally:
        os.kill(int(holder.read_text()), signal.SIGKILL)

    assert time.monotonic() - started < holding_seconds


def test_a_shared_pool_with_an_idle_worker_is_not_called_stalled() -> None:
    stalled = DECLARED_PACKAGES_STALL_THREADS.read_text()
    waiting = next(thread for thread in inspection.THREAD_START.split(stalled) if inspection.DECLARED_PACKAGES_WAIT in thread)

    assert inspection.shared_pool_waits(stalled.replace(waiting, IDLE_SHARED_POOL_WORKER)) == (
        "PyCharm's shared pool had 16 workers: 1 idle, 13 in PythonPackageManagerKt.listDeclaredPackagesAsync, "
        "2 in code outside the Python plugin."
    )
    assert inspection.shared_pool_waits("") == "Its thread dump shows no worker of PyCharm's shared pool."


def test_threads_that_cannot_be_dumped_are_named_in_the_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    run = run_in(tmp_path / "run")

    waits = inspection.where_pycharm_waits(os.getpid(), run, {"PATH": os.environ["PATH"]})

    assert waits.startswith(f"Its threads could not be dumped: {inspection.THREAD_DUMP} exited 1: cat: ")
    assert not (run.inspection_log / inspection.THREAD_DUMP_FILE).exists()


def test_a_build_another_home_inspects_with_is_kept_until_that_inspection_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inspections: Inspections
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    borrowed = copy_build(inspection.INSPECTOR_HOME / "ides", "1.0")
    other_home = tmp_path / "other-home"
    (other_home / inspection.adopted_plugins(GENERAL).relative_to(inspection.INSPECTOR_HOME) / MAPPER_GUARD).mkdir(parents=True)
    other_repository = make_repository(tmp_path / "other", {"app.py": "x = 1\n"})
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    with held_launches(borrowed):
        other = inspections.start(other_repository, other_home, borrowed)
        wait_for_launches(calls, 1, lambda: other.poll() is None)

        assert inspection.inspect_repository(repository).findings == []
        assert (borrowed / "Contents" / "bin" / "inspect.sh").is_file()

    assert wait_for_exit(other) == 0
    assert inspection.inspect_repository(repository).findings == []
    assert not borrowed.exists()


def test_a_build_being_retired_cannot_be_taken_until_it_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    previous = copy_build(inspection.INSPECTOR_HOME / "ides", "1.0")
    retire = inspection.retire_build
    taken_during_retirement: list[bool] = []

    def retire_while_another_home_tries_to_take_it(build: Path, runs: int, setup: inspection.Setup) -> None:
        taken_during_retirement.append(not inspection.is_in_use(previous.parent))
        retire(build, runs, setup)

    monkeypatch.setattr(inspection, "retire_build", retire_while_another_home_tries_to_take_it)

    assert inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})).findings == []
    assert taken_during_retirement == [False]
    assert not previous.exists()


def test_inspections_started_together_each_answer_in_their_own_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inspections: Inspections
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repositories = [make_repository(tmp_path / f"repo-{number}", {"app.py": "x = 1\n"}) for number in range(3)]
    answers: dict[Path, list[Finding] | Exception] = {}

    def inspect(repository: Path) -> None:
        try:
            answers[repository] = inspection.inspect_repository(repository).findings
        except InspectionUnknownError as error:
            answers[repository] = error

    with held_launches(inspection.PYCHARM):
        threads = [inspections.start_in_thread(inspect, repository) for repository in repositories]
        wait_for_launches(calls, len(threads), lambda: all(started.is_alive() for started in threads))
    for thread in threads:
        finish(thread)

    assert answers == {repository: [] for repository in repositories}
    assert calls.read_text().split() == ["project"] * 3


def leave_finder_file(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".DS_Store").write_bytes(b"\0\0\0\1Bud1")


def test_a_later_inspection_removes_finished_run_folders_and_keeps_running_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    runs = inspection.INSPECTOR_HOME / "runs"
    finished, running = made_run_folder(runs, "finished"), made_run_folder(runs, "running")
    for folder in (finished, running):
        (folder / "system").mkdir()

    with inspection.locked(running, fcntl.LOCK_SH):
        assert inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})).findings == []

    assert not finished.exists()
    assert (running / "system").is_dir()


def test_an_unknown_run_keeps_its_folder_out_of_the_sweep_and_copies_pycharms_logs_into_the_callers_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    set_reports(tmp_path, [report for report in planted_reports() if report[2] != "ShellCheck"])
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    monkeypatch.chdir(repository)
    evidence = tmp_path / "task-evidence"

    assert inspection.main(["--evidence", str(evidence)]) == inspection.UNKNOWN_EXIT

    kept = only_kept_folder()
    copied = evidence / f"inspect-python-{kept.name}"
    answer = capsys.readouterr().err
    assert f"PyCharm's logs are copied to {copied}." in answer
    assert f"The run's folder stays in {kept} until {inspection.KEPT_RUNS} newer runs are kept." in answer
    assert (copied / "idea.log").read_text() == (kept / "inspection-log" / "idea.log").read_text()
    set_reports(tmp_path, planted_reports())
    assert inspection.inspect_repository(repository).findings == []
    assert run_folders(inspection.INSPECTOR_HOME) == [kept]


def test_a_kept_run_stays_where_it_ran_so_paths_inside_its_copy_still_lead_into_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    monkeypatch.chdir(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert inspection.main(["--keep"]) == 0

    kept = only_kept_folder()
    answer = capsys.readouterr().err
    assert f"planted prose mistakes in {kept}\n" in answer
    assert (kept / "project" / "app.py").read_text() == "x = 1\n"
    assert f"The run's folder stays in {kept} until {inspection.KEPT_RUNS} newer runs are kept." in answer


def kept_runs(runs: Path, count: int) -> list[Path]:
    oldest_first: list[Path] = []
    for age in range(count):
        folder = made_run_folder(runs, f"kept-{age}")
        (folder / inspection.KEPT_MARKER).touch()
        os.utime(folder / inspection.KEPT_MARKER, (1_000_000 + age, 1_000_000 + age))
        oldest_first.append(folder)
    return oldest_first


def test_each_start_keeps_only_the_newest_kept_run_folders_whatever_finder_left_in_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    home = inspection.INSPECTOR_HOME
    oldest_first = kept_runs(home / "runs", inspection.KEPT_RUNS + 2)
    for folder in (home, home / "runs", oldest_first[0]):
        leave_finder_file(folder)

    assert inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})).findings == []

    assert sorted(run_folders(home)) == oldest_first[-inspection.KEPT_RUNS :]


def test_a_run_that_keeps_its_folder_removes_the_oldest_kept_one_as_it_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    oldest_first = kept_runs(inspection.INSPECTOR_HOME / "runs", inspection.KEPT_RUNS)

    inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}), keep=True)

    left = run_folders(inspection.INSPECTOR_HOME)
    assert len(left) == inspection.KEPT_RUNS
    assert oldest_first[0] not in left


def test_a_setup_that_fails_keeps_no_more_than_the_capped_kept_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    oldest_first = kept_runs(inspection.INSPECTOR_HOME / "runs", inspection.KEPT_RUNS)

    def failed_download(_adoption: object, _plugins: Path, _partial: Path) -> None:
        message = "Could not install the PyCharm plugin under test"
        raise InspectionUnknownError(message)

    monkeypatch.setattr(inspection, "install_adopted_plugins", failed_download)
    with pytest.raises(InspectionUnknownError, match="Could not install the PyCharm plugin under test"):
        inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    left = run_folders(inspection.INSPECTOR_HOME)
    assert len(left) == inspection.KEPT_RUNS
    assert oldest_first[0] not in left


def test_a_setup_that_fails_after_the_run_folder_exists_keeps_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    def failed_download(_adoption: object, _plugins: Path, partial: Path) -> None:
        (partial / "half-unpacked").mkdir(parents=True)
        message = "Could not install the PyCharm plugin under test"
        raise InspectionUnknownError(message)

    install = inspection.install_adopted_plugins
    monkeypatch.setattr(inspection, "install_adopted_plugins", failed_download)
    with pytest.raises(InspectionUnknownError, match="Could not install the PyCharm plugin under test"):
        inspection.inspect_repository(repository)
    monkeypatch.setattr(inspection, "install_adopted_plugins", install)

    kept = only_kept_folder()
    assert inspection.inspect_repository(repository).findings == []
    assert (kept / "plugins" / "half-unpacked").is_dir()


def test_an_unknown_run_whose_folder_a_process_still_holds_is_kept_rather_than_swept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    holding: list[int] = []

    def left_running(_command: list[str | Path], run: Run, _settings: dict[str, str]) -> subprocess.CompletedProcess[str]:
        holding.append(os.open(run.folder, os.O_RDONLY))
        fcntl.flock(holding[0], fcntl.LOCK_SH)
        message = "PyCharm under test stopped"
        raise InspectionUnknownError(message)

    launch = inspection.run_pycharm
    monkeypatch.setattr(inspection, "run_pycharm", left_running)
    with pytest.raises(InspectionUnknownError, match="PyCharm under test stopped"):
        inspection.inspect_repository(repository)
    os.close(holding[0])
    monkeypatch.setattr(inspection, "run_pycharm", launch)

    kept = only_kept_folder()
    assert inspection.inspect_repository(repository).findings == []
    assert run_folders(inspection.INSPECTOR_HOME) == [kept]


@pytest.mark.parametrize("linked", ["runs", "home's parent"])
def test_a_link_on_the_homes_path_answers_unknown_naming_it_and_removes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    elsewhere = made_run_folder(tmp_path / "elsewhere", "finished-looking")
    if linked == "runs":
        link = inspection.INSPECTOR_HOME / "runs"
        link.symlink_to(elsewhere.parent, target_is_directory=True)
    else:
        link = tmp_path / "linked-parent"
        link.symlink_to(tmp_path, target_is_directory=True)
        (tmp_path / "inspector-home" / "runs").mkdir()
        elsewhere = made_run_folder(tmp_path / "inspector-home" / "runs", "finished-looking")
        monkeypatch.setattr(inspection, "INSPECTOR_HOME", link / "inspector-home")

    with pytest.raises(InspectionUnknownError, match=re.escape(f"{link}, on the path of the inspection home")):
        inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))
    assert elsewhere.is_dir()


def test_folders_from_before_the_mark_are_named_and_left_by_every_sweep_without_refusing_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    runs = inspection.INSPECTOR_HOME / "runs"
    before_the_mark = runs / "tmp-from-an-older-version"
    (before_the_mark / "project").mkdir(parents=True)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    lint = inspection.ruff_findings

    def unmarked_folder_appears_during_the_run(run: Run, settings: Path, checked: list[str]) -> list[Finding]:
        (runs / "appeared-during-the-run").mkdir()
        return lint(run, settings, checked)

    monkeypatch.setattr(inspection, "ruff_findings", unmarked_folder_appears_during_the_run)

    assert inspection.inspect_repository(repository).findings == []

    said = [line for line in capsys.readouterr().err.splitlines() if "carry no inspector mark" in line]
    assert [line.split(" in ")[0] for line in said] == [
        "inspect-python: Leaving tmp-from-an-older-version",
        "inspect-python: Leaving appeared-during-the-run, tmp-from-an-older-version",
    ]
    assert (before_the_mark / "project").is_dir()
    assert (runs / "appeared-during-the-run").is_dir()


def mount_another_device_at(mounted: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mounted_inode = mounted.stat().st_ino

    def on_another_device(found: os.stat_result) -> os.stat_result:
        if found.st_ino != mounted_inode:
            return found
        fields = list(found)
        fields[2] += 1
        return os.stat_result(fields)

    real_fstat, real_lstat = os.fstat, os.lstat

    def fstat(descriptor: int) -> os.stat_result:
        return on_another_device(real_fstat(descriptor))

    def lstat(path: str | Path, *, dir_fd: int | None = None) -> os.stat_result:
        return on_another_device(real_lstat(path, dir_fd=dir_fd))

    monkeypatch.setattr(inspection.os, "fstat", fstat)
    monkeypatch.setattr(inspection.os, "lstat", lstat)


def test_a_run_folder_whose_leftover_cannot_be_removed_keeps_its_mark_and_is_named_by_every_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    finished = made_run_folder(inspection.INSPECTOR_HOME / "runs", "finished")
    (finished / inspection.KEPT_MARKER).touch()
    mounted = finished / "mounted"
    (mounted / "data").mkdir(parents=True)
    mount_another_device_at(mounted, monkeypatch)
    oldest_first = kept_runs(inspection.INSPECTOR_HOME / "runs", inspection.KEPT_RUNS)
    os.utime(finished / inspection.KEPT_MARKER, (1, 1))

    for _ in range(2):
        inspection.sweep_before_a_run()
        assert f"{mounted}: another file system is mounted there" in capsys.readouterr().err

    assert (mounted / "data").is_dir()
    assert (finished / inspection.MADE_MARKER).is_file()
    assert (finished / inspection.KEPT_MARKER).is_file()
    assert sorted(run_folders(inspection.INSPECTOR_HOME)) == sorted([finished, *oldest_first])


def test_a_sweep_never_acts_on_another_file_system_mounted_at_a_run_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    mounted = made_run_folder(inspection.INSPECTOR_HOME / "runs", "finished")
    (mounted / "data").mkdir()
    mount_another_device_at(mounted, monkeypatch)

    inspection.sweep_before_a_run()

    assert sorted(path.name for path in mounted.iterdir()) == [inspection.MADE_MARKER, "data"]
    assert f"{mounted}: another file system is mounted there" in capsys.readouterr().err


def test_another_file_system_mounted_at_runs_answers_unknown_and_nothing_on_it_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    runs = inspection.INSPECTOR_HOME / "runs"
    finished = made_run_folder(runs, "finished")
    mount_another_device_at(runs, monkeypatch)

    with pytest.raises(InspectionUnknownError, match=re.escape(f"{runs} is another file system mounted in the inspection home")):
        inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))
    assert finished.is_dir()


def test_a_build_with_another_file_system_mounted_inside_it_stays_in_place_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    previous = copy_build(inspection.INSPECTOR_HOME / "ides", "1.0")
    mounted = previous / "Contents" / "mounted"
    (mounted / "data").mkdir(parents=True)
    mount_another_device_at(mounted, monkeypatch)

    inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert (mounted / "data").is_dir()
    assert run_folders(inspection.INSPECTOR_HOME) == []
    assert f"Leaving PyCharm build 1.0 in place: another file system is mounted at {mounted}." in capsys.readouterr().err


def test_a_folder_put_in_place_of_a_swept_one_after_the_listing_is_left_unless_it_carries_the_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    runs = inspection.INSPECTOR_HOME / "runs"
    finished = made_run_folder(runs, "finished")
    remove = inspection.remove_unless_in_use

    def swapped_before_removal(descriptor: int, listed: RunFolder, images_until: float) -> Removal:
        finished.rename(tmp_path / "moved-aside")
        (finished / "someone-elses").mkdir(parents=True)
        return remove(descriptor, listed, images_until)

    monkeypatch.setattr(inspection, "remove_unless_in_use", swapped_before_removal)
    inspection.sweep_before_a_run()

    assert (finished / "someone-elses").is_dir()
    assert f"{finished}: it no longer carries the inspector's mark" in capsys.readouterr().err


def test_removal_never_loosens_the_runs_folder_and_names_what_it_could_not_remove_keeping_its_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    runs = inspection.INSPECTOR_HOME / "runs"
    finished = made_run_folder(runs, "finished")
    read_only = 0o555
    runs.chmod(read_only)
    try:
        inspection.sweep_before_a_run()
        mode = stat.S_IMODE(runs.stat().st_mode)
    finally:
        runs.chmod(0o755)

    assert mode == read_only
    assert (finished / inspection.MADE_MARKER).is_file()
    assert f"Could not remove the inspection folder {finished}" in capsys.readouterr().err
    inspection.sweep_before_a_run()
    assert not finished.exists()


def test_a_folder_that_fails_to_be_removed_is_named_and_the_sweep_goes_on_to_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    runs = inspection.INSPECTOR_HOME / "runs"
    stuck, finished = made_run_folder(runs, "stuck"), made_run_folder(runs, "finished")
    (stuck / "sealed" / "data").mkdir(parents=True)
    (stuck / "sealed").chmod(0o555)

    def refused(_descriptor: int, _mode: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(inspection.os, "fchmod", refused)
    try:
        inspection.sweep_before_a_run()
    finally:
        (stuck / "sealed").chmod(0o755)

    assert not finished.exists()
    assert (stuck / inspection.MADE_MARKER).is_file()
    assert f"Could not remove the inspection folder {stuck}" in capsys.readouterr().err


def test_a_lock_error_other_than_in_use_leaves_only_that_folder_and_the_sweep_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    runs = inspection.INSPECTOR_HOME / "runs"
    unlockable, finished = made_run_folder(runs, "unlockable"), made_run_folder(runs, "finished")
    lock = fcntl.flock

    def no_locks_there(descriptor: int, operation: int) -> None:
        if os.fstat(descriptor).st_ino == unlockable.stat().st_ino:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        lock(descriptor, operation)

    monkeypatch.setattr(inspection.fcntl, "flock", no_locks_there)
    inspection.sweep_before_a_run()

    assert not finished.exists()
    assert (unlockable / inspection.MADE_MARKER).is_file()
    assert f"Could not lock the inspection folder {unlockable} to remove it" in capsys.readouterr().err


def test_folders_that_cannot_be_removed_are_totalled_by_every_sweep_so_they_never_grow_unseen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    runs = inspection.INSPECTOR_HOME / "runs"
    stuck = [made_run_folder(runs, name) for name in ("stuck-1", "stuck-2")]
    for folder in stuck:
        (folder / "sealed").mkdir()
        (folder / "sealed" / "data").write_bytes(bytes(2 * 1024 * 1024))
        (folder / "sealed").chmod(0o555)

    def refused(_descriptor: int, _mode: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(inspection.os, "fchmod", refused)
    try:
        inspection.sweep_before_a_run()
        first = capsys.readouterr().err
        inspection.sweep_before_a_run()
        second = capsys.readouterr().err
    finally:
        for folder in stuck:
            (folder / "sealed").chmod(0o755)

    total = f"2 inspection folders in {runs} could not be removed, holding 4 MB in all."
    assert total in first
    assert total in second


def test_each_earlier_build_is_retired_on_its_own_whatever_happens_to_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    ides = inspection.INSPECTOR_HOME / "ides"
    (inspection.INSPECTOR_HOME / "runs").mkdir()
    unreadable, in_use, unused = (copy_build(ides, build) for build in ("1.0", "1.1", "1.2"))
    unreadable.parent.chmod(0o300)
    try:
        with inspection.locked(in_use.parent, fcntl.LOCK_SH):
            inspection.retire_unused_builds()
    finally:
        unreadable.parent.chmod(0o755)

    said = capsys.readouterr().err
    assert not unused.exists()
    assert (in_use / "Contents" / "bin" / "inspect.sh").is_file()
    assert (unreadable / "Contents" / "bin" / "inspect.sh").is_file()
    assert "Keeping PyCharm build 1.1 while another inspection uses it." in said
    assert "Could not remove PyCharm build 1.0" in said


def test_a_run_kept_after_the_sweep_listed_it_is_left_for_its_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    finishing = made_run_folder(inspection.INSPECTOR_HOME / "runs", "finishing")
    remove = inspection.remove_unless_in_use

    def kept_before_the_lock(runs: int, listed: RunFolder, images_until: float) -> Removal:
        (finishing / inspection.KEPT_MARKER).touch()
        return remove(runs, listed, images_until)

    monkeypatch.setattr(inspection, "remove_unless_in_use", kept_before_the_lock)
    inspection.sweep_before_a_run()

    assert (finishing / inspection.KEPT_MARKER).is_file()


def test_logs_are_never_copied_through_a_link_at_their_root(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "secret.txt").write_text("not a log\n")
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "inspection-log").symlink_to(elsewhere, target_is_directory=True)

    said = inspection.logs_copied_to(tmp_path / "run", tmp_path / "evidence")

    assert said == f"Did not copy PyCharm's logs: {tmp_path / 'run' / 'inspection-log'} is a link, and the copy never follows one."
    assert not (tmp_path / "evidence").exists()


def test_logs_reach_the_callers_evidence_as_links_never_through_one_and_never_merged(tmp_path: Path) -> None:
    run = tmp_path / "run"
    (run / "inspection-log").mkdir(parents=True)
    (run / "inspection-log" / "idea.log").write_text("logged\n")
    secret = tmp_path / "secret.txt"
    secret.write_text("not a log\n")
    (run / "inspection-log" / "leads-out").symlink_to(secret)
    evidence = tmp_path / "evidence"
    target = tmp_path / "linked-target"
    target.mkdir()
    (evidence / "inspect-python-linked").parent.mkdir()
    (evidence / "inspect-python-linked").symlink_to(target, target_is_directory=True)
    (evidence / "inspect-python-merged").mkdir()
    (evidence / "inspect-python-merged" / "earlier.log").write_text("earlier\n")

    copied = inspection.logs_copied_to(run, evidence)
    linked = inspection.logs_copied_to(run.rename(tmp_path / "linked"), evidence)
    merged = inspection.logs_copied_to((tmp_path / "linked").rename(tmp_path / "merged"), evidence)

    assert copied == f"PyCharm's logs are copied to {evidence / 'inspect-python-run'}."
    assert (evidence / "inspect-python-run" / "leads-out").is_symlink()
    assert (evidence / "inspect-python-run" / "leads-out").resolve() == secret.resolve()
    assert "already exists and is not an empty folder" in linked
    assert "already exists and is not an empty folder" in merged
    assert list(target.iterdir()) == []
    assert sorted(path.name for path in (evidence / "inspect-python-merged").iterdir()) == ["earlier.log"]


def test_a_retirement_interrupted_after_its_move_is_swept_by_the_next_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    previous = copy_build(inspection.INSPECTOR_HOME / "ides", "1.0")
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    remove = inspection.remove_unless_in_use

    def interrupted_after_the_move(runs: int, listed: RunFolder, images_until: float) -> Removal:
        return Removal.LEFT if listed.name.startswith("retired.") else remove(runs, listed, images_until)

    monkeypatch.setattr(inspection, "remove_unless_in_use", interrupted_after_the_move)
    inspection.inspect_repository(repository)
    interrupted = [folder for folder in run_folders(inspection.INSPECTOR_HOME) if folder.name.startswith("retired.")]
    monkeypatch.setattr(inspection, "remove_unless_in_use", remove)
    inspection.inspect_repository(repository)

    assert len(interrupted) == 1
    assert not previous.exists()
    assert run_folders(inspection.INSPECTOR_HOME) == []


def test_a_retired_builds_folder_goes_even_when_finder_left_a_ds_store_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    previous = copy_build(inspection.INSPECTOR_HOME / "ides", "1.0")
    leave_finder_file(previous.parent)

    inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert not previous.parent.exists()


def test_a_run_whose_environment_has_a_read_only_folder_still_leaves_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    sealed = repository / ".venv" / "share" / "sealed"
    sealed.mkdir(parents=True)
    (sealed / "data").write_text("x")
    sealed.chmod(0o555)
    try:
        assert inspection.inspect_repository(repository).findings == []
    finally:
        sealed.chmod(0o755)

    assert run_folders(inspection.INSPECTOR_HOME) == []


@pytest.mark.skipif(sys.platform != "darwin", reason="clonefile is macOS's")
def test_the_project_and_its_environment_are_cloned_when_they_share_the_inspection_homes_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    (repository / ".venv" / "lib" / "installed.py").write_text("y = 2\n")
    clone = inspection.clonefile
    cloned: list[tuple[str, bool]] = []

    def recorded_clone(source: str | Path, destination: str | Path) -> bool:
        cloned.append((Path(destination).name, done := clone(source, destination)))
        return done

    monkeypatch.setattr(inspection, "clonefile", recorded_clone)

    assert inspection.inspect_repository(repository).findings == []

    assert {"app.py", "installed.py", "pyvenv.cfg"} <= {name for name, _ in cloned}
    assert all(done for _, done in cloned)


def test_a_file_that_cannot_be_cloned_is_copied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(_source: str | Path, _destination: str | Path) -> bool:
        return False

    monkeypatch.setattr(inspection, "clonefile", refused)
    (tmp_path / "source.py").write_text("x = 1\n")

    inspection.clone_or_copy(tmp_path / "source.py", tmp_path / "copy.py")

    assert (tmp_path / "copy.py").read_text() == "x = 1\n"


def test_retiring_cached_builds_preserves_unrelated_files_and_linked_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    ides = inspection.INSPECTOR_HOME / "ides"
    previous = copy_build(ides, "1.0")
    sibling = previous.parent / "keep.txt"
    sibling.touch()
    mismatch = copy_build(ides, "1.1")
    write_build(mismatch, "20.0")
    outside = copy_build(tmp_path / "elsewhere", "1.2")
    (ides / "1.2").symlink_to(outside.parent, target_is_directory=True)
    foreign = copy_build(tmp_path / "elsewhere", "1.3")
    (ides / "1.3").mkdir()
    (ides / "1.3" / "PyCharm.app").symlink_to(foreign, target_is_directory=True)

    inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert not previous.exists()
    assert sibling.is_file()
    assert mismatch.is_dir()
    assert (ides / "1.2" / "PyCharm.app").is_dir()
    assert (ides / "1.3" / "PyCharm.app").is_dir()


def test_an_explicit_application_leaves_cached_builds_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    previous = copy_build(inspection.INSPECTOR_HOME / "ides", "1.0")

    inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert previous.is_dir()


def test_a_linked_ide_cache_does_not_retire_an_external_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch, pinned=True)
    ides = inspection.INSPECTOR_HOME / "ides"
    external = ides.rename(tmp_path / "elsewhere")
    ides.symlink_to(external, target_is_directory=True)

    previous = copy_build(external, "1.0")
    inspection.inspect_repository(make_repository(tmp_path / "repo", {"app.py": "x = 1\n"}))

    assert previous.is_dir()


ODOO_ADDON = {"addon/__init__.py": "", "addon/__manifest__.py": '{"name": "addon", "depends": ["base"]}\n'}


def skip_analysis(home: Path, files: list[str]) -> None:
    (home / "unanalysed.json").write_text(json.dumps(files))


def write_files(folder: Path, files: dict[str, str]) -> list[str]:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    return sorted(files)


def test_git_reports_binary_content_and_files_the_copied_gitattributes_marks_binary_or_without_diff(tmp_path: Path) -> None:
    files = write_files(
        tmp_path,
        {
            "app.py": "x = 1\n",
            "empty.py": "",
            "static/lib/lib.min.js": "var a=1;\n",
            "static/lib/package-lock.json": "{}\n",
            "data.dat": "text\n",
            ".gitattributes": "*.min.js -diff\npackage-lock.json -diff\n*.dat binary\n",
        },
    )
    (tmp_path / "static" / "icon.png").write_bytes(b"\x89PNG\x00\x01")

    assert inspection.binary_files(tmp_path, [*files, "static/icon.png"]) == {
        "static/icon.png",
        "static/lib/lib.min.js",
        "static/lib/package-lock.json",
        "data.dat",
    }


def test_personal_and_system_git_attributes_cannot_exempt_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, personal = tmp_path / "project", tmp_path / "personal"
    files = write_files(project, {"lib.min.js": "var a=1;\n", "package-lock.json": "{}\n"})
    write_files(personal, {"attributes": "*.min.js -diff\npackage-lock.json -diff\n", "git/attributes": "* -diff\n"})
    (personal / "config").write_text(f"[core]\n\tattributesFile = {personal / 'attributes'}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(personal / "config"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(personal))
    monkeypatch.setenv("HOME", str(personal))

    assert inspection.binary_files(project, files) == set()


def test_a_repository_rule_cannot_exempt_a_planted_file(tmp_path: Path) -> None:
    write_files(tmp_path, {".gitattributes": "*.txt -diff\n", "notes.txt": "text\n", f"{PLANTED_FOLDER}/plain-text.txt": "text\n"})

    assert inspection.binary_files(tmp_path, [".gitattributes", "notes.txt"]) == {"notes.txt"}


def test_attributes_in_the_checkouts_git_folder_cannot_exempt_a_skipped_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n", "lib.min.js": "var a=1;\n"})
    (repository / ".git" / "info").mkdir(exist_ok=True)
    (repository / ".git" / "info" / "attributes").write_text("*.min.js -diff\n")
    assert (
        inspection.run_quietly(
            ["git", "config", "core.attributesFile", str(repository / ".git" / "info" / "attributes")], repository
        ).returncode
        == 0
    )
    skip_analysis(tmp_path, ["lib.min.js"])

    with pytest.raises(InspectionUnknownError, match=r"lib\.min\.js"):
        inspection.inspect_repository(repository)


def test_an_exemption_removed_from_the_checkout_during_startup_no_longer_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(
        tmp_path / "repo", {"app.py": "x = 1\n", "lib.min.js": "var a=1;\n", ".gitattributes": "*.min.js -diff\n"}
    )
    skip_analysis(tmp_path, ["lib.min.js"])
    install_plugins = inspection.install_adopted_plugins

    def remove_exemption_then_install_plugins(adoption: inspection.Adoption, plugins: Path, partial: Path) -> None:
        (repository / ".gitattributes").write_text("")
        install_plugins(adoption, plugins, partial)

    monkeypatch.setattr(inspection, "install_adopted_plugins", remove_exemption_then_install_plugins)

    with pytest.raises(InspectionUnknownError, match=r"lib\.min\.js"):
        inspection.inspect_repository(repository)


def test_files_git_treats_as_binary_need_not_be_analysed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(
        tmp_path / "repo", {"app.py": "x = 1\n", "lib.min.js": "var a=1;\n", ".gitattributes": "*.min.js -diff\n"}
    )
    (repository / "icon.png").write_bytes(b"\x89PNG\x00\x01")
    skip_analysis(tmp_path, ["icon.png", "lib.min.js"])

    assert inspection.inspect_repository(repository).findings == []


def test_an_unanalysed_text_file_the_repository_does_not_mark_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n", "lib.min.js": "var a=1;\n"})
    skip_analysis(tmp_path, ["lib.min.js"])

    with pytest.raises(InspectionUnknownError, match=r"lib\.min\.js.*\.gitattributes"):
        inspection.inspect_repository(repository)


def test_an_unanalysed_planted_text_file_answers_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    skip_analysis(tmp_path, [f"{PLANTED_FOLDER}/plain-text.txt"])

    with pytest.raises(InspectionUnknownError, match=r"plain-text\.txt"):
        inspection.inspect_repository(repository)


def require_setup_in(log: str) -> None:
    require_setup_finished_before_analysis(log, FIXTURE_INTERPRETER)


def test_a_launch_whose_setup_all_finished_before_scope_scanning_is_admitted() -> None:
    require_setup_in(SETUP_FINISHED.read_text())


def with_traces(log: str) -> list[str]:
    records: list[str] = []
    for line in log.splitlines(keepends=True):
        if inspection.LOG_RECORD.match(line) or not records:
            records.append(line)
        else:
            records[-1] += line
    return records


def without_records(log: str, marker: str) -> str:
    return "".join(line for line in log.splitlines(keepends=True) if marker not in line)


def after_record(log: str, marker: str, added: str) -> str:
    lines = log.splitlines(keepends=True)
    index = next(number for number, line in enumerate(lines) if marker in line)
    return "".join([*lines[: index + 1], added, *lines[index + 1 :]])


@pytest.mark.parametrize(
    "marker",
    [
        "Level DEBUG is set for the following category: #",
        "PythonSdkUpdater$Trigger - Starting",
        "PythonSdkUpdater$Trigger - Finishing",
        "PythonSdkUpdater$Trigger",
        "STDOUT - Done.",
        "IDE SHUTDOWN",
    ],
)
def test_a_launch_log_that_cannot_show_the_order_is_unknown(marker: str) -> None:
    with pytest.raises(InspectionUnknownError):
        require_setup_in(without_records(SETUP_FINISHED.read_text(), marker))


def test_a_backward_clock_correction_before_analysis_ends_cannot_hide_the_recorded_overlap() -> None:
    corrected = REFRESH_DURING_ANALYSIS.read_text().replace("[  18976]", "[   6976]")
    assert "[   6976]   INFO - STDOUT - Done." in corrected
    with pytest.raises(InspectionUnknownError, match="while the analysis ran"):
        require_setup_in(corrected)


def test_a_refresh_starting_after_analysis_that_never_finishes_is_unknown() -> None:
    late_refresh = (
        "2026-12-01 14:04:20,000 [  15090]   FINE - #c.j.p.s.PythonSdkUpdater$Trigger - "
        "Starting SDK refresh for '/inspection-home/project/.venv' triggered by Unknown trigger:\n"
    )
    with pytest.raises(InspectionUnknownError, match="never finishes"):
        require_setup_in(after_record(SETUP_FINISHED.read_text(), "STDOUT - Done.", late_refresh))


def test_a_launch_whose_only_refreshes_finish_after_analysis_cannot_show_the_packages_were_read_first() -> None:
    records = with_traces(SETUP_FINISHED.read_text())
    refreshes = [record for record in records if "SDK refresh for" in record]
    rest = [record for record in records if record not in refreshes]
    done = next(index for index, record in enumerate(rest) if "STDOUT - Done." in record)
    late = inspection.log_records("".join(rest[: done + 1] + refreshes + rest[done + 1 :]))
    started, _ = inspection.analysis_lines(late)
    assert "refreshPaths" in "".join(refreshes)
    with pytest.raises(InspectionUnknownError, match="no installed-package list"):
        inspection.require_packages_read_before(inspection.sdk_refreshes(late), started, FIXTURE_INTERPRETER)


def test_the_saved_launch_whose_package_read_failed_is_unknown_although_its_refreshes_finished_first() -> None:
    with pytest.raises(InspectionUnknownError, match="no installed-package list"):
        require_setup_in(PACKAGE_READ_FAILED.read_text())


def test_a_package_list_read_for_another_interpreter_does_not_admit_the_launch() -> None:
    records = inspection.log_records(SETUP_FINISHED.read_text())
    started, _ = inspection.analysis_lines(records)
    with pytest.raises(InspectionUnknownError, match="no installed-package list"):
        inspection.require_packages_read_before(inspection.sdk_refreshes(records), started, "/inspection-home/elsewhere/.venv")


def test_the_saved_launch_that_rebuilt_a_module_is_unknown_although_every_refresh_finished_first() -> None:
    with pytest.raises(InspectionUnknownError, match="rebuilt 1 module"):
        require_setup_in(MODULE_REBUILT.read_text())


def test_a_launch_that_never_applied_the_module_settings_is_unknown() -> None:
    with pytest.raises(InspectionUnknownError, match="module settings applied"):
        require_setup_in(without_records(SETUP_FINISHED.read_text(), "Changes were successfully applied"))


def test_the_inspection_reads_its_own_launch_log_and_answers_unknown_on_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    shutil.copy(REFRESH_DURING_ANALYSIS, tmp_path / "launch.log")
    monkeypatch.chdir(make_repository(tmp_path / "repository", {"module.py": "x = 1\n"}))
    assert "while the analysis ran" in answer_unknown(capsys)


def test_the_recorded_startup_refresh_that_began_after_the_wait_ended_is_a_late_start() -> None:
    with pytest.raises(LateStartupRefreshError, match="starting at line 27, after the analysis started at line 26"):
        require_setup_in(LATE_STARTUP_REFRESH.read_text())


def test_a_startup_refresh_that_began_before_the_analysis_and_overlapped_it_is_not_a_late_start() -> None:
    with pytest.raises(InspectionUnknownError, match="while the analysis ran") as raised:
        require_setup_in(REFRESH_DURING_ANALYSIS.read_text())
    assert not isinstance(raised.value, LateStartupRefreshError)


def test_a_late_refresh_after_an_earlier_one_is_not_a_late_start() -> None:
    late_refresh = (
        "2026-12-01 14:04:20,000 [  15090]   FINE - #c.j.p.s.PythonSdkUpdater$Trigger - "
        "Starting SDK refresh for '/inspection-home/project/.venv' triggered by STARTUP_ACTIVITY\n"
    )
    with pytest.raises(InspectionUnknownError) as raised:
        require_setup_in(after_record(SETUP_FINISHED.read_text(), "STDOUT - Scanning scope", late_refresh))
    assert not isinstance(raised.value, LateStartupRefreshError)


def test_a_first_refresh_after_scanning_for_another_interpreter_is_not_a_late_start() -> None:
    elsewhere = LATE_STARTUP_REFRESH.read_text().replace(FIXTURE_INTERPRETER, "/inspection-home/elsewhere/.venv")
    with pytest.raises(InspectionUnknownError) as raised:
        require_setup_in(elsewhere)
    assert not isinstance(raised.value, LateStartupRefreshError)


def test_a_first_refresh_after_scanning_with_another_trigger_is_not_a_late_start() -> None:
    other_trigger = LATE_STARTUP_REFRESH.read_text().replace("triggered by STARTUP_ACTIVITY", "triggered by Unknown trigger:")
    with pytest.raises(InspectionUnknownError) as raised:
        require_setup_in(other_trigger)
    assert not isinstance(raised.value, LateStartupRefreshError)


def queue_launch_logs(home: Path, *logs: Path) -> None:
    for number, log in enumerate(logs):
        shutil.copy(log, home / f"queued-launch-{number}.log")


def launched_projects(calls: Path) -> list[tuple[Path, str]]:
    lines = Path(f"{calls}-projects").read_text().splitlines()
    return [(Path(project), reuse) for project, reuse in (line.rsplit(" ", 1) for line in lines)]


def test_a_late_startup_refresh_relaunches_once_in_a_new_copy_and_answers_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    queue_launch_logs(tmp_path, LATE_STARTUP_REFRESH, SETUP_FINISHED)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    assert inspection.inspect_repository(repository).findings == []

    [(first, first_reuse), (second, second_reuse)] = launched_projects(calls)
    assert (first_reuse, second_reuse) == ("new", "new")
    assert first.parent != second.parent
    assert (first.parent / inspection.KEPT_MARKER).is_file()
    assert "triggered by STARTUP_ACTIVITY" in (first.parent / "inspection-log" / "idea.log").read_text()
    assert "relaunching PyCharm once, in a new run folder with a new copy of the project" in capsys.readouterr().err


def kept_log(project: Path) -> Path:
    assert (project.parent / inspection.KEPT_MARKER).is_file()
    return project.parent / "inspection-log" / "idea.log"


def test_a_relaunch_that_answers_keeps_both_logs_and_copies_both_to_evidence_without_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    queue_launch_logs(tmp_path, LATE_STARTUP_REFRESH, SETUP_FINISHED)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    evidence = tmp_path / "evidence"
    evidence.mkdir()

    assert inspection.inspect_repository(repository, evidence=evidence).findings == []

    [(first, _), (relaunched, _)] = launched_projects(calls)
    for project in (first, relaunched):
        copied = evidence / f"inspect-python-{project.parent.name}" / "idea.log"
        assert copied.read_text() == kept_log(project).read_text()


def test_a_relaunch_reports_the_blocking_finding_it_answers_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    queue_launch_logs(tmp_path, LATE_STARTUP_REFRESH, SETUP_FINISHED)
    set_reports(tmp_path, [*planted_reports(), ("app.py", 1, "PyTypeChecker", None)])
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    assert inspection.inspect_repository(repository).findings == [Finding("app.py", 1, 1, "PyTypeChecker", "PyTypeChecker")]


def test_a_relaunch_unknown_from_missing_coverage_names_both_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    queue_launch_logs(tmp_path, LATE_STARTUP_REFRESH, SETUP_FINISHED)
    skip_analysis(tmp_path, [f"{PLANTED_FOLDER}/plain-text.txt"])
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    with pytest.raises(InspectionUnknownError, match="without analyzing") as raised:
        inspection.inspect_repository(repository)

    [(first, _), (relaunched, _)] = launched_projects(calls)
    for project in (first, relaunched):
        assert str(kept_log(project)) in str(raised.value)


@pytest.mark.parametrize("relaunch_log", [LATE_STARTUP_REFRESH, REFRESH_DURING_ANALYSIS])
def test_a_relaunch_that_is_unknown_answers_unknown_naming_both_logs_and_never_launches_a_third_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relaunch_log: Path
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    queue_launch_logs(tmp_path, LATE_STARTUP_REFRESH, relaunch_log)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    with pytest.raises(InspectionUnknownError) as raised:
        inspection.inspect_repository(repository)

    assert not isinstance(raised.value, LateStartupRefreshError)
    [(first, _), (relaunched, _)] = launched_projects(calls)
    for project in (first, relaunched):
        assert str(project.parent / "inspection-log" / "idea.log") in str(raised.value)


def test_a_relaunch_names_its_own_run_folder_as_the_one_that_answered_never_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    queue_launch_logs(tmp_path, LATE_STARTUP_REFRESH, SETUP_FINISHED)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    inspection.inspect_repository(repository)

    [(first, _), (relaunched, _)] = launched_projects(calls)
    answered = [line for line in capsys.readouterr().err.splitlines() if "answered from the run in" in line]
    assert answered == [f"inspect-python: answered from the run in {relaunched.parent}"]
    assert first.parent != relaunched.parent


def test_a_relaunch_whose_setup_fails_names_the_run_folder_it_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    queue_launch_logs(tmp_path, LATE_STARTUP_REFRESH)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    install = inspection.install_adopted_plugins
    installed: list[Path] = []

    def failed_second_install(adoption: inspection.Adoption, plugins: Path, partial: Path) -> None:
        if installed:
            message = "Could not install the PyCharm plugin under test"
            raise InspectionUnknownError(message)
        installed.append(partial)
        install(adoption, plugins, partial)

    monkeypatch.setattr(inspection, "install_adopted_plugins", failed_second_install)
    with pytest.raises(InspectionUnknownError, match="Could not install") as raised:
        inspection.inspect_repository(repository)

    [(first, _)] = launched_projects(calls)
    [relaunch_folder] = [folder for folder in run_folders(inspection.INSPECTOR_HOME) if folder != first.parent]
    assert "made no run folder" not in str(raised.value)
    assert f"The relaunch's run folder {relaunch_folder} holds no PyCharm log" in str(raised.value)
    assert str(first.parent / "inspection-log" / "idea.log") in str(raised.value)


def test_an_overlap_that_is_not_a_late_start_answers_unknown_without_a_relaunch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    queue_launch_logs(tmp_path, REFRESH_DURING_ANALYSIS, SETUP_FINISHED)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    with pytest.raises(InspectionUnknownError, match="while the analysis ran"):
        inspection.inspect_repository(repository)

    assert len(launched_projects(calls)) == 1


def test_a_rotated_launch_log_is_unknown(tmp_path: Path) -> None:
    shutil.copy(SETUP_FINISHED, tmp_path / "idea.log")
    (tmp_path / "idea.1.log").write_text("")
    with pytest.raises(InspectionUnknownError, match="rotated"):
        inspection.read_inspection_log(tmp_path)


REPOSITORY_SOURCE = "def finish() -> int:\n    raise RuntimeError\n    return 0\n"
REPOSITORY_REPORT = ("app.py", 3, "PyUnreachableCodeInspection", None)
REPOSITORY_FINDING = Finding("app.py", 3, 1, "PyUnreachableCodeInspection", "PyUnreachableCodeInspection")


def test_a_repository_without_an_odoo_addon_gets_its_findings_without_odoo_ide_or_its_proofs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    set_reports(tmp_path, [*planted_reports(), REPOSITORY_REPORT])
    repository = make_repository(tmp_path / "repo", {"app.py": REPOSITORY_SOURCE})

    assert inspection.inspect_repository(repository).findings == [REPOSITORY_FINDING]
    assert f"with {len(PROOFS)} planted mistakes" in capsys.readouterr().err


def test_an_odoo_repository_whose_proofs_are_caught_gets_its_findings_without_the_names_odoo_ide_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    template = "addon/static/src/rows.xml"
    generated = (template, 3, "JSUnusedLocalSymbols", None, "Unused function _odoo_ide_template")
    set_reports(tmp_path, [*planted_reports(ODOO.proofs), *planted_loop_reports(), generated, REPOSITORY_REPORT])
    repository = make_repository(tmp_path / "repo", {"app.py": REPOSITORY_SOURCE, template: LOOPED_TEMPLATE, **ODOO_ADDON})

    assert inspection.inspect_repository(repository).findings == [REPOSITORY_FINDING]
    assert f"with {len(ODOO.proofs)} planted mistakes" in capsys.readouterr().err


def test_an_odoo_repository_whose_odoo_proofs_are_not_caught_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n", **ODOO_ADDON})

    with pytest.raises(InspectionUnknownError, match="Odoo manifest modules"):
        inspection.inspect_repository(repository)


LOOPED_TEMPLATE = """<templates xml:space="preserve">
    <t t-name="shop.Rows">
        <p t-foreach="this.rows" t-as="row" t-key="row.id" t-out="row.name"/>
        <p t-out="[1].some((row_first) => 1)" t-if="[1].map((items, cb) => 1)"/>
        <t t-set="total" t-value="1"/>
    </t>
    <t t-name="shop.ArrowFirst">
        <p t-ref="items => 1"/>
        <p t-foreach="items" t-as="row_first" t-key="1"/>
    </t>
    <t t-name="shop.EscapedArrowFirst">
        <p t-ref="cb =&gt; 1"/>
        <p t-foreach="items" t-as="row" t-key="1"/>
    </t>
    <t t-name="shop.NamedLikeTheSuffixes">
        <p t-foreach="this.values" t-as="value" t-key="value_index"/>
        <p title="📈" t-foreach="this.points" t-as="x_value" t-key="1"/>
    </t>
</templates>
"""


def unused_in_template(line: int, before: str, said: str, file: str = "shop/static/src/rows.xml") -> Finding:
    text = LOOPED_TEMPLATE.splitlines()[line - 1]
    column = len(text[: text.index(before) + len(before)].encode("utf-16-le")) // 2 + 1
    return Finding(file, line, column, "JSUnusedLocalSymbols", f"Unused {said}")


def run_with_looped_template(folder: Path) -> Run:
    run = Run(folder, folder / "plugins", adoption=ODOO)
    template = run.project / "shop" / "static" / "src" / "rows.xml"
    template.parent.mkdir(parents=True)
    template.write_text(LOOPED_TEMPLATE)
    return run


LOOP_FUNCTIONS = [
    unused_in_template(line, before, said)
    for line, before in ((3, 't-foreach="'), (8, 't-ref="'), (12, 't-ref="'))
    for said in ("function _odoo_ide_template", "function _odoo_ide_foreach")
]


def test_names_odoo_ide_writes_into_a_looped_template_are_not_findings(tmp_path: Path) -> None:
    generated = [unused_in_template(3, 't-foreach="', f"parameter {name}") for name in ("items", "cb")]
    generated += [
        unused_in_template(3, 't-as="row', f"parameter row_{name}") for name in ("value", "index", "first", "last", "size")
    ]
    generated.append(unused_in_template(9, 't-as="row_first', "parameter row_first_index"))
    generated.append(unused_in_template(17, 't-as="x_value', "parameter x_value_index"))

    assert inspection.without_names_odoo_ide_wrote([*LOOP_FUNCTIONS, *generated], run_with_looped_template(tmp_path)) == []


@pytest.mark.parametrize(
    "written",
    [
        unused_in_template(4, "[1].some((", "parameter row_first"),
        unused_in_template(4, "[1].map((", "parameter items"),
        unused_in_template(4, "items, ", "parameter cb"),
        unused_in_template(5, 't-set="', "local variable total"),
        unused_in_template(3, 't-as="', "parameter row"),
        unused_in_template(9, 't-as="', "parameter row_first"),
        unused_in_template(8, 't-ref="', "parameter items"),
        unused_in_template(12, 't-ref="', "parameter cb"),
        unused_in_template(16, 't-as="', "parameter value"),
        unused_in_template(17, 't-as="', "parameter x_value"),
        unused_in_template(3, 't-foreach="', "function _odoo_ide_foreach", "shop/data/rows.xml"),
    ],
    ids=lambda written: f"{written.line}:{written.description}",
)
def test_an_unused_name_the_author_wrote_in_a_template_stays_a_finding_even_when_odoo_ide_uses_it_too(
    tmp_path: Path, written: Finding
) -> None:
    run = run_with_looped_template(tmp_path)

    assert inspection.without_names_odoo_ide_wrote([*LOOP_FUNCTIONS, written], run) == [written]


def test_a_script_that_uses_odoo_ides_names_keeps_its_unused_ones(tmp_path: Path) -> None:
    written = unused_in_template(3, 't-foreach="', "function _odoo_ide_foreach", "shop/static/src/rows.js")

    assert inspection.without_names_odoo_ide_wrote([written], run_with_looped_template(tmp_path)) == [written]


@pytest.mark.parametrize("gone", range(len(planted_loop_reports())))
def test_an_odoo_ide_that_stops_reporting_a_name_it_writes_says_to_remove_the_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: int
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    still_reported = planted_loop_reports()
    *_, name = still_reported.pop(gone)
    set_reports(tmp_path, [*planted_reports(ODOO.proofs), *still_reported])
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n", **ODOO_ADDON})

    with pytest.raises(InspectionUnknownError, match=rf"{re.escape(name)}\. Remove the bypass"):
        inspection.inspect_repository(repository)


def test_a_planted_template_mistake_the_bypass_hides_answers_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def hides_every_unused_name(finding: Finding, _reported: set[Finding], _project: Path) -> bool:
        return finding.inspection == "JSUnusedLocalSymbols"

    install_fake_pycharm(tmp_path, monkeypatch)
    set_reports(tmp_path, [*planted_reports(ODOO.proofs), *planted_loop_reports()])
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n", **ODOO_ADDON})
    monkeypatch.setattr(inspection, "is_written_by_odoo_ide", hides_every_unused_name)

    with pytest.raises(InspectionUnknownError, match="Odoo screen template unused names"):
        inspection.inspect_repository(repository)


def renovate_plugin_matches(content: str, patterns: list[str]) -> list[dict[str, str]]:
    found: list[tuple[dict[str, str], str]] = [({}, content)]
    for pattern in (re.compile(pattern.replace("(?<", "(?P<")) for pattern in patterns):
        found = [(groups | match.groupdict(), match[0]) for groups, text in found for match in pattern.finditer(text)]
    return [groups for groups, _ in found]


def test_renovate_reads_the_pinned_pycharm_build() -> None:
    renovate = json.loads((Path(__file__).parents[1] / "renovate.json").read_text())
    manager = next(m for m in renovate["customManagers"] if m["datasourceTemplate"] == "custom.pycharm")
    matches = renovate_plugin_matches((inspection.PACKAGE / "inspection.py").read_text(), manager["matchStrings"])
    assert [match["currentValue"] for match in matches] == [inspection.PYCHARM_BUILD]


def test_renovate_reads_every_plugin_pin_with_the_pinned_build() -> None:
    renovate = json.loads((Path(__file__).parents[1] / "renovate.json").read_text())
    manager = next(m for m in renovate["customManagers"] if m["datasourceTemplate"] == "custom.jetbrains-plugin")
    matches = renovate_plugin_matches((inspection.PACKAGE / "inspection.py").read_text(), manager["matchStrings"])
    pins = {(match["pycharmBuild"], match["depName"], match["currentValue"]) for match in matches}
    assert pins == {(inspection.PYCHARM_BUILD, plugin, version) for plugin, version in ODOO.plugins.items()}


def test_the_plugin_set_for_a_repository_without_odoo_is_the_one_without_odoo_ide() -> None:
    assert "dev.ngocta.pycharm-odoo" not in GENERAL.plugins
    assert inspection.adopted_plugins(GENERAL) != inspection.adopted_plugins(ODOO)
    assert set(ODOO.proofs) - set(GENERAL.proofs) == set(ODOO_PROOFS)


@pytest.mark.parametrize(
    ("files", "odoo"),
    [
        (["addon/__init__.py", "addon/__manifest__.py", "addon/models.py"], True),
        (["__init__.py", "__manifest__.py"], True),
        (["src/manifest.py", "docs/__manifest__.md", "pyproject.toml"], False),
        (["tests/fixtures/__manifest__.py", "tests/__init__.py", "src/tool/__init__.py"], False),
    ],
)
def test_a_repository_is_odoo_only_when_a_manifest_sits_beside_its_package_init(files: list[str], *, odoo: bool) -> None:
    assert inspection.is_odoo_repository(files) is odoo


PREPARATION = """
import json, os, pathlib, subprocess
project = pathlib.Path.cwd()
top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True).stdout.strip()
assert pathlib.Path(top).resolve() == project.resolve(), top
odoo = pathlib.Path(os.environ["XDG_CACHE_HOME"]) / "odoo"
(odoo / "odoo").mkdir(parents=True, exist_ok=True)
(odoo / "odoo" / "__init__.py").write_text("")
names = ("HOME", "TMPDIR", "XDG_CACHE_HOME", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_LINK_MODE", "DOCKER_CONFIG")
idea = project / ".idea"
(idea / "inspectionProfiles").mkdir(parents=True, exist_ok=True)
(idea / "prepared-environment.json").write_text(json.dumps({name: os.environ.get(name) for name in names}))
(idea / "inspectionProfiles" / "Project_Default.xml").write_text("<component name='InspectionProjectProfileManager' />")
(idea / "prepared.iml").write_text(
    '<module type="PYTHON_MODULE" version="4"><component name="NewModuleRootManager">'
    f'<content url="file://$PROJECT_DIR$" /><content url="file://{odoo}" />'
    '<orderEntry type="inheritedJdk" /><orderEntry type="sourceFolder" forTests="false" /></component></module>'
)
(idea / "modules.xml").write_text(
    '<project version="4"><component name="ProjectModuleManager"><modules>'
    '<module fileurl="file://$PROJECT_DIR$/.idea/prepared.iml" filepath="$PROJECT_DIR$/.idea/prepared.iml" />'
    "</modules></component></project>"
)
"""
UNCONFINED_SANDBOX = (
    "#!/bin/sh\n# Stands in for sandbox-exec: drops '-p <profile>' and runs the command unconfined.\nshift 2\nexec \"$@\"\n"
)


def sandbox_applies() -> bool:
    if not inspection.SANDBOX_EXEC.is_file():
        return False
    probe = [inspection.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"]
    return subprocess.run(probe, capture_output=True, check=False).returncode == 0  # noqa: S603 fixed probe


@pytest.fixture
def unconfined_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "sandbox-exec"
    fake.write_text(UNCONFINED_SANDBOX)
    fake.chmod(0o755)
    monkeypatch.setattr(inspection, "SANDBOX_EXEC", fake)
    monkeypatch.setattr(inspection, "process_is_sandboxed", lambda: False)
    monkeypatch.setattr(inspection, "INSPECTOR_HOME", tmp_path / "inspector-home")
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "callers-docker"))
    (tmp_path / "callers-docker").mkdir()
    (tmp_path / "callers-docker" / "config.json").write_text('{"currentContext": "callers"}')


def repository_declaring(tmp_path: Path, prepare: object, extra: dict[str, str] | None = None) -> tuple[Path, list[str]]:
    settings = {"qualityGate": {"inspection": {"ide": "PyCharm", "prepare": prepare}}}
    files = {
        "app.py": "x = 1\n",
        "prepare.py": PREPARATION,
        ".github/github.json": json.dumps(settings),
        ".idea/inspectionProfiles/Tracked.xml": "<component name='InspectionProjectProfileManager' />",
    } | (extra or {})
    return make_repository(tmp_path / "repo", files), sorted(files)


def preparing(*then: str) -> str:
    return " && ".join([f"{shlex.quote(sys.executable)} -I prepare.py", *then])


def prepared_copy(tmp_path: Path, prepare: str, extra: dict[str, str] | None = None) -> tuple[Run, Any]:
    repository, listed = repository_declaring(tmp_path, prepare, extra)
    run = run_in(tmp_path / "run")
    return run, inspection.copy_project(repository, listed, run, [])


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_declared_preparation_runs_through_the_shell_in_a_git_root_copy_and_its_module_names_the_private_interpreter(
    tmp_path: Path,
) -> None:
    run, copied = prepared_copy(tmp_path, preparing("test -d .git"))

    odoo = tmp_path / "inspector-home" / "prepared" / "odoo"
    assert copied.prepared == inspection.Prepared((odoo,))
    module = run.project / ".idea" / "prepared.iml"
    entries = [entry.attrib for entry in parse(module).iterfind("component/orderEntry")]  # noqa: S314 written by the code under test
    assert {"type": "jdk", "jdkName": str(run.project / ".venv"), "jdkType": "Python SDK"} in entries
    assert {"type": "inheritedJdk"} not in entries
    assert inspection.launch_scope(run.project, copied.prepared) == ("-d", str(run.project))
    assert not (run.project / ".git").exists()
    assert sorted(path.name for path in (run.project / ".idea" / "inspectionProfiles").iterdir()) == ["Tracked.xml"]
    environment = json.loads((run.project / ".idea" / "prepared-environment.json").read_text())
    assert environment["HOME"] == str(run.home)
    assert environment["TMPDIR"] == str(run.folder / "preparation-tmp")
    assert environment["XDG_CACHE_HOME"] == str(tmp_path / "inspector-home" / "prepared")
    assert environment["DOCKER_CONFIG"] == str(run.folder / "docker-config")
    assert environment["UV_LINK_MODE"] in {"clone", "copy"}
    assert environment["UV_CACHE_DIR"]
    assert environment["UV_PYTHON_INSTALL_DIR"]


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_preparation_changes_only_a_private_copy_of_the_callers_docker_settings(tmp_path: Path) -> None:
    changing = preparing('echo \'{"currentContext": "changed"}\' > "$DOCKER_CONFIG/config.json"')

    run, _ = prepared_copy(tmp_path, changing)

    assert json.loads((tmp_path / "callers-docker" / "config.json").read_text()) == {"currentContext": "callers"}
    assert json.loads((run.folder / "docker-config" / "config.json").read_text()) == {"currentContext": "changed"}


@pytest.mark.skipif(not sandbox_applies(), reason="macOS sandbox-exec cannot be applied here")
def test_the_sandbox_refuses_a_preparation_write_outside_the_copy_its_home_and_the_shared_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inspection, "INSPECTOR_HOME", tmp_path / "inspector-home")
    outside = tmp_path / "outside"
    outside.mkdir()
    escaping = preparing(f"echo escaped > {shlex.quote(str(outside / 'escaped.txt'))}")

    with pytest.raises(InspectionUnknownError, match=r"exited 1[^$]*(Operation not permitted|not permitted)"):
        prepared_copy(tmp_path, escaping)
    assert not (outside / "escaped.txt").exists()
    assert (tmp_path / "inspector-home" / "prepared" / "odoo" / "odoo" / "__init__.py").is_file()


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_preparation_answers_unknown_before_running_when_this_process_is_already_sandboxed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inspection, "process_is_sandboxed", lambda: True)
    marker = tmp_path / "ran"

    with pytest.raises(InspectionUnknownError, match=r"already runs inside a macOS sandbox.*rebuild launcher, or macOS CI"):
        prepared_copy(tmp_path, preparing(f"touch {shlex.quote(str(marker))}"))
    assert not marker.exists()


@pytest.mark.skipif(not inspection.SANDBOX_EXEC.is_file(), reason="macOS sandbox-exec is missing")
def test_the_sandbox_probe_agrees_with_whether_sandbox_exec_can_apply_a_profile() -> None:
    assert inspection.process_is_sandboxed() is not sandbox_applies()


def test_a_preparation_answers_unknown_where_the_macos_sandbox_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inspection, "SANDBOX_EXEC", tmp_path / "no-sandbox-exec")
    monkeypatch.setattr(inspection, "INSPECTOR_HOME", tmp_path / "inspector-home")

    with pytest.raises(InspectionUnknownError, match=r"only inside macOS"):
        prepared_copy(tmp_path, preparing())


@pytest.mark.usefixtures("unconfined_sandbox")
@pytest.mark.parametrize(
    "settings", [None, {"qualityGate": {"inspection": {"ide": "PyCharm"}}}, {"qualityGate": []}, {"qualityGate": "x"}]
)
def test_a_repository_that_declares_no_preparation_is_copied_and_launched_as_before(
    tmp_path: Path, settings: dict[str, object] | None
) -> None:
    unreadable_modules = {".idea/modules.xml": "<project"}
    files = {"app.py": "x = 1\n"} | unreadable_modules | ({} if settings is None else {".github/github.json": json.dumps(settings)})
    repository = make_repository(tmp_path / "repo", files)
    run = run_in(tmp_path / "run")

    copied = inspection.copy_project(repository, sorted(files), run, [])

    assert copied.prepared is None
    assert inspection.launch_scope(run.project, copied.prepared) == ("-scope", "!file:.venv//*")
    inspection.require_prepared_roots_kept(run.project, copied.prepared)
    assert not (run.project / ".git").exists()
    assert not (run.folder / "docker-config").exists()


@pytest.mark.parametrize("value", [3, ["uv", "sync"], "", "   ", "uv\tsync", "uv sync\nuv run x", "x" * 1025])
def test_a_preparation_that_is_not_one_command_line_answers_unknown_naming_the_key(tmp_path: Path, value: object) -> None:
    repository, listed = repository_declaring(tmp_path, value)

    with pytest.raises(InspectionUnknownError, match=r"qualityGate\.inspection\.prepare"):
        inspection.copy_project(repository, listed, run_in(tmp_path / "run"), [])


def test_unreadable_repository_settings_answer_unknown_since_a_preparation_may_be_declared(tmp_path: Path) -> None:
    repository = make_repository(tmp_path / "repo", {".github/github.json": "{"})

    with pytest.raises(InspectionUnknownError, match=r"github\.json"):
        inspection.copy_project(repository, [".github/github.json"], run_in(tmp_path / "run"), [])


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_failed_preparation_answers_unknown_with_its_last_lines_and_leaves_no_git_root(tmp_path: Path) -> None:
    run = run_in(tmp_path / "run")
    repository, listed = repository_declaring(tmp_path, "echo docker is not running; exit 3")

    with pytest.raises(InspectionUnknownError, match=r"exited 3[^$]*docker is not running"):
        inspection.copy_project(repository, listed, run, [])
    assert not (run.project / ".git").exists()


@pytest.mark.usefixtures("unconfined_sandbox")
@pytest.mark.parametrize(
    "change",
    [
        "printf 'x = 2\\n' > app.py && touch -r prepare.py app.py",
        "chmod +x app.py",
        "rm app.py && ln -s prepare.py app.py",
        "rm app.py",
    ],
)
def test_a_preparation_that_changes_a_file_git_lists_answers_unknown_naming_it(tmp_path: Path, change: str) -> None:
    with pytest.raises(InspectionUnknownError, match=r"changed, replaced or removed files Git lists[^$]*app\.py"):
        prepared_copy(tmp_path, change)


@pytest.mark.usefixtures("unconfined_sandbox")
def test_files_are_classified_binary_from_the_repositorys_attributes_before_preparation(tmp_path: Path) -> None:
    _, copied = prepared_copy(tmp_path, preparing("echo '*.py -diff' > .gitattributes"))

    assert copied.binary == set()


@pytest.mark.usefixtures("unconfined_sandbox")
@pytest.mark.parametrize(
    "linking",
    [
        "mkdir -p .idea && ln -s {outside} .idea/elsewhere",
        "mv .idea .idea-moved && ln -s {outside} .idea",
        "ln -s {outside} inspect-python-planted-mistakes",
        "rm -rf .venv/lib && ln -s {outside} .venv/lib",
    ],
)
def test_a_link_out_of_the_copy_left_by_preparation_answers_unknown_before_the_inspector_writes(
    tmp_path: Path, linking: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(InspectionUnknownError, match=r"links .* lead outside it"):
        prepared_copy(tmp_path, linking.format(outside=shlex.quote(str(outside))))
    assert list(outside.iterdir()) == []


def test_the_inspector_refuses_to_write_through_a_path_that_leads_outside_the_copy(tmp_path: Path) -> None:
    project, outside = tmp_path / "project", tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    (project / ".idea").symlink_to(outside)

    with pytest.raises(InspectionUnknownError, match=r"leads outside the inspected copy"):
        inspection.set_sql_dialect_if_unset(project)
    assert list(outside.iterdir()) == []


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_prepared_module_naming_an_empty_or_missing_root_answers_unknown(tmp_path: Path) -> None:
    emptied = preparing('rm -rf "$XDG_CACHE_HOME/odoo/odoo"')

    with pytest.raises(InspectionUnknownError, match=r"missing or empty: \S*prepared/odoo"):
        prepared_copy(tmp_path, emptied)


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_listed_module_with_an_external_root_and_a_fileurl_only_entry_are_both_counted(tmp_path: Path) -> None:
    attached = tmp_path / "inspector-home" / "prepared" / "attached"
    tracked = (
        '<module type="PYTHON_MODULE" version="4"><component name="NewModuleRootManager">'
        f'<content url="file://{attached}" /><orderEntry type="inheritedJdk" /></component></module>'
    )
    listing = (
        "printf '%s' '<project><component name=\"ProjectModuleManager\"><modules>"
        '<module fileurl="file://$PROJECT_DIR$/tracked.iml" />'
        '<module filepath="$PROJECT_DIR$/.idea/prepared.iml" />'
        "</modules></component></project>' > .idea/modules.xml"
    )
    prepare = preparing(f"mkdir -p {shlex.quote(str(attached))}", f"touch {shlex.quote(str(attached / 'lib.py'))}", listing)

    run, copied = prepared_copy(tmp_path, prepare, {"tracked.iml": tracked})

    assert copied.prepared == inspection.Prepared((attached, tmp_path / "inspector-home" / "prepared" / "odoo"))
    assert inspection.launch_scope(run.project, copied.prepared)[0] == "-d"


def worker_file(tmp_path: Path) -> Path:
    return tmp_path / "inspector-home" / "prepared" / "worker.pid"


def leaving_a_worker(pid_file: Path, *, ignoring_sigterm: bool = False) -> str:
    ignore = "trap '' TERM; " if ignoring_sigterm else ""
    part = shlex.quote(f"{pid_file}.part")
    return preparing(f"({ignore}sleep 60 & echo $! > {part} && mv {part} {shlex.quote(str(pid_file))})")


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_preparation_that_leaves_a_process_running_answers_unknown_and_the_process_is_stopped(tmp_path: Path) -> None:
    pid_file = worker_file(tmp_path)

    with pytest.raises(InspectionUnknownError, match=r"left processes running.*They were stopped\."):
        prepared_copy(tmp_path, leaving_a_worker(pid_file))
    assert worker_is_stopped(int(pid_file.read_text()))


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_preparation_that_fails_and_leaves_a_process_running_shows_why_it_failed(tmp_path: Path) -> None:
    pid_file = worker_file(tmp_path)
    failing = f"{leaving_a_worker(pid_file)} && echo 'Docker buildx timed out while resolving IDE addon sources' && false"

    with pytest.raises(InspectionUnknownError, match=r"left processes running.*\n.*Docker buildx timed out"):
        prepared_copy(tmp_path, failing)
    assert worker_is_stopped(int(pid_file.read_text()))


def worker_is_stopped(pid: int) -> bool:
    listing = subprocess.run(["/bin/ps", "-A", "-o", "pid=,stat="], capture_output=True, text=True, check=True).stdout
    states = dict(line.split() for line in listing.splitlines())
    return states.get(str(pid), "Z").startswith("Z")


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_stop_signal_during_the_first_listing_still_stops_the_preparations_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = worker_file(tmp_path)
    listings: list[int] = []
    list_processes = inspection.process_group_alive

    def stopped_while_listing(group: int) -> bool:
        listings.append(group)
        if len(listings) == 1:
            inspection.stop_the_run(signal.SIGINT, None)
        return list_processes(group)

    monkeypatch.setattr(inspection, "process_group_alive", stopped_while_listing)

    with pytest.raises(InspectionUnknownError, match=r"stopped by SIGINT"):
        prepared_copy(tmp_path, leaving_a_worker(pid_file))
    assert worker_is_stopped(int(pid_file.read_text()))


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_stop_signal_during_cleanup_waits_until_a_process_that_ignores_sigterm_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inspection, "PROCESS_GROUP_GRACE_SECONDS", 1)
    pid_file = worker_file(tmp_path)
    listings: list[int] = []
    list_processes = inspection.process_group_alive

    def signalled_on_a_listing_during_cleanup(group: int) -> bool:
        if listings:
            signal.raise_signal(signal.SIGTERM)
        listings.append(group)
        return list_processes(group)

    monkeypatch.setattr(inspection, "process_group_alive", signalled_on_a_listing_during_cleanup)

    with inspection.signals_stop_the_run(), pytest.raises(InspectionUnknownError, match=r"left processes running"):
        prepared_copy(tmp_path, leaving_a_worker(pid_file, ignoring_sigterm=True))
    assert worker_is_stopped(int(pid_file.read_text()))


def test_a_group_whose_only_member_has_exited_but_is_not_yet_reaped_has_no_process_left_running() -> None:
    leader = subprocess.Popen(["/usr/bin/true"], start_new_session=True)
    os.waitid(os.P_PID, leader.pid, os.WEXITED | os.WNOWAIT)

    try:
        assert not inspection.process_group_alive(leader.pid)
    finally:
        leader.wait()


def test_a_group_with_a_member_still_running_has_a_process_left_running() -> None:
    leader = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)

    try:
        assert inspection.process_group_alive(leader.pid)
    finally:
        leader.kill()
        leader.wait()


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_preparation_whose_processes_cannot_be_listed_is_killed_without_claiming_its_processes_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inspection, "PROCESS_LISTING", (str(tmp_path / "no-such-ps"),))
    monkeypatch.setattr(inspection, "PROCESS_GROUP_GRACE_SECONDS", 1)
    pid_file = worker_file(tmp_path)

    with pytest.raises(InspectionUnknownError, match=r"left processes running.*may still be running in process group"):
        prepared_copy(tmp_path, leaving_a_worker(pid_file, ignoring_sigterm=True))
    assert worker_is_stopped(int(pid_file.read_text()))


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_preparation_that_times_out_is_stopped_with_its_children_shows_its_last_output_and_leaves_no_git_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inspection, "INSPECTOR_TIMEOUT_SECONDS", 2)
    pid_file = worker_file(tmp_path)
    run = run_in(tmp_path / "run")
    hanging = f"echo 'Docker could not resolve the addon sources'; {working_until_stopped(pid_file)}"
    repository, listed = repository_declaring(tmp_path, hanging)
    wait = subprocess.Popen[bytes].wait

    def timed_once_the_worker_started(process: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        if timeout == inspection.INSPECTOR_TIMEOUT_SECONDS:
            wait_for(pid_file)
        return wait(process, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", timed_once_the_worker_started)

    with pytest.raises(
        InspectionUnknownError, match=r"did not finish within 2 seconds.*\n.*Docker could not resolve the addon sources"
    ):
        inspection.copy_project(repository, listed, run, [])
    assert worker_is_stopped(int(pid_file.read_text()))
    assert not (run.project / ".git").exists()


@pytest.mark.usefixtures("unconfined_sandbox")
def test_prepared_roots_count_as_kept_in_a_module_pycharm_renamed_and_as_lost_once_no_module_has_them(tmp_path: Path) -> None:
    run, copied = prepared_copy(tmp_path, preparing())
    [root] = copied.prepared.roots
    module = run.project / ".idea" / "prepared.iml"
    moved = run.project / ".idea" / "prepared@1.iml"
    relative = f"file://$MODULE_DIR$/{os.path.relpath(root, run.project)}"
    moved.write_text(module.read_text().replace(f"file://{root}", relative))
    modules = run.project / ".idea" / "modules.xml"
    modules.write_text(modules.read_text().replace("prepared.iml", "prepared@1.iml"))
    module.unlink()
    inspection.require_prepared_roots_kept(run.project, copied.prepared)

    moved.write_text(moved.read_text().replace(relative, "file://$PROJECT_DIR$/elsewhere"))

    with pytest.raises(InspectionUnknownError, match=r"no module .* has the content roots"):
        inspection.require_prepared_roots_kept(run.project, copied.prepared)


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_prepared_repository_is_launched_on_the_copy_folder_and_answers_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository, _ = repository_declaring(tmp_path, preparing())

    assert inspection.inspect_repository(repository).findings == []

    arguments = json.loads(Path(f"{calls}-arguments").read_text())
    assert arguments[-2] == "-d"
    assert Path(arguments[-1]).name == "project"
    assert "-scope" not in arguments


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_launch_that_drops_a_prepared_content_root_answers_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    dropping = (
        "import pathlib, re\n"
        "module = pathlib.Path(__file__).parent / '.idea' / 'prepared.iml'\n"
        "module.write_text(re.sub(r'<content url=\"file:///[^\"]*\" ?/>', '', module.read_text()))\n"
    )
    repository, _ = repository_declaring(tmp_path, preparing(), {"verify_environment.py": dropping})

    with pytest.raises(InspectionUnknownError, match=r"has the content roots \S*prepared/odoo"):
        inspection.inspect_repository(repository)


@pytest.mark.usefixtures("unconfined_sandbox")
@pytest.mark.parametrize(("arguments", "verdict"), [([], "clean: repo"), (["app.py"], "clean: 1 named file of repo")])
def test_a_repository_whose_preparation_makes_its_environment_needs_none_beforehand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], arguments: list[str], verdict: str
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    making = preparing(f"{shlex.quote(sys.executable)} -I -m venv .venv")
    repository, _ = repository_declaring(tmp_path, making)
    shutil.rmtree(repository / ".venv")
    monkeypatch.chdir(repository)

    exit_code = inspection.main(arguments)

    assert capsys.readouterr().out.splitlines()[0] == verdict
    assert exit_code == 0
    assert not (repository / ".venv").exists()


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_preparation_that_makes_no_environment_where_the_repository_has_none_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository, _ = repository_declaring(tmp_path, preparing())
    shutil.rmtree(repository / ".venv")

    with pytest.raises(InspectionUnknownError, match=r"has no interpreter at \.venv/bin/python, and its preparation made none"):
        inspection.inspect_repository(repository)


def test_a_folder_git_cannot_list_without_an_interpreter_hears_about_the_interpreter_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    (repository / ".venv" / "bin" / "python").unlink()
    shutil.rmtree(repository / ".git")
    monkeypatch.chdir(repository)

    assert inspection.main([]) == inspection.UNKNOWN_EXIT
    assert "has no interpreter at .venv/bin/python. Run `uv sync` there" in capsys.readouterr().err


def test_unreadable_settings_git_ignores_declare_nothing_and_the_run_goes_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n", ".github/github.json": "not json"})
    (repository / ".gitignore").write_text(".venv/\n.github/\n")

    assert inspection.inspect_repository(repository).findings == []


@pytest.mark.usefixtures("unconfined_sandbox")
@pytest.mark.parametrize("repository_has_one", [False, True])
def test_a_preparation_that_leaves_an_interpreter_of_another_environment_answers_unknown(
    tmp_path: Path, *, repository_has_one: bool
) -> None:
    other = tmp_path / "other-env"
    venv.EnvBuilder(symlinks=True).create(other)
    wrapper = f'#!/bin/sh\\nexec {other}/bin/python "$@"\\n'
    writing = f"mkdir -p .venv/bin && rm -f .venv/bin/python && printf {shlex.quote(wrapper)} > .venv/bin/python"
    reusing = preparing(writing, "chmod +x .venv/bin/python")
    repository, listed = repository_declaring(tmp_path, reusing)
    if not repository_has_one:
        shutil.rmtree(repository / ".venv")

    with pytest.raises(InspectionUnknownError, match=r"runs the environment \S*other-env, outside the copy"):
        inspection.copy_project(repository, listed, run_in(tmp_path / "run"), [])


@pytest.mark.usefixtures("unconfined_sandbox")
@pytest.mark.parametrize(
    "linking",
    [
        "ln -sf {outside}/python .venv/bin/python",
        "ln -sf {other}/bin/python .venv/bin/python && rm .venv/pyvenv.cfg",
        "ln -sf {base} .venv/bin/python && printf 'home = {outside}\\n' > .venv/pyvenv.cfg",
    ],
)
def test_an_interpreter_link_counts_as_the_environments_own_only_when_it_leads_to_the_base_its_pyvenv_names(
    tmp_path: Path, linking: str
) -> None:
    outside, other = tmp_path / "outside", tmp_path / "other-env"
    outside.mkdir()
    (outside / "python").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    (outside / "python").chmod(0o755)
    venv.EnvBuilder(symlinks=True).create(other)
    base = (other / "bin" / "python").resolve()
    making = preparing(f"{shlex.quote(sys.executable)} -I -m venv .venv", linking.format(outside=outside, other=other, base=base))
    repository, listed = repository_declaring(tmp_path, making)
    shutil.rmtree(repository / ".venv")

    with pytest.raises(InspectionUnknownError, match=r"lead outside it.*: \.venv/bin/python[,.]"):
        inspection.copy_project(repository, listed, run_in(tmp_path / "run"), [])


@pytest.mark.usefixtures("unconfined_sandbox")
def test_the_links_a_new_environment_makes_to_its_base_interpreter_count_as_its_own(tmp_path: Path) -> None:
    making = preparing(f"{shlex.quote(sys.executable)} -I -m venv .venv")
    repository, listed = repository_declaring(tmp_path, making)
    shutil.rmtree(repository / ".venv")
    run = run_in(tmp_path / "run")

    inspection.copy_project(repository, listed, run, [])

    links = sorted(path.name for path in (run.project / ".venv" / "bin").iterdir() if path.is_symlink())
    assert links
    assert all(inspection.is_interpreter_link(run.project, run.project / ".venv" / "bin" / name) for name in links)


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_sandboxed_caller_without_an_environment_hears_why_its_preparation_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    monkeypatch.setattr(inspection, "process_is_sandboxed", lambda: True)
    repository, _ = repository_declaring(tmp_path, preparing())
    shutil.rmtree(repository / ".venv")

    with pytest.raises(InspectionUnknownError, match=r"already runs inside a macOS sandbox"):
        inspection.inspect_repository(repository)
    assert not (inspection.INSPECTOR_HOME / "runs").exists()


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_signal_during_preparation_stops_it_with_its_children_and_leaves_no_git_root(tmp_path: Path) -> None:
    pid_file = worker_file(tmp_path)
    run = run_in(tmp_path / "run")
    repository, listed = repository_declaring(tmp_path, working_until_stopped(pid_file))
    stopping = threading.Thread(target=signalled_once_written, args=(pid_file,), daemon=True)

    with inspection.signals_stop_the_run():
        stopping.start()
        with pytest.raises(InspectionUnknownError, match=r"stopped by SIGTERM"):
            inspection.copy_project(repository, listed, run, [])
    assert worker_is_stopped(int(pid_file.read_text()))
    assert not (run.project / ".git").exists()


def working_until_stopped(pid_file: Path) -> str:
    part = shlex.quote(f"{pid_file}.part")
    return f"mkdir -p $XDG_CACHE_HOME; sleep 60 & echo $! > {part} && mv {part} {shlex.quote(str(pid_file))}; wait"


def wait_for(path: Path, within_seconds: float = 60) -> None:
    deadline = time.monotonic() + within_seconds
    while not path.exists():
        if time.monotonic() > deadline:
            pytest.fail(f"the preparation never wrote {path}, so the test could not start its timer")
        time.sleep(0.05)


def signalled_once_written(path: Path) -> None:
    with suppress(pytest.fail.Exception):
        wait_for(path)
        signal.raise_signal(signal.SIGTERM)


def test_the_readiness_wait_fails_the_test_rather_than_hang_when_the_preparation_never_starts(tmp_path: Path) -> None:
    with pytest.raises(pytest.fail.Exception, match="never wrote"):
        wait_for(tmp_path / "never-written", within_seconds=0)


def test_stopping_pycharm_gives_up_waiting_for_a_process_that_survives_sigkill(monkeypatch: pytest.MonkeyPatch) -> None:
    surviving = subprocess.Popen(["/bin/sleep", "60"])

    def never_exits(timeout: float | None = None) -> int:
        if timeout is None:
            message = "stop_pycharm waited for PyCharm without a bound"
            raise AssertionError(message)
        command = "pycharm"
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(surviving, "kill", lambda: None)
    monkeypatch.setattr(surviving, "wait", never_exits)
    try:
        inspection.stop_pycharm(surviving)
    finally:
        monkeypatch.undo()
        surviving.kill()
        surviving.wait()


def git(repository: Path, *arguments: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
    command = ["git", *identity, *arguments]
    return subprocess.run(command, cwd=repository, capture_output=True, text=True, check=True).stdout  # noqa: S603 test repository


def branched_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n", "old.py": "y = 2\n", "lib/util.py": "z = 3\n"})
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "base")
    git(repository, "branch", "-qM", "main")
    git(repository, "switch", "-qc", "work")
    monkeypatch.chdir(repository)
    return repository


def launched_scope(calls: Path) -> str:
    arguments = json.loads(Path(f"{calls}-arguments").read_text())
    return arguments[arguments.index("-scope") + 1]


def test_named_files_and_folders_are_inspected_fully_and_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    branched_repository(tmp_path, monkeypatch)
    set_reports(tmp_path, [*planted_reports(), ("app.py", 1, "Mistake", None)])

    assert inspection.main(["lib", "./old.py"]) == 0
    assert capsys.readouterr().out == "clean: 2 named files of repo\n"
    assert launched_scope(calls) == f"projectPath:lib/util.py||projectPath:old.py||projectPath:{PLANTED_FOLDER}//*"

    assert inspection.main(["app.py"]) == 1
    assert capsys.readouterr().out == "app.py:1:1: Mistake [Mistake]\n1 finding in 1 named file of repo\n"


def test_named_paths_that_are_missing_outside_or_not_listed_answer_unknown_naming_each_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / ".gitignore").write_text(".venv/\nignored.py\nbuild/\n")
    (repository / "ignored.py").write_text("x = 1\n")
    (repository / "build").mkdir()
    (repository / "build" / "out.py").write_text("x = 1\n")

    assert inspection.main(["app.py", "nope.py", "../elsewhere.py", "ignored.py", "build"]) == inspection.UNKNOWN_EXIT

    errors = capsys.readouterr().err
    assert "nope.py (missing); ../elsewhere.py (outside the repository); ignored.py (is not a file Git lists" in errors
    assert "build (holds no file Git lists" in errors
    assert "app.py" not in errors
    assert not calls.exists()


def test_a_selected_file_a_scope_cannot_name_answers_unknown_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "my app.py").write_text("x = 1\n")

    assert inspection.main(["my app.py"]) == inspection.UNKNOWN_EXIT
    assert "Cannot name my app.py in a PyCharm scope" in capsys.readouterr().err
    assert not calls.exists()


def test_changed_files_are_those_touched_on_the_branch_and_an_old_finding_in_one_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "old.py").write_text("y = 2\nw = 4\n")
    git(repository, "commit", "-qam", "committed edit")
    (repository / "lib" / "util.py").write_text("z = 4\n")
    (repository / "new.py").write_text("v = 5\n")
    set_reports(tmp_path, [*planted_reports(), ("old.py", 1, "OldMistake", None), ("app.py", 1, "Untouched", None)])

    assert inspection.main(["--changed", "--base", "main"]) == 1

    assert capsys.readouterr().out == "old.py:1:1: OldMistake [OldMistake]\n1 finding in 3 changed files of repo\n"
    assert (
        launched_scope(calls) == f"projectPath:lib/util.py||projectPath:new.py||projectPath:old.py||projectPath:{PLANTED_FOLDER}//*"
    )


def test_nothing_changed_answers_nothing_to_inspect_only_from_a_resolved_merge_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    point = git(repository, "rev-parse", "main").strip()

    assert inspection.main(["--changed", "--base", "main"]) == 0
    assert capsys.readouterr().out == f"nothing to inspect: no file of repo differs from {point[:12]}, its merge base with main\n"

    git(repository, "rm", "-q", "old.py")
    git(repository, "commit", "-qm", "remove")
    assert inspection.main(["--changed", "--base", "main"]) == 0
    assert capsys.readouterr().out == (
        f"nothing to inspect: every file of repo that differs from {point[:12]}, its merge base with main, was removed: old.py\n"
    )

    assert inspection.main(["--changed", "--base", "no-such-branch"]) == inspection.UNKNOWN_EXIT
    assert "cannot resolve the base no-such-branch" in capsys.readouterr().err
    git(repository, "switch", "-q", "--orphan", "unrelated")
    (repository / "other.py").write_text("x = 1\n")
    git(repository, "add", "other.py")
    git(repository, "commit", "-qm", "unrelated history")
    git(repository, "switch", "-q", "work")
    assert inspection.main(["--changed", "--base", "unrelated"]) == inspection.UNKNOWN_EXIT
    assert "finds no merge base of HEAD with unrelated" in capsys.readouterr().err
    assert not calls.exists()


def test_a_changed_path_git_lists_as_no_file_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    head = git(repository, "rev-parse", "HEAD").strip()
    git(repository, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor/module")
    git(repository, "commit", "-qm", "submodule")

    assert inspection.main(["--changed", "--base", "main"]) == inspection.UNKNOWN_EXIT
    assert "such as a submodule, so this tool cannot inspect them: vendor/module" in capsys.readouterr().err
    assert not calls.exists()


def test_the_backlog_run_inspects_everything_and_fails_only_on_touched_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "old.py").write_text("y = 3\n")
    git(repository, "commit", "-qam", "touch a clean file")
    set_reports(tmp_path, [*planted_reports(), ("app.py", 1, "Untouched", None)])

    assert inspection.main(["--backlog", "--base", "main"]) == 0
    assert capsys.readouterr().out == (
        "backlog: 1 finding in 1 untouched file, not blocking:\n"
        "app.py:1:1: Untouched [Untouched]\n"
        "clean: 1 touched file of repo, whole project inspected\n"
    )
    assert launched_scope(calls) == "!file:.venv//*"

    (repository / "app.py").write_text("x = 2\n")
    assert inspection.main(["--backlog", "--base", "main"]) == 1
    assert capsys.readouterr().out == (
        "app.py:1:1: Untouched [Untouched]\n1 finding in 2 touched files of repo, whole project inspected\n"
    )


@pytest.mark.parametrize(
    "arguments", [["app.py", "--changed"], ["app.py", "--backlog"], ["--changed", "--backlog"], ["--base", "main"]]
)
def test_conflicting_choices_of_what_to_inspect_are_refused(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        inspection.main(arguments)
    assert refused.value.code == inspection.UNKNOWN_EXIT


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_scoped_run_drops_only_findings_in_attached_files_that_share_a_selected_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository, _ = repository_declaring(tmp_path, preparing(), {"odoo/__init__.py": "x = 1\n"})
    twin = tmp_path / "inspector-home" / "prepared" / "odoo" / "odoo" / "__init__.py"
    set_reports(tmp_path, [*planted_reports(), (str(twin), 1, "InAttachedTwin", None)])
    (tmp_path / "extra-analysis.json").write_text(json.dumps([str(twin)]))

    assert inspection.inspect_repository(repository, ["odoo/__init__.py"]).findings == []
    assert launched_scope(calls) == f"projectPath:odoo/__init__.py||projectPath:{PLANTED_FOLDER}//*"

    elsewhere = twin.parent / "models.py"
    set_reports(tmp_path, [*planted_reports(), (str(twin), 1, "InAttachedTwin", None), (str(elsewhere), 1, "Elsewhere", None)])
    with pytest.raises(InspectionUnknownError, match=r"did not ask about.*models\.py"):
        inspection.inspect_repository(repository, ["odoo/__init__.py"])


def test_a_named_file_in_a_uv_workspace_member_with_its_own_pyproject_is_analysed_though_pycharm_makes_the_member_a_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    workspace = '[project]\nname = "root"\n\n[tool.uv.workspace]\nmembers = ["member"]\n'
    files = {"pyproject.toml": workspace, "member/pyproject.toml": '[project]\nname = "member"\n', "member/greeting.py": "x = 1\n"}
    monkeypatch.chdir(make_repository(tmp_path / "repo", files))
    set_reports(tmp_path, [*planted_reports(), ("member/greeting.py", 1, "InMember", None)])

    assert inspection.main(["member/greeting.py"]) == 1
    assert capsys.readouterr().out == "member/greeting.py:1:1: InMember [InMember]\n1 finding in 1 named file of repo\n"


def test_only_the_outermost_of_nested_attached_roots_has_a_twin_since_a_project_path_matches_from_there(tmp_path: Path) -> None:
    outer, inner, separate = tmp_path / "odoo", tmp_path / "odoo" / "addons", tmp_path / "enterprise"
    for root in (outer, inner, separate):
        root.mkdir(parents=True, exist_ok=True)
        (root / "README.md").write_text("twin\n")

    twins = inspection.attached_twins(inspection.Prepared((separate, outer, inner)), ["README.md"])

    assert twins == {"README.md": frozenset({(outer / "README.md").resolve(), (separate / "README.md").resolve()})}


def test_a_selected_file_gone_before_the_launch_answers_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)

    with pytest.raises(InspectionUnknownError, match=r"changed before the launch: gone\.py"):
        inspection.inspect_repository(repository, ["app.py", "gone.py"])
    assert not calls.exists()


def test_an_edit_staged_and_then_undone_in_the_working_tree_still_counts_as_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "old.py").write_text("y = 3\n")
    git(repository, "add", "old.py")
    (repository / "old.py").write_text("y = 2\n")

    assert inspection.main(["--changed", "--base", "main"]) == 0
    assert capsys.readouterr().out == "clean: 1 changed file of repo\n"
    assert launched_scope(calls) == f"projectPath:old.py||projectPath:{PLANTED_FOLDER}//*"


def test_a_submodule_change_git_is_configured_to_ignore_still_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    git(repository, "config", "diff.ignoreSubmodules", "all")
    head = git(repository, "rev-parse", "HEAD").strip()
    git(repository, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor/module")

    assert inspection.main(["--changed", "--base", "main"]) == inspection.UNKNOWN_EXIT
    assert "cannot inspect them: vendor/module" in capsys.readouterr().err
    assert not calls.exists()


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_a_file_git_is_told_not_to_watch_answers_unknown_for_changed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    git(repository, "update-index", flag, "app.py")
    (repository / "app.py").write_text("x = 2\n")

    for mode in ("--changed", "--backlog"):
        assert inspection.main([mode, "--base", "main"]) == inspection.UNKNOWN_EXIT
        assert "(assume-unchanged or skip-worktree)" in capsys.readouterr().err
    assert not calls.exists()


def test_criss_cross_history_with_two_merge_bases_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "old.py").write_text("y = 3\n")
    git(repository, "commit", "-qam", "on work")
    git(repository, "switch", "-q", "main")
    (repository / "app.py").write_text("x = 3\n")
    git(repository, "commit", "-qam", "on main")
    main_before = git(repository, "rev-parse", "HEAD").strip()
    git(repository, "merge", "-q", "--no-edit", "work")
    git(repository, "switch", "-q", "work")
    git(repository, "merge", "-q", "--no-edit", main_before)
    git(repository, "switch", "-q", "main")
    (repository / "lib" / "util.py").write_text("z = 9\n")
    git(repository, "commit", "-qam", "main moves on")
    git(repository, "switch", "-q", "work")
    (repository / "new.py").write_text("v = 1\n")
    git(repository, "add", "new.py")
    git(repository, "commit", "-qm", "work moves on")

    assert inspection.main(["--changed", "--base", "main"]) == inspection.UNKNOWN_EXIT
    assert "finds 2 merge bases of HEAD with main" in capsys.readouterr().err
    assert not calls.exists()


def test_a_repository_that_changes_while_it_is_copied_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "old.py").write_text("y = 3\n")
    copy = inspection.copy_files

    def copying_while(editing: Callable[[], object]) -> Callable[[Path, list[str], Path], None]:
        def copy_then_edit(source: Path, files: list[str], destination: Path) -> None:
            copy(source, files, destination)
            editing()

        return copy_then_edit

    cases = [
        (["--backlog", "--base", "main"], lambda: (repository / "app.py").write_text("x = 5\n"), "app.py"),
        (["lib"], (repository / "lib" / "made.py").touch, "lib/made.py"),
    ]
    for arguments, edit, changed in cases:
        monkeypatch.setattr(inspection, "copy_files", copying_while(edit))
        assert inspection.main(arguments) == inspection.UNKNOWN_EXIT
        assert (
            f"changed while the tool copied it, so the copy may not match what was selected: {changed}." in capsys.readouterr().err
        )
        (repository / "app.py").write_text("x = 1\n")
        (repository / "lib" / "made.py").unlink(missing_ok=True)
    assert not calls.exists()


def test_a_listed_link_to_a_file_outside_the_repository_answers_unknown_in_every_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (tmp_path / "elsewhere.py").write_text("x = 1\n")
    (repository / "inside.py").symlink_to("app.py")
    (repository / "outside.py").symlink_to(tmp_path / "elsewhere.py")

    for arguments in ([], ["outside.py"], ["--changed", "--base", "main"], ["--backlog", "--base", "main"]):
        assert inspection.main(arguments) == inspection.UNKNOWN_EXIT
        assert (
            "lead outside it, to files Git does not track there, so the tool will not inspect them as the repository's: outside.py."
            in capsys.readouterr().err
        )
    assert not calls.exists()

    (repository / "outside.py").unlink()
    assert inspection.main(["inside.py"]) == 0


@pytest.mark.usefixtures("unconfined_sandbox")
def test_a_sandboxed_caller_hears_so_before_any_setup_in_every_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository, _ = repository_declaring(tmp_path, preparing())
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "base")
    git(repository, "branch", "-qM", "main")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(inspection, "process_is_sandboxed", lambda: True)

    for arguments in ([], ["app.py"], ["--changed", "--base", "main"], ["--backlog", "--base", "main"]):
        assert inspection.main(arguments) == inspection.UNKNOWN_EXIT
        assert "already runs inside a macOS sandbox" in capsys.readouterr().err
    assert not (tmp_path / "inspector-home" / "runs").exists()
    assert not calls.exists()


@pytest.mark.usefixtures("unconfined_sandbox")
@pytest.mark.parametrize(
    ("logged", "answer"),
    [
        ("absolute", r"without analyzing: odoo/__init__\.py"),
        ("relative", r"cannot tell these selected files from the attached files at the same path.*odoo/__init__\.py"),
        ("both relative", r"cannot tell these selected files from the attached files at the same path.*odoo/__init__\.py"),
    ],
)
def test_an_attached_twin_never_stands_in_for_the_repository_file_in_the_analysis_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logged: str, answer: str
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository, _ = repository_declaring(tmp_path, preparing(), {"odoo/__init__.py": "x = 1\n"})
    twin = tmp_path / "inspector-home" / "prepared" / "odoo" / "odoo" / "__init__.py"
    if logged != "both relative":
        (tmp_path / "unanalysed.json").write_text(json.dumps(["odoo/__init__.py"]))
    # "both relative": the copy's file is logged, but so is a second record of the same name beside the twin's own.
    extra = {"absolute": [str(twin)], "relative": ["…/odoo/__init__.py"], "both relative": ["…/odoo/__init__.py", str(twin)]}[logged]
    (tmp_path / "extra-analysis.json").write_text(json.dumps(extra))

    with pytest.raises(InspectionUnknownError, match=answer):
        inspection.inspect_repository(repository, ["odoo/__init__.py"])


@pytest.mark.parametrize(
    ("arguments", "verdict"),
    [
        ([], "clean: repo"),
        (["app.py"], "clean: 1 named file of repo"),
        (["--changed", "--base", "main"], "clean: 1 changed file of repo"),
        (["--backlog", "--base", "main"], "clean: 1 touched file of repo, whole project inspected"),
    ],
)
def test_prose_findings_are_shown_after_the_verdict_and_never_block_it(
    arguments: list[str], verdict: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "app.py").write_text("x = 2\n")
    set_reports(tmp_path, [*planted_reports(), ("app.py", 1, "GrazieStyle", None), ("app.py", 1, "GrazieInspection", None)])

    assert inspection.main(arguments) == 0
    assert capsys.readouterr().out == (
        f"{verdict}\n"
        "advisory: 2 grammar or style notes, never blocking:\n"
        "app.py:1:1: GrazieInspection [GrazieInspection]\n"
        "app.py:1:1: GrazieStyle [GrazieStyle]\n"
    )


def test_prose_findings_beside_a_real_finding_leave_the_count_and_exit_code_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    branched_repository(tmp_path, monkeypatch)
    set_reports(tmp_path, [*planted_reports(), ("app.py", 1, "Mistake", None), ("old.py", 1, "GrazieInspection", None)])

    assert inspection.main(["app.py", "old.py"]) == 1
    assert capsys.readouterr().out == (
        "app.py:1:1: Mistake [Mistake]\n"
        "1 finding in 2 named files of repo\n"
        "advisory: 1 grammar or style note, never blocking:\n"
        "old.py:1:1: GrazieInspection [GrazieInspection]\n"
    )


def test_the_backlog_run_shows_prose_findings_in_untouched_files_as_advisory_not_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "app.py").write_text("x = 2\n")
    set_reports(tmp_path, [*planted_reports(), ("old.py", 1, "GrazieStyle", None), ("lib/util.py", 1, "Untouched", None)])

    assert inspection.main(["--backlog", "--base", "main"]) == 0
    assert capsys.readouterr().out == (
        "backlog: 1 finding in 1 untouched file, not blocking:\n"
        "lib/util.py:1:1: Untouched [Untouched]\n"
        "clean: 1 touched file of repo, whole project inspected\n"
        "advisory: 1 grammar or style note, never blocking:\n"
        "old.py:1:1: GrazieStyle [GrazieStyle]\n"
    )


def test_grammar_turned_off_at_runtime_misses_its_planted_mistake_as_an_advisory_line_not_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    branched_repository(tmp_path, monkeypatch)
    profile = tmp_path / "profile.xml"
    on = 'class="GrazieInspection" enabled="true"'
    profile.write_text(inspection.PROFILE_TEMPLATE.read_text().replace(on, 'class="GrazieInspection" enabled="false"'))
    monkeypatch.setattr(inspection, "PROFILE_TEMPLATE", profile)
    set_reports(tmp_path, [*planted_reports(), ("app.py", 1, "GrazieInspection", None)])

    assert inspection.main(["app.py"]) == 0
    assert capsys.readouterr().out == (
        "clean: 1 named file of repo\nadvisory: grammar did not catch the planted prose mistake, so its silence proves nothing\n"
    )


def test_a_missed_prose_proof_beside_a_missed_mandatory_proof_still_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    branched_repository(tmp_path, monkeypatch)
    missed = {"GrazieInspection", PROOFS["unreachable code"][2]}
    set_reports(tmp_path, [report for report in planted_reports() if report[2] not in missed])

    assert inspection.main(["app.py"]) == inspection.UNKNOWN_EXIT
    captured = capsys.readouterr()
    assert "did not catch their planted mistake" in captured.err
    assert "unreachable code" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    ("check", "severity", "advisory"),
    [
        ("GrazieInspection", "GRAMMAR_ERROR", True),
        ("GrazieInspection", "ERROR", True),
        ("GrazieStyle", "WARNING", True),
        ("SpellCheckingInspection", "TYPO", False),
        ("PluginKeyCheck", "TYPO", False),
        ("PyTypeCheckerInspection", "STYLE_SUGGESTION", False),
    ],
)
def test_a_finding_is_advisory_by_its_check_whatever_severity_pycharm_reports(
    tmp_path: Path, check: str, severity: str, *, advisory: bool
) -> None:
    problem = pycharm_problem("app.py", 1, check)
    problem["problem_class"]["severity"] = severity

    [finding] = read_findings(write_pycharm_results(tmp_path, [problem]))

    assert finding.is_advisory is advisory


@pytest.mark.parametrize("check", ["GrazieInspection", "PyTypeCheckerInspection"])
def test_copies_of_one_finding_at_different_severities_count_once_in_the_class_of_their_check(tmp_path: Path, check: str) -> None:
    copies = [pycharm_problem("app.py", 1, check) for _ in range(2)]
    copies[0]["problem_class"]["severity"] = "TYPO"

    [finding] = read_findings(write_pycharm_results(tmp_path, copies))

    assert finding.is_advisory is (check in ADVISORY_INSPECTIONS)


@pytest.mark.parametrize("severity", ["absent", None, {}, [], 1])
def test_a_severity_that_is_not_text_is_unknown_since_the_report_is_not_one_pycharm_writes(tmp_path: Path, severity: object) -> None:
    problem = pycharm_problem("app.py", 1, "GrazieInspection")
    if severity == "absent":
        del problem["problem_class"]["severity"]
    else:
        problem["problem_class"]["severity"] = severity

    with pytest.raises(InspectionUnknownError, match="cannot read"):
        read_findings(write_pycharm_results(tmp_path, [problem]))


def test_the_profile_turns_on_the_advisory_checks_each_proven_and_turns_spelling_off() -> None:
    tools = parse(inspection.PROFILE_TEMPLATE).getroot().iter("inspection_tool")  # noqa: S314 the package's own profile
    enabled = {tool.get("class"): tool.get("enabled") for tool in tools}

    assert {check: enabled[check] for check in ADVISORY_INSPECTIONS} == dict.fromkeys(ADVISORY_INSPECTIONS, "true")
    assert enabled["SpellCheckingInspection"] == "false"
    assert {check for _, _, check in ADVISORY_PROOFS.values()} == ADVISORY_INSPECTIONS


def test_each_planted_prose_mistake_sits_on_its_proof_line() -> None:
    lines = inspection.read_stored_proofs(GENERAL)["prose.md"].splitlines()
    mistakes = {"grammar": "greetings is", "style": "very unique"}

    assert {name: lines[line - 1] for name, (_, line, _) in ADVISORY_PROOFS.items()} == {
        name: next(line for line in lines if mistake in line) for name, mistake in mistakes.items()
    }


def test_a_tracked_dictionary_reaches_the_copy_as_a_project_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    dictionary = Path(".idea") / "dictionaries" / "project.xml"
    words = '<component name="ProjectDictionaryState"><dictionary name="project"><words><w>zorblax</w></words></dictionary>'
    words += "</component>\n"
    (repository / dictionary).parent.mkdir(parents=True)
    (repository / dictionary).write_text(words)
    git(repository, "add", dictionary.as_posix())

    assert inspection.inspect_repository(repository, keep=True).findings == []

    assert "copied as project settings: .idea/dictionaries/project.xml" in capsys.readouterr().err
    [copied] = (tmp_path / "inspector-home" / "runs").glob(f"*/project/{dictionary}")
    assert copied.read_text() == words


def ruff_checked(run_folder: Path) -> list[str]:
    return json.loads((run_folder / "ruff-checked.json").read_text())


def ruff_formatted(run_folder: Path) -> list[str]:
    return json.loads((run_folder / "ruff-formatted.json").read_text())


def checked_by_ruff(tmp_path: Path, files: dict[str, str], version: str = "3.15") -> set[tuple[str, str]]:
    run = run_in(tmp_path / "run")
    for name, text in files.items():
        (run.project / name).parent.mkdir(parents=True, exist_ok=True)
        (run.project / name).write_text(text)
    inspection.plant_proofs(run.project, GENERAL)
    settings = run.folder / "ruff.toml"
    settings.write_text(inspection.ruff_settings(version, sorted(files)))
    findings = inspection.ruff_findings(run, settings, sorted(files))
    return {(finding.file, finding.inspection.removeprefix("Ruff ")) for finding in findings if finding.file in files}


@pytest.mark.usefixtures("real_ruff")
def test_ruff_checks_every_stable_rule_with_the_catalogs_settings_and_never_the_repositorys(tmp_path: Path) -> None:
    files = {
        "ruff.toml": 'lint.select = ["F"]\nlint.ignore = ["T201"]\nline-length = 200\n',
        "app.py": "print(1)\n",
        "fits.py": f'TEXT = "{"x" * 124}"\n',
        "long.py": f'TEXT = "{"x" * 125}"\n',
    }

    found = checked_by_ruff(tmp_path, files)

    assert {("app.py", "T201"), ("long.py", "E501")} <= found
    assert ("fits.py", "E501") not in found
    assert not {code for _, code in found if code == "CPY001"}


@pytest.mark.usefixtures("real_ruff")
def test_ruff_asks_for_no_docstring_but_checks_how_one_is_written(tmp_path: Path) -> None:
    files = {
        "shop/__init__.py": "",
        "shop/bare.py": (
            "class Order:\n    class Line:\n        pass\n\n    def __init__(self) -> None:\n        pass\n\n"
            "    def __len__(self) -> int:\n        return 0\n\n    def total(self) -> int:\n        return 0\n\n\n"
            "def place() -> None:\n    pass\n"
        ),
        "shop/written.py": '""" Keep orders"""\n\n\ndef place() -> None:\n    """place an order"""\n',
    }

    found = {(file, code) for file, code in checked_by_ruff(tmp_path, files) if code.startswith("D")}

    assert found == {
        ("shop/written.py", "D210"),
        ("shop/written.py", "D400"),
        ("shop/written.py", "D403"),
        ("shop/written.py", "D415"),
    }


@pytest.mark.usefixtures("real_ruff")
def test_ruff_lets_a_standard_exception_carry_its_message_but_checks_how_the_message_is_built(tmp_path: Path) -> None:
    files = {
        "literal.py": 'def check() -> None:\n    raise ValueError("The order total cannot be negative.")\n',
        "formatted.py": 'def check(total: int) -> None:\n    raise ValueError(f"The order total {total} cannot be negative.")\n',
        "dotted.py": 'def check(total: int) -> None:\n    raise ValueError("The order total {} is negative.".format(total))\n',
        "built.py": 'def check(total: int) -> None:\n    message = f"Total {total} is negative."\n    raise ValueError(message)\n',
    }

    found = {(file, code) for file, code in checked_by_ruff(tmp_path, files) if code.startswith(("TRY", "EM"))}

    assert found == {("literal.py", "EM101"), ("formatted.py", "EM102"), ("dotted.py", "EM103")}


@pytest.mark.usefixtures("real_ruff")
def test_asserts_are_reported_outside_test_folders_only(tmp_path: Path) -> None:
    files = {
        "tests/test_app.py": "def test_app() -> None:\n    assert True\n",
        "tests/helpers/checks.py": "assert True\n",
        "app.py": "assert True\n",
        "docs/tests/notes.py": "assert True\n",
    }

    asserts = {file for file, code in checked_by_ruff(tmp_path, files) if code == "S101"}

    assert asserts == {"app.py", "docs/tests/notes.py"}


@pytest.mark.usefixtures("real_ruff")
def test_a_folder_that_is_not_a_package_is_reported_outside_test_folders_only(tmp_path: Path) -> None:
    files = {
        "tests/test_app.py": "def test_app() -> None:\n    pass\n",
        "shop/tests/test_order.py": "def test_order() -> None:\n    pass\n",
        "tools/orders.py": "ORDERS = 1\n",
        "docs/tests/notes.py": "NOTES = 1\n",
    }

    found = {file for file, code in checked_by_ruff(tmp_path, files) if code == "INP001"}

    assert found == {"tools/orders.py", "docs/tests/notes.py"}


MIGRATION = "def migrate(cr: object, version: str) -> None:\n    pass\n"


@pytest.mark.usefixtures("real_ruff")
@pytest.mark.parametrize("addon", ["shop", "."])
def test_an_odoo_manifest_may_be_a_bare_dict_and_its_migrations_need_no_package(tmp_path: Path, addon: str) -> None:
    under = "" if addon == "." else f"{addon}/"
    files = {
        f"{under}__init__.py": "",
        f"{under}__manifest__.py": '{"name": "Shop"}\n',
        f"{under}migrations/1.0/pre-migrate.py": MIGRATION,
        f"{under}upgrades/1.0/post-migrate.py": MIGRATION,
        "tools/__manifest__.py": '{"name": "Not an add-on"}\n',
        "tools/1.0/pre-migrate.py": MIGRATION,
    }

    found = checked_by_ruff(tmp_path, files)

    assert {(file, code) for file, code in found if code in {"B018", "INP001"}} == {
        ("tools/__manifest__.py", "B018"),
        ("tools/__manifest__.py", "INP001"),
        ("tools/1.0/pre-migrate.py", "INP001"),
    }


UNITTEST_CHECK = (
    "import unittest\n\n\nclass TestShop(unittest.TestCase):\n"
    "    def test_total(self) -> None:\n        self.assertEqual(1, 1)\n        with self.assertRaises(ValueError):\n"
    "            int('x')\n"
)


@pytest.mark.usefixtures("real_ruff")
@pytest.mark.parametrize("addon", ["shop", "."])
def test_unittest_assertions_are_reported_outside_odoo_add_ons_only(tmp_path: Path, addon: str) -> None:
    under = "" if addon == "." else f"{addon}/"
    files = {
        f"{under}__init__.py": "",
        f"{under}__manifest__.py": '{"name": "Shop"}\n',
        f"{under}tests/__init__.py": "",
        f"{under}tests/test_shop.py": UNITTEST_CHECK,
        f"{under}models/checks.py": UNITTEST_CHECK,
    }
    if addon != ".":
        files |= {"tests/test_tools.py": UNITTEST_CHECK, "tools/checks.py": UNITTEST_CHECK}

    found = {(file, code) for file, code in checked_by_ruff(tmp_path, files) if code in {"PT009", "PT027"}}

    expected: set[str] = {"tests/test_tools.py", "tools/checks.py"} if addon != "." else set()
    assert found == {(file, code) for file in expected for code in ("PT009", "PT027")}


PRIVATE_CALL = "def total(order: object) -> int:\n    return order._compute_total()  # type: ignore[attr-defined]\n"


@pytest.mark.usefixtures("real_ruff")
@pytest.mark.parametrize("addon", ["shop", "."])
def test_private_member_access_is_reported_outside_odoo_add_ons_only(tmp_path: Path, addon: str) -> None:
    under = "" if addon == "." else f"{addon}/"
    files = {
        f"{under}__init__.py": "",
        f"{under}__manifest__.py": '{"name": "Shop"}\n',
        f"{under}models/order.py": PRIVATE_CALL,
        f"{under}tests/test_order.py": PRIVATE_CALL,
    }
    if addon != ".":
        files |= {"tools/orders.py": PRIVATE_CALL, "tests/test_tools.py": PRIVATE_CALL}

    found = {file for file, code in checked_by_ruff(tmp_path, files) if code == "SLF001"}

    assert found == ({"tools/orders.py", "tests/test_tools.py"} if addon != "." else set())


ODOO_IDE_TYPE = 'import odoo\n\n\ndef partner_name(partner: "odoo.model.res_partner") -> str:\n    return partner.name\n'


@pytest.mark.usefixtures("real_ruff")
@pytest.mark.parametrize("addon", ["shop", "."])
def test_a_quoted_odoo_ide_type_is_left_quoted_in_odoo_add_ons_only(tmp_path: Path, addon: str) -> None:
    under = "" if addon == "." else f"{addon}/"
    files = {f"{under}__init__.py": "", f"{under}__manifest__.py": '{"name": "Shop"}\n', f"{under}models/partner.py": ODOO_IDE_TYPE}
    if addon != ".":
        files |= {"tools/partners.py": ODOO_IDE_TYPE}

    found = {file for file, code in checked_by_ruff(tmp_path, files) if code == "UP037"}

    assert found == ({"tools/partners.py"} if addon != "." else set())


@pytest.mark.usefixtures("real_ruff")
def test_an_import_used_only_in_annotations_may_stay_at_runtime(tmp_path: Path) -> None:
    files = {
        "app.py": (
            "from collections.abc import Callable\nfrom typing import cast\n\n"
            "from requests import Session\n\nfrom shop import Order\n\n\n"
            "def run(action: Callable[[], int], order: Order, session: Session) -> int:\n"
            "    return cast(int, action()) + order.total + len(session.headers)\n"
        ),
        "shop/__init__.py": "class Order:\n    total = 0\n",
    }

    assert not {code for _, code in checked_by_ruff(tmp_path, files) if code.startswith("TC")}


@pytest.mark.usefixtures("real_ruff")
def test_a_method_marked_as_an_override_keeps_its_parents_signature(tmp_path: Path) -> None:
    signature = "(self, flag: bool = False, id: int = 0, a: int = 0, b: int = 0, c: int = 0, unused: int = 0) -> int"
    body = f"    def method{signature}:\n        return flag + id + a + b + c\n"
    files = {
        "base.py": f"class Base:\n    def method{signature}:\n        return flag + id + a + b + c + unused\n",
        "plain.py": f"from base import Base\n\n\nclass Plain(Base):\n{body}",
        "marked.py": f"from typing import override\n\nfrom base import Base\n\n\nclass Marked(Base):\n    @override\n{body}",
    }
    rules = {"FBT001", "FBT002", "A002", "ARG002", "PLR0913", "PLR0917"}

    found = checked_by_ruff(tmp_path, files)

    assert {code for file, code in found if file == "plain.py"} >= rules
    assert not {code for file, code in found if file == "marked.py"} & rules


@pytest.mark.usefixtures("real_ruff")
def test_a_migration_folder_made_a_package_reports_the_name_odoo_requires(tmp_path: Path) -> None:
    files = {
        "shop/__init__.py": "",
        "shop/__manifest__.py": '{"name": "Shop"}\n',
        "shop/migrations/__init__.py": "",
        "shop/migrations/1.0/__init__.py": "",
        "shop/migrations/1.0/pre-migrate.py": MIGRATION,
    }

    assert ("shop/migrations/1.0/pre-migrate.py", "N999") in checked_by_ruff(tmp_path, files)


@pytest.mark.usefixtures("real_ruff")
def test_a_test_folder_that_is_also_an_odoo_add_on_keeps_the_exceptions_of_both(tmp_path: Path) -> None:
    files = {
        "tests/__init__.py": "",
        "tests/__manifest__.py": '{"name": "Tests"}\n',
        "tests/test_addon.py": "def test_addon() -> None:\n    assert True\n",
        "tests/sub/test_shop.py": UNITTEST_CHECK,
    }

    assert not {code for _, code in checked_by_ruff(tmp_path, files) if code in {"S101", "INP001", "PT009", "PT027"}}


@pytest.mark.usefixtures("real_ruff")
def test_a_migrations_folder_that_is_also_an_odoo_add_on_keeps_its_migrations_free_of_packages(tmp_path: Path) -> None:
    files = {
        "__init__.py": "",
        "__manifest__.py": '{"name": "Shop"}\n',
        "migrations/__init__.py": "",
        "migrations/__manifest__.py": '{"name": "Migrations"}\n',
        "migrations/1.0/pre-migrate.py": MIGRATION,
    }

    assert ("migrations/1.0/pre-migrate.py", "INP001") not in checked_by_ruff(tmp_path, files)


def test_a_folder_ruff_cannot_name_answers_unknown() -> None:
    with pytest.raises(InspectionUnknownError, match=r"Cannot name \./my app/tests/\*\* in a Ruff exception"):
        inspection.ruff_exceptions(["my app/tests/test_app.py"])


@pytest.mark.usefixtures("real_ruff")
def test_ruff_warns_of_no_rule_conflicting_with_its_formatter_or_another_rule(tmp_path: Path) -> None:
    settings = tmp_path / "ruff.toml"
    settings.write_text(inspection.ruff_settings("3.15", ["tests/test_app.py", "shop/__init__.py", "shop/__manifest__.py"]))
    (tmp_path / "app.py").write_text('"""App."""\n')
    environment = inspection.isolated_environment(tmp_path)

    for command in (["check", "--no-cache", "--exit-zero"], ["format", "--check", "--no-cache"]):
        result = inspection.run_quietly([*REAL_RUFF, *command, "--config", settings, "app.py"], tmp_path, environment)
        assert "warning" not in result.stderr


@pytest.mark.usefixtures("real_ruff")
def test_the_inspector_runs_the_ruff_its_package_pins(tmp_path: Path) -> None:
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    pinned = next(spec.removeprefix("ruff==") for spec in project["project"]["dependencies"] if spec.startswith("ruff=="))

    reported = inspection.run_quietly([*REAL_RUFF, "--version"], tmp_path).stdout

    assert reported.split() == ["ruff", pinned]


def test_ruff_settings_name_the_target_version() -> None:
    assert inspection.ruff_settings("3.13", []).startswith('target-version = "py313"\n')


@pytest.mark.parametrize(
    ("required", "target"),
    [
        (">=3.10", "3.10"),
        (">=3.12.4,<3.13", "3.12"),
        (">= 3.11, != 3.12.1", "3.11"),
        ("~=3.11.2", "3.11"),
        ("==3.13.*", "3.13"),
        (">3.10", "3.10"),
        (">=3.14.0a1", "3.14"),
        (">=3.10,>=3.12", "3.12"),
    ],
)
def test_ruff_targets_the_lowest_python_the_repository_supports(tmp_path: Path, required: str, target: str) -> None:
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "app"\nrequires-python = "{required}"\n')

    assert inspection.ruff_target_version(tmp_path, "3.15") == target


@pytest.mark.parametrize(
    "settings",
    [
        None,
        '[project]\nname = "app"\n',
        '[project]\nname = "app"\ndynamic = ["requires-python"]\n',
        '[project]\nrequires-python = ""\n',
        '[project]\nrequires-python = "<3.16"\n',
        '[tool.poetry.dependencies]\npython = "^3.10"\n',
        "[tool.ruff]\nline-length = 100\n",
    ],
)
def test_ruff_targets_the_interpreters_python_and_says_so_when_no_lowest_python_is_declared(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], settings: str | None
) -> None:
    if settings is not None:
        (tmp_path / "pyproject.toml").write_text(settings)

    assert inspection.ruff_target_version(tmp_path, "3.15") == "3.15"

    assert "Ruff targets the interpreter's Python 3.15: pyproject.toml declares no lowest Python" in capsys.readouterr().err


def test_a_declared_lowest_python_needs_no_note(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.10"\n')

    assert inspection.ruff_target_version(tmp_path, "3.15") == "3.10"

    assert "Ruff targets" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("settings", "said"),
    [
        ('[project]\nrequires-python = "python3"\n', r"Cannot read requires-python 'python3' in pyproject\.toml"),
        ('[project]\nrequires-python = ">=3.10,"\n', r"Cannot read requires-python '>=3\.10,'"),
        ("[project]\nrequires-python = 3.10\n", r"Cannot read requires-python in pyproject\.toml: it is not text"),
        ('project = "app"\n', r"Could not read the Python pyproject\.toml declares"),
        ("[project\n", r"Could not read the Python pyproject\.toml declares"),
    ],
)
def test_a_python_declaration_the_tool_cannot_read_answers_unknown(tmp_path: Path, settings: str, said: str) -> None:
    (tmp_path / "pyproject.toml").write_text(settings)

    with pytest.raises(InspectionUnknownError, match=said):
        inspection.ruff_target_version(tmp_path, "3.15")


@pytest.mark.parametrize(
    ("settings", "target"), [({"pyproject.toml": '[project]\nrequires-python = ">=3.10"\n'}, "py310"), ({}, "py315")]
)
def test_an_inspection_runs_ruff_for_the_lowest_python_the_repository_supports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: dict[str, str], target: str
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n", **settings})

    inspection.inspect_repository(repository, keep=True)

    assert (only_run_folder() / "ruff.toml").read_text().startswith(f'target-version = "{target}"\n')


DECLARED_PROJECT = '[project]\nname = "app"\nrequires-python = ">=3.13"\n'


def uv_findings_in(project: Path, files: dict[str, str]) -> list[inspection.Finding]:
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text)
    return inspection.uv_findings(project, sorted(files))


def found_where(findings: list[inspection.Finding]) -> set[tuple[str, str]]:
    return {(finding.file, finding.inspection) for finding in findings}


def test_a_repository_without_a_root_pyproject_gets_no_uv_finding_whatever_it_holds(tmp_path: Path) -> None:
    files = {"app.py": "", "requirements.txt": "", "Pipfile": "", "poetry.lock": "", "tool/pyproject.toml": "[tool.poetry]\n"}

    assert uv_findings_in(tmp_path, files) == []


def test_a_root_pyproject_without_a_uv_lock_is_a_finding_that_says_to_run_uv_lock(tmp_path: Path) -> None:
    (finding,) = uv_findings_in(tmp_path, {"pyproject.toml": DECLARED_PROJECT})

    assert (finding.file, finding.inspection) == ("pyproject.toml", "uv lock")
    assert "Run `uv lock` and commit uv.lock" in finding.description


ADD_REQUIRES_PYTHON = "Add requires-python under [project], such as '>=3.13'"
UNDO_DYNAMIC = 'Remove "requires-python" from dynamic under [project], and add requires-python under [project]'
NEW_PROJECT_TABLE = (
    "It has no [project] table, which uv needs with a name, a version and requires-python, such as [project] with "
    'name = "app", version = "0.1.0" and requires-python = ">=3.13"'
)


@pytest.mark.parametrize(
    ("settings", "fix"),
    [
        ('[project]\nname = "app"\n', ADD_REQUIRES_PYTHON),
        ('[project]\nrequires-python = ""\n', ADD_REQUIRES_PYTHON),
        ('[project]\nname = "app"\ndynamic = ["requires-python"]\n', UNDO_DYNAMIC),
        ("[tool.x]\n", NEW_PROJECT_TABLE),
    ],
)
def test_a_root_pyproject_without_requires_python_is_a_finding_whose_fix_leaves_settings_uv_can_lock(
    tmp_path: Path, settings: str, fix: str
) -> None:
    (finding,) = uv_findings_in(tmp_path, {"pyproject.toml": settings, "uv.lock": ""})

    assert (finding.file, finding.inspection) == ("pyproject.toml", "uv requires-python")
    assert fix in finding.description
    assert finding.description.endswith("then run `uv lock`.")


def test_a_pyproject_that_is_not_utf_8_answers_unknown_for_the_ruff_target_and_the_uv_rule(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_bytes(b'[project]\nname = "\xff"\nrequires-python = ">=3.13"\n')
    said = r"Could not read the Python pyproject\.toml declares"

    with pytest.raises(InspectionUnknownError, match=said):
        inspection.ruff_target_version(tmp_path, "3.15")
    with pytest.raises(InspectionUnknownError, match=said):
        inspection.uv_findings(tmp_path, ["pyproject.toml", "uv.lock"])


OTHER_MANAGERS = [
    ({"requirements.txt": ""}, ("requirements.txt", "uv pip-requirements"), "Run `uv add -r requirements.txt`"),
    (
        {"docker/requirements-dev.txt": ""},
        ("docker/requirements-dev.txt", "uv pip-requirements"),
        "`uv add -r docker/requirements-dev.txt`",
    ),
    ({"poetry.lock": ""}, ("poetry.lock", "uv poetry"), "run `uv lock`, then remove poetry.lock"),
    (
        {"pyproject.toml": f"{DECLARED_PROJECT}[tool.poetry]\nname = 'app'\n"},
        ("pyproject.toml", "uv poetry"),
        "run `uv lock`, then remove [tool.poetry] in pyproject.toml",
    ),
    ({"Pipfile": ""}, ("Pipfile", "uv pipenv"), "run `uv lock`, then remove Pipfile"),
    ({"Pipfile.lock": "{}"}, ("Pipfile.lock", "uv pipenv"), "run `uv lock`, then remove Pipfile.lock"),
]


@pytest.mark.parametrize(("files", "where", "fix"), OTHER_MANAGERS)
def test_pip_poetry_or_pipenv_settings_in_a_pyproject_repository_without_a_uv_lock_are_findings_that_name_the_uv_fix(
    tmp_path: Path, files: dict[str, str], where: tuple[str, str], fix: str
) -> None:
    findings = uv_findings_in(tmp_path, {"pyproject.toml": DECLARED_PROJECT} | files)

    assert found_where(findings) == {("pyproject.toml", "uv lock"), where}
    assert any(fix in finding.description for finding in findings if (finding.file, finding.inspection) == where)


@pytest.mark.parametrize("files", [files for files, _, _ in OTHER_MANAGERS])
def test_pip_poetry_or_pipenv_settings_beside_a_root_uv_lock_are_no_finding(tmp_path: Path, files: dict[str, str]) -> None:
    assert uv_findings_in(tmp_path, {"pyproject.toml": DECLARED_PROJECT, "uv.lock": ""} | files) == []


@pytest.mark.parametrize("poetry", ["false", '["app"]'])
def test_a_poetry_key_under_tool_that_is_not_a_table_is_not_reported_as_poetry_settings(tmp_path: Path, poetry: str) -> None:
    findings = uv_findings_in(tmp_path, {"pyproject.toml": f"{DECLARED_PROJECT}[tool]\npoetry = {poetry}\n"})

    assert found_where(findings) == {("pyproject.toml", "uv lock")}


def test_a_uv_finding_counts_in_its_own_file_or_wherever_the_change_set_touches_uv_settings(tmp_path: Path) -> None:
    files = sorted(["pyproject.toml", "app.py", "requirements.txt"])
    uv_findings_in(tmp_path, {"pyproject.toml": DECLARED_PROJECT, "app.py": "", "requirements.txt": ""})
    everything = {("pyproject.toml", "uv lock"), ("requirements.txt", "uv pip-requirements")}

    assert inspection.counted_uv_findings(tmp_path, files, ["app.py"], None) == []
    assert found_where(inspection.counted_uv_findings(tmp_path, files, ["requirements.txt"], None)) == {
        ("requirements.txt", "uv pip-requirements")
    }
    assert found_where(inspection.counted_uv_findings(tmp_path, files, None, None)) == everything
    lock_removed = inspection.Changes("base", ["app.py"], ["uv.lock"])
    assert found_where(inspection.counted_uv_findings(tmp_path, files, ["app.py"], lock_removed)) == everything
    unrelated = inspection.Changes("base", ["app.py"], ["old.py"])
    assert inspection.counted_uv_findings(tmp_path, files, ["app.py"], unrelated) == []


def test_an_inspection_reports_a_missing_uv_lock_in_the_pyproject_it_inspects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    monkeypatch.chdir(make_repository(tmp_path / "repo", {"app.py": "x = 1\n", "pyproject.toml": DECLARED_PROJECT}))

    assert inspection.main(["app.py"]) == 0
    capsys.readouterr()
    assert inspection.main(["pyproject.toml"]) == 1

    said = capsys.readouterr().out.splitlines()
    assert said[0].startswith("pyproject.toml:1:1: No uv.lock beside pyproject.toml")
    assert said[0].endswith("[uv lock]")
    assert said[1] == "1 finding in 1 named file of repo"


def uv_project_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: dict[str, str]) -> Path:
    repository = branched_repository(tmp_path, monkeypatch)
    for name, text in settings.items():
        (repository / name).write_text(text)
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "uv settings")
    git(repository, "branch", "-qf", "main")
    return repository


def lines_with(said: str, inspection_name: str) -> list[str]:
    return [line for line in said.splitlines() if line.endswith(f"[{inspection_name}]")]


def test_a_branch_that_only_deletes_uv_lock_fails_changed_without_launching_pycharm_and_fails_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = install_fake_pycharm(tmp_path, monkeypatch)
    repository = uv_project_branch(tmp_path, monkeypatch, {"pyproject.toml": DECLARED_PROJECT, "uv.lock": ""})
    git(repository, "rm", "-q", "uv.lock")
    git(repository, "commit", "-qm", "drop the lock")

    assert inspection.main(["--changed", "--base", "main"]) == 1
    said = capsys.readouterr().out
    assert len(lines_with(said, "uv lock")) == 1
    assert said.splitlines()[-1] == "1 finding in the uv settings of repo, whose branch removed uv.lock"
    assert launches(calls) == 0

    assert inspection.main(["--backlog", "--base", "main"]) == 1
    said = capsys.readouterr().out
    assert said.startswith(lines_with(said, "uv lock")[0])
    assert "backlog:" not in said


def test_a_branch_that_adds_a_requirements_file_without_a_uv_lock_blocks_on_every_uv_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = uv_project_branch(tmp_path, monkeypatch, {"pyproject.toml": DECLARED_PROJECT})
    (repository / "requirements.txt").write_text("requests\n")
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "pip again")

    assert inspection.main(["--changed", "--base", "main"]) == 1
    said = capsys.readouterr().out
    assert (len(lines_with(said, "uv lock")), len(lines_with(said, "uv pip-requirements"))) == (1, 1)

    assert inspection.main(["--backlog", "--base", "main"]) == 1
    said = capsys.readouterr().out
    assert "backlog:" not in said
    assert (len(lines_with(said, "uv lock")), len(lines_with(said, "uv pip-requirements"))) == (1, 1)


def test_a_branch_that_touches_no_uv_settings_leaves_an_old_uv_finding_in_the_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = uv_project_branch(tmp_path, monkeypatch, {"pyproject.toml": DECLARED_PROJECT})
    (repository / "app.py").write_text("x = 2\n")
    git(repository, "commit", "-qam", "unrelated")

    assert inspection.main(["--backlog", "--base", "main"]) == 0
    said = capsys.readouterr().out.splitlines()
    assert said[0] == "backlog: 1 finding in 1 untouched file, not blocking:"
    assert said[1].endswith("[uv lock]")


def test_ruff_settings_that_cannot_be_written_are_named_in_the_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})

    def refuse(*_: object) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(inspection, "ruff_settings", refuse)

    with pytest.raises(InspectionUnknownError, match=r"Could not write Ruff's settings for .* to .*ruff\.toml: .*No space left"):
        inspection.inspect_repository(repository)


@pytest.mark.usefixtures("real_ruff")
def test_ruff_reports_an_annotation_python_3_9_cannot_run_only_when_the_repository_supports_it(tmp_path: Path) -> None:
    files = {"app.py": "def first(values: list[int]) -> int | None:\n    return values[0] if values else None\n"}

    assert ("app.py", "FA102") in checked_by_ruff(tmp_path, files, version="3.9")
    assert ("app.py", "FA102") not in checked_by_ruff(tmp_path / "newer", files, version="3.10")


def test_ruff_findings_are_counted_with_pycharms_in_named_files_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "print(1)\n", "other.py": "print(2)\n", "notes.txt": "x\n"})
    monkeypatch.chdir(repository)

    assert inspection.main(["--keep", "app.py"]) == 1

    assert capsys.readouterr().out == "app.py:1:1: `print` found [Ruff T201]\n1 finding in 1 named file of repo\n"
    (run,) = (tmp_path / "inspector-home" / "runs").iterdir()
    assert ruff_checked(run) == ["app.py", f"{PLANTED_FOLDER}/{RUFF_PROOF[0]}"]


def test_a_file_ruffs_formatter_would_change_is_a_finding_in_named_files_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    files = {
        "app.py": "x = 1\nVALUE = [1,2]\n",
        "other.py": "VALUE = [3,4]\n",
        "pyproject.toml": f"{DECLARED_PROJECT}[tool.x]\nv = [1,2]\n",
        "uv.lock": "",
    }
    monkeypatch.chdir(make_repository(tmp_path / "repo", files))

    assert inspection.main(["--keep", "app.py", "pyproject.toml"]) == 1

    assert capsys.readouterr().out == (
        "app.py:2:1: File would be reformatted [Ruff unformatted]\n1 finding in 2 named files of repo\n"
    )
    (run,) = (tmp_path / "inspector-home" / "runs").iterdir()
    assert ruff_formatted(run) == ["app.py", f"{PLANTED_FOLDER}/{RUFF_FORMAT_PROOF[0]}"]
    assert ruff_checked(run) == ["app.py", "pyproject.toml", f"{PLANTED_FOLDER}/{RUFF_PROOF[0]}"]


def test_a_file_ruffs_formatter_would_change_is_backlog_when_untouched_and_counts_when_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "lib" / "util.py").write_text("z = [3,4]\n")
    git(repository, "commit", "-qam", "base format")
    git(repository, "branch", "-qf", "main")
    (repository / "old.py").write_text("y = 3\n")
    git(repository, "commit", "-qam", "touch a clean file")

    assert inspection.main(["--backlog", "--base", "main"]) == 0
    assert capsys.readouterr().out == (
        "backlog: 1 finding in 1 untouched file, not blocking:\n"
        "lib/util.py:1:1: File would be reformatted [Ruff unformatted]\n"
        "clean: 1 touched file of repo, whole project inspected\n"
    )

    (repository / "lib" / "util.py").write_text("z = [4,5]\n")
    assert inspection.main(["--changed", "--base", "main"]) == 1
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "lib/util.py:1:1: File would be reformatted [Ruff unformatted]",
        "1 finding in 2 changed files of repo",
    ]


@pytest.mark.usefixtures("real_ruff")
def test_ruffs_formatter_holds_files_to_double_quotes_and_the_catalogs_line_length(tmp_path: Path) -> None:
    fits = f"RESULT = max({'a' * 58}, {'b' * 59})\n"
    files = {
        "formatted.py": 'VALUE = "double"\n',
        "quoted.py": "FIRST = 1\nVALUE = 'single'\n",
        "fits.py": fits,
        "long.py": fits.replace("b" * 59, "b" * 60),
        "broken.py": "def broken(:\n",
        "pyproject.toml": "[project]\nname='x'\n",
    }
    assert len(fits.removesuffix("\n")) == tomllib.loads(RUFF_RULES.read_text())["line-length"]

    found = {(file, code) for file, code in checked_by_ruff(tmp_path, files) if code in {"unformatted", "Q000", "invalid-syntax"}}

    assert found == {
        ("quoted.py", "unformatted"),
        ("quoted.py", "Q000"),
        ("long.py", "unformatted"),
        ("broken.py", "invalid-syntax"),
    }


@pytest.mark.usefixtures("real_ruff")
def test_ruffs_formatter_names_the_first_line_it_would_change_and_leaves_syntax_errors_to_the_linter(tmp_path: Path) -> None:
    run = run_in(tmp_path / "run")
    run.project.mkdir()
    (run.project / "app.py").write_text("FIRST = 1\nSECOND = 2\nVALUE = [1,2]\n")
    (run.project / "broken.py").write_text("def broken(:\n")
    inspection.plant_proofs(run.project, GENERAL)
    settings = run.folder / "ruff.toml"
    settings.write_text(inspection.ruff_settings("3.15", ["app.py", "broken.py"]))

    findings = [str(finding) for finding in inspection.ruff_findings(run, settings, ["app.py", "broken.py"])]

    assert [finding for finding in findings if finding.startswith("app.py:")] == [
        "app.py:3:12: File would be reformatted [Ruff unformatted]"
    ]
    # The formatter reports a file it cannot parse as the linter does, and only the linter's report is kept.
    assert [finding for finding in findings if finding.startswith("broken.py:")] == [
        "broken.py:1:12: Expected a parameter or the end of the parameter list [Ruff invalid-syntax]",
        "broken.py:2:1: unexpected EOF while parsing [Ruff invalid-syntax]",
    ]


UNPARSED_APP = (
    "{'code': 'invalid-syntax', 'message': 'Expected an expression', 'filename': str(pathlib.Path.cwd() / 'app.py'), "
    "'location': {'row': 1, 'column': 5}}"
)
PLANTED_REPORT = (
    "{'code': %r, 'message': 'planted', 'filename': str(pathlib.Path.cwd() / '%s/%s'), 'location': {'row': 1, 'column': 1}}"
)


def ruff_that_cannot_parse_app(said: str) -> str:
    planted_lint = PLANTED_REPORT % ("T201", PLANTED_FOLDER, RUFF_PROOF[0])
    planted_format = PLANTED_REPORT % ("unformatted", PLANTED_FOLDER, RUFF_FORMAT_PROOF[0])
    return (
        "import json, pathlib, sys\n"
        'if sys.argv[1] == "check":\n'
        f"    print(json.dumps([{planted_lint}, {UNPARSED_APP}]))\n"
        "else:\n"
        f"    print(json.dumps([{planted_format}, {UNPARSED_APP}]))\n"
        f"    sys.stderr.write({said!r})\n"
        "    sys.exit(2)\n"
    )


@pytest.mark.parametrize("said", ["", "error: Failed to format other.py"])
def test_the_formatters_exit_2_is_excused_only_for_files_the_linter_also_cannot_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    run = run_in(tmp_path / "run")
    run.project.mkdir()
    (run.project / "app.py").write_text("x = \n")
    inspection.plant_proofs(run.project, GENERAL)
    monkeypatch.setattr(inspection, "RUFF", (sys.executable, "-I", "-c", ruff_that_cannot_parse_app(said)))
    settings = run.folder / "ruff.toml"
    settings.write_text(inspection.ruff_settings("3.15", ["app.py"]))

    if said:
        with pytest.raises(
            InspectionUnknownError, match=r"Ruff could not check the format of .*: error: Failed to format other\.py"
        ):
            inspection.ruff_findings(run, settings, ["app.py"])
    else:
        found = inspection.ruff_findings(run, settings, ["app.py"])
        assert [str(finding) for finding in found if finding.file == "app.py"] == [
            "app.py:1:5: Expected an expression [Ruff invalid-syntax]"
        ]


FORMAT_PROOF_FOUND = (
    "import json, pathlib; print(json.dumps([{'code': '%s', 'message': 'File would be reformatted', 'filename': "
    f"str(pathlib.Path.cwd() / '{PLANTED_FOLDER}/{RUFF_FORMAT_PROOF[0]}'), 'location': {{'row': 1, 'column': 1}}}}]))"
)


FORMAT_PROOF_AND_UNPARSED_APP = (
    f"import json, pathlib; print(json.dumps([{PLANTED_REPORT % ('unformatted', PLANTED_FOLDER, RUFF_FORMAT_PROOF[0])}, "
    f"{UNPARSED_APP}]))"
)


@pytest.mark.parametrize(
    ("formatter", "said"),
    [
        ("print('[]')", r"Ruff did not catch its planted mistake in inspect-python-planted-mistakes/ruff_format_proof\.py"),
        ("sys.stderr.write('format failed'); sys.exit(2)", r"Ruff could not check .*: format failed"),
        (f"{FORMAT_PROOF_FOUND % 'unformatted'}; sys.exit(2)", r"Ruff could not check the format of .*without naming a file"),
        (f"{FORMAT_PROOF_AND_UNPARSED_APP}; sys.exit(2)", r"its formatter could not parse app\.py, which its linter parsed"),
        (
            f"{FORMAT_PROOF_AND_UNPARSED_APP}; sys.stderr.write('format failed'); sys.exit(2)",
            r"Ruff could not check .*: format failed",
        ),
        (FORMAT_PROOF_FOUND % "E501", r"Ruff's formatter wrote a report this tool cannot read: Ruff E501"),
        ("print('not json'); sys.exit(1)", r"Ruff could not check "),
        ("sys.exit(3)", r"Ruff could not check "),
    ],
)
def test_a_ruff_format_check_that_proves_nothing_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, formatter: str, said: str
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    script = f"import sys\nif sys.argv[1] == 'check':\n    exec({FAKE_RUFF!r})\n{formatter}\n"
    monkeypatch.setattr(inspection, "RUFF", (sys.executable, "-I", "-c", script))

    with pytest.raises(InspectionUnknownError, match=said):
        inspection.inspect_repository(repository)


def test_ruff_findings_in_untouched_files_are_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = branched_repository(tmp_path, monkeypatch)
    (repository / "lib" / "util.py").write_text("print(3)\n")
    git(repository, "commit", "-qam", "base print")
    git(repository, "branch", "-qf", "main")
    (repository / "old.py").write_text("y = 3\n")
    git(repository, "commit", "-qam", "touch a clean file")

    assert inspection.main(["--backlog", "--base", "main"]) == 0
    assert capsys.readouterr().out == (
        "backlog: 1 finding in 1 untouched file, not blocking:\n"
        "lib/util.py:1:1: `print` found [Ruff T201]\n"
        "clean: 1 touched file of repo, whole project inspected\n"
    )

    (repository / "lib" / "util.py").write_text("print(4)\n")
    assert inspection.main(["--changed", "--base", "main"]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "1 finding in 2 changed files of repo"


@pytest.mark.usefixtures("real_ruff")
def test_real_ruff_findings_decide_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    monkeypatch.chdir(make_repository(tmp_path / "repo", {"app.py": "print(1)\n"}))

    assert inspection.main([]) == 1

    out = capsys.readouterr().out.splitlines()
    assert "app.py:1:1: `print` found [Ruff T201]" in out
    assert out[-1].endswith(" findings")


@pytest.mark.parametrize(
    ("script", "said"),
    [
        ("print('[]')", r"Ruff did not catch its planted mistake in inspect-python-planted-mistakes/ruff_proof\.py"),
        ("import sys; sys.stderr.write('ruff failed'); sys.exit(2)", r"Ruff could not check .*: ruff failed"),
        ("print('not json')", r"Ruff wrote a report this tool cannot read"),
        ("print('[{\"code\": null}]')", r"Ruff wrote a report this tool cannot read"),
    ],
)
def test_a_ruff_run_that_proves_nothing_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, said: str
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    repository = make_repository(tmp_path / "repo", {"app.py": "x = 1\n"})
    monkeypatch.setattr(inspection, "RUFF", (sys.executable, "-I", "-c", script))

    with pytest.raises(InspectionUnknownError, match=said):
        inspection.inspect_repository(repository)


@pytest.mark.usefixtures("real_ruff")
def test_a_python_version_the_pinned_ruff_does_not_know_answers_unknown(tmp_path: Path) -> None:
    with pytest.raises(InspectionUnknownError, match=r"(?s)Ruff could not check .*py399"):
        checked_by_ruff(tmp_path, {"app.py": "x = 1\n"}, version="3.99")


def test_a_notebook_finding_names_its_cell(tmp_path: Path) -> None:
    problem = {
        "code": "T201",
        "message": "`print` found",
        "filename": str(tmp_path / "a.ipynb"),
        "location": {"row": 1, "column": 1},
    }

    finding = inspection.ruff_finding(tmp_path, problem | {"cell": 2})

    assert str(finding) == "a.ipynb:1:1: cell 2: `print` found [Ruff T201]"


@pytest.mark.parametrize(("code", "message"), [(None, "`print` found"), ("T201", None), (["T201"], "`print` found")])
def test_a_ruff_problem_whose_rule_or_message_is_not_text_is_not_read(tmp_path: Path, code: object, message: object) -> None:
    problem = {"code": code, "message": message, "filename": str(tmp_path / "a.py"), "location": {"row": 1, "column": 1}}

    with pytest.raises(TypeError, match="is not text"):
        inspection.ruff_finding(tmp_path, problem)


FAKE_DOWNLOADS = """#!/bin/bash
# Stands in for curl: writes what JetBrains would answer for each address, or fails as an unreachable host does.
[[ -e {failing} ]] && {{ echo "curl: (6) Could not resolve host" >&2; exit 6; }}
while [[ $# -gt 0 ]]; do case $1 in -o) out=$2; shift 2 ;; https://*) url=$1; shift ;; *) shift ;; esac; done
case $url in
    *products/releases*) printf '%s' '{release}' >"$out" ;;
    *checksum*) printf '%s  PyCharm.dmg\\n' {checksum} >"$out" ;;
    *) printf 'disk image' >"$out" ;;
esac
"""
FAKE_DISK_IMAGES = """#!/bin/bash
# Stands in for hdiutil. Attaching copies the prepared app into the mount point, lists the image as attached at its real path
# and answers that /dev/disk99 holds it; info lists the images in attached.plist; detach records the device it was given,
# and fails while busy exists. With unlisted, an attach is not listed; with info-fails, info lists and then exits 1.
case $1 in
    attach)
        ditto {app} "${{@: -3:1}}/PyCharm.app" && cat {tools}/attach.plist
        [[ -e {tools}/unlisted ]] && exit 0
        image="<key>image-path</key><string>$(pwd -P)/${{@: -1}}</string>"
        entity='<key>system-entities</key><array><dict><key>dev-entry</key><string>/dev/disk99</string></dict></array>'
        printf '<plist version="1.0"><dict><key>images</key><array><dict>%s%s</dict></array></dict></plist>' "$image" "$entity" \
            >{tools}/attached.plist ;;
    info) cat {tools}/attached.plist && [[ ! -e {tools}/info-fails ]] ;;
    detach)
        echo "$2" >>{tools}/detached
        [[ ! -e {tools}/busy ]] || {{ echo "hdiutil: couldn't unmount: Resource busy" >&2; exit 16; }} ;;
esac
"""


def fake_disk_images(tools: Path, app: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools.mkdir(exist_ok=True)
    entities = [{"dev-entry": "/dev/disk99"}, {"dev-entry": "/dev/disk99s2", "mount-point": "mount"}]
    (tools / "attach.plist").write_bytes(plistlib.dumps({"system-entities": entities}))
    say_attached(tools, {})
    (tools / "hdiutil").write_text(FAKE_DISK_IMAGES.format(app=shlex.quote(str(app)), tools=shlex.quote(str(tools))))
    (tools / "hdiutil").chmod(0o755)
    monkeypatch.setattr(inspection, "HDIUTIL", str(tools / "hdiutil"))
    return tools


def say_attached(tools: Path, images: dict[str, str]) -> None:
    attached = [{"image-path": image, "system-entities": [{"dev-entry": device}]} for image, device in images.items()]
    (tools / "attached.plist").write_bytes(plistlib.dumps({"images": attached}))


def detached(tools: Path) -> list[str]:
    return (tools / "detached").read_text().splitlines() if (tools / "detached").exists() else []


def downloadable_pycharm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home, tools, prepared = tmp_path / "inspector-home", tmp_path / "tools", tmp_path / "prepared" / "PyCharm.app"
    (home / "runs").mkdir(parents=True)
    write_build(prepared, inspection.PYCHARM_BUILD)
    (prepared / "Contents" / "bin").mkdir()
    (prepared / "Contents" / "bin" / "inspect.sh").write_text("#!/bin/sh\n")
    (prepared / "Contents" / "bin" / "inspect.sh").chmod(0o755)
    link = {"link": "https://download.invalid/PyCharm.dmg", "checksumLink": "https://download.invalid/checksum"}
    release = json.dumps({"PCP": [{"build": inspection.PYCHARM_BUILD, "downloads": {"macM1": link, "mac": link}}]})
    tools.mkdir(exist_ok=True)
    fakes = {
        "curl": FAKE_DOWNLOADS.format(
            failing=shlex.quote(str(tmp_path / "offline")),
            release=release,
            checksum=hashlib.sha256(b"disk image").hexdigest(),
        ),
    }
    fake_disk_images(tools, prepared, monkeypatch)
    for name, script in fakes.items():
        (tools / name).write_text(script)
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.delenv("INSPECT_PYTHON_PYCHARM", raising=False)
    monkeypatch.setattr(inspection, "INSPECTOR_HOME", home)
    monkeypatch.setattr(inspection, "PYCHARM", home / "ides" / inspection.PYCHARM_BUILD / "PyCharm.app")
    return home


def staging_left_by_the_previous_installer(home: Path) -> Path:
    staging = home / ".pycharm-install"
    staging.mkdir()
    (staging / ".DS_Store").write_bytes(b"\0\0\0\1Bud1")
    (staging / "PyCharm.dmg").write_bytes(b"cut short")
    return staging


@pytest.mark.skipif(sys.platform != "darwin", reason="the PyCharm installer runs on macOS only")
def test_staging_an_earlier_installer_left_unmarked_neither_blocks_a_new_build_nor_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = downloadable_pycharm(tmp_path, monkeypatch)
    staging = staging_left_by_the_previous_installer(home)

    with inspection.exclusive_setup() as setup:
        inspection.install_pinned_inspector(setup)

    assert inspection.is_pycharm_build(inspection.PYCHARM, inspection.PYCHARM_BUILD)
    assert sorted(path.name for path in staging.iterdir()) == [".DS_Store", "PyCharm.dmg"]
    assert list((home / "runs").iterdir()) == []
    assert detached(tmp_path / "tools") == ["/dev/disk99"]


@pytest.mark.skipif(sys.platform != "darwin", reason="the PyCharm installer runs on macOS only")
def test_the_installer_detaches_only_a_disk_image_hdiutil_lists_as_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    downloadable_pycharm(tmp_path, monkeypatch)
    (tmp_path / "tools" / "unlisted").touch()

    with inspection.exclusive_setup() as setup:
        inspection.install_pinned_inspector(setup)

    assert inspection.is_pycharm_build(inspection.PYCHARM, inspection.PYCHARM_BUILD)
    assert detached(tmp_path / "tools") == []


@pytest.mark.skipif(sys.platform != "darwin", reason="the PyCharm installer runs on macOS only")
def test_an_install_asks_hdiutil_nothing_beyond_the_time_a_sweep_allows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = downloadable_pycharm(tmp_path, monkeypatch)
    monkeypatch.setattr(inspection, "HOUSEKEEPING_SECONDS", 0)

    with inspection.exclusive_setup() as setup:
        inspection.install_pinned_inspector(setup)

    (staging,) = (home / "runs").iterdir()
    assert inspection.is_pycharm_build(inspection.PYCHARM, inspection.PYCHARM_BUILD)
    assert detached(tmp_path / "tools") == []
    assert (staging / inspection.ATTACHED_IMAGE).read_text() == "/dev/disk99\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="the PyCharm installer runs on macOS only")
def test_a_failed_download_answers_unknown_and_leaves_no_staging_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = downloadable_pycharm(tmp_path, monkeypatch)
    (tmp_path / "offline").touch()

    with inspection.exclusive_setup() as setup, pytest.raises(InspectionUnknownError, match="Could not resolve host"):
        inspection.install_pinned_inspector(setup)

    assert not os.path.lexists(inspection.PYCHARM)
    assert list((home / "runs").iterdir()) == []


def test_an_app_at_the_pinned_path_that_is_not_the_pinned_build_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloadable_pycharm(tmp_path, monkeypatch)
    write_build(inspection.PYCHARM, "1.2")

    with inspection.exclusive_setup() as setup, pytest.raises(InspectionUnknownError, match="not an inspectable"):
        inspection.install_pinned_inspector(setup)


def abandoned_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: str = "/dev/disk99") -> tuple[Path, Path]:
    install_fake_pycharm(tmp_path, monkeypatch)
    tools = fake_disk_images(tmp_path / "tools", inspection.PYCHARM, monkeypatch)
    staging = made_run_folder(inspection.INSPECTOR_HOME / "runs", "install.abandoned")
    (staging / "PyCharm.dmg").write_bytes(b"disk image")
    (staging / "mount").mkdir()
    (staging / inspection.ATTACHED_IMAGE).write_text(f"{device}\n")
    return staging, tools


def test_a_sweep_detaches_the_disk_image_an_abandoned_install_recorded_before_removing_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch)
    say_attached(tools, {str(staging / "PyCharm.dmg"): "/dev/disk99"})

    inspection.sweep_before_a_run()

    assert detached(tools) == ["/dev/disk99"]
    assert not staging.exists()


def test_a_failed_hdiutil_info_never_reads_as_no_image_attached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch)
    (tools / "info-fails").touch()

    inspection.sweep_before_a_run()

    assert detached(tools) == []
    assert (staging / inspection.ATTACHED_IMAGE).is_file()


def test_an_empty_disk_image_record_is_never_acted_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch, device="")
    say_attached(tools, {str(staging / "PyCharm.dmg"): ""})

    inspection.sweep_before_a_run()

    assert detached(tools) == []
    assert (staging / inspection.ATTACHED_IMAGE).is_file()


def test_a_folder_that_lost_the_inspectors_mark_after_the_listing_detaches_no_image_it_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch)
    say_attached(tools, {str(staging / "PyCharm.dmg"): "/dev/disk99"})
    read_marker = inspection.marker_time

    def mark_lost_once_opened(folder: int, marker: str) -> float | None:
        if marker == inspection.KEPT_MARKER and (staging / inspection.MADE_MARKER).exists():
            (staging / inspection.MADE_MARKER).unlink()
        return read_marker(folder, marker)

    monkeypatch.setattr(inspection, "marker_time", mark_lost_once_opened)
    inspection.sweep_before_a_run()

    assert detached(tools) == []
    assert staging.is_dir()


def test_a_disk_image_reached_through_a_link_in_the_folder_is_not_detached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere.dmg"
    elsewhere.write_bytes(b"another disk image")
    (staging / "PyCharm.dmg").unlink()
    (staging / "PyCharm.dmg").symlink_to(elsewhere)
    say_attached(tools, {str(elsewhere.resolve()): "/dev/disk99"})

    inspection.sweep_before_a_run()

    assert detached(tools) == []


def test_a_recorded_disk_image_that_will_not_detach_keeps_its_folder_and_is_named_by_every_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch)
    say_attached(tools, {str(staging / "PyCharm.dmg"): "/dev/disk99"})
    (tools / "busy").touch()

    inspection.sweep_before_a_run()
    first = capsys.readouterr().err
    inspection.sweep_before_a_run()
    second = capsys.readouterr().err

    named = "the disk image /dev/disk99 attached there did not detach: hdiutil: couldn't unmount"
    assert detached(tools) == ["/dev/disk99", "/dev/disk99"]
    assert (staging / inspection.MADE_MARKER).is_file()
    assert named in first
    assert named in second


@pytest.mark.parametrize(
    ("device", "attached_from"),
    [("/dev/disk99", "elsewhere/PyCharm.dmg"), ("/dev/disk7", "install.abandoned/PyCharm.dmg")],
    ids=["another image on the recorded device", "this image on another device"],
)
def test_a_sweep_never_detaches_what_the_install_folder_did_not_record_as_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: str, attached_from: str
) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch, device="/dev/disk99")
    say_attached(tools, {str(staging.parent / attached_from): device})

    inspection.sweep_before_a_run()

    assert detached(tools) == []


def cut_short(tools: Path) -> None:
    (tools / "attached.plist").write_bytes(b"<?xml version")


def unlisted(tools: Path) -> None:
    (tools / "attached.plist").unlink()


@pytest.mark.parametrize("list_attached", [cut_short, unlisted], ids=["an unreadable list", "a failed hdiutil info"])
def test_a_sweep_that_cannot_tell_whether_a_recorded_image_is_attached_keeps_the_record_and_the_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], list_attached: Callable[[Path], None]
) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch)
    list_attached(tools)

    inspection.sweep_before_a_run()

    assert (staging / inspection.ATTACHED_IMAGE).read_text() == "/dev/disk99\n"
    assert (staging / "PyCharm.dmg").read_bytes() == b"disk image"
    assert detached(tools) == []
    assert "could not tell whether the disk image /dev/disk99 recorded there is still attached" in capsys.readouterr().err


def test_a_sweep_spends_one_time_limit_on_disk_images_and_keeps_the_folders_it_did_not_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch)
    second = made_run_folder(staging.parent, "install.second")
    (second / inspection.ATTACHED_IMAGE).write_text("/dev/disk98\n")
    say_attached(tools, {str(staging / "PyCharm.dmg"): "/dev/disk99", str(second / "PyCharm.dmg"): "/dev/disk98"})
    monkeypatch.setattr(inspection, "HOUSEKEEPING_SECONDS", 0)

    inspection.sweep_before_a_run()

    assert detached(tools) == []
    assert staging.is_dir()
    assert second.is_dir()
    unanswered = capsys.readouterr().err.count("gave no answer within the 0 seconds a sweep has for disk images")
    assert unanswered == len([staging, second])


def test_a_sweep_never_waits_on_a_pipe_at_the_disk_image_records_name_and_keeps_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    staging, tools = abandoned_install(tmp_path, monkeypatch)
    (staging / inspection.ATTACHED_IMAGE).unlink()
    os.mkfifo(staging / inspection.ATTACHED_IMAGE)
    sweep = threading.Thread(target=inspection.sweep_before_a_run, daemon=True)

    sweep.start()
    sweep.join(timeout=60)

    assert not sweep.is_alive()
    assert stat.S_ISFIFO((staging / inspection.ATTACHED_IMAGE).lstat().st_mode)
    assert detached(tools) == []
    assert "could not read the disk image recorded there: it is not a regular file" in capsys.readouterr().err


def stuck_folder_with_an_unreadable_part(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    install_fake_pycharm(tmp_path, monkeypatch)
    stuck = made_run_folder(inspection.INSPECTOR_HOME / "runs", "stuck")
    (stuck / "unreadable").mkdir()
    (stuck / "unreadable" / "data").write_bytes(bytes(1024 * 1024))
    (stuck / "unreadable").chmod(0)
    return stuck


@pytest.mark.skipif(sys.platform != "darwin", reason="the inspector runs on macOS only and reads its du's messages")
def test_a_size_du_could_only_partly_read_is_reported_as_at_least_and_names_what_it_could_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stuck = stuck_folder_with_an_unreadable_part(tmp_path, monkeypatch)
    try:
        inspection.sweep_before_a_run()
    finally:
        (stuck / "unreadable").chmod(0o755)

    said = capsys.readouterr().err
    assert "1 inspection folder in" in said
    assert "holding at least 0 MB in all; stuck/unreadable could not be read" in said


DU_THAT_NOTES_THE_HOMES_LOCK = """#!{python} -I
import fcntl, os, pathlib, sys
home = os.open({home!r}, os.O_RDONLY)
try:
    fcntl.flock(home, fcntl.LOCK_EX | fcntl.LOCK_NB)
    pathlib.Path({note!r}).write_text("free")
except BlockingIOError:
    pathlib.Path({note!r}).write_text("held")
print("2048\\ttotal")
"""


def test_the_size_of_what_a_sweep_left_is_read_only_once_the_homes_lock_is_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stuck = stuck_folder_with_an_unreadable_part(tmp_path, monkeypatch)
    du, note = tmp_path / "du", tmp_path / "lock-during-du"
    du.write_text(DU_THAT_NOTES_THE_HOMES_LOCK.format(python=sys.executable, home=str(inspection.INSPECTOR_HOME), note=str(note)))
    du.chmod(0o755)
    monkeypatch.setattr(inspection, "DU", str(du))
    try:
        with inspection.exclusive_setup() as setup:
            inspection.sweep_before_a_run(setup)
            reported_under_the_lock = "could not be removed" in capsys.readouterr().err
    finally:
        (stuck / "unreadable").chmod(0o755)

    assert not reported_under_the_lock
    assert note.read_text() == "free"
    assert "holding 2 MB in all" in capsys.readouterr().err


def test_a_size_du_cannot_read_in_time_is_reported_as_unread_and_the_sweep_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stuck = stuck_folder_with_an_unreadable_part(tmp_path, monkeypatch)

    def never_answers(
        command: list[str],
        _folder: Path,
        _until: float,
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, inspection.HOUSEKEEPING_SECONDS)

    monkeypatch.setattr(inspection, "housekeeping", never_answers)
    try:
        inspection.sweep_before_a_run()
    finally:
        (stuck / "unreadable").chmod(0o755)

    assert f"their size could not be read within {inspection.HOUSEKEEPING_SECONDS} seconds" in capsys.readouterr().err


def build_numbers(build: str) -> tuple[int, ...]:
    return tuple(int(part) for part in build.split("."))


@pytest.mark.parametrize(
    ("fix_build", "issue", "workaround"),
    [
        (
            inspection.PY_93208_FIX_BUILD,
            "PY-93208",
            "the shared pool sizing, FEWEST_SHARED_POOL_WORKERS, MOST_SHARED_POOL_WORKERS and SPARE_SHARED_POOL_WORKERS",
        ),
        (inspection.PY_94503_FIX_BUILD, "PY-94503", "the interpreter registered before launch, register_private_sdk"),
    ],
)
def test_the_pinned_pycharm_predates_each_fix_a_workaround_waits_for(fix_build: str, issue: str, workaround: str) -> None:
    assert build_numbers(inspection.PYCHARM_BUILD) < build_numbers(fix_build), (
        f"The PyCharm pin {inspection.PYCHARM_BUILD} has reached build {fix_build}, which holds JetBrains' fix for {issue}. "
        f"Remove {workaround} in this pull request, and verify that inspections still answer without it."
    )


MAIN_AT_017C3BE = (
    "skills/harness-test/scripts/tester/harness.py:416:5: Function 'recorded_runs' is too large to analyse "
    "[PyUnboundLocalVariableInspection]"
)


def test_the_function_main_reported_too_large_at_017c3be_is_named_as_unchecked_not_reported_as_a_finding(tmp_path: Path) -> None:
    problem = pycharm_problem("skills/harness-test/scripts/tester/harness.py", 416, inspection.UNBOUND_LOCAL)
    problem |= {"offset": 4, "description": "Function 'recorded_runs' is too large to analyse"}
    findings = read_findings(write_pycharm_results(tmp_path, [problem]))

    assert [str(finding) for finding in findings] == [MAIN_AT_017C3BE]
    assert [inspection.unanalysed_function(finding) for finding in findings] == [
        "skills/harness-test/scripts/tester/harness.py:416 recorded_runs"
    ]


def test_a_run_with_a_function_pycharm_gave_up_on_prints_its_other_findings_and_answers_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_pycharm(tmp_path, monkeypatch)
    gave_up = ("app.py", 1, inspection.UNBOUND_LOCAL, None, "Function `build` is too large to analyse")
    set_reports(tmp_path, [*planted_reports(), gave_up, ("app.py", 2, "ExampleInspection", None)])
    monkeypatch.chdir(make_repository(tmp_path / "repo", {"app.py": "def build() -> None:\n    pass\n"}))

    exit_code = inspection.main([])
    said = capsys.readouterr()

    assert exit_code == inspection.UNKNOWN_EXIT
    assert said.out.splitlines() == ["app.py:2:1: ExampleInspection [ExampleInspection]"]
    assert "UNKNOWN: PyCharm gave up analysing app.py:1 build and did not check it" in said.err


def test_an_unbound_local_variable_pycharm_did_find_stays_a_finding() -> None:
    found = Finding("app.py", 3, 5, inspection.UNBOUND_LOCAL, "Local variable 'total' might be referenced before assignment")

    assert inspection.unanalysed_function(found) is None
