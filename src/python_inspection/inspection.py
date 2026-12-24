import argparse
import ctypes
import errno
import fcntl
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import tomllib
import urllib.request
import zipfile
from collections import Counter
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import Enum
from importlib.metadata import PackageNotFoundError, requires
from importlib.metadata import version as installed_version
from pathlib import Path, PurePosixPath
from typing import Any, Final, TypeIs
from urllib.parse import urlencode
from xml.etree.ElementTree import Element, ElementTree, ParseError, SubElement, parse
from xml.parsers import expat

PACKAGE: Final = Path(__file__).resolve().parent
# Wrong arguments exit with the same status, as argparse does.
UNKNOWN_EXIT: Final = 2
PYCHARM_BUILD: Final = "263.8311.194"
INSPECTOR_HOME: Final = Path(os.environ.get("INSPECT_PYTHON_HOME", Path.home() / ".cache" / "inspect-python")).absolute()
PYCHARM: Final = Path(os.environ.get("INSPECT_PYTHON_PYCHARM") or INSPECTOR_HOME / "ides" / PYCHARM_BUILD / "PyCharm.app")
INSPECTOR: Final = PYCHARM / "Contents" / "bin" / "inspect.sh"
USERS_JETBRAINS_CONFIG: Final = Path.home() / "Library" / "Application Support" / "JetBrains"
LICENSE: Final = "pycharm.key"
STOPPING_SIGNALS: Final = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
PASSED_ENVIRONMENT: Final = ("PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")
INSPECTOR_TIMEOUT_SECONDS: Final = 900
INSPECTOR_MAX_HEAP: Final = "6g"
# PY-93208: inspections waiting for the declared packages can hold every worker of PyCharm's shared pool, the one that would
# finish the wait. More workers than Python files in flight keep one free, and each worker beyond that costs processor time.
# Each worker is a thread analysing a file on the shared host, so a repository of thousands of files gets no more than the most.
# Remove these when the pin reaches the build with JetBrains' fix.
PY_93208_FIX_BUILD: Final = "271.4559"
FEWEST_SHARED_POOL_WORKERS: Final = 64
MOST_SHARED_POOL_WORKERS: Final = 128
SPARE_SHARED_POOL_WORKERS: Final = 24
THREAD_DUMP: Final = PYCHARM / "Contents" / "jbr" / "Contents" / "Home" / "bin" / "jstack"
THREAD_DUMP_TIMEOUT_SECONDS: Final = 60
THREAD_DUMP_FILE: Final = "threads-at-time-limit.txt"
THREAD_START: Final = re.compile(r'\n(?=")')
SHARED_POOL_WORKER: Final = '"JobScheduler FJ pool '
PYTHON_PLUGIN_FRAME: Final = re.compile(r"^\s+at com\.jetbrains\.python\.[\w.$]*?([\w$]+\.[\w$]+)\(", re.MULTILINE)
IDLE_POOL_WORKER: Final = "java.util.concurrent.ForkJoinPool.awaitWork("
DECLARED_PACKAGES_WAIT: Final = "PythonPackageManagerKt.listDeclaredPackagesAsync"
DECLARED_PACKAGES_STALL: Final = "https://youtrack.jetbrains.com/issue/PY-93208"
UNBOUND_LOCAL: Final = "PyUnboundLocalVariableInspection"
UNUSED_JAVASCRIPT_NAME: Final = "JSUnusedLocalSymbols"
TOO_LARGE_TO_ANALYSE: Final = re.compile(r"Function [`'](?P<function>.+)[`'] is too large to analyse")
PROFILE_TEMPLATE: Final = PACKAGE / "profile.xml"
STORED_PROOFS: Final = PACKAGE / "proofs.toml"
STORED_ODOO_PROOFS: Final = PACKAGE / "odoo-proofs.toml"
RUFF_RULES: Final = PACKAGE / "ruff.toml"
# The Ruff the package pins, so every repository is checked by one version of the rule set.
RUFF: Final = (sys.executable, "-m", "ruff")
# The ShellCheck the package pins, which PyCharm runs from its PATH, so every run answers by one version's checks.
SHELLCHECK: Final = Path(sysconfig.get_path("scripts")) / "shellcheck"
CATALOG_DISTRIBUTION: Final = "agent-catalog"
SHELLCHECK_DISTRIBUTION: Final = "shellcheck-py"
EXACT_SHELLCHECK_PIN: Final = re.compile(rf"^{SHELLCHECK_DISTRIBUTION}==(?P<version>[0-9][0-9.]*)$")
RUFF_SUFFIXES: Final = frozenset({".py", ".pyi", ".ipynb"})
RUFF_SETTINGS_FILE: Final = "pyproject.toml"
UV_LOCK: Final = "uv.lock"
PIP_REQUIREMENTS: Final = re.compile(r"requirements.*\.txt")
OTHER_MANAGER_FILES: Final = {"poetry.lock": "Poetry", "Pipfile": "Pipenv", "Pipfile.lock": "Pipenv"}
PIP: Final = "pip"
UV_INSPECTION_PREFIX: Final = "uv "
RUFF_PROOF: Final = ("ruff_proof.py", 1, "Ruff T201")
RUFF_FORMAT_PROOF: Final = ("ruff_format_proof.py", 1, "Ruff unformatted")
# Ruff's formatter exits 1 when a file would change and 2 when one does not parse, which the linter reports.
RUFF_FORMAT_UNPARSED: Final = 2
ODOO_MANIFEST: Final = "__manifest__.py"
PYTHON_PACKAGE: Final = "__init__.py"
PLANTED_FOLDER: Final = "inspect-python-planted-mistakes"
# PyCharm's grammar and style checks: their findings are shown, never counted, whatever severity they are reported at.
# Every other inspection blocks, whatever its severity.
ADVISORY_INSPECTIONS: Final = frozenset({"GrazieInspection", "GrazieStyle"})
TEST_FOLDER: Final = "tests"
TEST_MODULE: Final = re.compile(r"test_.*\.py|.*_test\.py|conftest\.py")
SCOPES_FOLDER: Final = Path(".idea") / "scopes"
SCOPE_NAME_PREFIX: Final = "inspect-python "
PATTERN_SAFE_FOLDER: Final = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
# One PEP 440 clause of requires-python: its operator and the major and minor parts of its version.
REQUIRED_PYTHON_CLAUSE: Final = re.compile(r"(~=|===|==|!=|<=|>=|<|>)\s*(\d+)(?:\.(\d+))?[.*+\w-]*")
LOWER_BOUND_OPERATORS: Final = frozenset({"~=", "===", "==", ">=", ">"})
REQUIRED_PYTHON_FORM: Final = "Write it as PEP 440 version specifiers, such as '>=3.12', then inspect again."
PREPARATION_SETTINGS: Final = Path(".github") / "github.json"
PREPARATION_KEYS: Final = ("qualityGate", "inspection", "prepare")
PREPARATION_MAX_LENGTH: Final = 1024
PROFILES_FOLDER: Final = Path(".idea") / "inspectionProfiles"
WHOLE_COPY_BUT_ENVIRONMENT: Final = ("-scope", "!file:.venv//*")
FROM_PROJECT_ROOT: Final = "projectPath:"
DEFAULT_BASE: Final = "origin/HEAD"
SANDBOX_EXEC: Final = Path("/usr/bin/sandbox-exec")
SYSTEM_LIBRARY: Final = "/usr/lib/libSystem.B.dylib"
# A few UNKNOWN or --keep runs keep their folders for their logs; the oldest go first.
KEPT_RUNS: Final = 3
# A sweep removes only folders holding the first; the second keeps one within KEPT_RUNS.
MADE_MARKER: Final = ".inspect-python-made"
PATH_BUFFER: Final = 1024
KEPT_MARKER: Final = ".inspect-python-kept"
# Removed last, the made marker last of all, so a folder holding anything else is still swept.
MARKERS: Final = (KEPT_MARKER, MADE_MARKER)
# The installer records here the disk image device it attached in its staging folder, so a sweep detaches only that.
ATTACHED_IMAGE: Final = ".inspect-python-attached-image"
HDIUTIL: Final = "/usr/bin/hdiutil"
DU: Final = "/usr/bin/du"
# Detaching and measuring leftovers is housekeeping: it never holds up an inspection for long.
HOUSEKEEPING_SECONDS: Final = 30
BUILD_NUMBER: Final = re.compile(r"[0-9]+(\.[0-9]+)+")
OPEN_FOLDER: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
DOCKER_CONFIG_PARTS: Final = ("config.json", "contexts", "cli-plugins", "buildx")
PROCESS_GROUP_GRACE_SECONDS: Final = 10
PROCESS_LISTING: Final = ("/bin/ps", "-A", "-o", "pgid=,stat=")
EXITED_PROCESS_STATE: Final = "Z"
PROCESS_LISTING_SECONDS: Final = 10
INTERPRETER_NAME: Final = re.compile(r"python(3(\.[0-9]+)?)?")
ANALYZED_LINE_PREFIX: Final = "Analyzing code in …/"
ANALYZED_ELSEWHERE_PREFIX: Final = "Analyzing code in /"
SDK_REFRESH_LOGGER: Final = "#com.jetbrains.python.sdk.PythonSdkUpdater$Trigger"
LOG_RECORD: Final = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \[\s*\d+]\s+[A-Z]+ - (.*)$")
SDK_REFRESH_RECORD: Final = re.compile(
    r"#c\.j\.p\.s\.PythonSdkUpdater\$Trigger - (Starting|Finishing) SDK refresh for '(.*?)' "
    r"(?:triggered by|originally scheduled at) "
)
ANALYSIS_STARTED: Final = "STDOUT - Scanning scope…"
ANALYSIS_FINISHED: Final = "STDOUT - Done."
LAUNCH_RECORDS: Final = (
    "IDE STARTED",
    "args: inspect ",
    f"Level DEBUG is set for the following category: {SDK_REFRESH_LOGGER}",
    "IDE SHUTDOWN",
)
PACKAGE_READ_REFRESH: Final = "PythonSdkUpdateProjectActivityKt$refreshPaths$"
STARTUP_REFRESH: Final = "triggered by STARTUP_ACTIVITY"
MODULE_SETTINGS_APPLIED: Final = re.compile(r"JpsProjectModelSynchronizer - Attempt \d+: Changes were successfully applied")
MODULES_REBUILT: Final = re.compile(r"EntitiesOrphanageImpl - Update orphanage\. (\d+) modules added")
RESULTS_INDEX: Final = ".descriptions.json"
# The Python Security plugin's startup scan reads the installed packages outside the setup the inspection waits for, so the
# interpreter refresh that read starts can overlap the analysis. No check uses the scan, and Disabled stops it before it reads.
SECURITY_STARTUP_SCAN_OFF: Final = (
    '<application><component name="PythonSecuritySettings">'
    '<option name="SAFETY_DB_MODE" value="Disabled" /></component></application>\n'
)
POSTGRESQL_DIALECT: Final = (
    '<project version="4"><component name="SqlDialectMappings"><file url="PROJECT" dialect="PostgreSQL" /></component></project>\n'
)
MARKETPLACE_DOWNLOAD: Final = "https://plugins.jetbrains.com/plugin/download"
PLUGINS: Final = {
    "io.github.mwassong.mapper-guard": "0.1.7",
    "com.github.chbndrhnns.betterpy": "2026.12.3+263",
    "ru.meanmail.plugin.pyannotations": "2026.1",
    "org.tonybaloney.security.pycharm-security": "1.29.0",
    "net.sjrx.intellij.plugins.systemdunitfiles": "242.261216.1020",
    "dev.protsenko.security-linter": "2.0.21",
}
ODOO_PLUGINS: Final = {"dev.ngocta.pycharm-odoo": "2026.9.2-263"}


class InspectionUnknownError(Exception):
    pass


class LateStartupRefreshError(InspectionUnknownError):
    pass


@dataclass(frozen=True)
class Adoption:
    odoo: bool

    @property
    def plugins(self) -> dict[str, str]:
        return PLUGINS | ODOO_PLUGINS if self.odoo else PLUGINS

    @property
    def proofs(self) -> dict[str, tuple[str, int, str]]:
        return PROOFS | ODOO_PROOFS if self.odoo else PROOFS

    @property
    def stored_proofs(self) -> tuple[Path, ...]:
        return (STORED_PROOFS, STORED_ODOO_PROOFS) if self.odoo else (STORED_PROOFS,)


GENERAL: Final = Adoption(odoo=False)
ODOO: Final = Adoption(odoo=True)


@dataclass(frozen=True)
class Run:
    folder: Path
    plugins: Path
    locks: tuple[int, ...] = ()
    adoption: Adoption = GENERAL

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

    @property
    def is_advisory(self) -> bool:
        return self.inspection in ADVISORY_INSPECTIONS


PROOFS: Final = {
    "the standard library resolves": ("canary.py", 5, "PyUnresolvedReferencesInspection"),
    "Mapper Guard": ("mapper_guard.py", 12, "SqlaReference"),
    "BetterPy": ("betterpy_fixture.py", 5, "PytestFixtureUninjectedReferenceInspection"),
    "pyannotations": ("pyannotations.py", 1, "PipeSyntaxWithObjectInspection"),
    "pycharm-security": ("pycharm_security.py", 2, "TimingAttackInspection"),
    "systemd unit files": ("systemd.service", 6, "InvalidValue"),
    "security-linter": ("Dockerfile", 2, "DockerfileRun"),
    "duplicate code": ("duplicate_a.py", 1, "DuplicatedCode"),
    "SQL in Python": ("sql.py", 3, "Annotator"),
    "compose files": ("compose.yaml", 4, "ComposeUnknownKeys"),
    "GitHub workflows": (".github/workflows/proof.yml", 8, "IllegalJobDependency"),
    "unreachable code": ("unreachable.py", 3, "PyUnreachableCodeInspection"),
    "augmented assignment": ("augmented_assignment.py", 2, "PyAugmentAssignmentInspection"),
    "missing type hints": ("missing_type_hints.py", 1, "PyMissingTypeHintsInspection"),
    "asserts outside tests": ("asserts.py", 2, "AssertInspection"),
    "Markdown": ("README.md", 3, "MarkdownUnresolvedFileReference"),
    ".env files": (".env.example", 2, "DotEnvDuplicateKeyInspection"),
    "ShellCheck": ("shellcheck.sh", 2, "ShellCheck"),
    "JavaScript names": ("javascript.js", 6, "JSUnresolvedReference"),
    "JavaScript constants": ("javascript.js", 8, "JSConstantReassignment"),
    "JavaScript declarations": ("javascript.js", 12, "JSDuplicatedDeclaration"),
}
# A prose check that misses its planted mistake is reported beside the answer, never as UNKNOWN, since it never blocks.
ADVISORY_PROOFS: Final = {
    "grammar": ("prose.md", 3, "GrazieInspection"),
    "style": ("prose.md", 5, "GrazieStyle"),
}
ODOO_PROOFS: Final = {
    "Odoo manifest modules": ("odoo_proof/__manifest__.py", 3, "PyUnresolvedReferencesInspection"),
    "Odoo manifest data files": ("odoo_proof/__manifest__.py", 6, "PyUnresolvedReferencesInspection"),
    "Odoo relational models": ("odoo_proof/models.py", 12, "PyUnresolvedReferencesInspection"),
    "Odoo computed dependencies": ("odoo_proof/models.py", 16, "PyUnresolvedReferencesInspection"),
    "Odoo mapped paths": ("odoo_proof/models.py", 24, "PyUnresolvedReferencesInspection"),
    "Odoo domains": ("odoo_proof/models.py", 34, "PyUnresolvedReferencesInspection"),
    "Odoo view fields": ("odoo_proof/views/proof_views.xml", 10, "XmlUnresolvedReference"),
    "Odoo XML ids": ("odoo_proof/views/proof_views.xml", 20, "XmlUnresolvedReference"),
    "Odoo deprecated methods": ("odoo_proof/models.py", 42, "OdooPy"),
    "Odoo duplicate templates": ("odoo_proof/views/proof_views.xml", 26, "OdooXml"),
    "Odoo screen template names": ("odoo_proof/static/src/proof_templates.xml", 7, "JSUnresolvedReference"),
    # An author's unused parameter that shares a name with one Odoo IDE writes, so the bypass below must not hide it.
    "Odoo screen template unused names": ("odoo_proof/static/src/proof_templates.xml", 8, UNUSED_JAVASCRIPT_NAME),
}
# Odoo IDE turns a screen template into JavaScript, and PyCharm reports the names the plugin wrote there as unused, beside the
# template's own text. Remove these, is_written_by_odoo_ide and what uses them when the planted loop stops being reported.
ODOO_IDE_LOOP_PROOF: Final = ("odoo_proof/static/src/proof_templates.xml", 4)
ODOO_IDE_LOOP_FUNCTION: Final = "_odoo_ide_foreach"
ODOO_IDE_FUNCTIONS: Final = ("_odoo_ide_template", ODOO_IDE_LOOP_FUNCTION)
ODOO_IDE_LOOP_FUNCTION_PARAMETERS: Final = ("items", "cb")
ODOO_IDE_LOOP_VARIABLE_SUFFIXES: Final = ("value", "index", "first", "last", "size")
UNUSED_FUNCTION: Final = "Unused function "
UNUSED_PARAMETER: Final = "Unused parameter "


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
        return [reported_finding(problem) for problem in json.loads(report.read_text())["problems"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        message = f"PyCharm wrote a report this tool cannot read, {report.name}: {error!r}"
        raise InspectionUnknownError(message) from error


def reported_finding(problem: dict[str, Any]) -> Finding:
    # Every problem PyCharm writes names its severity; a report without one, or with another kind of value, is not one it wrote.
    severity = problem["problem_class"]["severity"]
    if not isinstance(severity, str):
        message = f"severity {severity!r} is not text"
        raise TypeError(message)
    return Finding(
        file=problem.get("file", "").removeprefix("file://$PROJECT_DIR$/"),
        line=problem.get("line", 0),
        column=problem.get("offset", 0) + 1,
        inspection=problem["problem_class"]["id"],
        description=problem["description"],
    )


def require_inspections_listed(index: Path) -> None:
    try:
        groups = json.loads(index.read_text()).get("groups", [])
    except (OSError, ValueError, AttributeError) as error:
        message = f"PyCharm wrote no readable results index at {index}, so the inspection did not finish."
        raise InspectionUnknownError(message) from error
    if not any(group.get("inspections") for group in groups):
        message = f"PyCharm's results index {index} lists no inspections, so it checked nothing."
        raise InspectionUnknownError(message)


def analysis_records(inspector_log: str, project: Path) -> tuple[Counter[str], set[Path]]:
    # PyCharm names a file in the copy relative to it, after '…/', and a file outside the copy by its absolute path.
    in_copy: Counter[str] = Counter()
    elsewhere: set[Path] = set()
    for line in inspector_log.splitlines():
        if line.startswith(ANALYZED_LINE_PREFIX):
            name = recorded_name(line.removeprefix(ANALYZED_LINE_PREFIX), project)
            if name is not None:
                in_copy[name] += 1
        elif line.startswith(ANALYZED_ELSEWHERE_PREFIX):
            name = recorded_name(line.removeprefix("Analyzing code in "), project)
            if name is not None:
                elsewhere.add(Path(name).resolve())
    return in_copy, elsewhere


def recorded_name(name: str, project: Path) -> str | None:
    if not (name.endswith("]") and " [" in name):
        return name
    # In a multi-module project the IDE appends an unescaped ' [module]' to the file name.
    candidates = [name, *(name[: match.start()] for match in re.finditer(r" \[", name))]
    matches = [candidate for candidate in candidates if (project / candidate).is_file()]
    return matches[0] if len(matches) == 1 else None


def unanalyzed_files(expected: list[str], inspector_log: str, project: Path) -> list[str]:
    in_copy, _ = analysis_records(inspector_log, project)
    return [file for file in expected if file not in in_copy]


def require_twins_told_apart(twins: dict[str, frozenset[Path]], inspector_log: str, project: Path) -> None:
    in_copy, elsewhere = analysis_records(inspector_log, project)
    ambiguous = sorted(file for file, paths in twins.items() if in_copy[file] != 1 or not paths <= elsewhere)
    if ambiguous:
        message = (
            f"PyCharm's analysis log for {project} cannot tell these selected files from the attached files at the same "
            f"path, so it may not have analysed the repository's own: {', '.join(ambiguous)}. Inspect the whole project."
        )
        raise InspectionUnknownError(message)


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
    at_startup: bool

    def overlaps(self, analysis_started: int, analysis_finished: int) -> bool:
        return self.started < analysis_finished and (self.finished is None or self.finished > analysis_started)


def read_inspection_log(folder: Path) -> str:
    log = folder / "idea.log"
    rotated = sorted(path.name for path in folder.glob("idea.*.log"))
    if rotated:
        message = (
            f"PyCharm rotated part of its inspection log into {', '.join(rotated)}, "
            f"so {log} cannot show whether an interpreter refresh overlapped the analysis."
        )
        raise InspectionUnknownError(message)
    try:
        return log.read_text(errors="replace")
    except OSError as error:
        message = f"Could not read PyCharm's inspection log to check that no interpreter refresh overlapped the analysis: {error}"
        raise InspectionUnknownError(message) from error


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
        message = f"has {len(lines)} records with {marker!r} where exactly one was expected"
        raise unreadable_order(message)
    return lines[0]


def analysis_lines(records: list[LogRecord]) -> tuple[int, int]:
    started, finished = only_record_line(records, ANALYSIS_STARTED), only_record_line(records, ANALYSIS_FINISHED)
    if finished < started:
        message = f"records the end of analysis at line {finished}, before its start at line {started}"
        raise unreadable_order(message)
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
            message = f"records {kind.lower()} a refresh of {sdk} at line {record.line} that pairs with no other record"
            raise unreadable_order(message)
    return refreshes + [started_refresh(start, sdk, None) for sdk, start in running.items()]


def started_refresh(start: LogRecord, sdk: str, finished: int | None) -> SdkRefresh:
    return SdkRefresh(
        sdk,
        start.line,
        finished,
        follows_package_read=PACKAGE_READ_REFRESH in start.trace,
        at_startup=STARTUP_REFRESH in start.message,
    )


def require_setup_finished_before_analysis(log: str, interpreter: str) -> None:
    records = log_records(log)
    for marker in LAUNCH_RECORDS:
        only_record_line(records, marker)
    started, finished = analysis_lines(records)
    refreshes = sdk_refreshes(records)
    require_startup_refresh_before_analysis(refreshes, started, interpreter)
    require_analysis_apart_from_sdk_refreshes(refreshes, started, finished)
    require_packages_read_before(refreshes, started, interpreter)
    require_module_settings_applied_before(records, started)


def require_startup_refresh_before_analysis(refreshes: list[SdkRefresh], started: int, interpreter: str) -> None:
    first = min(refreshes, key=lambda refresh: refresh.started, default=None)
    if first is not None and first.sdk == interpreter and first.at_startup and first.started > started:
        message = (
            f"PyCharm's inspection log shows its startup refresh of the interpreter {interpreter} starting at line "
            f"{first.started}, after the analysis started at line {started}, with no refresh before it: the wait for setup "
            "ended before PyCharm began its startup interpreter refresh, so checks may have run before the interpreter was ready."
        )
        raise LateStartupRefreshError(message)


def require_analysis_apart_from_sdk_refreshes(refreshes: list[SdkRefresh], started: int, finished: int) -> None:
    for refresh in refreshes:
        if refresh.overlaps(started, finished):
            ending = f"to line {refresh.finished}" if refresh.finished is not None else "and never finishes"
            message = (
                f"PyCharm's inspection log shows a refresh of the interpreter {refresh.sdk} "
                f"from line {refresh.started} {ending}, while the analysis ran from line {started} to line {finished}. "
                "Checks that ran during the refresh may have reported nothing. Run again."
            )
            raise InspectionUnknownError(message)
    for refresh in refreshes:
        if refresh.finished is None:
            message = f"records a refresh of {refresh.sdk} starting at line {refresh.started} that never finishes"
            raise unreadable_order(message)


def require_packages_read_before(refreshes: list[SdkRefresh], started: int, interpreter: str) -> None:
    if not any(
        refresh.sdk == interpreter and refresh.follows_package_read and refresh.finished is not None and refresh.finished < started
        for refresh in refreshes
    ):
        message = (
            f"PyCharm's inspection log shows no installed-package list of {interpreter} read successfully before the analysis "
            f"started at line {started}. Build {PYCHARM_BUILD} refreshes the interpreter again after each new package list "
            "it reads, and no such refresh finished first, so checks may have run with no packages installed. "
            "Its package error, if any, is in the log. Run again."
        )
        raise InspectionUnknownError(message)


def require_module_settings_applied_before(records: list[LogRecord], started: int) -> None:
    if not any(record.line < started and MODULE_SETTINGS_APPLIED.search(record.message) for record in records):
        message = (
            f"PyCharm's inspection log does not show the project's module settings applied before the analysis started "
            f"at line {started}, so the analysis may have used other modules. Run again."
        )
        raise InspectionUnknownError(message)
    for record in records:
        rebuilt = MODULES_REBUILT.search(record.message)
        if rebuilt is not None and int(rebuilt[1]) > 0:
            message = (
                f"PyCharm's inspection log shows at line {record.line} that it rebuilt {rebuilt[1]} module(s) it could not "
                "load from their settings, so the analysis may have used a module without the repository's settings. Run again."
            )
            raise InspectionUnknownError(message)


def run_quietly(
    command: Sequence[str | Path],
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
        message = f"{command[0]} did not finish within {INSPECTOR_TIMEOUT_SECONDS} seconds in {cwd}."
        raise InspectionUnknownError(message) from error
    except OSError as error:
        message = f"Could not run {command[0]} in {cwd}: {error}"
        raise InspectionUnknownError(message) from error


def say(progress: str) -> None:
    sys.stderr.write(f"inspect-python: {progress}\n")
    sys.stderr.flush()


def repository_files(repository: Path) -> list[str]:
    result = run_quietly(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--exclude=/.venv/"], repository)
    if result.returncode != 0:
        message = f"Could not list the files of {repository} with git: {result.stderr.strip()}"
        raise InspectionUnknownError(message)
    names = [file for file in result.stdout.split("\0") if file]
    root = repository.resolve()
    # A link Git lists is copied as the file it leads to, so that file must be the repository's own.
    leaving = sorted(file for file in names if is_link_out(repository / file, root))
    if leaving:
        message = (
            f"Git lists links in {repository} that lead outside it, to files Git does not track there, so the tool will "
            f"not inspect them as the repository's: {', '.join(leaving)}."
        )
        raise InspectionUnknownError(message)
    files = sorted(file for file in names if (repository / file).is_file())
    for file in files:
        if file.startswith(".venv/"):
            message = (
                f"Git tracks {file} inside the virtual environment, which PyCharm excludes from source inspection. "
                "Move tracked source outside .venv or remove environment files from the Git index."
            )
            raise InspectionUnknownError(message)
    return files


def is_link_out(path: Path, root: Path) -> bool:
    return path.is_symlink() and path.is_file() and not path.resolve().is_relative_to(root)


def binary_files(project: Path, files: list[str]) -> set[str]:
    with tempfile.TemporaryDirectory() as empty:
        git = git_over_private_copy(project, Path(empty))
        return (files_with_binary_content(git, project) & set(files)) | files_marked_without_diff(git, project, files)


def git_over_private_copy(project: Path, git_dir: Path) -> list[str | Path]:
    created = run_quietly(["git", "init", "-q", "--bare", git_dir], project, repository_git_environment())
    if created.returncode != 0:
        message = f"Could not prepare git to classify the files of {project}: {created.stderr.strip()}"
        raise InspectionUnknownError(message)
    return ["git", f"--git-dir={git_dir}", f"--work-tree={project}"]


def repository_git_environment() -> dict[str, str]:
    return passed_environment() | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}


def files_with_binary_content(git: list[str | Path], project: Path) -> set[str]:
    result = run_quietly([*git, "ls-files", "-z", "--others", "--exclude=/.venv/", "--eol"], project, repository_git_environment())
    if result.returncode != 0:
        message = f"Could not ask git which files in {project} are binary: {result.stderr.strip()}"
        raise InspectionUnknownError(message)
    entries = (entry.partition("\t") for entry in result.stdout.split("\0") if entry)
    return {file for line_endings, _, file in entries if "w/-text" in line_endings.split()}


def files_marked_without_diff(git: list[str | Path], project: Path, files: list[str]) -> set[str]:
    command = [*git, "check-attr", "-z", "--stdin", "diff"]
    result = run_quietly(command, project, repository_git_environment(), input_text="\0".join(files))
    if result.returncode != 0:
        message = f"Could not ask git which files in {project} its .gitattributes marks binary or -diff: {result.stderr.strip()}"
        raise InspectionUnknownError(message)
    fields = result.stdout.split("\0")
    return {file for file, _, value in zip(fields[0::3], fields[1::3], fields[2::3], strict=False) if value == "unset"}


def odoo_addon_folders(files: list[str]) -> list[str]:
    listed = set(files)
    manifests = (PurePosixPath(file) for file in files if PurePosixPath(file).name == ODOO_MANIFEST)
    return sorted(str(manifest.parent) for manifest in manifests if str(manifest.with_name(PYTHON_PACKAGE)) in listed)


def is_odoo_repository(files: list[str]) -> bool:
    return bool(odoo_addon_folders(files))


def find_test_folders(files: list[str]) -> list[str]:
    folders: set[str] = set()
    for file in files:
        path = PurePosixPath(file)
        if TEST_MODULE.fullmatch(path.name) and TEST_FOLDER in path.parent.parts:
            outermost = path.parent.parts.index(TEST_FOLDER)
            folders.add(str(PurePosixPath(*path.parent.parts[: outermost + 1])))
    return sorted(folders)


@dataclass(frozen=True)
class ScopedException:
    inspection: str
    level: str
    scope: str
    folders: tuple[str, ...]

    @property
    def pattern(self) -> str:
        return "||".join(f"{FROM_PROJECT_ROOT}{'*' if folder == '.' else folder}//*" for folder in self.folders)

    @property
    def scope_file(self) -> str:
        return f"{self.scope.replace(' ', '_').replace('-', '_')}.xml"


def scoped_exceptions(files: list[str]) -> list[ScopedException]:
    candidates = (
        ScopedException("AssertInspection", "WEAK WARNING", f"{SCOPE_NAME_PREFIX}test folders", tuple(find_test_folders(files))),
        ScopedException("CssUnusedSymbol", "WARNING", f"{SCOPE_NAME_PREFIX}Odoo add-ons", tuple(odoo_addon_folders(files))),
    )
    return [exception for exception in candidates if exception.folders]


def scoped_ruff_rules(files: list[str]) -> list[tuple[str, list[str]]]:
    # Each pattern starts at the copy's root: Ruff matches a pattern without a slash against every file's name.
    # PT009 and PT027 ask a test to check with assert, which S101 reports everywhere.
    # pytest collects a test module whose folder is not a package, which INP001 reports.
    scoped = [(f"./{folder}/**", ["S101", "INP001"]) for folder in find_test_folders(files)]
    for addon in odoo_addon_folders(files):
        under = "./" if addon == "." else f"./{addon}/"
        # Odoo runs its tests with unittest, and pytest is not part of its runtime, so a test checks with self.assert* there.
        # An add-on extends Odoo through the framework's underscored methods and attributes, which SLF001 reports.
        # Odoo IDE's types, such as "odoo.model.res_partner", exist only as quoted annotations, which UP037 would unquote.
        scoped.append((f"{under}**", ["PT009", "PT027", "SLF001", "UP037"]))
        # Odoo reads a manifest with ast.literal_eval, so it must be one bare dict, which B018 reports as a useless expression.
        scoped.append((f"{under}{ODOO_MANIFEST}", ["B018"]))
        # Odoo runs a migration by a file name starting pre-, post- or end-. Making its version folder a package, as INP001
        # asks, makes N999 report that name.
        scoped.extend((f"{under}{migrations}/**", ["INP001"]) for migrations in ("migrations", "upgrades"))
    return scoped


def ruff_exceptions(files: list[str]) -> dict[str, list[str]]:
    exceptions: dict[str, list[str]] = {}
    for pattern, rules in scoped_ruff_rules(files):
        merged = exceptions.setdefault(pattern, [])
        merged.extend(rule for rule in rules if rule not in merged)
    named = {pattern: pattern[2:].removesuffix("**").removesuffix("/") for pattern in exceptions}
    unsafe = [pattern for pattern, path in named.items() if path and not PATTERN_SAFE_FOLDER.fullmatch(path)]
    if unsafe:
        message = (
            f"Cannot name {', '.join(unsafe)} in a Ruff exception. Use letters, digits, '.', '_' or '-' in the folder names, "
            "then inspect again."
        )
        raise InspectionUnknownError(message)
    return exceptions


def ruff_settings(version: str, files: list[str]) -> str:
    scoped = "".join(f"{json.dumps(pattern)} = {json.dumps(rules)}\n" for pattern, rules in ruff_exceptions(files).items())
    target = f'target-version = "py{version.replace(".", "")}"\n'
    return f"{target}{RUFF_RULES.read_text()}\n[lint.per-file-ignores]\n{scoped}"


def ruff_target_version(project: Path, interpreter_version: str) -> str:
    # Ruff's rules and fixes assume the target version, so it is the lowest Python the repository supports: an import moved into a
    # type-checking block for annotations Python 3.14 defers breaks the same module on 3.13.
    lowest = lowest_declared_python(project)
    if lowest is None:
        say(
            f"Ruff targets the interpreter's Python {interpreter_version}: {RUFF_SETTINGS_FILE} declares no lowest Python in "
            "requires-python"
        )
        return interpreter_version
    return lowest


def project_settings(project: Path) -> dict[str, Any]:
    try:
        with (project / RUFF_SETTINGS_FILE).open("rb") as settings:
            return tomllib.load(settings)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        message = f"Could not read the Python {RUFF_SETTINGS_FILE} declares: {error}"
        raise InspectionUnknownError(message) from error


def declared_requires_python(project: Path) -> object:
    try:
        return project_settings(project).get("project", {}).get("requires-python")
    except AttributeError as error:
        message = f"Could not read the Python {RUFF_SETTINGS_FILE} declares: {error}"
        raise InspectionUnknownError(message) from error


def is_declared(required: object) -> bool:
    return required is not None and required != ""


def lowest_declared_python(project: Path) -> str | None:
    required = declared_requires_python(project)
    if not is_declared(required):
        return None
    if not isinstance(required, str):
        message = f"Cannot read requires-python in {RUFF_SETTINGS_FILE}: it is not text. {REQUIRED_PYTHON_FORM}"
        raise InspectionUnknownError(message)
    return lowest_required_python(required)


def lowest_required_python(required: str) -> str | None:
    bounds: list[tuple[int, int]] = []
    for clause in required.split(","):
        matched = REQUIRED_PYTHON_CLAUSE.fullmatch(clause.strip())
        if matched is None:
            message = f"Cannot read requires-python {required!r} in {RUFF_SETTINGS_FILE}. {REQUIRED_PYTHON_FORM}"
            raise InspectionUnknownError(message)
        operator, major, minor = matched.groups()
        if operator in LOWER_BOUND_OPERATORS:
            bounds.append((int(major), int(minor or 0)))
    if not bounds:
        return None
    major, minor = max(bounds)
    return f"{major}.{minor}"


def uv_findings(repository: Path, files: list[str]) -> list[Finding]:
    if RUFF_SETTINGS_FILE not in files:
        return []
    findings = [*missing_uv_lock(files), *missing_requires_python(repository)]
    if UV_LOCK not in files:
        findings += other_package_managers(repository, files)
    return findings


def counted_uv_findings(
    repository: Path, files: list[str], selected: Sequence[str] | None, changes: Changes | None
) -> list[Finding]:
    findings = uv_findings(repository, files)
    if selected is None or (changes is not None and changes_uv_settings(changes)):
        return findings
    return [finding for finding in findings if finding.file in selected]


def changes_uv_settings(changes: Changes) -> bool:
    return any(is_uv_settings_file(file) for file in [*changes.files, *changes.removed])


def is_uv_settings_file(file: str) -> bool:
    return file in {RUFF_SETTINGS_FILE, UV_LOCK} or other_manager(file) is not None


def other_manager(file: str) -> str | None:
    name = PurePosixPath(file).name
    return PIP if PIP_REQUIREMENTS.fullmatch(name) else OTHER_MANAGER_FILES.get(name)


def is_uv_finding(finding: Finding) -> bool:
    return finding.inspection.startswith(UV_INSPECTION_PREFIX)


def uv_finding(file: str, kind: str, description: str) -> Finding:
    return Finding(file=file, line=1, column=1, inspection=f"{UV_INSPECTION_PREFIX}{kind}", description=description)


def missing_uv_lock(files: list[str]) -> list[Finding]:
    if UV_LOCK in files:
        return []
    said = f"No {UV_LOCK} beside {RUFF_SETTINGS_FILE}, so uv does not lock this project. Run `uv lock` and commit {UV_LOCK}."
    return [uv_finding(RUFF_SETTINGS_FILE, "lock", said)]


def missing_requires_python(repository: Path) -> list[Finding]:
    if is_declared(declared_requires_python(repository)):
        return []
    return [
        uv_finding(RUFF_SETTINGS_FILE, "requires-python", requires_python_fix(subtable(project_settings(repository), "project")))
    ]


def subtable(table: dict[str, Any], key: str) -> dict[str, Any] | None:
    value: object = table.get(key)
    return value if is_table(value) else None


def is_table(value: object) -> TypeIs[dict[str, Any]]:
    return isinstance(value, dict)


def requires_python_fix(table: dict[str, Any] | None) -> str:
    unknown = f"{RUFF_SETTINGS_FILE} declares no requires-python, so uv cannot tell which Pythons the project supports."
    if table is None:
        return (
            f"{unknown} It has no [project] table, which uv needs with a name, a version and requires-python, such as "
            '[project] with name = "app", version = "0.1.0" and requires-python = ">=3.13" for the lowest Python it supports. '
            "Add one, then run `uv lock`."
        )
    dynamic: object = table.get("dynamic")
    undo = (
        'Remove "requires-python" from dynamic under [project], and add'
        if isinstance(dynamic, list) and "requires-python" in dynamic
        else "Add"
    )
    return (
        f"{unknown} {undo} requires-python under [project], such as '>=3.13' for the lowest Python it supports, then run `uv lock`."
    )


def other_package_managers(repository: Path, files: list[str]) -> list[Finding]:
    findings: list[Finding] = []
    for file in files:
        manager = other_manager(file)
        if manager == PIP:
            said = (
                f"A pip requirements file in a project uv does not lock. Run `uv add -r {file}`, delete {file} and commit {UV_LOCK}."
            )
            findings.append(uv_finding(file, "pip-requirements", said))
        elif manager is not None:
            findings.append(moved_to_uv(file, manager, file))
    tool = subtable(project_settings(repository), "tool")
    if tool is not None and subtable(tool, "poetry") is not None:
        findings.append(moved_to_uv(RUFF_SETTINGS_FILE, "Poetry", f"[tool.poetry] in {RUFF_SETTINGS_FILE}"))
    return findings


def moved_to_uv(file: str, manager: str, settings: str) -> Finding:
    said = (
        f"{manager} settings in a project uv does not lock. Declare the dependencies under [project] in {RUFF_SETTINGS_FILE}, "
        f"run `uv lock`, then remove {settings} and commit {UV_LOCK}."
    )
    return uv_finding(file, manager.lower(), said)


def is_ruff_file(file: str) -> bool:
    path = PurePosixPath(file)
    return path.suffix in RUFF_SUFFIXES or path.name == RUFF_SETTINGS_FILE


def ruff_findings(run: Run, settings: Path, checked: list[str]) -> list[Finding]:
    files = [file for file in checked if is_ruff_file(file)]
    say(f"checking {counted(len(files), 'file')} with Ruff's linter and formatter and the catalog's settings")
    status, linted, said = ruff_report(run, settings, ["check", "--no-fix", "--exit-zero"], [*files, planted_proof(RUFF_PROOF)])
    if status:
        message = f"Ruff could not check {run.project}: {said}"
        raise InspectionUnknownError(message)
    require_ruff_proof(linted, RUFF_PROOF, said)
    formatted = [file for file in files if PurePosixPath(file).suffix in RUFF_SUFFIXES]
    status, unformatted, said = ruff_report(run, settings, ["format", "--check"], [*formatted, planted_proof(RUFF_FORMAT_PROOF)])
    unparsed = [finding for finding in unformatted if finding.inspection == "Ruff invalid-syntax"]
    failure = unexplained_format_failure(status, said, unparsed, linted)
    if failure:
        message = f"Ruff could not check the format of {run.project}: {failure}"
        raise InspectionUnknownError(message)
    unexpected = {finding.inspection for finding in unformatted} - {RUFF_FORMAT_PROOF[2], "Ruff invalid-syntax"}
    if unexpected:
        message = f"Ruff's formatter wrote a report this tool cannot read: {', '.join(sorted(unexpected))}"
        raise InspectionUnknownError(message)
    unformatted = [finding for finding in unformatted if finding not in unparsed]
    require_ruff_proof(unformatted, RUFF_FORMAT_PROOF, said)
    return linted + unformatted


def unexplained_format_failure(status: int, said: str, unparsed: list[Finding], linted: list[Finding]) -> str | None:
    if status in {0, 1}:
        return None
    if status != RUFF_FORMAT_UNPARSED or said:
        return said or f"its formatter exited {status}"
    if not unparsed:
        return f"its formatter exited {status} without naming a file it could not parse"
    unexplained = {finding.file for finding in unparsed} - {
        finding.file for finding in linted if finding.inspection == "Ruff invalid-syntax"
    }
    if unexplained:
        return f"its formatter could not parse {', '.join(sorted(unexplained))}, which its linter parsed"
    return None


def planted_proof(proof: tuple[str, int, str]) -> str:
    return f"{PLANTED_FOLDER}/{proof[0]}"


def ruff_report(run: Run, settings: Path, command: list[str], files: list[str]) -> tuple[int, list[Finding], str]:
    options = ["--config", settings, "--no-cache", "--output-format", "json"]
    result = run_quietly([*RUFF, *command, *options, "--", *files], run.project, isolated_environment(run.home))
    said = result.stderr.strip()
    if result.returncode not in {0, 1, 2}:
        message = f"Ruff could not check {run.project}: {said}"
        raise InspectionUnknownError(message)
    try:
        return result.returncode, [ruff_finding(run.project, problem) for problem in json.loads(result.stdout)], said
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        if result.returncode:
            message = f"Ruff could not check {run.project}: {said}"
            raise InspectionUnknownError(message) from error
        message = f"Ruff wrote a report this tool cannot read: {error}"
        raise InspectionUnknownError(message) from error


def require_ruff_proof(findings: list[Finding], proof: tuple[str, int, str], said: str) -> None:
    planted = planted_proof(proof)
    if (planted, proof[1], proof[2]) not in {(finding.file, finding.line, finding.inspection) for finding in findings}:
        message = (
            f"Ruff did not catch its planted mistake in {planted}, so a clean answer would be false. Ruff said: {said or 'nothing'}"
        )
        raise InspectionUnknownError(message)


def ruff_finding(project: Path, problem: dict[str, Any]) -> Finding:
    code, message, location = problem["code"], problem["message"], problem["location"]
    if not isinstance(code, str) or not isinstance(message, str):
        explanation = f"rule {code!r} with message {message!r} is not text"
        raise TypeError(explanation)
    cell = problem.get("cell")
    return Finding(
        file=Path(problem["filename"]).resolve().relative_to(project.resolve()).as_posix(),
        line=location["row"],
        column=location["column"],
        inspection=f"Ruff {code}",
        description=message if cell is None else f"cell {cell}: {message}",
    )


def adoption_for(files: list[str]) -> Adoption:
    return ODOO if is_odoo_repository(files) else GENERAL


def read_stored_proofs(adoption: Adoption) -> dict[str, str]:
    proofs: dict[str, str] = {}
    for path in adoption.stored_proofs:
        with path.open("rb") as stored:
            proofs |= tomllib.load(stored)
    return proofs


def planted_files(adoption: Adoption) -> list[str]:
    return sorted(read_stored_proofs(adoption))


def plant_proofs(project: Path, adoption: Adoption) -> None:
    for file, text in read_stored_proofs(adoption).items():
        planted = inside(project, project / PLANTED_FOLDER / file)
        planted.parent.mkdir(parents=True, exist_ok=True)
        inside(project, planted).write_text(text)


def require_home_apart_from(repository: Path) -> None:
    home = INSPECTOR_HOME.resolve()
    for source in (repository.resolve(), (repository / ".venv").resolve()):
        if home.is_relative_to(source) or source.is_relative_to(home):
            message = (
                f"The inspection home {home} and source {source} are inside one another. "
                "Set INSPECT_PYTHON_HOME to a folder separate from the repository and its environment."
            )
            raise InspectionUnknownError(message)


def run_installer(staging: Path, locks: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
    # The installer stops a stalled download itself; the sweep after it detaches the disk image it recorded.
    return subprocess.run(  # noqa: S603 the packaged installer downloads into the staging folder made for it
        ["/bin/bash", PACKAGE / "install-pycharm.sh", PYCHARM_BUILD, staging, ATTACHED_IMAGE],
        pass_fds=locks,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def install_pinned_inspector(setup: Setup) -> None:
    if os.environ.get("INSPECT_PYTHON_PYCHARM"):
        return
    if not os.path.lexists(PYCHARM):
        say(f"downloading PyCharm build {PYCHARM_BUILD}")
        install_in_fresh_staging(setup)
    if not is_pycharm_build(PYCHARM, PYCHARM_BUILD):
        message = f"Could not use PyCharm build {PYCHARM_BUILD}: {PYCHARM} is not an inspectable PyCharm build {PYCHARM_BUILD}."
        raise InspectionUnknownError(message)
    say(f"using PyCharm build {PYCHARM_BUILD}")


def install_in_fresh_staging(setup: Setup) -> None:
    staging = made_run_folder("install.")
    try:
        result = run_installer(staging, (setup.lock,))
        if result.returncode:
            message = f"Could not prepare PyCharm build {PYCHARM_BUILD}: {result.stderr.strip()}"
            raise InspectionUnknownError(message)
        if result.stderr.strip():
            say(result.stderr.strip())
        move_into_place(staging / "PyCharm.app")
    finally:
        sweep_after_a_run(staging, setup)


def move_into_place(app: Path) -> None:
    if not is_pycharm_build(app, PYCHARM_BUILD):
        message = f"Could not prepare PyCharm build {PYCHARM_BUILD}: the download held no inspectable PyCharm build {PYCHARM_BUILD}."
        raise InspectionUnknownError(message)
    PYCHARM.parent.mkdir(parents=True, exist_ok=True)
    app.rename(PYCHARM)


def require_inspector_present() -> None:
    if not INSPECTOR.is_file():
        message = f"The selected PyCharm application is missing {INSPECTOR}. Set INSPECT_PYTHON_PYCHARM to the PyCharm application."
        raise InspectionUnknownError(message)


def python_version(interpreter: Path, project: Path) -> str:
    result = run_quietly([interpreter, "-I", "-B", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], project)
    if result.returncode:
        message = f"Could not read the Python version from {interpreter}: {result.stderr.strip()}"
        raise InspectionUnknownError(message)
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


@dataclass(frozen=True)
class Setup:
    lock: int
    # Folders a sweep could not remove while the home's lock was held, measured only once it is released.
    left: list[str]


@contextmanager
def exclusive_setup() -> Generator[Setup]:
    if is_in_use(INSPECTOR_HOME):
        say(f"waiting for another inspection to finish setting up {INSPECTOR_HOME}")
    left: list[str] = []
    try:
        with locked(INSPECTOR_HOME, fcntl.LOCK_EX) as install_lock:
            yield Setup(install_lock, left)
    finally:
        if left:
            say_left_in_all(left)


@contextmanager
def private_run(
    adoption: Adoption, made: list[Path], evidence: Path | None = None, *, keep: bool = False, keep_logs: bool = False
) -> Generator[Run]:
    with ExitStack() as in_use:
        try:
            run = claim_run(in_use, adoption, made)
        except OSError as error:
            message = f"Could not prepare a private inspection folder in {INSPECTOR_HOME}: {error}"
            raise InspectionUnknownError(message) from error
        try:
            yield run
        except InspectionUnknownError as error:
            copied = f" {logs_copied_to(run.folder, evidence)}" if evidence is not None else ""
            said = kept_for_its_logs(run.folder)
            in_use.close()
            sweep_after_a_run(run.folder)
            message = f"{error}{copied} {said}"
            raise type(error)(message) from error
        if keep or keep_logs:
            copied = f" {logs_copied_to(run.folder, evidence)}" if keep_logs and evidence is not None else ""
            say(f"{kept_for_its_logs(run.folder)}{copied}")
            say(f"answered from the run in {run.folder}")
        in_use.close()
        sweep_after_a_run(run.folder)


def kept_for_its_logs(folder: Path) -> str:
    try:
        (folder / KEPT_MARKER).touch()
    except OSError as error:
        return f"Could not keep {folder} for its logs: {error.strerror}."
    return f"The run's folder stays in {folder} until {KEPT_RUNS} newer runs are kept."


def logs_copied_to(folder: Path, evidence: Path) -> str:
    log_root = folder / "inspection-log"
    if log_root.is_symlink():
        return f"Did not copy PyCharm's logs: {log_root} is a link, and the copy never follows one."
    logs = evidence / f"inspect-python-{folder.name}"
    try:
        # Only an empty folder goes; a link, a file or a folder holding anything stays, and nothing is merged into it.
        logs.rmdir()
    except FileNotFoundError:
        pass
    except OSError as error:
        return f"Did not copy PyCharm's logs: {logs} already exists and is not an empty folder ({error.strerror})."
    try:
        shutil.copytree(log_root, logs, symlinks=True)
    except (OSError, shutil.Error) as failure:
        return f"Could not copy PyCharm's logs into {logs}: {failure}"
    return f"PyCharm's logs are copied to {logs}."


def claim_run(in_use: ExitStack, adoption: Adoption, made: list[Path]) -> Run:
    require_home_without_links()
    (INSPECTOR_HOME / "runs").mkdir(parents=True, exist_ok=True)
    with exclusive_setup() as setup:
        sweep_before_a_run(setup)
        folder = made_run_folder()
        made.append(folder)
        locks = [in_use.enter_context(locked(folder, fcntl.LOCK_SH))]
        try:
            plugins = set_up_run(adoption, folder, setup, in_use, locks)
        except InspectionUnknownError as error:
            message = f"{error} {kept_for_its_logs(folder)}"
            sweep_after_a_run(folder, setup)
            raise InspectionUnknownError(message) from error
    return Run(folder, plugins, tuple(locks), adoption)


def made_run_folder(prefix: str | None = None) -> Path:
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=INSPECTOR_HOME / "runs"))
    (folder / MADE_MARKER).touch()
    return folder


def set_up_run(adoption: Adoption, folder: Path, setup: Setup, in_use: ExitStack, locks: list[int]) -> Path:
    try:
        (folder / "home").mkdir()
        return installed_for(adoption, folder, setup, in_use, locks)
    except OSError as error:
        message = f"Could not prepare the private inspection folder {folder}: {error}"
        raise InspectionUnknownError(message) from error


def installed_for(adoption: Adoption, folder: Path, setup: Setup, in_use: ExitStack, locks: list[int]) -> Path:
    install_pinned_inspector(setup)
    require_inspector_present()
    locks.append(in_use.enter_context(locked(PYCHARM.parent, fcntl.LOCK_SH)))
    require_inspector_present()
    plugins = adopted_plugins(adoption)
    install_adopted_plugins(adoption, plugins, folder / "plugins")
    locks.append(in_use.enter_context(locked(plugins, fcntl.LOCK_SH)))
    return plugins


def require_home_without_links() -> None:
    for part in (INSPECTOR_HOME / "runs", INSPECTOR_HOME, *INSPECTOR_HOME.parents):
        if part.is_symlink():
            message = (
                f"{part}, on the path of the inspection home {INSPECTOR_HOME}, is a link, so the inspector removes nothing "
                "there. Set INSPECT_PYTHON_HOME to a path without links, then inspect again."
            )
            raise InspectionUnknownError(message)


@contextmanager
def lent_license(run: Run) -> Generator[None]:
    lent = run.folder / "config" / LICENSE
    try:
        lend_users_license(lent)
        yield
    finally:
        lent.unlink(missing_ok=True)


def lend_users_license(lent: Path) -> None:
    owned = users_license()
    if owned is None or not owned.is_file():
        return
    try:
        lent.parent.mkdir(exist_ok=True)
        lent.touch(mode=0o600)
        shutil.copyfile(owned, lent)
    except OSError as error:
        message = f"Could not copy the PyCharm license {owned} into {lent}: {error.strerror}"
        raise InspectionUnknownError(message) from error


def users_license() -> Path | None:
    metadata = PYCHARM / "Contents" / "Resources" / "product-info.json"
    try:
        return USERS_JETBRAINS_CONFIG / json.loads(metadata.read_text())["dataDirectoryName"] / LICENSE
    except OSError, ValueError, KeyError, TypeError:
        return None


@dataclass(frozen=True)
class RunFolder:
    name: str
    kept_at: float | None


@contextmanager
def opened_runs() -> Generator[int]:
    require_home_without_links()
    descriptor = os.open(INSPECTOR_HOME / "runs", OPEN_FOLDER)
    try:
        require_runs_on_the_homes_file_system(descriptor)
        yield descriptor
    finally:
        os.close(descriptor)


def require_runs_on_the_homes_file_system(runs: int) -> None:
    if os.fstat(runs).st_dev != INSPECTOR_HOME.stat().st_dev:
        message = (
            f"{INSPECTOR_HOME / 'runs'} is another file system mounted in the inspection home, so the inspector removes "
            "nothing there. Unmount it, or set INSPECT_PYTHON_HOME to a folder of its own, then inspect again."
        )
        raise InspectionUnknownError(message)


def sweep_before_a_run(setup: Setup | None = None) -> None:
    with opened_runs() as runs:
        made = made_run_folders(runs)
        remove_each_unless_in_use(runs, [folder for folder in made if folder.kept_at is None] + beyond_the_cap(made), setup)


def sweep_after_a_run(own: Path, setup: Setup | None = None) -> None:
    # Without the home's lock, so a run that just claimed its folder may not hold it yet: only kept folders and this
    # run's own are removed here.
    try:
        with opened_runs() as runs:
            made = made_run_folders(runs)
            mine = [folder for folder in made if folder.name == own.name and folder.kept_at is None]
            if own.name in remove_each_unless_in_use(runs, mine + beyond_the_cap(made), setup):
                say(f"A process this run started still holds {own}, so the next inspection removes it.")
    except (InspectionUnknownError, OSError) as error:
        say(f"Removed nothing in {INSPECTOR_HOME / 'runs'} after the run: {error}")


def made_run_folders(runs: int) -> list[RunFolder]:
    made, unmarked = run_folders(runs)
    if unmarked:
        say(
            f"Leaving {', '.join(sorted(unmarked))} in {INSPECTOR_HOME / 'runs'}: they carry no inspector mark, so no "
            "sweep removes them. Folders left by inspector versions before the mark look like this. Remove them by hand "
            "once no inspection uses them."
        )
    return made


def run_folders(runs: int) -> tuple[list[RunFolder], list[str]]:
    made: list[RunFolder] = []
    unmarked: list[str] = []
    with os.scandir(runs) as entries:
        for entry in entries:
            if entry.is_symlink() or (
                entry.is_dir(follow_symlinks=False) and marker_time(runs, f"{entry.name}/{MADE_MARKER}") is None
            ):
                unmarked.append(entry.name)
            elif entry.is_dir(follow_symlinks=False):
                made.append(RunFolder(entry.name, marker_time(runs, f"{entry.name}/{KEPT_MARKER}")))
    return made, unmarked


def marker_time(folder: int, marker: str) -> float | None:
    try:
        found = os.stat(marker, dir_fd=folder, follow_symlinks=False)
    except OSError:
        return None
    return found.st_mtime if stat.S_ISREG(found.st_mode) else None


def beyond_the_cap(made: list[RunFolder]) -> list[RunFolder]:
    kept = sorted((folder for folder in made if folder.kept_at is not None), key=lambda folder: folder.kept_at or 0.0)
    return kept[: max(0, len(kept) - KEPT_RUNS)]


class Removal(Enum):
    REMOVED = "removed"
    IN_USE = "in use"
    KEPT = "kept"
    LEFT = "left"


def remove_each_unless_in_use(runs: int, folders: list[RunFolder], setup: Setup | None) -> list[str]:
    images_until = time.monotonic() + HOUSEKEEPING_SECONDS
    outcomes = {folder.name: remove_unless_in_use(runs, folder, images_until) for folder in folders}
    left = [name for name, outcome in outcomes.items() if outcome is Removal.LEFT]
    if setup is not None:
        setup.left.extend(name for name in left if name not in setup.left)
    elif left:
        say_left_in_all(left)
    return [name for name, outcome in outcomes.items() if outcome is Removal.IN_USE]


def say_left_in_all(names: list[str]) -> None:
    folder = INSPECTOR_HOME / "runs"
    say(
        f"{counted(len(names), 'inspection folder')} in {folder} could not be removed{held_in_all(folder, names)}. "
        "Each is named above; remove them by hand."
    )


def held_in_all(folder: Path, names: list[str]) -> str:
    measured = [name for name in names if is_on_the_homes_file_system(folder / name)]
    unread = [name for name in names if name not in measured]
    if not measured:
        return f"; {', '.join(unread)} could not be read"
    try:
        done = housekeeping([DU, "-skxc", "--", *measured], folder, time.monotonic() + HOUSEKEEPING_SECONDS)
    except subprocess.TimeoutExpired, OSError:
        return f"; their size could not be read within {HOUSEKEEPING_SECONDS} seconds"
    said = done.stdout.splitlines()
    total = said[-1].split() if said else []
    if total[1:] != ["total"] or not total[0].isdigit():
        return "; their size could not be read"
    megabytes = int(total[0]) // 1024
    unread += unreadable_paths(done.stderr)
    if done.returncode or unread:
        return f", holding at least {megabytes} MB in all; {', '.join(unread) or 'part of them'} could not be read"
    return f", holding {megabytes} MB in all"


def is_on_the_homes_file_system(path: Path) -> bool:
    try:
        return os.lstat(path).st_dev == INSPECTOR_HOME.stat().st_dev
    except OSError:
        return False


def unreadable_paths(said: str) -> list[str]:
    return [line.removeprefix("du: ").rsplit(": ", 1)[0] for line in said.splitlines() if line.startswith("du: ")]


def housekeeping(command: list[str], folder: Path, until: float) -> subprocess.CompletedProcess[str]:
    left = until - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return subprocess.run(  # noqa: S603 the system's own du and hdiutil
        command, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=left, check=False
    )


def remove_unless_in_use(runs: int, listed: RunFolder, images_until: float) -> Removal:
    folder = INSPECTOR_HOME / "runs" / listed.name
    try:
        descriptor = os.open(listed.name, OPEN_FOLDER, dir_fd=runs)
    except OSError as error:
        say(f"Could not open the inspection folder {folder} to remove it: {error.strerror}")
        return Removal.LEFT
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return Removal.IN_USE
        except OSError as error:
            say(f"Could not lock the inspection folder {folder} to remove it: {error.strerror}")
            return Removal.LEFT
        if marker_time(descriptor, KEPT_MARKER) != listed.kept_at:
            return Removal.KEPT
        left = (
            unmarked_or_elsewhere(descriptor, os.fstat(runs).st_dev, folder)
            or detached_recorded_image(descriptor, folder, images_until)
            or removed_run_folder(runs, descriptor, folder)
        )
    finally:
        os.close(descriptor)
    if left:
        say(f"Could not remove the inspection folder {folder}, so it stays until removed by hand: {'; '.join(left)}")
        return Removal.LEFT
    return Removal.REMOVED


def detached_recorded_image(descriptor: int, folder: Path, until: float) -> list[str]:
    try:
        device = recorded_device(descriptor)
    except FileNotFoundError:
        return []
    except OSError as error:
        return [f"{folder / ATTACHED_IMAGE}: could not read the disk image recorded there: {error.strerror}"]
    if not device:
        return [f"{folder / ATTACHED_IMAGE}: it names no disk image device, so an image may still be mounted in {folder / 'mount'}"]
    return detached_if_attached(descriptor, folder, device, until)


def opened_path(folder: int) -> str:
    if sys.platform == "darwin":
        return os.fsdecode(fcntl.fcntl(folder, fcntl.F_GETPATH, bytes(PATH_BUFFER)).split(b"\0", 1)[0])
    return str(Path(f"/proc/self/fd/{folder}").readlink())


def image_in(folder: int) -> str:
    return f"{opened_path(folder)}/PyCharm.dmg"


def detached_if_attached(descriptor: int, folder: Path, device: str, until: float) -> list[str]:
    try:
        if not is_attached_from(image_in(descriptor), device, until, folder):
            return []
        done = housekeeping([HDIUTIL, "detach", device], folder, until)
    except AttachmentsUnreadError as error:
        return [f"{folder}: could not tell whether the disk image {device} recorded there is still attached: {error}"]
    except (subprocess.TimeoutExpired, OSError) as error:
        return [f"{folder}: the disk image {device} attached there did not detach: {error}"]
    if done.returncode:
        return [f"{folder}: the disk image {device} attached there did not detach: {' '.join(done.stderr.split())}"]
    return []


def recorded_device(folder: int) -> str:
    record = os.open(ATTACHED_IMAGE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(record) as opened:
        if not stat.S_ISREG(os.fstat(record).st_mode):
            raise OSError(errno.EINVAL, "it is not a regular file")
        return opened.read().strip()


class AttachmentsUnreadError(Exception):
    pass


def is_attached_from(image: str, device: str, until: float, folder: Path) -> bool:
    try:
        listed = housekeeping([HDIUTIL, "info", "-plist"], folder, until)
    except subprocess.TimeoutExpired as error:
        message = f"hdiutil info gave no answer within the {HOUSEKEEPING_SECONDS} seconds a sweep has for disk images"
        raise AttachmentsUnreadError(message) from error
    except OSError as error:
        message = f"hdiutil info could not run: {error.strerror}"
        raise AttachmentsUnreadError(message) from error
    if listed.returncode:
        message = f"hdiutil info exited {listed.returncode}: {' '.join(listed.stderr.split()) or 'it said nothing'}"
        raise AttachmentsUnreadError(message)
    try:
        attached = plistlib.loads(listed.stdout.encode())["images"]
        return any(
            entry["image-path"] == image and any(part.get("dev-entry") == device for part in entry["system-entities"])
            for entry in attached
        )
    except ValueError, expat.ExpatError, KeyError, TypeError, AttributeError:
        message = f"hdiutil info exited {listed.returncode} without a readable list of attached images"
        raise AttachmentsUnreadError(message) from None


def removed_run_folder(runs: int, descriptor: int, folder: Path) -> list[str]:
    try:
        left = emptied_run_folder(descriptor, os.fstat(runs).st_dev, folder)
    except OSError as error:
        return [f"{folder}: {error}"]
    if left:
        return left
    left = removed(os.rmdir, folder.name, runs, folder.parent, loosen=False)
    return left and left + marked_again(descriptor, folder)


def marked_again(folder: int, path: Path) -> list[str]:
    try:
        os.close(os.open(MADE_MARKER, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o644, dir_fd=folder))
    except OSError as error:
        return [f"{path}: could not mark it again for a later sweep: {error.strerror}"]
    return []


def unmarked_or_elsewhere(folder: int, device: int, path: Path) -> list[str]:
    if os.fstat(folder).st_dev != device:
        return [f"{path}: another file system is mounted there"]
    if marker_time(folder, MADE_MARKER) is None:
        return [f"{path}: it no longer carries the inspector's mark"]
    return []


def emptied_run_folder(folder: int, device: int, path: Path) -> list[str]:
    if left := unmarked_or_elsewhere(folder, device, path):
        return left
    left = removed_contents(folder, device, path, spared=MARKERS)
    for marker in MARKERS:
        left = left or removed(os.unlink, marker, folder, path, loosen=True)
    return left


def removed_contents(folder: int, device: int, path: Path, spared: tuple[str, ...] = ()) -> list[str]:
    left: list[str] = []
    with os.scandir(folder) as entries:
        listed = [entry for entry in entries if entry.name not in spared]
    for entry in listed:
        if entry.is_dir(follow_symlinks=False):
            left += removed_folder(folder, entry.name, device, path)
        else:
            left += removed(os.unlink, entry.name, folder, path, loosen=True)
    return left


def removed_folder(parent: int, name: str, device: int, path: Path) -> list[str]:
    try:
        descriptor = os.open(name, OPEN_FOLDER, dir_fd=parent)
    except OSError as error:
        return [f"{path / name}: {error.strerror}"]
    try:
        if os.fstat(descriptor).st_dev != device:
            return [f"{path / name}: another file system is mounted there"]
        left = removed_contents(descriptor, device, path / name)
    finally:
        os.close(descriptor)
    return left or removed(os.rmdir, name, parent, path, loosen=True)


def removed(remove: Callable[..., None], name: str, folder: int, path: Path, *, loosen: bool) -> list[str]:
    try:
        remove(name, dir_fd=folder)
    except PermissionError as error:
        if not loosen:
            return [f"{path / name}: {error.strerror}"]
        # Only a folder inside the tree being removed is loosened, through its descriptor: a clone keeps an
        # environment's read-only folder read-only.
        os.fchmod(folder, stat.S_IRWXU)
        return removed(remove, name, folder, path, loosen=False)
    except FileNotFoundError:
        return []
    except OSError as error:
        return [f"{path / name}: {error.strerror}"]
    return []


def adopted_plugins(adoption: Adoption) -> Path:
    pins = hashlib.sha256(json.dumps(adoption.plugins, sort_keys=True).encode()).hexdigest()
    return INSPECTOR_HOME / "plugin-sets" / pins[:16]


def install_adopted_plugins(adoption: Adoption, plugins: Path, partial: Path) -> None:
    if plugins.exists():
        return
    say(f"installing {len(adoption.plugins)} PyCharm plugins into {plugins}")
    for plugin, version in adoption.plugins.items():
        url = f"{MARKETPLACE_DOWNLOAD}?{urlencode({'pluginId': plugin, 'version': version})}"
        try:
            with urllib.request.urlopen(url) as response:  # noqa: S310 a fixed https URL
                zipfile.ZipFile(io.BytesIO(response.read())).extractall(partial)
        except (OSError, zipfile.BadZipFile) as error:
            message = f"Could not install the PyCharm plugin {plugin} {version} from {url}: {error}"
            raise InspectionUnknownError(message) from error
    plugins.parent.mkdir(exist_ok=True)
    partial.rename(plugins)


def retire_unused_builds() -> None:
    ides = INSPECTOR_HOME / "ides"
    if not is_this_homes_pinned_build(ides):
        say("Leaving earlier PyCharm builds in place because the selected build is not this inspection home's own.")
        return
    try:
        with exclusive_setup() as setup, opened_runs() as runs:
            for build in [build for build in sorted(ides.iterdir()) if is_earlier_build(build)]:
                retire_unless_in_use(build, runs, setup)
    except (InspectionUnknownError, OSError) as error:
        say(f"Could not finish removing old PyCharm builds: {error}")


def retire_unless_in_use(build: Path, runs: int, setup: Setup) -> None:
    try:
        with locked(build, fcntl.LOCK_EX | fcntl.LOCK_NB):
            retire_build(build, runs, setup)
    except BlockingIOError:
        say(f"Keeping PyCharm build {build.name} while another inspection uses it.")
    except OSError as error:
        say(f"Could not remove PyCharm build {build.name}: {error}")


def is_this_homes_pinned_build(ides: Path) -> bool:
    linked = any(path.is_symlink() for path in (ides, PYCHARM.parent, PYCHARM))
    return not linked and ides / PYCHARM_BUILD / "PyCharm.app" == PYCHARM and is_pycharm_build(PYCHARM, PYCHARM_BUILD)


def is_earlier_build(build: Path) -> bool:
    app = build / "PyCharm.app"
    return build.name != PYCHARM_BUILD and not build.is_symlink() and not app.is_symlink() and is_pycharm_build(app, build.name)


def is_pycharm_build(app: Path, number: str) -> bool:
    inspector = app / "Contents" / "bin" / "inspect.sh"
    if BUILD_NUMBER.fullmatch(number) is None or not inspector.is_file() or not os.access(inspector, os.X_OK):
        return False
    try:
        product = json.loads((app / "Contents" / "Resources" / "product-info.json").read_text())
        return bool(product["productCode"] == "PY" and product["buildNumber"] == number)
    except OSError, ValueError, KeyError, TypeError:
        return False


def retire_build(build: Path, runs: int, setup: Setup) -> None:
    mounts = mounts_inside(build / "PyCharm.app")
    if mounts:
        say(f"Leaving PyCharm build {build.name} in place: another file system is mounted at {', '.join(mounts)}.")
        return
    retired = made_run_folder("retired.")
    try:
        (build / "PyCharm.app").rename(retired / "PyCharm.app")
    except OSError as error:
        say(f"Could not move PyCharm build {build.name} out of {build} to remove it: {error.strerror}")
        remove_each_unless_in_use(runs, [RunFolder(retired.name, None)], setup)
        return
    remove_each_unless_in_use(runs, [RunFolder(retired.name, None)], setup)
    remove_emptied_build_folder(build)
    say(f"retired PyCharm build {build.name}")


def mounts_inside(folder: Path) -> list[str]:
    device = INSPECTOR_HOME.stat().st_dev
    if os.lstat(folder).st_dev != device:
        return [str(folder)]
    mounts: list[str] = []
    for parent, folders, _files in os.walk(folder):
        for name in list(folders):
            if os.lstat(Path(parent, name)).st_dev != device:
                mounts.append(str(Path(parent, name)))
                folders.remove(name)
    return mounts


def remove_emptied_build_folder(build: Path) -> None:
    finder_file = build / ".DS_Store"
    with suppress(OSError):
        if not finder_file.is_symlink() and finder_file.is_file():
            finder_file.unlink()
        build.rmdir()


def planted_paths(adoption: Adoption) -> list[str]:
    return [f"{PLANTED_FOLDER}/{file}" for file in planted_files(adoption)]


def require_planted_folder_free(files: list[str]) -> None:
    if any(file.startswith(f"{PLANTED_FOLDER}/") for file in files):
        message = f"The repository has its own {PLANTED_FOLDER} folder, which this tool needs for its proofs."
        raise InspectionUnknownError(message)


def copy_environment(source: Path, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    for part in source.iterdir():
        resolved = part.resolve()
        if resolved.is_dir():
            # Preserve interpreter launchers; installed package files must be private even when uv linked them.
            shutil.copytree(resolved, destination / part.name, symlinks=part.name == "bin", copy_function=clone_or_copy)
        else:
            clone_or_copy(resolved, destination / part.name)
    for copied in destination.rglob("*"):
        if copied.is_file(follow_symlinks=False) and os.access(source / copied.relative_to(destination), os.X_OK):
            copied.chmod(0o700)


@dataclass(frozen=True)
class CopiedProject:
    binary: set[str]
    configuration: set[str]
    prepared: Prepared | None


def copy_project(
    repository: Path, files: list[str], run: Run, exceptions: list[ScopedException], snapshot: Snapshot | None = None
) -> CopiedProject:
    project = run.project
    try:
        copy_files(repository, files, project)
        # Without .venv the repository declares a preparation, which may make the environment in the copy.
        if (repository / ".venv").exists():
            copy_environment(repository / ".venv", project / ".venv")
    except OSError as error:
        message = f"Could not copy {repository} and its environment into {project}: {error}"
        raise InspectionUnknownError(message) from error
    if snapshot is not None:
        require_snapshot_kept(repository, snapshot)
    # Classify from the repository's own state, before a preparation could add attributes or settings.
    binary = binary_files(project, files)
    configuration = {file for file in files if is_project_setting(project, file)}
    try:
        prepared = prepare_copy(repository, files, run)
        require_copied_interpreter(repository, project)
        inherit_private_sdk_in_modules(project, files)
        plant_proofs(project, run.adoption)
        define_scopes(project, exceptions)
        set_sql_dialect_if_unset(project)
        configure_plain_project(project)
    except OSError as error:
        message = f"Could not prepare the copy {project} of {repository}: {error}"
        raise InspectionUnknownError(message) from error
    return CopiedProject(binary, configuration, prepared)


def require_copied_interpreter(repository: Path, project: Path) -> None:
    interpreter = project / ".venv" / "bin" / "python"
    if not interpreter.is_file():
        message = (
            f"{repository} has no interpreter at .venv/bin/python, and its preparation made none in the copy {project}. "
            "Make the preparation create .venv, or run `uv sync` in the repository, then inspect again."
        )
        raise InspectionUnknownError(message)
    # The interpreter must run the copy's own environment, not one a preparation reused from elsewhere.
    result = run_quietly([interpreter, "-I", "-B", "-c", "import sys; print(sys.prefix)"], project)
    if result.returncode:
        message = f"Could not run the copy's interpreter {interpreter}: {result.stderr.strip()}"
        raise InspectionUnknownError(message)
    prefix = Path(result.stdout.strip()).resolve()
    if not prefix.is_relative_to(project.resolve()):
        message = (
            f"The copy's interpreter {interpreter} runs the environment {prefix}, outside the copy, so its packages are not "
            "the private ones the inspection needs. Make the preparation create .venv in the copy, then inspect again."
        )
        raise InspectionUnknownError(message)


def inside(project: Path, path: Path) -> Path:
    if not path.resolve().is_relative_to(project.resolve()):
        message = f"{path} leads outside the inspected copy {project}, so the inspector will not write there."
        raise InspectionUnknownError(message)
    return path


@dataclass(frozen=True)
class Prepared:
    roots: tuple[Path, ...]


@dataclass(frozen=True)
class FileState:
    kind: int
    mode: int
    digest: str


def declared_preparation(project: Path) -> str | None:
    settings = project / PREPARATION_SETTINGS
    if not settings.is_file():
        return None
    try:
        value: Any = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        message = f"Could not read {PREPARATION_SETTINGS}, so whether the repository declares a preparation is unknown: {error}"
        raise InspectionUnknownError(message) from error
    try:
        for key in PREPARATION_KEYS:
            value = value[key]
    except KeyError, TypeError:
        return None
    return preparation_command(value)


def preparation_command(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        problem = "is not a command line"
    elif len(value) > PREPARATION_MAX_LENGTH:
        problem = f"is longer than {PREPARATION_MAX_LENGTH} characters"
    elif not value.isprintable():
        problem = "contains a control character"
    else:
        return value
    message = (
        f"The preparation {'.'.join(PREPARATION_KEYS)} in {PREPARATION_SETTINGS} {problem}. "
        "Declare it as one command line for /bin/sh."
    )
    raise InspectionUnknownError(message)


def prepare_copy(repository: Path, files: list[str], run: Run) -> Prepared | None:
    project = run.project
    command = declared_preparation(project)
    if command is None:
        return None
    require_own_sandbox()
    say(f"preparing the copy with the repository's command: {command}")
    listed = {file: file_state(project / file) for file in files}
    environment, writable = preparation_environment(repository, run)
    git = project / ".git"
    try:
        made_root = run_quietly(["git", "init", "-q"], project, isolated_environment(run.home))
        if made_root.returncode:
            message = f"Could not make the copy {project} a Git root for its preparation: {made_root.stderr.strip()}"
            raise InspectionUnknownError(message)
        code, output = run_sandboxed(command, project, environment, writable, run)
    finally:
        remove_path(git)
    if code:
        hint = (
            " This process runs in a sandbox that forbids another; run the inspection outside it."
            if "sandbox_apply" in output
            else ""
        )
        message = f"The repository's preparation exited {code} in {project}:{hint}\n{last_lines_of(output)}"
        raise InspectionUnknownError(message)
    require_no_links_out(project)
    changed = [file for file, state in listed.items() if file_state(project / file) != state]
    if changed:
        message = (
            f"The repository's preparation changed, replaced or removed files Git lists, so the copy no longer shows the "
            f"repository: {', '.join(changed)}. A preparation may only add files."
        )
        raise InspectionUnknownError(message)
    remove_generated_profiles(project, files)
    roots: list[Path] = []
    for module in listed_modules(project):
        roots.extend(root for root in module_roots(project, module, files) if root not in roots)
    require_roots_filled(roots)
    return Prepared(tuple(roots))


def file_state(path: Path) -> FileState | None:
    try:
        status = path.lstat()
        if stat.S_ISREG(status.st_mode):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            digest = str(path.readlink()) if stat.S_ISLNK(status.st_mode) else ""
    except FileNotFoundError:
        return None
    return FileState(stat.S_IFMT(status.st_mode), stat.S_IMODE(status.st_mode), digest)


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def preparation_environment(repository: Path, run: Run) -> tuple[dict[str, str], list[Path]]:
    temporary, docker = run.folder / "preparation-tmp", run.folder / "docker-config"
    temporary.mkdir(exist_ok=True)
    copy_docker_config(docker)
    folders = {
        "UV_CACHE_DIR": Path(callers_uv_folder(repository, "cache")),
        "UV_PYTHON_INSTALL_DIR": Path(callers_uv_folder(repository, "python")),
        "XDG_CACHE_HOME": INSPECTOR_HOME / "prepared",
        "DOCKER_CONFIG": docker,
        "TMPDIR": temporary,
    }
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    environment = (
        isolated_environment(run.home) | {name: str(folder) for name, folder in folders.items()} | {"UV_LINK_MODE": "clone"}
    )
    return environment, [run.project, run.home, *folders.values()]


def copy_docker_config(destination: Path) -> None:
    # The private copy keeps docker's settings and plugins, so a preparation cannot change the caller's.
    source = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
    destination.mkdir(exist_ok=True)
    for part in DOCKER_CONFIG_PARTS:
        if (source / part).is_dir():
            shutil.copytree(source / part, destination / part, symlinks=True)
        elif (source / part).is_file():
            shutil.copy2(source / part, destination / part)


def sandbox_profile(writable: list[Path]) -> str:
    def literal(path: Path) -> str:
        return '"' + str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"') + '"'

    allowed = " ".join(f"(subpath {literal(path)})" for path in writable)
    return f'(version 1)(allow default)(deny file-write*)(allow file-write* {allowed} (subpath "/dev"))'


def require_own_sandbox() -> None:
    if not SANDBOX_EXEC.is_file():
        message = f"A declared preparation runs only inside macOS {SANDBOX_EXEC}, which this machine does not have."
        raise InspectionUnknownError(message)
    if process_is_sandboxed():
        message = (
            "This repository declares a preparation, and this process already runs inside a macOS sandbox, which "
            "cannot hold another; a preparation never runs unconfined. Run the inspection from an unsandboxed parent: "
            "the rebuild launcher, or macOS CI."
        )
        raise InspectionUnknownError(message)


def process_is_sandboxed() -> bool:
    # sandbox_check with no operation asks only whether any sandbox confines the process. Where it cannot be asked,
    # sandbox-exec itself still refuses to nest, and the preparation answers UNKNOWN from its exit.
    try:
        check = ctypes.CDLL(SYSTEM_LIBRARY).sandbox_check
    except OSError, AttributeError:
        return False
    check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    check.restype = ctypes.c_int
    return check(os.getpid(), None, 0) != 0


def run_sandboxed(command: str, project: Path, environment: dict[str, str], writable: list[Path], run: Run) -> tuple[int, str]:
    sandboxed = [SANDBOX_EXEC, "-p", sandbox_profile(writable), "/bin/sh", "-c", command]
    log = run.folder / "preparation.log"
    # Output goes to a file, so a child left holding it open cannot delay the wait for the command itself.
    try:
        with log.open("w") as output:
            process = subprocess.Popen(  # noqa: S603 the repository's own declared setup, confined by the sandbox
                sandboxed,
                cwd=project,
                env=environment,
                pass_fds=run.locks,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as error:
        message = f"Could not start the repository's preparation in {project}: {error}"
        raise InspectionUnknownError(message) from error
    try:
        process.wait(timeout=INSPECTOR_TIMEOUT_SECONDS)
        left_running = process_group_alive(process.pid)
    except subprocess.TimeoutExpired as error:
        stopped = stop_process_group(process)
        message = f"The repository's preparation did not finish within {INSPECTOR_TIMEOUT_SECONDS} seconds in {project}. "
        message += f"{said_stopped(process.pid, stopped=stopped)}\n{last_lines_of(log.read_text(errors='replace'))}"
        raise InspectionUnknownError(message) from error
    except BaseException:
        stop_process_group(process)
        raise
    if left_running:
        stopped = stop_process_group(process)
        message = (
            f"The repository's preparation exited {process.returncode} but left processes running in {project}, "
            "which could still change the copy. "
        )
        message += f"{said_stopped(process.pid, stopped=stopped)}\n{last_lines_of(log.read_text(errors='replace'))}"
        raise InspectionUnknownError(message)
    return process.returncode, log.read_text(errors="replace")


def last_lines_of(output: str) -> str:
    return "\n".join(output.splitlines()[-20:])


def process_group_alive(group: int) -> bool:
    # killpg(group, 0) also answers for members that exited and await their parent's wait, so it cannot tell a left process.
    # A listing that fails counts the group as running, so the caller stops it rather than trusts it.
    try:
        listing = subprocess.run(PROCESS_LISTING, capture_output=True, text=True, check=True, timeout=PROCESS_LISTING_SECONDS)  # noqa: S603 fixed system tool
    except OSError, subprocess.SubprocessError:
        return True
    members = (line.split() for line in listing.stdout.splitlines())
    return any(pgid == str(group) and not state.startswith(EXITED_PROCESS_STATE) for pgid, state in members)


def stop_process_group(process: subprocess.Popen[bytes]) -> bool:
    with stopping_signals_held():
        for stopping in (signal.SIGTERM, signal.SIGKILL):
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, stopping)
            deadline = time.monotonic() + PROCESS_GROUP_GRACE_SECONDS
            while time.monotonic() < deadline:
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=0.1)
                if process.poll() is not None and not process_group_alive(process.pid):
                    return True
    return False


def said_stopped(group: int, *, stopped: bool) -> str:
    if stopped:
        return "They were stopped."
    return f"After SIGKILL they still ran or could not be listed, so they may still be running in process group {group}."


def require_no_links_out(project: Path) -> None:
    resolved = project.resolve()
    leaving: list[str] = []
    for folder, folders, names in os.walk(project):
        for name in [*folders, *names]:
            path = Path(folder) / name
            if path.is_symlink() and not path.resolve().is_relative_to(resolved) and not is_interpreter_link(project, path):
                leaving.append(path.relative_to(project).as_posix())
    if leaving:
        message = (
            f"After the repository's preparation these links in {project} lead outside it, where the inspector and PyCharm "
            f"could write through them: {', '.join(sorted(leaving))}."
        )
        raise InspectionUnknownError(message)


def is_interpreter_link(project: Path, path: Path) -> bool:
    # A virtual environment's interpreter links to the base Python its pyvenv.cfg names as home, and nowhere else.
    environment = project / ".venv"
    if path.parent != environment / "bin" or not INTERPRETER_NAME.fullmatch(path.name):
        return False
    home = environment_home(environment)
    if home is None or not home.is_dir():
        return False
    bases = {candidate.resolve() for candidate in home.iterdir() if INTERPRETER_NAME.fullmatch(candidate.name)}
    return path.resolve() in bases


def environment_home(environment: Path) -> Path | None:
    try:
        lines = (environment / "pyvenv.cfg").read_text().splitlines()
    except OSError, UnicodeDecodeError:
        return None
    homes = [value.strip() for key, _, value in (line.partition("=") for line in lines) if key.strip() == "home"]
    return Path(homes[0]) if len(homes) == 1 and Path(homes[0]).is_absolute() else None


def remove_generated_profiles(project: Path, files: list[str]) -> None:
    listed = set(files)
    for profile in sorted((project / PROFILES_FOLDER).rglob("*")):
        if profile.is_file() and profile.relative_to(project).as_posix() not in listed:
            inside(project, profile).unlink()


def listed_modules(project: Path) -> list[Path]:
    modules = project / ".idea" / "modules.xml"
    if not modules.is_file():
        return []
    try:
        entries = list(parse(modules).getroot().iterfind(".//module"))  # noqa: S314 read from the private project
    except ParseError as error:
        message = f"Could not read the module list {modules}: {error}"
        raise InspectionUnknownError(message) from error
    paths: list[Path] = []
    for entry in entries:
        location = entry.get("filepath") or entry.get("fileurl", "").removeprefix("file://")
        path = Path(os.path.normpath(location.replace("$PROJECT_DIR$", str(project))))
        if not path.is_relative_to(project):
            message = f"The module list {modules} names {location}, outside the inspected copy."
            raise InspectionUnknownError(message)
        if path not in paths:
            paths.append(path)
    return paths


def module_roots(project: Path, module: Path, files: list[str]) -> list[Path]:
    if module.relative_to(project).as_posix() in files:
        try:
            urls = read_module_settings(inside(project, module).read_bytes()).content_urls
        except (OSError, expat.ExpatError, LookupError) as error:
            message = f"Could not read the module {module} after the repository's preparation: {error}"
            raise InspectionUnknownError(message) from error
        roots = (content_path(url, project, module) for url in urls)
    else:
        roots = name_private_sdk(project, module)
    return [root for root in roots if not root.is_relative_to(project)]


def name_private_sdk(project: Path, module: Path) -> list[Path]:
    try:
        tree = parse(inside(project, module))  # noqa: S314 written by the preparation in the private project
    except (OSError, ParseError) as error:
        message = f"Could not read the module {module} the repository's preparation wrote: {error}"
        raise InspectionUnknownError(message) from error
    manager = tree.getroot().find("component[@name='NewModuleRootManager']")
    if manager is None:
        message = f"The module {module} the repository's preparation wrote has no roots."
        raise InspectionUnknownError(message)
    interpreter = {"type": "jdk", "jdkName": str(project / ".venv"), "jdkType": "Python SDK"}
    entries = [entry for entry in manager.iterfind("orderEntry") if is_python_sdk_entry(entry)]
    for entry in entries:
        entry.attrib.clear()
        entry.attrib.update(interpreter)
    if not entries:
        SubElement(manager, "orderEntry", interpreter)
    tree.write(module, encoding="utf-8", xml_declaration=True)
    return [content_path(content.get("url", ""), project, module) for content in manager.iterfind("content")]


def is_python_sdk_entry(entry: Element) -> bool:
    kind = entry.get("type")
    return kind == "inheritedJdk" or (kind == "jdk" and entry.get("jdkType") == "Python SDK")


def require_roots_filled(roots: list[Path]) -> None:
    empty = [str(root) for root in roots if not root.is_dir() or next(root.iterdir(), None) is None]
    if empty:
        message = f"The repository's preparation attached content roots that are missing or empty: {', '.join(empty)}."
        raise InspectionUnknownError(message)


def require_prepared_roots_kept(project: Path, prepared: Prepared | None) -> None:
    if prepared is None:
        return
    # PyCharm's pyproject sync may rename the module file and rewrite its roots relative to the module during the launch.
    kept: set[Path] = set()
    for module in listed_modules(project):
        try:
            urls = read_module_settings(module.read_bytes()).content_urls
        except OSError, expat.ExpatError, LookupError:
            continue
        kept.update(content_path(url, project, module) for url in urls)
    lost = [str(root) for root in prepared.roots if root not in kept]
    if lost:
        message = (
            f"After the launch no module in {project} has the content roots {', '.join(lost)} that the repository's "
            "preparation wrote, so PyCharm may have reported imports from them as unresolved."
        )
        raise InspectionUnknownError(message)


def selected_scope(analysed: list[str]) -> tuple[str, ...]:
    unsafe = [file for file in analysed if not PATTERN_SAFE_FOLDER.fullmatch(file)]
    if unsafe:
        message = (
            f"Cannot name {', '.join(unsafe)} in a PyCharm scope, which takes letters, digits, '.', '_', '-' and '/'. "
            "Inspect the whole project, or rename the file."
        )
        raise InspectionUnknownError(message)
    return "-scope", "||".join([*(f"{FROM_PROJECT_ROOT}{file}" for file in analysed), f"{FROM_PROJECT_ROOT}{PLANTED_FOLDER}//*"])


def attached_twins(prepared: Prepared | None, analysed: list[str]) -> dict[str, frozenset[Path]]:
    roots = outermost_roots(prepared.roots) if prepared is not None else []
    found = {file: frozenset((root / file).resolve() for root in roots if (root / file).is_file()) for file in analysed}
    twins: dict[str, frozenset[Path]] = {file: paths for file, paths in found.items() if paths}
    if twins:
        named = sorted(str(path) for paths in twins.values() for path in paths)
        say(f"also analysed, since an attached root has the same path: {', '.join(named)}")
    return twins


def outermost_roots(roots: Sequence[Path]) -> list[Path]:
    return [root for root in roots if not any(root != other and root.is_relative_to(other) for other in roots)]


def reported_path(project: Path, finding: Finding) -> Path:
    path = Path(finding.file.removeprefix("file://"))
    return (path if path.is_absolute() else project / path).resolve()


def launch_scope(project: Path, prepared: Prepared | None) -> tuple[str, ...]:
    # A file: pattern matches paths relative to each content root, so it cannot tell the copy from roots outside it.
    return ("-d", str(project)) if prepared is not None and prepared.roots else WHOLE_COPY_BUT_ENVIRONMENT


def copy_files(source: Path, files: list[str], destination: Path) -> None:
    for file in files:
        (destination / file).parent.mkdir(parents=True, exist_ok=True)
        clone_or_copy(source / file, destination / file)


def clone_or_copy(source: str | Path, destination: str | Path) -> None:
    # A clone is a file of its own that shares unchanged blocks, so it costs no space until one side changes.
    if clonefile(source, destination):
        return
    shutil.copy2(source, destination)


def clonefile(source: str | Path, destination: str | Path) -> bool:
    try:
        clone = ctypes.CDLL(SYSTEM_LIBRARY).clonefile
    except OSError, AttributeError:
        return False
    clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    clone.restype = ctypes.c_int
    return clone(os.fsencode(source), os.fsencode(destination), 0) == 0


def shared_pool_workers(inspected: Sequence[str]) -> int:
    python_files = sum(PurePosixPath(file).suffix in {".py", ".pyi"} for file in inspected)
    return min(max(python_files + SPARE_SHARED_POOL_WORKERS, FEWEST_SHARED_POOL_WORKERS), MOST_SHARED_POOL_WORKERS)


def write_run_settings(
    version: str, run: Run, exceptions: list[ScopedException], inspected: Sequence[str]
) -> tuple[Path, dict[str, str]]:
    profile, properties, vm_options = (run.folder / name for name in ("profile.xml", "idea.properties", "pycharm.vmoptions"))
    profile.write_text(profile_for(version, exceptions))
    properties.write_text(ide_properties(run))
    run.options.mkdir(parents=True, exist_ok=True)
    (run.options / "python-security.xml").write_text(SECURITY_STARTUP_SCAN_OFF)
    vm_options.write_text(
        f"-Xmx{INSPECTOR_MAX_HEAP}\n-Duser.home={run.home}\n-Dij.load.shell.env=false\n"
        "-Dide.inspect.activity.based.inspections.enabled=true\n"
        f"-Djava.util.concurrent.ForkJoinPool.common.parallelism={shared_pool_workers(inspected)}\n"
        f"-Didea.log.debug.categories={SDK_REFRESH_LOGGER}\n"
    )
    environment = isolated_environment(run.home)
    path = f"{folder_of_pinned_shellcheck(run)}{os.pathsep}{environment.get('PATH', os.defpath)}"
    require_pinned_shellcheck_found(path, run)
    return profile, environment | {
        "PATH": path,
        "PYCHARM_PROPERTIES": str(properties),
        "PYCHARM_VM_OPTIONS": str(vm_options),
    }


def folder_of_pinned_shellcheck(run: Run) -> Path:
    folder = run.folder / "pinned-tools"
    folder.mkdir()
    (folder / SHELLCHECK.name).symlink_to(SHELLCHECK)
    return folder


def declared_shellcheck_package() -> str:
    try:
        declared = requires(CATALOG_DISTRIBUTION) or []
        installed = installed_version(SHELLCHECK_DISTRIBUTION)
    except PackageNotFoundError as error:
        message = (
            f"The installed metadata of {error.name} is missing, so the ShellCheck this package pins cannot be checked; "
            "reinstall the catalog with uv sync"
        )
        raise InspectionUnknownError(message) from error
    matches = (EXACT_SHELLCHECK_PIN.match(requirement) for requirement in declared)
    pins = [found["version"] for found in matches if found is not None]
    if pins != [installed]:
        message = (
            f"The catalog pins {SHELLCHECK_DISTRIBUTION} {' and '.join(pins) or 'at no exact version'}, "
            f"but {installed} is installed, so PyCharm would not run the pinned ShellCheck; reinstall the catalog with uv sync"
        )
        raise InspectionUnknownError(message)
    return installed


def require_pinned_shellcheck_found(path: str, run: Run) -> None:
    pinned = declared_shellcheck_package().rpartition(".")[0]
    found = shutil.which(SHELLCHECK.name, path=path)
    if found is None or Path(found).resolve() != SHELLCHECK.resolve():
        message = f"PyCharm would run {found or 'no ShellCheck'}, not the ShellCheck {pinned} this package pins at {SHELLCHECK}."
        raise InspectionUnknownError(message)
    said = run_quietly([found, "--version"], run.folder).stdout
    if f"version: {pinned}" not in said.splitlines():
        message = (
            f"The ShellCheck at {SHELLCHECK} is not the {pinned} this package pins: {' '.join(said.split()) or 'it said nothing'}"
        )
        raise InspectionUnknownError(message)


def profile_for(version: str, exceptions: list[ScopedException]) -> str:
    scoped = "".join(
        f'    <inspection_tool class="{exception.inspection}" enabled="true" level="{exception.level}" enabled_by_default="true">\n'
        f'      <scope name="{exception.scope}" level="{exception.level}" enabled="false" />\n'
        "    </inspection_tool>\n"
        for exception in exceptions
    )
    return PROFILE_TEMPLATE.read_text().replace("PYTHON_VERSION", version).replace("  </profile>", f"{scoped}  </profile>")


def ide_properties(run: Run) -> str:
    folders = {kind: run.folder / kind for kind in ("config", "system")} | {"plugins": run.plugins, "log": run.inspection_log}
    return "".join(f"idea.{kind}.path={folder}\n" for kind, folder in folders.items())


def passed_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in PASSED_ENVIRONMENT if name in os.environ}


def isolated_environment(home: Path) -> dict[str, str]:
    return passed_environment() | {"HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}


def set_sql_dialect_if_unset(project: Path) -> None:
    dialects = inside(project, project / ".idea" / "sqldialects.xml")
    if not dialects.exists():
        inside(project, dialects.parent).mkdir(exist_ok=True)
        inside(project, dialects).write_text(POSTGRESQL_DIALECT)


def is_uv_project(project: Path) -> bool:
    return (project / RUFF_SETTINGS_FILE).is_file() and (project / UV_LOCK).is_file()


def define_scopes(project: Path, exceptions: list[ScopedException]) -> None:
    require_scopes_free(project, exceptions)
    for exception in exceptions:
        require_pattern_safe(exception)
        scope = f'<scope name="{exception.scope}" pattern="{exception.pattern}" />'
        inside(project, project / SCOPES_FOLDER).mkdir(parents=True, exist_ok=True)
        inside(project, project / SCOPES_FOLDER / exception.scope_file).write_text(
            f'<component name="DependencyValidationManager">{scope}</component>\n'
        )


def require_scopes_free(project: Path, exceptions: list[ScopedException]) -> None:
    reserved_files = {exception.scope_file for exception in exceptions}
    for supplied in sorted((project / SCOPES_FOLDER).glob("*.xml")):
        if supplied.name in reserved_files or SCOPE_NAME_PREFIX in supplied.read_text(errors="replace"):
            message = (
                f"The repository's {SCOPES_FOLDER / supplied.name} uses a name the inspector reserves for its own scopes "
                f"({SCOPE_NAME_PREFIX.strip()}). Rename that scope or its file, then inspect again."
            )
            raise InspectionUnknownError(message)


def require_pattern_safe(exception: ScopedException) -> None:
    unsafe = [folder for folder in exception.folders if folder != "." and not PATTERN_SAFE_FOLDER.fullmatch(folder)]
    if unsafe:
        message = (
            f"Cannot name {', '.join(unsafe)} in a PyCharm scope, so {exception.inspection} cannot be turned off there. "
            "Use letters, digits, '.', '_' or '-' in the folder names, then inspect again."
        )
        raise InspectionUnknownError(message)


def configure_plain_project(project: Path) -> None:
    modules = inside(project, project / ".idea" / "modules.xml")
    if modules.exists() or is_uv_project(project):
        return
    inside(project, modules.parent)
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


@dataclass(frozen=True)
class SdkEntry:
    start: int
    end: int
    name: str


@dataclass(frozen=True)
class ModuleSettings:
    content_urls: list[str]
    sdk_entries: list[SdkEntry]


def read_module_settings(text: bytes) -> ModuleSettings:
    parser = expat.ParserCreate()
    settings = ModuleSettings([], [])
    opened: list[tuple[int, str]] = []

    def close_opened_tags(*_: object) -> None:
        settings.sdk_entries.extend(SdkEntry(start, parser.CurrentByteIndex, name) for start, name in opened)
        opened.clear()

    def read_element(tag: str, attributes: dict[str, str]) -> None:
        close_opened_tags()
        if tag == "content":
            settings.content_urls.append(attributes.get("url", ""))
        if tag == "orderEntry" and attributes.get("type") == "jdk" and attributes.get("jdkType") == "Python SDK":
            opened.append((parser.CurrentByteIndex, attributes.get("jdkName", "")))

    parser.StartElementHandler = read_element
    parser.EndElementHandler = parser.CharacterDataHandler = parser.CommentHandler = close_opened_tags
    parser.ParseFile(io.BytesIO(text))
    return settings


def module_folder(project: Path, module: Path) -> Path:
    return project if module.parent == project / ".idea" else module.parent


def content_path(url: str, project: Path, module: Path) -> Path:
    path = url.removeprefix("file://").replace("$MODULE_DIR$", str(module_folder(project, module)))
    return Path(os.path.normpath(path.replace("$PROJECT_DIR$", str(project))))


def is_project_root(url: str, project: Path, module: Path) -> bool:
    return content_path(url, project, module) == project


def with_inherited_sdk(text: bytes, entries: list[SdkEntry]) -> bytes:
    for entry in sorted(entries, key=lambda found: found.start, reverse=True):
        tag = text[entry.start : entry.end]
        ending = b" />" if tag.endswith(b"/>") else b">"
        text = text[: entry.start] + b'<orderEntry type="inheritedJdk"' + b"\n" * tag.count(b"\n") + ending + text[entry.end :]
    return text


def inherit_private_sdk_in_modules(project: Path, files: list[str]) -> None:
    for file in (file for file in files if file.endswith(".iml")):
        module = project / file
        text = module.read_bytes()
        try:
            settings = read_module_settings(text)
        except expat.ExpatError, LookupError:
            continue
        if not settings.sdk_entries:
            continue
        if not any(is_project_root(url, project, module) for url in settings.content_urls):
            names = ", ".join(repr(entry.name) for entry in settings.sdk_entries)
            message = (
                f"The module {file} names the interpreter {names}, which this inspection does not have, and its content "
                "is not the project root, so the repository's .venv may not be its environment. Make the module inherit "
                'the project interpreter (<orderEntry type="inheritedJdk" />) to inspect it with .venv.'
            )
            raise InspectionUnknownError(message)
        inside(project, module).write_bytes(with_inherited_sdk(text, settings.sdk_entries))


def install_local_editables(repository: Path, interpreter: Path, run: Run) -> None:
    inside(run.project, run.project / ".venv" / "lib")
    env = isolated_environment(run.home)
    listed = run_quietly(["uv", "pip", "list", "--editable", "--format", "json", "--python", interpreter], run.project, env)
    if listed.returncode:
        message = f"Could not identify editable packages in the private environment: {listed.stderr.strip()}"
        raise InspectionUnknownError(message)
    packages: list[str | Path] = []
    for distribution in json.loads(listed.stdout):
        original = Path(distribution["editable_project_location"]).resolve()
        if original.is_relative_to(repository):
            packages.extend(("--editable", run.project / original.relative_to(repository)))
    if packages:
        cache = callers_uv_folder(repository, "cache")
        installed = run_quietly(
            ["uv", "pip", "install", "--offline", "--no-deps", "--cache-dir", cache, "--python", interpreter, *packages],
            run.project,
            env,
            pass_fds=run.locks,
        )
        if installed.returncode:
            message = (
                f"Could not install editable packages from the private copy with the build backend in uv's cache {cache}. "
                f"If uv says the backend is not in the cache, run `uv sync` in {repository}, then inspect again. "
                f"uv said: {installed.stderr.strip()}"
            )
            raise InspectionUnknownError(message)


def callers_uv_folder(repository: Path, kind: str) -> str:
    found = run_quietly(["uv", kind, "dir"], repository)
    if found.returncode or not found.stdout.strip():
        message = f"Could not find the uv {kind} folder that built {repository}'s environment: {found.stderr.strip()}"
        raise InspectionUnknownError(message)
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
        message = f"Could not read {configuration} to tell whether uv made the environment: {error}"
        raise InspectionUnknownError(message) from error
    return any(key.strip() == "uv" for key, _, _ in (line.partition("=") for line in settings))


def private_sdk_flavor(project: Path) -> SdkFlavor:
    environment = project / ".venv"
    if not (is_uv_project(project) or is_made_by_uv(environment)):
        return SdkFlavor("VirtualEnvSdkFlavor", {}, {})
    uv = shutil.which("uv")
    if uv is None:
        message = f"uv is not on the PATH, so PyCharm cannot be given the uv interpreter for {project}."
        raise InspectionUnknownError(message)
    markers = {"IS_UV": "true", "UV_WORKING_DIR": str(project), "UV_VENV_PATH": str(environment)}
    return SdkFlavor("UvSdkFlavor", markers, {"uvWorkingDirectory": str(project), "venvPath": str(environment), "uvPath": uv})


PY_94503_FIX_BUILD: Final = "271.5312"


def register_private_sdk(run: Run) -> None:
    project = run.project
    environment = project / ".venv"
    flavor = private_sdk_flavor(project)
    table = Element("application")
    sdk = SubElement(SubElement(table, "component", name="ProjectJdkTable"), "jdk", version="2")
    SubElement(sdk, "name", value=str(environment))
    SubElement(sdk, "type", value="Python SDK")
    SubElement(sdk, "homePath", value=str(environment / "bin" / "python"))
    roots = SubElement(sdk, "roots")
    for kind in ("classPath", "sourcePath"):
        SubElement(SubElement(roots, kind), "root", type="composite")
    additional = SubElement(sdk, "additional", {"ASSOCIATED_PROJECT_PATH": str(project), **flavor.markers})
    SubElement(additional, "setting", name="FLAVOR_ID", value=flavor.name)
    SubElement(additional, "setting", name="FLAVOR_DATA", value=json.dumps(flavor.data))
    try:
        run.options.mkdir(parents=True, exist_ok=True)
        ElementTree(table).write(run.options / "jdk.table.xml", encoding="unicode")
    except OSError as error:
        message = f"Could not register the private interpreter for {project} with PyCharm: {error}"
        raise InspectionUnknownError(message) from error


def select_project_sdk(project: Path) -> None:
    misc = inside(project, project / ".idea" / "misc.xml")
    try:
        root = (
            parse(misc).getroot()  # noqa: S314 read from the private project
            if misc.exists()
            else Element("project", version="4")
        )
        manager = root.find("component[@name='ProjectRootManager']")
        if manager is None:
            manager = SubElement(root, "component", name="ProjectRootManager", version="2")
        manager.set("project-jdk-name", str(project / ".venv"))
        manager.set("project-jdk-type", "Python SDK")
        inside(project, misc.parent).mkdir(exist_ok=True)
        ElementTree(root).write(inside(project, misc), encoding="unicode")
    except (OSError, ParseError) as error:
        message = f"Could not select the private interpreter in {misc}: {error}"
        raise InspectionUnknownError(message) from error


def expand_ide_path(value: str, run: Run) -> str:
    return value.replace("$USER_HOME$", str(run.home)).replace("$PROJECT_DIR$", str(run.project))


def require_private_interpreter_read(run: Run) -> None:
    project = run.project
    environment = project / ".venv"
    try:
        table = parse(run.options / "jdk.table.xml")  # noqa: S314 written by PyCharm in its private home
        settings = parse(project / ".idea/misc.xml")  # noqa: S314 read from the private project
    except (OSError, ParseError, LookupError) as error:
        message = f"Could not read PyCharm's interpreter settings after the inspection: {error}"
        raise InspectionUnknownError(message) from error
    manager = settings.find("component[@name='ProjectRootManager'][@project-jdk-type='Python SDK']")
    selected = expand_ide_path(manager.get("project-jdk-name", ""), run) if manager is not None else ""
    if selected != str(environment):
        message = f"PyCharm finished the inspection with {selected!r} selected instead of the private interpreter {environment}."
        raise InspectionUnknownError(message)
    for sdk in table.iterfind("component[@name='ProjectJdkTable']/jdk"):
        name = sdk.find("name")
        if name is not None and expand_ide_path(name.get("value", ""), run) == selected and was_read_by_pycharm(sdk, run):
            return
    message = (
        f"PyCharm finished the inspection without reading the private interpreter {environment / 'bin' / 'python'}: "
        f"its SDK has no version or no site-packages path. The interpreter's error is in {run.inspection_log / 'idea.log'}."
    )
    raise InspectionUnknownError(message)


def was_read_by_pycharm(sdk: Element, run: Run) -> bool:
    version = sdk.find("version")
    roots = (Path(expand_ide_path(root.get("url", "").removeprefix("file://"), run)) for root in sdk.iterfind(".//root[@url]"))
    return (
        version is not None
        and bool(version.get("value"))
        and any(root.name == "site-packages" and root.is_relative_to(run.project / ".venv") for root in roots)
    )


def inspect_copy(
    repository: Path, files: list[str], run: Run, selected: Sequence[str] | None = None, snapshot: Snapshot | None = None
) -> list[Finding]:
    exceptions = scoped_exceptions(files)
    copied = copy_project(repository, files, run, exceptions, snapshot)
    interpreter = run.project / ".venv" / "bin" / "python"
    try:
        install_local_editables(repository, interpreter, run)
        version = python_version(interpreter, run.project)
        profile, settings = write_run_settings(version, run, exceptions, [*(selected or files), *planted_paths(run.adoption)])
    except OSError as error:
        message = f"Could not prepare PyCharm to inspect {run.project}: {error}"
        raise InspectionUnknownError(message) from error
    ruff = run.folder / "ruff.toml"
    try:
        ruff.write_text(ruff_settings(ruff_target_version(run.project, version), files))
    except OSError as error:
        message = f"Could not write Ruff's settings for {run.project} to {ruff}: {error}"
        raise InspectionUnknownError(message) from error
    register_private_sdk(run)
    select_project_sdk(run.project)
    if selected is None:
        launch = Launch(profile, settings, copied.binary, copied.configuration, launch_scope(run.project, copied.prepared))
        expected = files
    else:
        expected = list(selected)
        analysed = [file for file in expected if file not in copied.binary and file not in copied.configuration]
        twins = attached_twins(copied.prepared, analysed)
        scope = selected_scope(analysed)
        launch = Launch(profile, settings, copied.binary, copied.configuration, scope, twins)
    linted = ruff_findings(run, ruff, expected)
    findings = run_inspector(run, expected + planted_paths(run.adoption), launch)
    require_prepared_roots_kept(run.project, copied.prepared)
    return sorted(set(findings + linted))


@dataclass(frozen=True)
class Launch:
    profile: Path
    settings: dict[str, str]
    binary: set[str]
    configuration: set[str]
    scope: tuple[str, ...] = WHOLE_COPY_BUT_ENVIRONMENT
    attached_twins: dict[str, frozenset[Path]] = field(default_factory=dict[str, frozenset[Path]])


def run_inspector(run: Run, expected: list[str], launch: Launch) -> list[Finding]:
    project = run.project
    configuration = launch.configuration
    if configuration:
        say(f"copied as project settings: {', '.join(sorted(configuration))}")
    with tempfile.TemporaryDirectory() as output:
        command = [INSPECTOR, project, launch.profile, output, "-v2", "-format", "json", *launch.scope]
        with lent_license(run):
            result = run_pycharm(command, run, launch.settings)
        if result.returncode != 0:
            last_lines = "\n".join((result.stdout + result.stderr).splitlines()[-20:])
            message = f"PyCharm's inspector exited {result.returncode} on {project}:\n{last_lines}"
            raise InspectionUnknownError(message)
        require_launch_log_ordered(run)
        require_private_interpreter_read(run)
        required = [file for file in expected if file not in configuration and file not in launch.binary]
        missing = unanalyzed_files(required, result.stdout, project)
        if missing:
            message = (
                f"PyCharm finished {project} without analyzing: {', '.join(missing)}. "
                "Mark a file PyCharm should not analyse, such as a minified or lock file, -diff in the repository's .gitattributes."
            )
            raise InspectionUnknownError(message)
        require_twins_told_apart(launch.attached_twins, result.stdout, project)
        findings = read_findings(Path(output))
    attached = {path for paths in launch.attached_twins.values() for path in paths}
    twins = [finding for finding in findings if reported_path(project, finding) in attached]
    if twins:
        say(
            f"dropped {counted(len(twins), 'finding')} in attached files analysed only because they share a selected "
            f"file's path: {', '.join(sorted({finding.file for finding in twins}))}"
        )
        findings = [finding for finding in findings if finding not in twins]
    unrecognised = sorted({finding.file for finding in findings} - set(expected))
    if unrecognised:
        message = (
            f"PyCharm reported problems in {project} at paths this tool did not ask about, so it cannot tell what they mean: "
            f"{', '.join(repr(file) for file in unrecognised)}"
        )
        raise InspectionUnknownError(message)
    return findings


def run_pycharm(command: list[str | Path], run: Run, settings: dict[str, str]) -> subprocess.CompletedProcess[str]:
    try:
        pycharm = subprocess.Popen(  # noqa: S603 the pinned PyCharm's own inspector
            command,
            cwd=run.folder,
            env=settings,
            pass_fds=run.locks,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        message = f"Could not run {command[0]} in {run.folder}: {error}"
        raise InspectionUnknownError(message) from error
    try:
        stdout, stderr = pycharm.communicate(timeout=INSPECTOR_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as error:
        late = f"{command[0]} did not finish within {INSPECTOR_TIMEOUT_SECONDS} seconds in {run.folder}."
        try:
            waits = where_pycharm_waits(pycharm.pid, run, settings)
        except InspectionUnknownError:
            raise
        except Exception as failure:
            message = f"{late} Its threads could not be read: {failure!r}"
            raise InspectionUnknownError(message) from failure
        finally:
            stop_pycharm(pycharm)
        message = f"{late} {waits}"
        raise InspectionUnknownError(message) from error
    except BaseException:
        stop_pycharm(pycharm)
        raise
    return subprocess.CompletedProcess(command, pycharm.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace"))


@contextmanager
def stopping_signals_held() -> Generator[None]:
    # The run already ends with UNKNOWN, so a stop asked for during cleanup is held until the cleanup ends, then dropped.
    held = signal.pthread_sigmask(signal.SIG_BLOCK, STOPPING_SIGNALS)
    try:
        yield
    finally:
        while pending := signal.sigpending() & set(STOPPING_SIGNALS):
            signal.sigwait(pending)
        signal.pthread_sigmask(signal.SIG_SETMASK, held)


def stop_pycharm(pycharm: subprocess.Popen[bytes]) -> None:
    # The output is discarded unread: a process PyCharm started can keep it open, and its bytes need not decode.
    with stopping_signals_held():
        pycharm.kill()
        for output in (pycharm.stdout, pycharm.stderr):
            if output is not None:
                output.close()
        try:
            pycharm.wait(timeout=PROCESS_GROUP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            seconds = PROCESS_GROUP_GRACE_SECONDS
            say(f"PyCharm (process {pycharm.pid}) had not exited {seconds} seconds after SIGKILL; stop it by hand.")


def where_pycharm_waits(pid: int, run: Run, settings: dict[str, str]) -> str:
    # CI keeps no run folder, so the answer itself says where PyCharm's shared pool waits; the whole dump stays in the run.
    try:
        dumped = subprocess.run(  # noqa: S603 the pinned PyCharm's own thread dump tool
            [THREAD_DUMP, str(pid)],
            env=settings,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=THREAD_DUMP_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"Its threads could not be dumped: {error}"
    if dumped.returncode:
        return f"Its threads could not be dumped: {THREAD_DUMP} exited {dumped.returncode}: {dumped.stderr.strip()}"
    dump = run.inspection_log / THREAD_DUMP_FILE
    try:
        run.inspection_log.mkdir(parents=True, exist_ok=True)
        dump.write_text(dumped.stdout)
    except OSError as error:
        return f"{shared_pool_waits(dumped.stdout)} Its threads could not be saved to {dump}: {error}"
    return f"{shared_pool_waits(dumped.stdout)} Its threads at the limit are in {dump}."


def shared_pool_waits(threads: str) -> str:
    workers = [thread for thread in THREAD_START.split(threads) if thread.startswith(SHARED_POOL_WORKER)]
    idle = [worker for worker in workers if IDLE_POOL_WORKER in worker]
    busy = Counter(
        frame.group(1) if (frame := PYTHON_PLUGIN_FRAME.search(worker)) else "code outside the Python plugin"
        for worker in workers
        if worker not in idle
    )
    if not workers:
        return "Its thread dump shows no worker of PyCharm's shared pool."
    places = "".join(f", {count} in {place}" for place, count in busy.most_common())
    summary = f"PyCharm's shared pool had {len(workers)} workers: {len(idle)} idle{places}."
    waiting = sum(DECLARED_PACKAGES_WAIT in worker for worker in workers if worker not in idle)
    if waiting and not idle:
        return (
            f"{summary} {waiting} of them wait for the project's declared packages and none is idle, which matches "
            f"{DECLARED_PACKAGES_STALL}: PyCharm reads them with the package manager and hands its exit back on this same "
            "pool, so no worker may be left to finish the read."
        )
    return summary


def require_launch_log_ordered(run: Run) -> None:
    folder = run.inspection_log
    try:
        require_setup_finished_before_analysis(read_inspection_log(folder), str(run.project / ".venv"))
    except InspectionUnknownError as error:
        message = f"{error} The log is {folder / 'idea.log'}."
        raise type(error)(message) from error


def is_project_setting(project: Path, file: str) -> bool:
    path = Path(file)
    if path.suffix == ".iml" or (path.name == ".gitignore" and path.parent.name == ".idea"):
        return True
    if path.suffix != ".xml" or ".idea" not in path.parent.parts:
        return False
    try:
        root = parse(project / path).getroot()  # noqa: S314 only the element names of the private copy are used
    except ParseError, OSError, LookupError:
        return False
    return (root.tag == "component" and bool(root.get("name"))) or (
        root.tag == "project" and root.find("component[@name]") is not None
    )


def require_proofs_caught(findings: list[Finding], run: Run) -> None:
    caught = {(finding.file, finding.line, finding.inspection) for finding in findings}
    proofs = run.adoption.proofs.items()
    failed = [name for name, (file, line, check) in proofs if (f"{PLANTED_FOLDER}/{file}", line, check) not in caught]
    if failed:
        message = (
            f"These checks did not catch their planted mistake in {PLANTED_FOLDER}, so a clean answer would be false: "
            f"{', '.join(failed)}. Look in {run.inspection_log / 'idea.log'} and check that the plugins are enabled. "
            f"To reinstall the plugin files, remove {run.plugins} once no inspection is running, since every run shares it. "
            "ShellCheck needs shellcheck on the PATH."
        )
        raise InspectionUnknownError(message)


def without_names_odoo_ide_wrote(findings: list[Finding], run: Run) -> list[Finding]:
    reported = set(findings)
    return [finding for finding in findings if not is_written_by_odoo_ide(finding, reported, run.project)]


def require_odoo_ide_names_reported(findings: list[Finding]) -> None:
    file, line = ODOO_IDE_LOOP_PROOF
    planted = {
        finding.description
        for finding in findings
        if (finding.file, finding.line, finding.inspection) == (f"{PLANTED_FOLDER}/{file}", line, UNUSED_JAVASCRIPT_NAME)
    }
    expected = [f"{UNUSED_FUNCTION}{name}" for name in ODOO_IDE_FUNCTIONS]
    expected += [f"{UNUSED_PARAMETER}{name}" for name in ODOO_IDE_LOOP_FUNCTION_PARAMETERS]
    expected += [f"{UNUSED_PARAMETER}row_{suffix}" for suffix in ODOO_IDE_LOOP_VARIABLE_SUFFIXES]
    gone = [description for description in expected if description not in planted]
    if gone:
        message = (
            f"Odoo IDE no longer makes PyCharm report some names it writes into the planted loop of {PLANTED_FOLDER}/{file}: "
            f"{', '.join(gone)}. Remove the bypass for them, is_written_by_odoo_ide in inspection.py, in the pull request that "
            "moves the Odoo IDE pin."
        )
        raise InspectionUnknownError(message)


def is_written_by_odoo_ide(finding: Finding, reported: set[Finding], project: Path) -> bool:
    is_screen_template = "/static/src/" in f"/{finding.file}" and finding.file.endswith(".xml")
    if finding.inspection != UNUSED_JAVASCRIPT_NAME or not is_screen_template:
        return False
    if finding.description in {f"{UNUSED_FUNCTION}{name}" for name in ODOO_IDE_FUNCTIONS}:
        return True
    if not finding.description.startswith(UNUSED_PARAMETER):
        return False
    name = finding.description.removeprefix(UNUSED_PARAMETER)
    before, after = split_at_finding(finding, project)
    if name in ODOO_IDE_LOOP_FUNCTION_PARAMETERS:
        loop_function = replace(finding, description=f"{UNUSED_FUNCTION}{ODOO_IDE_LOOP_FUNCTION}")
        return loop_function in reported and not re.match(rf"{name}\s*=(>|&gt;)", after)
    variable, _, suffix = name.rpartition("_")
    return (
        variable != ""
        and suffix in ODOO_IDE_LOOP_VARIABLE_SUFFIXES
        and re.search(rf"""\bt-as\s*=\s*["']\s*{re.escape(variable)}$""", before) is not None
    )


def split_at_finding(finding: Finding, project: Path) -> tuple[str, str]:
    try:
        line = (project / finding.file).read_text(encoding="utf-8").split("\n")[finding.line - 1]
    except (OSError, UnicodeDecodeError, IndexError) as error:
        message = (
            f"Could not read line {finding.line} of {finding.file} to tell whether Odoo IDE wrote the name reported there: {error}"
        )
        raise InspectionUnknownError(message) from error
    # PyCharm counts a column in UTF-16 code units, so an emoji before it takes two.
    units = line.encode("utf-16-le")
    place = 2 * (finding.column - 1)
    return units[:place].decode("utf-16-le", errors="replace"), units[place:].decode("utf-16-le", errors="replace")


def is_repository_finding(finding: Finding) -> bool:
    return not finding.file.startswith(f"{PLANTED_FOLDER}/")


def unproven_advisory_checks(findings: list[Finding]) -> list[str]:
    caught = {(finding.file, finding.line, finding.inspection) for finding in findings}
    return [name for name, (file, line, check) in ADVISORY_PROOFS.items() if (f"{PLANTED_FOLDER}/{file}", line, check) not in caught]


@dataclass(frozen=True)
class Inspection:
    findings: list[Finding]
    advisory: list[Finding]
    unproven: list[str]
    unanalysed: list[str] = field(default_factory=list[str])

    def require_every_function_analysed(self) -> None:
        if self.unanalysed:
            message = (
                f"PyCharm gave up analysing {', '.join(self.unanalysed)} and did not check "
                f"{'it' if len(self.unanalysed) == 1 else 'them'} for unbound local variables, so the findings above may "
                "not be all. It stops that analysis after one second, however small the function, so a slow launch can "
                "cause this; run the inspection again."
            )
            raise InspectionUnknownError(message)

    def write_advisory(self) -> None:
        if self.advisory:
            sys.stdout.write(f"advisory: {counted(len(self.advisory), 'grammar or style note')}, never blocking:\n")
            sys.stdout.writelines(f"{finding}\n" for finding in self.advisory)
        if self.unproven:
            sys.stdout.write(
                f"advisory: {', '.join(self.unproven)} did not catch the planted prose mistake, so its silence proves nothing\n"
            )


def proven_findings(
    repository: Path, files: list[str], run: Run, selected: Sequence[str] | None = None, snapshot: Snapshot | None = None
) -> list[Finding]:
    findings = inspect_copy(repository, files, run, selected, snapshot)
    if not run.adoption.odoo:
        require_proofs_caught(findings, run)
        return findings
    kept = without_names_odoo_ide_wrote(findings, run)
    require_proofs_caught(kept, run)
    require_odoo_ide_names_reported(findings)
    return kept


def unanalysed_function(finding: Finding) -> str | None:
    found = TOO_LARGE_TO_ANALYSE.fullmatch(finding.description) if finding.inspection == UNBOUND_LOCAL else None
    return None if found is None else f"{finding.file}:{finding.line} {found.group('function')}"


def counted(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def named_files(repository: Path, files: list[str], names: Sequence[str]) -> list[str]:
    selected: set[str] = set()
    problems: list[str] = []
    for name in names:
        given = Path(name)
        # An absolute name may reach the repository through a linked folder, such as /tmp for /private/tmp.
        path = given.parent.resolve() / given.name if given.is_absolute() else repository / given
        relative = Path(os.path.normpath(path)).relative_to(repository, walk_up=True).as_posix()
        under = [file for file in files if relative == "." or file.startswith(f"{relative}/")]
        if relative == ".." or relative.startswith("../"):
            problems.append(f"{name} (outside the repository)")
        elif relative in files:
            selected.add(relative)
        elif under:
            selected.update(under)
        elif not os.path.lexists(path):
            problems.append(f"{name} (missing)")
        else:
            problems.append(
                f"{name} ({'holds no file' if path.is_dir() else 'is not a file'} Git lists, tracked or untracked and not ignored)"
            )
    if problems:
        message = f"Cannot inspect these named paths of {repository}: {'; '.join(problems)}."
        raise InspectionUnknownError(message)
    return sorted(selected)


def merge_base(repository: Path, base: str) -> str:
    resolved = run_quietly(["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}"], repository)
    if resolved.returncode != 0 or not resolved.stdout.strip():
        message = (
            f"Git in {repository} cannot resolve the base {base}, so it cannot tell which files changed. "
            "Fetch it, or name the branch to compare with in --base REF."
        )
        raise InspectionUnknownError(message)
    found = run_quietly(["git", "merge-base", "--all", "HEAD", resolved.stdout.strip()], repository)
    bases = found.stdout.split() if found.returncode == 0 else []
    if not bases:
        message = (
            f"Git in {repository} finds no merge base of HEAD with {base}, so it cannot tell which files changed. "
            "A shallow clone needs its full history (fetch-depth: 0)."
        )
        raise InspectionUnknownError(message)
    if len(bases) > 1:
        message = (
            f"Git in {repository} finds {len(bases)} merge bases of HEAD with {base} ({', '.join(point[:12] for point in bases)}), "
            "so which files changed depends on the one chosen. Merge the base into the branch, or compare with another base."
        )
        raise InspectionUnknownError(message)
    return bases[0]


@dataclass(frozen=True)
class Changes:
    merge_base: str
    files: list[str]
    removed: list[str]


def changed_files(repository: Path, files: list[str], base: str) -> Changes:
    point = merge_base(repository, base)
    require_no_hidden_changes(repository)
    differ = ["git", "diff", "--name-only", "-z", "--no-renames", "--relative", "--no-ext-diff", "--ignore-submodules=none"]
    # Committed, staged and working-tree changes each count: an edit staged and then undone in the working tree, or a
    # submodule that is not checked out, shows in only one of them.
    changed = git_names(repository, [*differ, point, "HEAD", "--"])
    changed |= git_names(repository, [*differ, "--cached", point, "--"])
    changed |= git_names(repository, [*differ, point, "--"])
    changed |= git_names(repository, ["git", "ls-files", "-z", "--others", "--exclude-standard", "--exclude=/.venv/"])
    submodules = {
        entry.split("\t", 1)[1]
        for entry in git_names(repository, ["git", "ls-files", "-z", "--stage"])
        if entry.startswith("160000 ")
    }
    listed = changed & set(files)
    unlisted = sorted(name for name in changed - listed if name in submodules or os.path.lexists(repository / name))
    if unlisted:
        message = (
            f"Git shows changes in {repository} that are not files it lists, such as a submodule, so this tool cannot "
            f"inspect them: {', '.join(unlisted)}."
        )
        raise InspectionUnknownError(message)
    return Changes(point, sorted(listed), sorted(changed - listed))


def require_no_hidden_changes(repository: Path) -> None:
    # 'ls-files -v' tags a file marked assume-unchanged in lower case and one marked skip-worktree with S.
    entries = git_names(repository, ["git", "ls-files", "-z", "-v"])
    hidden = sorted(entry[2:] for entry in entries if entry[:1].islower() or entry[:1] == "S")
    if hidden:
        message = (
            f"Git in {repository} is told not to look at changes to these files (assume-unchanged or skip-worktree), so "
            f"it cannot show whether they changed: {', '.join(hidden)}. Clear the flags with git update-index, then inspect again."
        )
        raise InspectionUnknownError(message)


def git_names(repository: Path, command: list[str]) -> set[str]:
    result = run_quietly(command, repository)
    if result.returncode != 0:
        message = f"Could not list the changed files of {repository} with git: {result.stderr.strip()}"
        raise InspectionUnknownError(message)
    return {name for name in result.stdout.split("\0") if name}


def require_repository_interpreter(repository: Path) -> None:
    if not (repository / ".venv" / "bin" / "python").is_file():
        message = f"{repository} has no interpreter at .venv/bin/python. Run `uv sync` there, then inspect again."
        raise InspectionUnknownError(message)


@dataclass(frozen=True)
class Snapshot:
    files: list[str]
    changes: Changes | None = None
    base: str | None = None


def take_snapshot(repository: Path, base: str | None = None) -> Snapshot:
    files = repository_files(repository)
    return Snapshot(files, None if base is None else changed_files(repository, files, base), base)


def require_snapshot_kept(repository: Path, snapshot: Snapshot) -> None:
    now = take_snapshot(repository, snapshot.base)
    if now == snapshot:
        return
    moved = sorted(set(now.files) ^ set(snapshot.files))
    if now.changes is not None and snapshot.changes is not None:
        moved += sorted(set(now.changes.files) ^ set(snapshot.changes.files))
    message = (
        f"{repository} changed while the tool copied it, so the copy may not match what was selected: "
        f"{', '.join(sorted(set(moved))) or 'the merge base moved'}. Inspect again once it is still."
    )
    raise InspectionUnknownError(message)


def require_interpreter_unless_declared(repository: Path) -> None:
    # Asked before Git lists the files, so a repository without a declaration hears this first, in every mode.
    try:
        declared = declared_preparation(repository) is not None
    except InspectionUnknownError:
        declared = True  # Unreadable settings are answered once Git shows whether the file is the repository's.
    if not declared:
        require_repository_interpreter(repository)


def require_environment_or_preparation(repository: Path, files: list[str]) -> None:
    # Answered before any setup, so a sandboxed caller gets this answer rather than a failed download or copy.
    if PREPARATION_SETTINGS.as_posix() in files and declared_preparation(repository) is not None:
        require_own_sandbox()
    else:
        # A declared preparation may make the environment, so only the copy's interpreter is checked, once it has run.
        require_repository_interpreter(repository)


def inspect_repository(
    repository: Path,
    selected: Sequence[str] | None = None,
    snapshot: Snapshot | None = None,
    evidence: Path | None = None,
    *,
    keep: bool = False,
) -> Inspection:
    repository = repository.resolve()
    require_home_apart_from(repository)
    require_interpreter_unless_declared(repository)
    snapshot = snapshot or take_snapshot(repository)
    files = snapshot.files
    require_planted_folder_free(files)
    require_environment_or_preparation(repository, files)
    gone = sorted(set(selected or ()) - set(files))
    if gone:
        message = f"These selected files of {repository} changed before the launch: {', '.join(gone)}."
        raise InspectionUnknownError(message)
    adoption = adoption_for(files)
    if adoption.odoo:
        say(f"{repository.name} holds an Odoo add-on {ODOO_MANIFEST}, so Odoo IDE and its proofs are added")
    made: list[Path] = []

    def findings_in_a_new_run(*, relaunch: bool = False) -> list[Finding]:
        with private_run(adoption, made, evidence, keep=keep, keep_logs=relaunch) as run:
            asked = f"{len(files)} files" if selected is None else f"{len(selected)} of {len(files)} files"
            planted = f"{len(adoption.proofs)} planted mistakes and {len(ADVISORY_PROOFS)} planted prose mistakes"
            say(f"inspecting {asked} of {repository.name} with {planted} in {run.folder}")
            return proven_findings(repository, files, run, selected, snapshot)

    try:
        findings = findings_in_a_new_run()
    except LateStartupRefreshError as late:
        say(f"relaunching PyCharm once, in a new run folder with a new copy of the project, because {late}")
        try:
            findings = findings_in_a_new_run(relaunch=True)
        except InspectionUnknownError as again:
            raise InspectionUnknownError(unknown_after_relaunch(again, late, made)) from again
    if not os.environ.get("INSPECT_PYTHON_PYCHARM"):
        retire_unused_builds()
    repository_findings = sorted(
        [finding for finding in findings if is_repository_finding(finding) and unanalysed_function(finding) is None]
        + counted_uv_findings(repository, files, selected, snapshot.changes)
    )
    return Inspection(
        findings=[finding for finding in repository_findings if not finding.is_advisory],
        advisory=[finding for finding in repository_findings if finding.is_advisory],
        unproven=unproven_advisory_checks(findings),
        unanalysed=[name for name in map(unanalysed_function, findings) if name is not None],
    )


def unknown_after_relaunch(again: InspectionUnknownError, late: LateStartupRefreshError, made: list[Path]) -> str:
    first, *relaunched = (folder / "inspection-log" / "idea.log" for folder in made)
    relaunch = relaunch_log_named(relaunched)
    return f"{again} {relaunch}, and the first launch's is {first}. The first launch was not used because {late}"


def relaunch_log_named(relaunched: list[Path]) -> str:
    if not relaunched:
        return "The relaunch made no run folder"
    if not relaunched[0].is_file():
        return f"The relaunch's run folder {relaunched[0].parents[1]} holds no PyCharm log"
    return f"The relaunch's PyCharm log is {relaunched[0]}"


def stop_the_run(stopping: int, _frame: object) -> None:
    message = f"The inspection was stopped by {signal.Signals(stopping).name} before it could answer."
    raise InspectionUnknownError(message)


@contextmanager
def signals_stop_the_run() -> Generator[None]:
    previous = {stopping: signal.signal(stopping, stop_the_run) for stopping in STOPPING_SIGNALS}
    try:
        yield
    finally:
        for stopping, handler in previous.items():
            signal.signal(stopping, handler)


@dataclass(frozen=True)
class Request:
    paths: tuple[str, ...] = ()
    changed: bool = False
    backlog: bool = False
    base: str = DEFAULT_BASE
    evidence: Path | None = None
    keep: bool = False


def parse_request(arguments: Sequence[str]) -> Request:
    parser = argparse.ArgumentParser(
        prog="inspect-python",
        description="Inspect the repository in the current folder with headless PyCharm: exit 0 clean, 1 findings, 2 UNKNOWN.",
    )
    parser.add_argument(
        "paths", nargs="*", help="files or folders to inspect, each file fully; a folder means every file Git lists under it"
    )
    chosen = parser.add_mutually_exclusive_group()
    chosen.add_argument("--changed", action="store_true", help="inspect every file that differs from the merge base with --base")
    chosen.add_argument(
        "--backlog",
        action="store_true",
        help="inspect the whole project; only findings in files that differ from the merge base with --base fail the run",
    )
    parser.add_argument("--base", default=DEFAULT_BASE, help=f"the branch to compare with (default {DEFAULT_BASE})")
    parser.add_argument(
        "--evidence", type=Path, help="the caller's task evidence folder, where an UNKNOWN run copies PyCharm's logs"
    )
    parser.add_argument(
        "--keep", action="store_true", help="keep this run's folder in the inspection home's kept folder whatever the answer"
    )
    parsed = parser.parse_args(arguments)
    if parsed.paths and (parsed.changed or parsed.backlog):
        parser.error("name paths, or use --changed or --backlog, not both")
    if parsed.base != DEFAULT_BASE and not (parsed.changed or parsed.backlog):
        parser.error("--base goes with --changed or --backlog")
    evidence = parsed.evidence.resolve() if parsed.evidence else None
    return Request(tuple(parsed.paths), parsed.changed, parsed.backlog, parsed.base, evidence, keep=parsed.keep)


def answer(repository: Path, request: Request) -> int:
    if not (request.paths or request.changed or request.backlog):
        inspected = inspect_repository(repository, evidence=request.evidence, keep=request.keep)
        findings = inspected.findings
        sys.stdout.writelines(f"{finding}\n" for finding in findings)
        inspected.require_every_function_analysed()
        sys.stdout.write(f"{len(findings)} findings\n" if findings else f"clean: {repository.name}\n")
        inspected.write_advisory()
        return 1 if findings else 0
    repository = repository.resolve()
    require_interpreter_unless_declared(repository)
    if request.paths:
        snapshot = take_snapshot(repository)
        require_environment_or_preparation(repository, snapshot.files)
        selected = named_files(repository, snapshot.files, request.paths)
        return answer_for_files(repository, selected, counted(len(selected), "named file"), snapshot, request)
    files = repository_files(repository)
    changes = changed_files(repository, files, request.base)
    snapshot = Snapshot(files, changes, request.base)
    require_environment_or_preparation(repository, files)
    if request.backlog:
        return answer_with_backlog(repository, set(changes.files), snapshot, request)
    if not changes.files:
        removed_settings = uv_findings(repository, files) if changes_uv_settings(changes) else []
        if removed_settings:
            return answer_removed_uv_settings(repository, removed_settings, changes)
        compared = f"{changes.merge_base[:12]}, its merge base with {request.base}"
        sys.stdout.write(
            f"nothing to inspect: every file of {repository.name} that differs from {compared}, was removed: "
            f"{', '.join(changes.removed)}\n"
            if changes.removed
            else f"nothing to inspect: no file of {repository.name} differs from {compared}\n"
        )
        return 0
    return answer_for_files(repository, changes.files, counted(len(changes.files), "changed file"), snapshot, request)


def answer_removed_uv_settings(repository: Path, findings: list[Finding], changes: Changes) -> int:
    sys.stdout.writelines(f"{finding}\n" for finding in findings)
    gone = ", ".join(changes.removed)
    sys.stdout.write(f"{counted(len(findings), 'finding')} in the uv settings of {repository.name}, whose branch removed {gone}\n")
    return 1


def answer_for_files(repository: Path, selected: list[str], described: str, snapshot: Snapshot, request: Request) -> int:
    inspected = inspect_repository(repository, selected, snapshot, request.evidence, keep=request.keep)
    findings = inspected.findings
    sys.stdout.writelines(f"{finding}\n" for finding in findings)
    inspected.require_every_function_analysed()
    verdict = f"{counted(len(findings), 'finding')} in {described}" if findings else f"clean: {described}"
    sys.stdout.write(f"{verdict} of {repository.name}\n")
    inspected.write_advisory()
    return 1 if findings else 0


def is_blocking(finding: Finding, touched: set[str], changes: Changes | None) -> bool:
    return finding.file in touched or (is_uv_finding(finding) and changes is not None and changes_uv_settings(changes))


def answer_with_backlog(repository: Path, touched: set[str], snapshot: Snapshot, request: Request) -> int:
    inspected = inspect_repository(repository, None, snapshot, request.evidence, keep=request.keep)
    findings = inspected.findings
    blocking = [finding for finding in findings if is_blocking(finding, touched, snapshot.changes)]
    backlog = [finding for finding in findings if finding not in blocking]
    sys.stdout.writelines(f"{finding}\n" for finding in blocking)
    if backlog:
        files = counted(len({finding.file for finding in backlog}), "untouched file")
        sys.stdout.write(f"backlog: {counted(len(backlog), 'finding')} in {files}, not blocking:\n")
        sys.stdout.writelines(f"{finding}\n" for finding in backlog)
    inspected.require_every_function_analysed()
    described = f"{counted(len(touched), 'touched file')} of {repository.name}"
    verdict = f"{counted(len(blocking), 'finding')} in {described}" if blocking else f"clean: {described}"
    sys.stdout.write(f"{verdict}, whole project inspected\n")
    inspected.write_advisory()
    return 1 if blocking else 0


def main(arguments: Sequence[str] | None = None) -> int:
    request = parse_request(sys.argv[1:] if arguments is None else arguments)
    try:
        with signals_stop_the_run():
            return answer(Path.cwd(), request)
    except InspectionUnknownError as error:
        sys.stderr.write(f"UNKNOWN: {error}\n")
        return UNKNOWN_EXIT
