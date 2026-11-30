import fcntl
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
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode
from xml.etree import ElementTree

PACKAGE = Path(__file__).resolve().parent
PYCHARM_BUILD = "263.8311.32"
INSPECTOR_HOME = Path(os.environ.get("INSPECT_PYTHON_HOME", Path.home() / ".cache" / "inspect-python")).resolve()
PYCHARM = Path(os.environ.get("INSPECT_PYTHON_PYCHARM") or INSPECTOR_HOME / "ides" / PYCHARM_BUILD / "PyCharm.app")
INSPECTOR = PYCHARM / "Contents" / "bin" / "inspect.sh"
INSPECTOR_PLUGINS = INSPECTOR_HOME / "plugins"
INSPECTOR_CONFIG = INSPECTOR_HOME / "config"
INSPECTOR_OPTIONS = INSPECTOR_CONFIG / "options"
INSPECTOR_CACHES = INSPECTOR_HOME / "system"
INSPECTED_PROJECT = INSPECTOR_HOME / "project"
PYCHARM_USER_HOME = INSPECTOR_HOME / "home"
INSPECTION_LOG = INSPECTOR_HOME / "inspection-log"
INSPECTION_PROPERTIES = INSPECTOR_HOME / "inspection.properties"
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
class Finding:
    file: str
    line: int
    inspection: str
    description: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.description} [{self.inspection}]"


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
    return findings


def read_report(report: Path) -> list[Finding]:
    try:
        return [
            Finding(
                file=problem.get("file", "").removeprefix("file://$PROJECT_DIR$/"),
                line=problem.get("line", 0),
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
class SdkRefresh:
    sdk: str
    started: int
    finished: int | None

    def overlaps(self, analysis_started: int, analysis_finished: int) -> bool:
        return self.started < analysis_finished and (self.finished is None or self.finished > analysis_started)


def read_inspection_log() -> str:
    log = INSPECTION_LOG / "idea.log"
    rotated = sorted(path.name for path in INSPECTION_LOG.glob("idea.*.log"))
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


def log_records(log: str) -> list[tuple[int, str]]:
    lines = enumerate(log.splitlines(), start=1)
    return [(number, record[1]) for number, line in lines for record in LOG_RECORD.finditer(line)]


def unreadable_order(problem: str) -> InspectionUnknownError:
    return InspectionUnknownError(
        f"PyCharm's inspection log {INSPECTION_LOG / 'idea.log'} {problem}, "
        "so it cannot show whether an interpreter refresh overlapped the analysis."
    )


def only_record_line(records: list[tuple[int, str]], marker: str) -> int:
    lines = [line for line, message in records if marker in message]
    if len(lines) != 1:
        raise unreadable_order(f"has {len(lines)} records with {marker!r} where exactly one was expected")
    return lines[0]


def analysis_lines(records: list[tuple[int, str]]) -> tuple[int, int]:
    started, finished = only_record_line(records, ANALYSIS_STARTED), only_record_line(records, ANALYSIS_FINISHED)
    if finished < started:
        raise unreadable_order(f"records the end of analysis at line {finished}, before its start at line {started}")
    return started, finished


def sdk_refreshes(records: list[tuple[int, str]]) -> list[SdkRefresh]:
    running: dict[str, int] = {}
    refreshes: list[SdkRefresh] = []
    for line, message in records:
        event = SDK_REFRESH_RECORD.match(message)
        if event is None:
            continue
        kind, sdk = event.groups()
        if kind == "Starting" and sdk not in running:
            running[sdk] = line
        elif kind == "Finishing" and sdk in running:
            refreshes.append(SdkRefresh(sdk, running.pop(sdk), line))
        else:
            raise unreadable_order(f"records {kind.lower()} a refresh of {sdk} at line {line} that pairs with no other record")
    return refreshes + [SdkRefresh(sdk, started, None) for sdk, started in running.items()]


def require_analysis_apart_from_sdk_refreshes(log: str) -> None:
    records = log_records(log)
    for marker in LAUNCH_RECORDS:
        only_record_line(records, marker)
    started, finished = analysis_lines(records)
    refreshes = sdk_refreshes(records)
    if not refreshes:
        raise unreadable_order(
            f"records no interpreter refresh, which build {PYCHARM_BUILD} always runs on opening the project, "
            "so its refresh records may have changed"
        )
    for refresh in refreshes:
        if refresh.overlaps(started, finished):
            ending = f"to line {refresh.finished}" if refresh.finished is not None else "and never finishes"
            raise InspectionUnknownError(
                f"PyCharm's inspection log {INSPECTION_LOG / 'idea.log'} shows a refresh of the interpreter {refresh.sdk} "
                f"from line {refresh.started} {ending}, while the analysis ran from line {started} to line {finished}. "
                "Checks that ran during the refresh may have reported nothing. Run again."
            )
    for refresh in refreshes:
        if refresh.finished is None:
            raise unreadable_order(f"records a refresh of {refresh.sdk} starting at line {refresh.started} that never finishes")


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
    return isolated_environment() | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}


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


def run_installer(lock_fd: int, *options: str) -> subprocess.CompletedProcess[str]:
    # The installer handles stalled downloads and unmounts the disk image on exit.
    return subprocess.run(  # noqa: S603 the packaged installer manages the build in this home
        ["/bin/bash", PACKAGE / "install-pycharm.sh", PYCHARM_BUILD, PYCHARM, *options],
        cwd=INSPECTOR_HOME,
        pass_fds=(lock_fd,),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def require_inspector_installed(lock_fd: int) -> None:
    if not os.environ.get("INSPECT_PYTHON_PYCHARM"):
        if not PYCHARM.exists():
            say(f"downloading PyCharm build {PYCHARM_BUILD}")
        result = run_installer(lock_fd)
        if result.returncode:
            raise InspectionUnknownError(f"Could not prepare PyCharm build {PYCHARM_BUILD}: {result.stderr.strip()}")
        say(f"using PyCharm build {PYCHARM_BUILD}")
    if not INSPECTOR.is_file():
        raise InspectionUnknownError(
            f"The selected PyCharm application is missing {INSPECTOR}. Set INSPECT_PYTHON_PYCHARM to the PyCharm application."
        )


def python_version(interpreter: Path) -> str:
    result = run_quietly([interpreter, "-I", "-B", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], INSPECTED_PROJECT)
    if result.returncode:
        raise InspectionUnknownError(f"Could not read the Python version from {interpreter}: {result.stderr.strip()}")
    return result.stdout.strip()


@contextmanager
def exclusive_inspector_home() -> Generator[int]:
    try:
        INSPECTOR_HOME.mkdir(parents=True, exist_ok=True)
        lock = (INSPECTOR_HOME / "inspection.lock").open("w")
    except OSError as error:
        raise InspectionUnknownError(f"Could not open PyCharm's inspection home {INSPECTOR_HOME}: {error}") from error
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise InspectionUnknownError(
                f"Another inspection is using {INSPECTOR_HOME}. Wait for it to finish, then run again."
            ) from error
        # A child using the home keeps its lock if the calling process dies.
        yield lock.fileno()


def install_plugins_into_new_home() -> None:
    if INSPECTOR_PLUGINS.exists():
        return
    say(f"installing {len(PLUGINS)} PyCharm plugins into {INSPECTOR_PLUGINS}")
    partial = INSPECTOR_HOME / "plugins.partial"
    shutil.rmtree(partial, ignore_errors=True)
    for plugin, version in PLUGINS.items():
        url = f"{MARKETPLACE_DOWNLOAD}?{urlencode({'pluginId': plugin, 'version': version})}"
        try:
            with urllib.request.urlopen(url) as response:  # noqa: S310 a fixed https URL
                zipfile.ZipFile(io.BytesIO(response.read())).extractall(partial)
        except (OSError, zipfile.BadZipFile) as error:
            raise InspectionUnknownError(f"Could not install the PyCharm plugin {plugin} {version} from {url}: {error}") from error
    partial.rename(INSPECTOR_PLUGINS)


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


def copy_project(repository: Path, files: list[str]) -> Path:
    environment = repository / ".venv"
    private_env = INSPECTED_PROJECT / ".venv"
    try:
        if INSPECTED_PROJECT.is_symlink():
            INSPECTED_PROJECT.unlink()
        elif INSPECTED_PROJECT.exists():
            shutil.rmtree(INSPECTED_PROJECT)
        copy_files(repository, files, INSPECTED_PROJECT)
        plant_proofs(INSPECTED_PROJECT / PLANTED_FOLDER)
        set_sql_dialect_if_unset(INSPECTED_PROJECT)
        configure_plain_project(INSPECTED_PROJECT)
        copy_environment(environment, private_env)
    except OSError as error:
        raise InspectionUnknownError(f"Could not copy {repository} and its environment into {INSPECTED_PROJECT}: {error}") from error
    return private_env / "bin" / "python"


def copy_files(source: Path, files: list[str], destination: Path) -> None:
    for file in files:
        (destination / file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / file, destination / file)


def write_run_settings(version: str) -> tuple[Path, dict[str, str]]:
    profile, properties, vm_options = (INSPECTOR_HOME / name for name in ("profile.xml", "idea.properties", "pycharm.vmoptions"))
    profile.write_text(PROFILE_TEMPLATE.read_text().replace("PYTHON_VERSION", version))
    properties.write_text(ide_properties(INSPECTOR_HOME / "log"))
    INSPECTION_PROPERTIES.write_text(ide_properties(INSPECTION_LOG))
    vm_options.write_text(
        f"-Duser.home={PYCHARM_USER_HOME}\n-Dij.load.shell.env=false\n"
        "-Dide.inspect.activity.based.inspections.enabled=true\n"
        f"-Didea.log.debug.categories={SDK_REFRESH_LOGGER}\n"
    )
    return profile, isolated_environment() | {"PYCHARM_PROPERTIES": str(properties), "PYCHARM_VM_OPTIONS": str(vm_options)}


def ide_properties(log: Path) -> str:
    folders = {kind: INSPECTOR_HOME / kind for kind in ("config", "system", "plugins")} | {"log": log}
    return "".join(f"idea.{kind}.path={folder}\n" for kind, folder in folders.items())


def isolated_environment() -> dict[str, str]:
    passed = {name: os.environ[name] for name in PASSED_ENVIRONMENT if name in os.environ}
    return passed | {"HOME": str(PYCHARM_USER_HOME), "PYTHONDONTWRITEBYTECODE": "1"}


def forget_earlier_inspections() -> None:
    try:
        for state in (INSPECTOR_CONFIG, INSPECTOR_CACHES, PYCHARM_USER_HOME, INSPECTION_LOG):
            if state.exists():
                shutil.rmtree(state)
        PYCHARM_USER_HOME.mkdir()
    except OSError as error:
        raise InspectionUnknownError(
            f"Could not reset PyCharm's private settings, caches, home and inspection log in {INSPECTOR_HOME}: {error}."
        ) from error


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
            '<orderEntry type="inheritedJdk"/><orderEntry type="sourceFolder" forTests="false"/></component></module>\n'
        )
    path = f"$PROJECT_DIR$/.idea/{Path(module.name).name}"
    modules.write_text(
        '<project version="4"><component name="ProjectModuleManager"><modules>'
        f'<module fileurl="file://{path}" filepath="{path}"/></modules></component></project>\n'
    )


def install_local_editables(repository: Path, interpreter: Path, lock_fd: int) -> None:
    env = isolated_environment()
    listed = run_quietly(["uv", "pip", "list", "--editable", "--format", "json", "--python", interpreter], INSPECTED_PROJECT, env)
    if listed.returncode:
        raise InspectionUnknownError(f"Could not identify editable packages in the private environment: {listed.stderr.strip()}")
    packages: list[str | Path] = []
    for distribution in json.loads(listed.stdout):
        original = Path(distribution["editable_project_location"]).resolve()
        if original.is_relative_to(repository):
            packages.extend(("--editable", INSPECTED_PROJECT / original.relative_to(repository)))
    if packages:
        installed = run_quietly(
            ["uv", "pip", "install", "--offline", "--no-deps", "--python", interpreter, *packages],
            INSPECTED_PROJECT,
            env,
            pass_fds=(lock_fd,),
        )
        if installed.returncode:
            raise InspectionUnknownError(f"Could not install editable packages from the private copy: {installed.stderr.strip()}")


def warm_project(project: Path, settings: dict[str, str], lock_fd: int) -> None:
    launcher = PYCHARM / "Contents" / "MacOS" / "pycharm"
    result = run_quietly([launcher, "warmup", f"--project-dir={project}"], INSPECTOR_HOME, settings, pass_fds=(lock_fd,))
    if result.returncode:
        detail = "\n".join((result.stdout + result.stderr).splitlines()[-20:])
        raise InspectionUnknownError(
            f"PyCharm could not warm up the private project {project} (exit {result.returncode}):\n{detail}"
        )


def warm_uv_project(project: Path, settings: dict[str, str], lock_fd: int) -> None:
    register_private_uv_sdk(project)
    select_project_sdk(project)
    warm_project(project, settings, lock_fd)
    require_private_interpreter_read(project)


def register_private_uv_sdk(project: Path) -> None:
    environment = project / ".venv"
    uv = shutil.which("uv")
    if uv is None:
        raise InspectionUnknownError(f"uv is not on the PATH, so PyCharm cannot be given the uv interpreter for {project}.")
    table = ElementTree.Element("application")
    sdk = ElementTree.SubElement(ElementTree.SubElement(table, "component", name="ProjectJdkTable"), "jdk", version="2")
    ElementTree.SubElement(sdk, "name", value=str(environment))
    ElementTree.SubElement(sdk, "type", value="Python SDK")
    ElementTree.SubElement(sdk, "homePath", value=str(environment / "bin" / "python"))
    roots = ElementTree.SubElement(sdk, "roots")
    for kind in ("classPath", "sourcePath"):
        ElementTree.SubElement(ElementTree.SubElement(roots, kind), "root", type="composite")
    additional = ElementTree.SubElement(
        sdk,
        "additional",
        ASSOCIATED_PROJECT_PATH=str(project),
        IS_UV="true",
        UV_WORKING_DIR=str(project),
        UV_VENV_PATH=str(environment),
    )
    flavor = {"uvWorkingDirectory": str(project), "venvPath": str(environment), "uvPath": uv}
    ElementTree.SubElement(additional, "setting", name="FLAVOR_ID", value="UvSdkFlavor")
    ElementTree.SubElement(additional, "setting", name="FLAVOR_DATA", value=json.dumps(flavor))
    try:
        INSPECTOR_OPTIONS.mkdir(parents=True, exist_ok=True)
        ElementTree.ElementTree(table).write(INSPECTOR_OPTIONS / "jdk.table.xml", encoding="unicode")
    except OSError as error:
        raise InspectionUnknownError(f"Could not register the private uv interpreter for {project} with PyCharm: {error}") from error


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
        raise InspectionUnknownError(f"Could not select the private uv interpreter in {misc}: {error}") from error


def expand_ide_path(value: str, project: Path) -> str:
    return value.replace("$USER_HOME$", str(PYCHARM_USER_HOME)).replace("$PROJECT_DIR$", str(project))


def require_private_interpreter_read(project: Path) -> None:
    environment = project / ".venv"
    try:
        table = ElementTree.parse(INSPECTOR_OPTIONS / "jdk.table.xml")  # noqa: S314 written by PyCharm in its private home
        settings = ElementTree.parse(project / ".idea/misc.xml")  # noqa: S314 read from the private project
    except (OSError, ElementTree.ParseError, LookupError) as error:
        raise InspectionUnknownError(f"Could not read PyCharm's interpreter settings after warmup: {error}") from error
    manager = settings.find("component[@name='ProjectRootManager'][@project-jdk-type='Python SDK']")
    selected = expand_ide_path(manager.get("project-jdk-name", ""), project) if manager is not None else ""
    if selected != str(environment):
        raise InspectionUnknownError(
            f"PyCharm finished warmup with {selected!r} selected instead of the private uv interpreter {environment}."
        )
    for sdk in table.iterfind("component[@name='ProjectJdkTable']/jdk"):
        name = sdk.find("name")
        if name is not None and expand_ide_path(name.get("value", ""), project) == selected and was_read_by_pycharm(sdk, project):
            return
    raise InspectionUnknownError(
        f"PyCharm finished warmup without reading the private interpreter {environment / 'bin' / 'python'}: "
        f"its SDK has no version or no site-packages path. The interpreter's error is in {INSPECTOR_HOME / 'log' / 'idea.log'}."
    )


def was_read_by_pycharm(sdk: ElementTree.Element, project: Path) -> bool:
    version = sdk.find("version")
    roots = (Path(expand_ide_path(root.get("url", "").removeprefix("file://"), project)) for root in sdk.iterfind(".//root[@url]"))
    return (
        version is not None
        and bool(version.get("value"))
        and any(root.name == "site-packages" and root.is_relative_to(project / ".venv") for root in roots)
    )


def inspect_copy(repository: Path, files: list[str], lock_fd: int) -> list[Finding]:
    interpreter = copy_project(repository, files)
    binary = binary_files(INSPECTED_PROJECT, files)
    try:
        install_local_editables(repository, interpreter, lock_fd)
        profile, settings = write_run_settings(python_version(interpreter))
    except OSError as error:
        raise InspectionUnknownError(f"Could not prepare PyCharm to inspect {INSPECTED_PROJECT}: {error}") from error
    if is_uv_project(INSPECTED_PROJECT):
        warm_uv_project(INSPECTED_PROJECT, settings, lock_fd)
    else:
        settings["PYCHARM_PYTHON_PATH"] = str(interpreter)
        warm_project(INSPECTED_PROJECT, settings, lock_fd)
    return run_inspector(INSPECTED_PROJECT, files + planted_paths(), binary, profile, settings, lock_fd)


def run_inspector(
    project: Path, expected: list[str], binary: set[str], profile: Path, settings: dict[str, str], lock_fd: int
) -> list[Finding]:
    configuration = {file for file in expected if is_project_setting(project, file)}
    if configuration:
        say(f"copied as project settings: {', '.join(sorted(configuration))}")
    with tempfile.TemporaryDirectory() as output:
        command = [INSPECTOR, project, profile, output, "-v2", "-format", "json", "-scope", "!file:.venv//*"]
        launch = settings | {"PYCHARM_PROPERTIES": str(INSPECTION_PROPERTIES)}
        result = run_quietly(command, INSPECTOR_HOME, launch, pass_fds=(lock_fd,))
        if result.returncode != 0:
            last_lines = "\n".join((result.stdout + result.stderr).splitlines()[-20:])
            raise InspectionUnknownError(f"PyCharm's inspector exited {result.returncode} on {project}:\n{last_lines}")
        require_analysis_apart_from_sdk_refreshes(read_inspection_log())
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


def require_proofs_caught(findings: list[Finding]) -> None:
    caught = {(finding.file, finding.line, finding.inspection) for finding in findings}
    failed = [name for name, (file, line, check) in PROOFS.items() if (f"{PLANTED_FOLDER}/{file}", line, check) not in caught]
    if failed:
        raise InspectionUnknownError(
            f"These checks did not catch their planted mistake in {PLANTED_FOLDER}, so a clean answer would be false: "
            f"{', '.join(failed)}. Look in {INSPECTION_LOG / 'idea.log'} and check that the plugins are enabled. "
            f"To reinstall the plugin files, remove {INSPECTOR_PLUGINS}. ShellCheck needs shellcheck on the PATH."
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
    with exclusive_inspector_home() as lock_fd:
        require_inspector_installed(lock_fd)
        forget_earlier_inspections()
        install_plugins_into_new_home()
        say(f"inspecting {len(files)} files of {repository.name} with {len(PROOFS)} planted mistakes")
        findings = inspect_copy(repository, files, lock_fd)
        require_proofs_caught(findings)
        if not os.environ.get("INSPECT_PYTHON_PYCHARM"):
            cleanup = run_installer(lock_fd, "--retire-others")
            if cleanup.stdout:
                say(cleanup.stdout.strip())
            if cleanup.returncode:
                say(f"Could not finish removing old PyCharm builds: {cleanup.stderr.strip()}")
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
