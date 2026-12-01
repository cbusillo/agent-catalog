import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
import zipfile
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode
from xml.etree import ElementTree

PACKAGE = Path(__file__).resolve().parent
PYCHARM_BUILD = "263.8311.32"
INSPECTOR_HOME = Path(os.environ.get("INSPECT_PYTHON_HOME", Path.home() / ".cache" / "inspect-python")).resolve()
PYCHARM = Path(os.environ.get("INSPECT_PYTHON_PYCHARM") or INSPECTOR_HOME / "ides" / PYCHARM_BUILD / "PyCharm.app")
INSPECTOR = PYCHARM / "Contents" / "bin" / "inspect.sh"
PASSED_ENVIRONMENT = ("PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")
INSPECTOR_TIMEOUT_SECONDS = 900
PROFILE_TEMPLATE = PACKAGE / "profile.xml"
STORED_PROOFS = PACKAGE / "proofs.toml"
PLANTED_FOLDER = "inspect-python-planted-mistakes"
ANALYZED_LINE_PREFIX = "Analyzing code in …/"
SDK_REFRESH_LOGGER = "#com.jetbrains.python.sdk.PythonSdkUpdater$Trigger"
LOG_RECORD = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \[\s*\d+]\s+[A-Z]+ - (.*)$")
SDK_REFRESH_RECORD = re.compile(
    r"#c\.j\.p\.s\.PythonSdkUpdater\$Trigger - (Starting|Finishing) SDK refresh for '(.*?)' "
    r"(?:triggered by|originally scheduled at) "
)
ANALYSIS_STARTED = "STDOUT - Scanning scope…"
ANALYSIS_FINISHED = "STDOUT - Done."
LAUNCH_RECORDS = (
    "IDE STARTED",
    "args: inspect ",
    f"Level DEBUG is set for the following category: {SDK_REFRESH_LOGGER}",
    "IDE SHUTDOWN",
)
PACKAGE_READ_REFRESH = "PythonSdkUpdateProjectActivityKt$refreshPaths$"
MODULE_SETTINGS_APPLIED = re.compile(r"JpsProjectModelSynchronizer - Attempt \d+: Changes were successfully applied")
MODULES_REBUILT = re.compile(r"EntitiesOrphanageImpl - Update orphanage\. (\d+) modules added")
SDK_IN_GLOBAL_MODEL = re.compile(
    r"GlobalWorkspaceModel - Global model updated .*?: (?:Adding SDK: (.*) Python SDK$|Modifying SDK SdkId\(name=(.*), type=)"
)
SCAN_STARTED = re.compile(r"UnindexedFilesScanner - \[\w+] scanning stage \(scanning id=(\d+)\)")
SCAN_FINISHED = re.compile(r"UnindexedFilesScannerExecutor - \[\w+] Task finished \(scanning id=(\d+)\)")
DUMB_MODE_ENTERED = "DumbServiceImpl - enter dumb mode"
DUMB_MODE_EXITED = "DumbServiceImpl - exit dumb mode"
PROJECT_CHANGES = (
    "UnindexedFilesScanner - [",
    "UnindexedFilesIndexer[",
    "WorkspaceModelImpl - Project model for project",
)
RESULTS_INDEX = ".descriptions.json"
POSTGRESQL_DIALECT = (
    '<project version="4"><component name="SqlDialectMappings"><file url="PROJECT" dialect="PostgreSQL" /></component></project>\n'
)
MARKETPLACE_DOWNLOAD = "https://plugins.jetbrains.com/plugin/download"
PLUGINS = {
    "io.github.mwassong.mapper-guard": "0.1.7",
    "com.github.chbndrhnns.betterpy": "2026.11.2+263",
    "ru.meanmail.plugin.pyannotations": "2026.1",
    "org.tonybaloney.security.pycharm-security": "1.29.0",
    "net.sjrx.intellij.plugins.systemdunitfiles": "242.261111.978",
    "dev.protsenko.security-linter": "2.0.21",
}


class InspectionUnknownError(Exception):
    pass


@dataclass(frozen=True)
class Run:
    folder: Path
    plugins: Path
    locks: tuple[int, ...] = ()

    @property
    def project(self) -> Path:
        return self.folder / "project"

    @property
    def home(self) -> Path:
        return self.folder / "home"

    @property
    def options(self) -> Path:
        return self.folder / "config" / "options"

    @property
    def inspection_log(self) -> Path:
        return self.folder / "inspection-log"


@dataclass(frozen=True, order=True)
class Finding:
    file: str
    line: int
    column: int
    inspection: str
    description: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line}:{self.column}: {self.description} [{self.inspection}]"


PROOFS = {
    "the standard library resolves": ("canary.py", 5, "PyUnresolvedReferencesInspection"),
    "Mapper Guard": ("mapper_guard.py", 12, "SqlaReference"),
    "BetterPy": ("test_betterpy.py", 1, "PytestFixtureUninjectedReferenceInspection"),
    "pyannotations": ("pyannotations.py", 1, "PipeSyntaxWithObjectInspection"),
    "pycharm-security": ("pycharm_security.py", 2, "TimingAttackInspection"),
    "systemd unit files": ("systemd.service", 6, "InvalidValue"),
    "security-linter": ("Dockerfile", 2, "DockerfileRun"),
    "duplicate code": ("duplicate_a.py", 1, "DuplicatedCode"),
    "SQL in Python": ("sql.py", 3, "Annotator"),
    "compose files": ("compose.yaml", 4, "ComposeUnknownKeys"),
    "GitHub workflows": (".github/workflows/proof.yml", 8, "IllegalJobDependency"),
    "Markdown": ("README.md", 3, "MarkdownUnresolvedFileReference"),
    ".env files": (".env.example", 2, "DotEnvDuplicateKeyInspection"),
    "ShellCheck": ("shellcheck.sh", 2, "ShellCheck"),
    "JavaScript names": ("javascript.js", 6, "JSUnresolvedReference"),
    "JavaScript constants": ("javascript.js", 8, "JSConstantReassignment"),
    "JavaScript declarations": ("javascript.js", 12, "JSDuplicatedDeclaration"),
}


def read_findings(output: Path) -> list[Finding]:
    require_inspections_listed(output / RESULTS_INDEX)
    findings: list[Finding] = []
    for report in sorted(output.glob("*.json")):
        if report.name == RESULTS_INDEX or report.name.endswith("_aggregate.json"):
            continue
        findings.extend(read_report(report))
    return sorted(set(findings))


def read_report(report: Path) -> list[Finding]:
    try:
        return [
            Finding(
                file=problem.get("file", "").removeprefix("file://$PROJECT_DIR$/"),
                line=problem.get("line", 0),
                column=problem.get("offset", 0) + 1,
                inspection=problem["problem_class"]["id"],
                description=problem["description"],
            )
            for problem in json.loads(report.read_text())["problems"]
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise InspectionUnknownError(f"PyCharm wrote a report this tool cannot read, {report.name}: {error!r}") from error


def require_inspections_listed(index: Path) -> None:
    try:
        groups = json.loads(index.read_text()).get("groups", [])
    except (OSError, ValueError, AttributeError) as error:
        raise InspectionUnknownError(
            f"PyCharm wrote no readable results index at {index}, so the inspection did not finish."
        ) from error
    if not any(group.get("inspections") for group in groups):
        raise InspectionUnknownError(f"PyCharm's results index {index} lists no inspections, so it checked nothing.")


def unanalyzed_files(expected: list[str], inspector_log: str, project: Path) -> list[str]:
    analyzed: set[str] = set()
    for line in inspector_log.splitlines():
        if not line.startswith(ANALYZED_LINE_PREFIX):
            continue
        name = line.removeprefix(ANALYZED_LINE_PREFIX)
        if name.endswith("]") and " [" in name:
            # In a multi-module project the IDE appends an unescaped ' [module]' to the file name.
            candidates = [name, *(name[: match.start()] for match in re.finditer(r" \[", name))]
            matches = [candidate for candidate in candidates if (project / candidate).is_file()]
            if len(matches) != 1:
                continue
            name = matches[0]
        analyzed.add(name)
    return [file for file in expected if file not in analyzed]


@dataclass(frozen=True)
class LogRecord:
    line: int
    message: str
    trace: str


@dataclass(frozen=True)
class SdkRefresh:
    sdk: str
    started: int
    finished: int | None
    follows_package_read: bool

    def overlaps(self, analysis_started: int, analysis_finished: int) -> bool:
        return self.started < analysis_finished and (self.finished is None or self.finished > analysis_started)


def read_inspection_log(folder: Path) -> str:
    log = folder / "idea.log"
    rotated = sorted(path.name for path in folder.glob("idea.*.log"))
    if rotated:
        raise InspectionUnknownError(
            f"PyCharm rotated part of its inspection log into {', '.join(rotated)}, "
            f"so {log} cannot show whether an interpreter refresh overlapped the analysis."
        )
    try:
        return log.read_text(errors="replace")
    except OSError as error:
        raise InspectionUnknownError(
            f"Could not read PyCharm's inspection log to check that no interpreter refresh overlapped the analysis: {error}"
        ) from error


def log_records(log: str) -> list[LogRecord]:
    records: list[LogRecord] = []
    trace: list[str] = []
    for number, line in reversed(list(enumerate(log.splitlines(), start=1))):
        record = LOG_RECORD.match(line)
        if record is None:
            trace.append(line)
            continue
        records.append(LogRecord(number, record[1], "\n".join(reversed(trace))))
        trace = []
    return list(reversed(records))


def unreadable_order(problem: str) -> InspectionUnknownError:
    return InspectionUnknownError(
        f"PyCharm's inspection log {problem}, so it cannot show whether setup finished before the analysis."
    )


def only_record_line(records: list[LogRecord], marker: str) -> int:
    lines = [record.line for record in records if marker in record.message]
    if len(lines) != 1:
        raise unreadable_order(f"has {len(lines)} records with {marker!r} where exactly one was expected")
    return lines[0]


def analysis_lines(records: list[LogRecord]) -> tuple[int, int]:
    started, finished = only_record_line(records, ANALYSIS_STARTED), only_record_line(records, ANALYSIS_FINISHED)
    if finished < started:
        raise unreadable_order(f"records the end of analysis at line {finished}, before its start at line {started}")
    return started, finished


def sdk_refreshes(records: list[LogRecord]) -> list[SdkRefresh]:
    running: dict[str, LogRecord] = {}
    refreshes: list[SdkRefresh] = []
    for record in records:
        event = SDK_REFRESH_RECORD.match(record.message)
        if event is None:
            continue
        kind, sdk = event.groups()
        if kind == "Starting" and sdk not in running:
            running[sdk] = record
        elif kind == "Finishing" and sdk in running:
            refreshes.append(started_refresh(running.pop(sdk), sdk, record.line))
        else:
            raise unreadable_order(
                f"records {kind.lower()} a refresh of {sdk} at line {record.line} that pairs with no other record"
            )
    return refreshes + [started_refresh(start, sdk, None) for sdk, start in running.items()]


def started_refresh(start: LogRecord, sdk: str, finished: int | None) -> SdkRefresh:
    return SdkRefresh(sdk, start.line, finished, follows_package_read=PACKAGE_READ_REFRESH in start.trace)


def require_setup_finished_before_analysis(log: str, interpreter: str) -> None:
    records = log_records(log)
    for marker in LAUNCH_RECORDS:
        only_record_line(records, marker)
    started, finished = analysis_lines(records)
    refreshes = sdk_refreshes(records)
    require_only_interpreter_in_use(records, refreshes, interpreter)
    require_analysis_apart_from_sdk_refreshes(refreshes, started, finished)
    require_packages_read_before(refreshes, started, interpreter)
    require_module_settings_applied_before(records, started)
    require_indexes_complete_at(records, started)
    require_project_unchanged_from(records, started)


def require_only_interpreter_in_use(records: list[LogRecord], refreshes: list[SdkRefresh], interpreter: str) -> None:
    refreshed = [(refresh.started, refresh.sdk) for refresh in refreshes]
    modelled = [(record.line, sdk) for record in records if (sdk := sdk_in_global_model(record)) is not None]
    for line, sdk in sorted(refreshed + modelled):
        if sdk != interpreter:
            raise InspectionUnknownError(
                f"PyCharm's inspection log shows the interpreter {sdk} in use at line {line}, besides the private interpreter "
                f"{interpreter}, so a module may have been analysed with it. Run again."
            )


def sdk_in_global_model(record: LogRecord) -> str | None:
    event = SDK_IN_GLOBAL_MODEL.search(record.message)
    return None if event is None else event[1] or event[2]


def require_analysis_apart_from_sdk_refreshes(refreshes: list[SdkRefresh], started: int, finished: int) -> None:
    for refresh in refreshes:
        if refresh.overlaps(started, finished):
            ending = f"to line {refresh.finished}" if refresh.finished is not None else "and never finishes"
            raise InspectionUnknownError(
                f"PyCharm's inspection log shows a refresh of the interpreter {refresh.sdk} "
                f"from line {refresh.started} {ending}, while the analysis ran from line {started} to line {finished}. "
                "Checks that ran during the refresh may have reported nothing. Run again."
            )
    for refresh in refreshes:
        if refresh.finished is None:
            raise unreadable_order(f"records a refresh of {refresh.sdk} starting at line {refresh.started} that never finishes")


def require_packages_read_before(refreshes: list[SdkRefresh], started: int, interpreter: str) -> None:
    if not any(
        refresh.sdk == interpreter and refresh.follows_package_read and refresh.finished is not None and refresh.finished < started
        for refresh in refreshes
    ):
        raise InspectionUnknownError(
            f"PyCharm's inspection log shows no installed-package list of {interpreter} read successfully before the analysis "
            f"started at line {started}. Build {PYCHARM_BUILD} refreshes the interpreter again after each new package list "
            "it reads, and no such refresh finished first, so checks may have run with no packages installed. "
            "Its package error, if any, is in the log. Run again."
        )


def require_module_settings_applied_before(records: list[LogRecord], started: int) -> None:
    if not any(record.line < started and MODULE_SETTINGS_APPLIED.search(record.message) for record in records):
        raise InspectionUnknownError(
            f"PyCharm's inspection log does not show the project's module settings applied before the analysis started "
            f"at line {started}, so the analysis may have used other modules. Run again."
        )
    for record in records:
        rebuilt = MODULES_REBUILT.search(record.message)
        if rebuilt is not None and int(rebuilt[1]) > 0:
            raise InspectionUnknownError(
                f"PyCharm's inspection log shows at line {record.line} that it rebuilt {rebuilt[1]} module(s) it could not "
                "load from their settings, so the analysis may have used a module without the repository's settings. Run again."
            )


def require_indexes_complete_at(records: list[LogRecord], started: int) -> None:
    before = [record for record in records if record.line < started]
    if is_dumb_at_end(before):
        raise InspectionUnknownError(
            f"PyCharm's inspection log shows it still updating its indexes when the analysis started at line {started}, "
            "so checks may have read incomplete indexes. Run again."
        )
    scans, finished = scan_ids(before, SCAN_STARTED), scan_ids(before, SCAN_FINISHED)
    if scans - finished:
        raise InspectionUnknownError(
            f"PyCharm's inspection log shows a scan of the project's files (scanning id {min(scans - finished)}) that had not "
            f"finished when the analysis started at line {started}, so checks may have read incomplete indexes. Run again."
        )


def scan_ids(records: list[LogRecord], event: re.Pattern[str]) -> set[str]:
    return {scan for record in records for scan in event.findall(record.message)}


def is_dumb_at_end(records: list[LogRecord]) -> bool:
    dumb = False
    for record in records:
        if DUMB_MODE_ENTERED in record.message:
            dumb = True
        elif DUMB_MODE_EXITED in record.message:
            dumb = False
    return dumb


def require_project_unchanged_from(records: list[LogRecord], started: int) -> None:
    for record in records:
        if record.line > started and any(change in record.message for change in PROJECT_CHANGES):
            raise InspectionUnknownError(
                f"PyCharm's inspection log shows the project's files or model changing at line {record.line}, after the "
                f"analysis started at line {started}: {record.message} Checks may have read a project that was changing. "
                "Run again."
            )


def run_quietly(
    command: list[str | Path],
    cwd: Path,
    env: dict[str, str] | None = None,
    *,
    pass_fds: tuple[int, ...] = (),
    input_text: str = "",
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 commands are this tool's own
            command,
            cwd=cwd,
            env=env,
            pass_fds=pass_fds,
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
            timeout=INSPECTOR_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise InspectionUnknownError(f"{command[0]} did not finish within {INSPECTOR_TIMEOUT_SECONDS} seconds in {cwd}.") from error
    except OSError as error:
        raise InspectionUnknownError(f"Could not run {command[0]} in {cwd}: {error}") from error


def say(progress: str) -> None:
    sys.stderr.write(f"inspect-python: {progress}\n")
    sys.stderr.flush()


def repository_files(repository: Path) -> list[str]:
    result = run_quietly(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--exclude=/.venv/"], repository)
    if result.returncode != 0:
        raise InspectionUnknownError(f"Could not list the files of {repository} with git: {result.stderr.strip()}")
    files = sorted(file for file in result.stdout.split("\0") if file and (repository / file).is_file())
    for file in files:
        if file.startswith(".venv/"):
            raise InspectionUnknownError(
                f"Git tracks {file} inside the virtual environment, which PyCharm excludes from source inspection. "
                "Move tracked source outside .venv or remove environment files from the Git index."
            )
    return files


def binary_files(project: Path, files: list[str]) -> set[str]:
    with tempfile.TemporaryDirectory() as empty:
        git = git_over_private_copy(project, Path(empty))
        return (files_with_binary_content(git, project) & set(files)) | files_marked_without_diff(git, project, files)


def git_over_private_copy(project: Path, git_dir: Path) -> list[str | Path]:
    created = run_quietly(["git", "init", "-q", "--bare", git_dir], project, repository_git_environment())
    if created.returncode != 0:
        raise InspectionUnknownError(f"Could not prepare git to classify the files of {project}: {created.stderr.strip()}")
    return ["git", f"--git-dir={git_dir}", f"--work-tree={project}"]


def repository_git_environment() -> dict[str, str]:
    return passed_environment() | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}


def files_with_binary_content(git: list[str | Path], project: Path) -> set[str]:
    result = run_quietly([*git, "ls-files", "-z", "--others", "--exclude=/.venv/", "--eol"], project, repository_git_environment())
    if result.returncode != 0:
        raise InspectionUnknownError(f"Could not ask git which files in {project} are binary: {result.stderr.strip()}")
    entries = (entry.partition("\t") for entry in result.stdout.split("\0") if entry)
    return {file for line_endings, _, file in entries if "w/-text" in line_endings.split()}


def files_marked_without_diff(git: list[str | Path], project: Path, files: list[str]) -> set[str]:
    command = [*git, "check-attr", "-z", "--stdin", "diff"]
    result = run_quietly(command, project, repository_git_environment(), input_text="\0".join(files))
    if result.returncode != 0:
        raise InspectionUnknownError(
            f"Could not ask git which files in {project} its .gitattributes marks binary or -diff: {result.stderr.strip()}"
        )
    fields = result.stdout.split("\0")
    return {file for file, _, value in zip(fields[0::3], fields[1::3], fields[2::3], strict=False) if value == "unset"}


def read_stored_proofs() -> dict[str, str]:
    with STORED_PROOFS.open("rb") as stored:
        return tomllib.load(stored)


def planted_files() -> list[str]:
    return sorted(read_stored_proofs())


def plant_proofs(destination: Path) -> None:
    for file, text in read_stored_proofs().items():
        (destination / file).parent.mkdir(parents=True, exist_ok=True)
        (destination / file).write_text(text)


def require_home_apart_from(repository: Path) -> None:
    home = INSPECTOR_HOME.resolve()
    for source in (repository.resolve(), (repository / ".venv").resolve()):
        if home.is_relative_to(source) or source.is_relative_to(home):
            raise InspectionUnknownError(
                f"The inspection home {home} and source {source} are inside one another. "
                "Set INSPECT_PYTHON_HOME to a folder separate from the repository and its environment."
            )


def run_installer(locks: tuple[int, ...], *options: str) -> subprocess.CompletedProcess[str]:
    # The installer handles stalled downloads and unmounts the disk image on exit.
    return subprocess.run(  # noqa: S603 the packaged installer manages the build in this home
        ["/bin/bash", PACKAGE / "install-pycharm.sh", PYCHARM_BUILD, PYCHARM, *options],
        cwd=INSPECTOR_HOME,
        pass_fds=locks,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def install_pinned_inspector(install_lock: int) -> None:
    if os.environ.get("INSPECT_PYTHON_PYCHARM"):
        return
    if not PYCHARM.exists():
        say(f"downloading PyCharm build {PYCHARM_BUILD}")
    result = run_installer((install_lock,))
    if result.returncode:
        raise InspectionUnknownError(f"Could not prepare PyCharm build {PYCHARM_BUILD}: {result.stderr.strip()}")
    say(f"using PyCharm build {PYCHARM_BUILD}")


def require_inspector_present() -> None:
    if not INSPECTOR.is_file():
        raise InspectionUnknownError(
            f"The selected PyCharm application is missing {INSPECTOR}. Set INSPECT_PYTHON_PYCHARM to the PyCharm application."
        )


def python_version(interpreter: Path, project: Path) -> str:
    result = run_quietly([interpreter, "-I", "-B", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], project)
    if result.returncode:
        raise InspectionUnknownError(f"Could not read the Python version from {interpreter}: {result.stderr.strip()}")
    return result.stdout.strip()


@contextmanager
def locked(folder: Path, operation: int) -> Generator[int]:
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, operation)
        yield descriptor
    finally:
        os.close(descriptor)


def is_in_use(folder: Path) -> bool:
    try:
        with locked(folder, fcntl.LOCK_EX | fcntl.LOCK_NB):
            return False
    except BlockingIOError:
        return True


@contextmanager
def exclusive_setup() -> Generator[int]:
    if is_in_use(INSPECTOR_HOME):
        say(f"waiting for another inspection to finish setting up {INSPECTOR_HOME}")
    with locked(INSPECTOR_HOME, fcntl.LOCK_EX) as install_lock:
        yield install_lock


@contextmanager
def private_run() -> Generator[Run]:
    with ExitStack() as in_use:
        try:
            run = claim_run(in_use)
        except OSError as error:
            raise InspectionUnknownError(f"Could not prepare a private inspection folder in {INSPECTOR_HOME}: {error}") from error
        yield run


def claim_run(in_use: ExitStack) -> Run:
    runs = INSPECTOR_HOME / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    with exclusive_setup() as install_lock:
        remove_finished_runs(runs)
        folder = Path(tempfile.mkdtemp(dir=runs))
        locks = [in_use.enter_context(locked(folder, fcntl.LOCK_SH))]
        (folder / "home").mkdir()
        install_pinned_inspector(install_lock)
        require_inspector_present()
        locks.append(in_use.enter_context(locked(PYCHARM.parent, fcntl.LOCK_SH)))
        require_inspector_present()
        plugins = adopted_plugins()
        install_adopted_plugins(plugins, folder / "plugins")
        locks.append(in_use.enter_context(locked(plugins, fcntl.LOCK_SH)))
    return Run(folder, plugins, tuple(locks))


def remove_finished_runs(runs: Path) -> None:
    for finished in runs.iterdir():
        if not finished.is_dir():
            continue
        try:
            with locked(finished, fcntl.LOCK_EX | fcntl.LOCK_NB):
                shutil.rmtree(finished)
        except BlockingIOError:
            continue
        except OSError as error:
            say(f"Could not remove the finished inspection folder {finished}, so it stays on disk: {error}")


def adopted_plugins() -> Path:
    pins = hashlib.sha256(json.dumps(PLUGINS, sort_keys=True).encode()).hexdigest()
    return INSPECTOR_HOME / "plugin-sets" / pins[:16]


def install_adopted_plugins(plugins: Path, partial: Path) -> None:
    if plugins.exists():
        return
    say(f"installing {len(PLUGINS)} PyCharm plugins into {plugins}")
    for plugin, version in PLUGINS.items():
        url = f"{MARKETPLACE_DOWNLOAD}?{urlencode({'pluginId': plugin, 'version': version})}"
        try:
            with urllib.request.urlopen(url) as response:  # noqa: S310 a fixed https URL
                zipfile.ZipFile(io.BytesIO(response.read())).extractall(partial)
        except (OSError, zipfile.BadZipFile) as error:
            raise InspectionUnknownError(f"Could not install the PyCharm plugin {plugin} {version} from {url}: {error}") from error
    plugins.parent.mkdir(exist_ok=True)
    partial.rename(plugins)


def retire_unused_builds() -> None:
    with exclusive_setup() as install_lock, ExitStack() as retiring:
        others = [build for build in (INSPECTOR_HOME / "ides").iterdir() if build.is_dir() and build != PYCHARM.parent]
        try:
            locks = [retiring.enter_context(locked(build, fcntl.LOCK_EX | fcntl.LOCK_NB)) for build in others]
        except BlockingIOError:
            say("Keeping earlier PyCharm builds while another inspection uses one.")
            return
        cleanup = run_installer((install_lock, *locks), "--retire-others")
    if cleanup.stdout:
        say(cleanup.stdout.strip())
    if cleanup.returncode:
        say(f"Could not finish removing old PyCharm builds: {cleanup.stderr.strip()}")


def planted_paths() -> list[str]:
    return [f"{PLANTED_FOLDER}/{file}" for file in planted_files()]


def require_planted_folder_free(files: list[str]) -> None:
    if any(file.startswith(f"{PLANTED_FOLDER}/") for file in files):
        raise InspectionUnknownError(f"The repository has its own {PLANTED_FOLDER} folder, which this tool needs for its proofs.")


def copy_environment(source: Path, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    for part in source.iterdir():
        # Preserve interpreter launchers; installed package files must be private even when uv linked them.
        part.resolve().copy(destination / part.name, follow_symlinks=part.name != "bin")
    for copied in destination.rglob("*"):
        if copied.is_file(follow_symlinks=False) and os.access(source / copied.relative_to(destination), os.X_OK):
            copied.chmod(0o700)


def copy_project(repository: Path, files: list[str], project: Path) -> Path:
    environment = repository / ".venv"
    private_env = project / ".venv"
    try:
        copy_files(repository, files, project)
        plant_proofs(project / PLANTED_FOLDER)
        set_sql_dialect_if_unset(project)
        configure_plain_project(project)
        copy_environment(environment, private_env)
    except OSError as error:
        raise InspectionUnknownError(f"Could not copy {repository} and its environment into {project}: {error}") from error
    return private_env / "bin" / "python"


def copy_files(source: Path, files: list[str], destination: Path) -> None:
    for file in files:
        (destination / file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / file, destination / file)


def write_run_settings(version: str, run: Run) -> tuple[Path, dict[str, str]]:
    profile, properties, vm_options = (run.folder / name for name in ("profile.xml", "idea.properties", "pycharm.vmoptions"))
    profile.write_text(PROFILE_TEMPLATE.read_text().replace("PYTHON_VERSION", version))
    properties.write_text(ide_properties(run))
    vm_options.write_text(
        f"-Duser.home={run.home}\n-Dij.load.shell.env=false\n"
        "-Dide.inspect.activity.based.inspections.enabled=true\n"
        f"-Didea.log.debug.categories={SDK_REFRESH_LOGGER}\n"
    )
    return profile, isolated_environment(run.home) | {"PYCHARM_PROPERTIES": str(properties), "PYCHARM_VM_OPTIONS": str(vm_options)}


def ide_properties(run: Run) -> str:
    folders = {kind: run.folder / kind for kind in ("config", "system")} | {"plugins": run.plugins, "log": run.inspection_log}
    return "".join(f"idea.{kind}.path={folder}\n" for kind, folder in folders.items())


def passed_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in PASSED_ENVIRONMENT if name in os.environ}


def isolated_environment(home: Path) -> dict[str, str]:
    return passed_environment() | {"HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}


def set_sql_dialect_if_unset(project: Path) -> None:
    dialects = project / ".idea" / "sqldialects.xml"
    if not dialects.exists():
        dialects.parent.mkdir(exist_ok=True)
        dialects.write_text(POSTGRESQL_DIALECT)


def is_uv_project(project: Path) -> bool:
    return (project / "pyproject.toml").is_file() and (project / "uv.lock").is_file()


def configure_plain_project(project: Path) -> None:
    modules = project / ".idea" / "modules.xml"
    if modules.exists() or is_uv_project(project):
        return
    # A bare directory can finish its first inspection before PyCharm assigns its interpreter.
    with tempfile.NamedTemporaryFile(mode="w", suffix=".iml", dir=modules.parent, delete=False) as module:
        module.write(
            '<module type="PYTHON_MODULE" version="4"><component name="NewModuleRootManager">'
            '<content url="file://$MODULE_DIR$"><excludeFolder url="file://$MODULE_DIR$/.venv"/></content>'
            f'<orderEntry type="jdk" jdkName="{project / ".venv"}" jdkType="Python SDK"/>'
            '<orderEntry type="sourceFolder" forTests="false"/></component></module>\n'
        )
    path = f"$PROJECT_DIR$/.idea/{Path(module.name).name}"
    modules.write_text(
        '<project version="4"><component name="ProjectModuleManager"><modules>'
        f'<module fileurl="file://{path}" filepath="{path}"/></modules></component></project>\n'
    )


def install_local_editables(repository: Path, interpreter: Path, run: Run) -> None:
    env = isolated_environment(run.home)
    listed = run_quietly(["uv", "pip", "list", "--editable", "--format", "json", "--python", interpreter], run.project, env)
    if listed.returncode:
        raise InspectionUnknownError(f"Could not identify editable packages in the private environment: {listed.stderr.strip()}")
    packages: list[str | Path] = []
    for distribution in json.loads(listed.stdout):
        original = Path(distribution["editable_project_location"]).resolve()
        if original.is_relative_to(repository):
            packages.extend(("--editable", run.project / original.relative_to(repository)))
    if packages:
        cache = callers_uv_cache(repository)
        installed = run_quietly(
            ["uv", "pip", "install", "--offline", "--no-deps", "--cache-dir", cache, "--python", interpreter, *packages],
            run.project,
            env,
            pass_fds=run.locks,
        )
        if installed.returncode:
            raise InspectionUnknownError(
                f"Could not install editable packages from the private copy with the build backend in uv's cache {cache}. "
                f"If uv says the backend is not in the cache, run `uv sync` in {repository}, then inspect again. "
                f"uv said: {installed.stderr.strip()}"
            )


def callers_uv_cache(repository: Path) -> str:
    found = run_quietly(["uv", "cache", "dir"], repository)
    if found.returncode or not found.stdout.strip():
        raise InspectionUnknownError(
            f"Could not find the uv cache that built {repository}'s environment, which holds its build backend: "
            f"{found.stderr.strip()}"
        )
    return found.stdout.strip()


@dataclass(frozen=True)
class SdkFlavor:
    name: str
    markers: dict[str, str]
    data: dict[str, str]


def is_made_by_uv(environment: Path) -> bool:
    configuration = environment / "pyvenv.cfg"
    if not configuration.exists():
        return False
    try:
        settings = configuration.read_text().splitlines()
    except OSError as error:
        raise InspectionUnknownError(f"Could not read {configuration} to tell whether uv made the environment: {error}") from error
    return any(key.strip() == "uv" for key, _, _ in (line.partition("=") for line in settings))


def private_sdk_flavor(project: Path) -> SdkFlavor:
    environment = project / ".venv"
    if not (is_uv_project(project) or is_made_by_uv(environment)):
        return SdkFlavor("VirtualEnvSdkFlavor", {}, {})
    uv = shutil.which("uv")
    if uv is None:
        raise InspectionUnknownError(f"uv is not on the PATH, so PyCharm cannot be given the uv interpreter for {project}.")
    markers = {"IS_UV": "true", "UV_WORKING_DIR": str(project), "UV_VENV_PATH": str(environment)}
    return SdkFlavor("UvSdkFlavor", markers, {"uvWorkingDirectory": str(project), "venvPath": str(environment), "uvPath": uv})


def register_private_sdk(run: Run) -> None:
    project = run.project
    environment = project / ".venv"
    flavor = private_sdk_flavor(project)
    table = ElementTree.Element("application")
    sdk = ElementTree.SubElement(ElementTree.SubElement(table, "component", name="ProjectJdkTable"), "jdk", version="2")
    ElementTree.SubElement(sdk, "name", value=str(environment))
    ElementTree.SubElement(sdk, "type", value="Python SDK")
    ElementTree.SubElement(sdk, "homePath", value=str(environment / "bin" / "python"))
    roots = ElementTree.SubElement(sdk, "roots")
    for kind in ("classPath", "sourcePath"):
        ElementTree.SubElement(ElementTree.SubElement(roots, kind), "root", type="composite")
    additional = ElementTree.SubElement(sdk, "additional", {"ASSOCIATED_PROJECT_PATH": str(project), **flavor.markers})
    ElementTree.SubElement(additional, "setting", name="FLAVOR_ID", value=flavor.name)
    ElementTree.SubElement(additional, "setting", name="FLAVOR_DATA", value=json.dumps(flavor.data))
    try:
        run.options.mkdir(parents=True, exist_ok=True)
        ElementTree.ElementTree(table).write(run.options / "jdk.table.xml", encoding="unicode")
    except OSError as error:
        raise InspectionUnknownError(f"Could not register the private interpreter for {project} with PyCharm: {error}") from error


def select_project_sdk(project: Path) -> None:
    misc = project / ".idea" / "misc.xml"
    try:
        root = (
            ElementTree.parse(misc).getroot()  # noqa: S314 read from the private project
            if misc.exists()
            else ElementTree.Element("project", version="4")
        )
        manager = root.find("component[@name='ProjectRootManager']")
        if manager is None:
            manager = ElementTree.SubElement(root, "component", name="ProjectRootManager", version="2")
        manager.set("project-jdk-name", str(project / ".venv"))
        manager.set("project-jdk-type", "Python SDK")
        misc.parent.mkdir(exist_ok=True)
        ElementTree.ElementTree(root).write(misc, encoding="unicode")
    except (OSError, ElementTree.ParseError) as error:
        raise InspectionUnknownError(f"Could not select the private interpreter in {misc}: {error}") from error


def expand_ide_path(value: str, run: Run) -> str:
    return value.replace("$USER_HOME$", str(run.home)).replace("$PROJECT_DIR$", str(run.project))


def require_private_interpreter_read(run: Run) -> None:
    project = run.project
    environment = project / ".venv"
    try:
        table = ElementTree.parse(run.options / "jdk.table.xml")  # noqa: S314 written by PyCharm in its private home
        settings = ElementTree.parse(project / ".idea/misc.xml")  # noqa: S314 read from the private project
    except (OSError, ElementTree.ParseError, LookupError) as error:
        raise InspectionUnknownError(f"Could not read PyCharm's interpreter settings after the inspection: {error}") from error
    manager = settings.find("component[@name='ProjectRootManager'][@project-jdk-type='Python SDK']")
    selected = expand_ide_path(manager.get("project-jdk-name", ""), run) if manager is not None else ""
    if selected != str(environment):
        raise InspectionUnknownError(
            f"PyCharm finished the inspection with {selected!r} selected instead of the private interpreter {environment}."
        )
    for sdk in table.iterfind("component[@name='ProjectJdkTable']/jdk"):
        name = sdk.find("name")
        if name is not None and expand_ide_path(name.get("value", ""), run) == selected and was_read_by_pycharm(sdk, run):
            return
    raise InspectionUnknownError(
        f"PyCharm finished the inspection without reading the private interpreter {environment / 'bin' / 'python'}: "
        f"its SDK has no version or no site-packages path. The interpreter's error is in {run.inspection_log / 'idea.log'}."
    )


def was_read_by_pycharm(sdk: ElementTree.Element, run: Run) -> bool:
    version = sdk.find("version")
    roots = (Path(expand_ide_path(root.get("url", "").removeprefix("file://"), run)) for root in sdk.iterfind(".//root[@url]"))
    return (
        version is not None
        and bool(version.get("value"))
        and any(root.name == "site-packages" and root.is_relative_to(run.project / ".venv") for root in roots)
    )


def require_each_module_on_private_interpreter(run: Run) -> None:
    modules = project_modules(run)
    for module in modules:
        roots = saved_module_roots(module)
        if is_left_to_standard_library_proof(roots, modules):
            continue
        if roots is None or not names_private_interpreter(roots, module, run):
            raise InspectionUnknownError(
                f"PyCharm finished the inspection without showing that the module {module} used the private interpreter "
                f"{run.project / '.venv'}, so it may have analysed that module's files without it. "
                "Give the module the project's interpreter in the repository's settings, then inspect again."
            )


def is_left_to_standard_library_proof(roots: ElementTree.Element | None, modules: list[Path]) -> bool:
    return roots is None and len(modules) == 1


def expand_module_path(value: str, module: Path, run: Run) -> str:
    return expand_ide_path(value.replace("$MODULE_DIR$", str(module.parent)), run)


def project_modules(run: Run) -> list[Path]:
    modules = run.project / ".idea" / "modules.xml"
    try:
        listed = ElementTree.parse(modules).iterfind("component[@name='ProjectModuleManager']/modules/module")  # noqa: S314 saved by PyCharm in the private project
    except (OSError, ElementTree.ParseError) as error:
        raise InspectionUnknownError(f"Could not read the modules PyCharm inspected from {modules}: {error}") from error
    found = [Path(expand_ide_path(module.get("filepath", ""), run)).resolve() for module in listed]
    if not found:
        raise InspectionUnknownError(f"PyCharm finished the inspection with no module listed in {modules}.")
    outside = [str(module) for module in found if not module.is_relative_to(run.project.resolve())]
    if outside:
        raise InspectionUnknownError(f"{modules} lists modules outside the private copy {run.project}: {', '.join(outside)}")
    return found


def saved_module_roots(module: Path) -> ElementTree.Element | None:
    try:
        return ElementTree.parse(module).find("component[@name='NewModuleRootManager']")  # noqa: S314 saved by PyCharm in the private project
    except (OSError, ElementTree.ParseError) as error:
        raise InspectionUnknownError(f"Could not read which interpreter PyCharm gave the module {module}: {error}") from error


def names_private_interpreter(roots: ElementTree.Element, module: Path, run: Run) -> bool:
    environment = (run.project / ".venv").resolve()
    return any(
        entry.get("type") == "inheritedJdk"
        or (entry.get("type") == "jdk" and Path(expand_module_path(entry.get("jdkName", ""), module, run)).resolve() == environment)
        for entry in roots.iterfind("orderEntry")
    )


def inspect_copy(repository: Path, files: list[str], run: Run) -> list[Finding]:
    interpreter = copy_project(repository, files, run.project)
    binary = binary_files(run.project, files)
    try:
        install_local_editables(repository, interpreter, run)
        profile, settings = write_run_settings(python_version(interpreter, run.project), run)
    except OSError as error:
        raise InspectionUnknownError(f"Could not prepare PyCharm to inspect {run.project}: {error}") from error
    register_private_sdk(run)
    select_project_sdk(run.project)
    return run_inspector(run, files + planted_paths(), binary, profile, settings)


def run_inspector(run: Run, expected: list[str], binary: set[str], profile: Path, settings: dict[str, str]) -> list[Finding]:
    project = run.project
    configuration = {file for file in expected if is_project_setting(project, file)}
    if configuration:
        say(f"copied as project settings: {', '.join(sorted(configuration))}")
    with tempfile.TemporaryDirectory() as output:
        command = [INSPECTOR, project, profile, output, "-v2", "-format", "json", "-scope", "!file:.venv//*"]
        result = run_quietly(command, run.folder, settings, pass_fds=run.locks)
        if result.returncode != 0:
            last_lines = "\n".join((result.stdout + result.stderr).splitlines()[-20:])
            raise InspectionUnknownError(f"PyCharm's inspector exited {result.returncode} on {project}:\n{last_lines}")
        require_launch_log_ordered(run)
        require_private_interpreter_read(run)
        require_each_module_on_private_interpreter(run)
        required = [file for file in expected if file not in configuration and file not in binary]
        missing = unanalyzed_files(required, result.stdout, project)
        if missing:
            raise InspectionUnknownError(
                f"PyCharm finished {project} without analyzing: {', '.join(missing)}. "
                "Mark a file PyCharm should not analyse, such as a minified or lock file, -diff in the repository's .gitattributes."
            )
        findings = read_findings(Path(output))
    unrecognised = sorted({finding.file for finding in findings} - set(expected))
    if unrecognised:
        raise InspectionUnknownError(
            f"PyCharm reported problems in {project} at paths this tool did not ask about, so it cannot tell what they mean: "
            f"{', '.join(repr(file) for file in unrecognised)}"
        )
    return findings


def require_launch_log_ordered(run: Run) -> None:
    folder = run.inspection_log
    try:
        require_setup_finished_before_analysis(read_inspection_log(folder), str(run.project / ".venv"))
    except InspectionUnknownError as error:
        raise InspectionUnknownError(f"{error} The log is {folder / 'idea.log'}.") from error


def is_project_setting(project: Path, file: str) -> bool:
    path = Path(file)
    if path.suffix == ".iml" or (path.name == ".gitignore" and path.parent.name == ".idea"):
        return True
    if path.suffix != ".xml" or ".idea" not in path.parent.parts:
        return False
    try:
        root = ElementTree.parse(project / path).getroot()  # noqa: S314 only the element names of the private copy are used
    except ElementTree.ParseError, OSError, LookupError:
        return False
    return (root.tag == "component" and bool(root.get("name"))) or (
        root.tag == "project" and root.find("component[@name]") is not None
    )


def require_proofs_caught(findings: list[Finding], run: Run) -> None:
    caught = {(finding.file, finding.line, finding.inspection) for finding in findings}
    failed = [name for name, (file, line, check) in PROOFS.items() if (f"{PLANTED_FOLDER}/{file}", line, check) not in caught]
    if failed:
        raise InspectionUnknownError(
            f"These checks did not catch their planted mistake in {PLANTED_FOLDER}, so a clean answer would be false: "
            f"{', '.join(failed)}. Look in {run.inspection_log / 'idea.log'} and check that the plugins are enabled. "
            f"To reinstall the plugin files, remove {run.plugins} once no inspection is running, since every run shares it. "
            "ShellCheck needs shellcheck on the PATH."
        )


def is_repository_finding(finding: Finding) -> bool:
    return not finding.file.startswith(f"{PLANTED_FOLDER}/")


def inspect_repository(repository: Path) -> list[Finding]:
    repository = repository.resolve()
    require_home_apart_from(repository)
    if not (repository / ".venv" / "bin" / "python").is_file():
        raise InspectionUnknownError(
            f"{repository} has no interpreter at .venv/bin/python. Run `uv sync` there, then inspect again."
        )
    files = repository_files(repository)
    require_planted_folder_free(files)
    with private_run() as run:
        say(f"inspecting {len(files)} files of {repository.name} with {len(PROOFS)} planted mistakes in {run.folder}")
        findings = inspect_copy(repository, files, run)
        require_proofs_caught(findings, run)
    if not os.environ.get("INSPECT_PYTHON_PYCHARM"):
        retire_unused_builds()
    return [finding for finding in findings if is_repository_finding(finding)]


def main() -> int:
    repository = Path.cwd()
    try:
        findings = inspect_repository(repository)
    except InspectionUnknownError as error:
        sys.stderr.write(f"UNKNOWN: {error}\n")
        return 2
    sys.stdout.writelines(f"{finding}\n" for finding in findings)
    sys.stdout.write(f"{len(findings)} findings\n" if findings else f"clean: {repository.name}\n")
    return 1 if findings else 0
