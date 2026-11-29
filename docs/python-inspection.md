# Python inspection

`inspect-python` runs PyCharm's command-line inspector on the repository in the current folder. It prints `clean`, the findings, or `UNKNOWN` with the reason. Exit codes: 0 clean, 1 findings, 2 unknown.

Set `CATALOG_COMMIT` to the full catalog commit qualified for the repository, then run:

```sh
uvx --from "git+https://github.com/cbusillo/agent-catalog@${CATALOG_COMMIT:?set the catalog commit}" inspect-python
```

## Settings

- On a Mac with `jq` available, the first run downloads the pinned build from JetBrains, verifies its SHA-256 and installs it under `ides/<build>/PyCharm.app` in the inspection home. An update keeps the previous IDE until the new one inspects the project and catches the planted mistakes. Then the inspector removes the other managed builds, even when it found a problem in the project. A failed proof keeps the previous IDE for retry or rollback. Use separate homes if you regularly switch between two pins.
- Set `INSPECT_PYTHON_PYCHARM` to test a specific application. This leaves the managed IDEs in place.
- `INSPECT_PYTHON_HOME`: the folder PyCharm uses as its home while inspecting. Default `~/.cache/inspect-python`. It must not be inside the repository or contain it; the tool refuses with `UNKNOWN`.

The repository must have its interpreter at `.venv/bin/python`, as `uv sync` leaves it. The inspection home needs space for a copy of this environment.

Renovate checks JetBrains' stable builds weekly. On a pull request, a GitHub-hosted Mac inspects a project with a declared dependency, then removes the declaration and checks that the same import produces a dependency warning while the package is still installed.

## What a run does

- When the home has no `plugins` folder, it downloads the adopted plugins from the JetBrains Marketplace at their pinned versions and unpacks them there. The folder appears only once every plugin is unpacked. To reinstall the plugin files, remove only `plugins` from the inspection home.
- It copies tracked and unignored project files into `project` in the home, alongside the planted mistakes in `inspect-python-planted-mistakes`. A repository with a folder of that name answers `UNKNOWN`. The package stores those mistakes as text in `proofs.toml` and writes them out under their real names only there, so no tool reads them as real files in this catalog. The tool copies the existing virtual environment separately. If Git tracks a file inside `.venv/`, the command names the conflict and returns `UNKNOWN` before launching PyCharm. For a locked uv project, the tool registers the private environment with PyCharm as a uv interpreter and selects it in the copy's `.idea/misc.xml`. A tracked `misc.xml` keeps its other settings. For a plain Python project the tool passes the private interpreter through `PYCHARM_PYTHON_PATH`. The source checkout and environment stay untouched.
- If a package is installed in editable mode from the repository, uv reinstalls it offline from its private copy without changing dependencies. uv runs with PyCharm's private environment and home, so it reads no user uv settings and starts each run with an empty cache. uv builds a project that uses its own build backend (`uv_build`) without downloading anything. Any other backend is missing from that cache, so the answer is `UNKNOWN` with uv’s error, as it is for a build that needs missing Git history. PyCharm imports a uv project from its own metadata. A plain directory without module settings gets a private Python module so its interpreter is ready on first inspection. The inspection scope excludes the private `.venv` from source analysis.
- PyCharm warms up the private copy before analysis. A plain Python project warms up with the interpreter passed in `PYCHARM_PYTHON_PATH`. This gives PyCharm time to resolve the standard library before inspecting the source and planted mistakes. For a locked uv project, the project must still select the private interpreter after warmup, and PyCharm must have recorded its version and its `site-packages` path in `config/options/jdk.table.xml`. PyCharm records both only after running the interpreter. Otherwise the answer is `UNKNOWN` before analysis starts.
- PyCharm inspects the source and planted mistakes together in one launch. Each adopted plugin and built-in check must report its planted mistake at the exact file, line and inspection inside the planted folder, or the answer is `UNKNOWN` naming it. A plugin that is missing fails its proof on the next run.
- The tool copies and lists shared module descriptors (`.iml`, including in nested modules), JetBrains component XML under `.idea`, and the store's `.gitignore` as project settings. PyCharm uses `modules.xml` to select the modules. Any findings it emits on supplied settings are included. A copy without SQL dialect settings gets PostgreSQL.
- Every other Git-listed project file and every planted proof file must appear in PyCharm's analysis log, and its results index must list the inspections it ran. A missed source file or a finding outside the supplied inputs makes the answer `UNKNOWN`. Findings in the planted folder are omitted from repository findings.
- PyCharm sees no personal IDE settings. From the caller's environment it gets only `PATH`, `TMPDIR`, `LANG`, `LC_ALL` and `LC_CTYPE`. Its home (`HOME` and `user.home`) is `home` in the inspection home, and its VM options come from `pycharm.vmoptions` that the tool writes there. So no vmoptions, Toolbox setting, license or other file from the user's JetBrains folders reaches the inspection. Tools PyCharm starts, such as uv, also see that home.
- Nothing PyCharm records in one run reaches the next. Before each launch the tool removes PyCharm's `config`, `system` and `home` folders in the inspection home, including interpreter records, trusted paths, disabled plugins and settings such as a Node.js interpreter. Only the pinned IDE and the adopted plugins stay.
- It prints what it is doing on stderr. PyCharm gets no input, and a launch that takes longer than 15 minutes answers `UNKNOWN`, so a run never needs a wrapper to stop it.

## How PyCharm behaves headless

The original headless measurements used PyCharm build PY-263.7307.206. The tracked-module and dependency checks also ran on the pinned 2026.3.1 release candidate.

- The launcher reads the user's `pycharm.vmoptions` from the default JetBrains folder under the user's home and adds it to the bundled options, even when `PYCHARM_PROPERTIES` moves the config folder elsewhere. A personal 16 GB heap, Toolbox token and heap-dump path reached every inspection that way. With `PYCHARM_VM_OPTIONS` naming another file, the log's `jb.vmOptionsFile` names that file, the bundled options stay, and nothing from the personal file appears. Seen on build 263.8311.32.
- Started from a terminal, PyCharm skips reading the login shell's environment only because `SHLVL` is set. `-Dij.load.shell.env=false` turns that off whatever the caller sets. Some components still start `/bin/sh` later with the environment PyCharm was given. Seen on build 263.8311.32.
- A headless launch trusts the project it opens and records that in `config/options/trusted-paths.xml` itself, so the tool writes no trust. In a fresh inspection home with `idea.trust.headless.disabled=false` set, warmup logs `Project is not trusted, aborting`, then never exits, and the launch limit answers `UNKNOWN`. A reused home was not measured with that setting. Seen on build 263.8311.32.
- Cached interpreter records and indexes can survive a change of project in the inspection home, which is one reason each run starts from empty settings and caches.
- Left to find a uv project's interpreter itself, PyCharm sets it up in a background job that warmup does not wait for. Under load, warmup can exit first and PyCharm removes the half-registered interpreter at shutdown ([PY-94503](https://youtrack.jetbrains.com/issue/PY-94503)). With a three-second interpreter startup delay on a fresh uv project, this lost the interpreter in 8 of 8 runs. An interpreter registered and selected before launch was kept in 13 of 13 runs: PyCharm's interpreter updater fills in its version and paths, and warmup waits for that updater. Seen on build 263.8311.32.
- `PYCHARM_PYTHON_PATH` does not select an interpreter for a fresh uv project. PyCharm applies it when the project loads, before it creates the module from `pyproject.toml`, so it configures nothing. It lost the interpreter in 3 of 3 delayed runs.
- A plugin can make the inspector analyse nothing and still exit successfully. The check that every file was analysed, and the proofs, are what reveal it.
- The standard-library proof calls a method `pathlib.Path` does not have. PyCharm can report that call only when it resolves the standard library. An unresolved import is reported on a different line and does not count.
- ShellCheck runs only when the `shellcheck` program is on the PATH. Without it, its proof fails.
- The GitHub workflow, compose, Markdown and `.env` checks also report files in a subfolder, such as `inspect-python-planted-mistakes/.github/workflows/proof.yml`.
- A renamed file can keep its real type. PyCharm still inspected `.env.example.txt` and `.env.example.planted` as `.env` files, and `shellcheck.sh.planted`, which starts with `#!/bin/sh`, with ShellCheck. Seen on build 263.8311.32.
- PyCharm's own command-line plugin installer cannot install a plugin that has no version for this build, so the tool unpacks Marketplace zips itself.
- The GitHub workflow check downloads an action's description from GitHub the first time. On a development Mac the download of `actions/checkout` and `astral-sh/setup-uv` timed out both in earlier runs and in runs with the private home, and the run went on without a finding about them. It has not been tested offline.

## Known and not fixed

- **The proofs do not prove every check finished every file.** The planted mistakes prove each check is installed, switched on and fires in this launch. An inspection that fails on one real file gives no finding for it, and the run can still answer `clean`. Comes back if a clean answer is ever traced to that.
- **A repository can weaken the standard-library proof.** A repository file named like a standard-library module could resolve the canary's import in its place. This is inference, not seen. Comes back if a repository with such a file answers `clean` while the canary passes.
- **Duplicate analysis can report repository code that matches planted code.** The planted duplicate files sit in the same project as the repository, so a repository file that matches them could be reported as a duplicate. This is inference, not seen. Comes back if such a finding appears.
- **A results index holding a null group gives a traceback.** PyCharm has not been seen writing one, so the run fails loudly rather than answering `clean`. Comes back if PyCharm is ever seen writing one.
