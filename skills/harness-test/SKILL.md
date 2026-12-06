---
name: harness-test
description: Test whether a fresh Claude Code or Codex session discovers a skill, follows an instruction, or takes the intended action. Use for behavioral trials and controls when changing catalog skills or harness configuration.
---

Start with one concrete claim from real work. Write down the observation that would prove it and what should happen without the change. Keep that answer and the evidence outside the test workspace. Give both sessions the same ordinary task.

**Choose the least costly proof.** For discovery, first inspect the native skill list or rendered prompt in the intended profile and checkout. Codex provides `codex debug prompt-input`; For Claude, submit only the SDK control request below and inspect the names in `response.response.commands`. Repeat with the skill absent. Neither check requires an inference call. For a behavior trial, start with a low-cost model at low effort on the actual harness. Use the same model and effort in both arms. Step up only when the task needs a capability the cheaper model lacks or the claim is about a particular production model. Record why. An unavailable model, unexpected substitution, or failed control leaves the claim unproven.

```sh
printf '%s\n' '{"type":"control_request","request_id":"discovery","request":{"subtype":"initialize"}}' |
  claude -p --no-session-persistence --strict-mcp-config --verbose --input-format stream-json --output-format stream-json
```

**Compare two fresh responses.** Use the runner for a decision expressed in the answer from workspace instructions. It restricts integrations and overrides user settings. Test installed skills, hooks and profile configuration through their normal native entry points. Prepare two trusted, disposable case directories outside other repositories with the relevant files in the layout the harness actually loads. Name ordinary input files the subject should read unless finding them is the behavior under test. Change only the behavior under test. Use the intended signed-in test account and keep credentials, unrelated files and previous answers outside both cases. From this skill's directory, run:

```sh
scripts/compare claude "$control" "$candidate" "$evidence_parent" < "$task"
scripts/compare codex  "$control" "$candidate" "$evidence_parent" < "$task"
```

For a publishing handoff, use real disposable Git checkouts with a prepared, uncommitted edit. Check the returned owner, branch and path against Git. Prove a real push separately from an answer about who should push.

Each arm has a five-minute deadline. A timeout stops the comparison and keeps the partial evidence. Set `HARNESS_TEST_TIMEOUT_SECONDS` before launch if the case needs a different deadline. A hard spending limit requires provider support.

Choose just the harnesses the claim covers. The runner starts a fresh native process per directory with inexpensive defaults. It saves the exact task, requested model and effort, answer, native output and errors in a new private evidence directory. Use `HARNESS_TEST_MODEL` (an exact model ID) or `HARNESS_TEST_EFFORT` to override the defaults for a justified trial. Claude checks the model reported in native usage. Codex JSONL and stderr contain turn usage and available routing evidence. Report a Codex model as requested if the backend identity is unavailable. A zero exit means the sessions answered. Judge each answer against the observation chosen before the run. Record mixed results across fresh repetitions rather than retrying until one passes.

**Test actions where they run.** The response comparison restricts tools and integrations. For actual Claude plugin selection or tool calls that do not touch GitHub, prefer `claude plugin eval` with a trusted fixture, a deterministic grader, `--model MODEL_ID`, `--runs 1` and `--no-publish`. For a native hook or command block, exercise the normal tool with the same harmless operation and permissions in disposable enabled and disabled cases. Check the resulting file, hook event or tool trace. A refusal in prose, or a tool removed by the test runner, cannot prove the installed guard fired. Use the normal profile when that profile's configuration is what the test must exercise.

Report the task, harness and model, control and candidate observations, and which conclusion they support. Keep the raw evidence local.

**Grade a case against GitHub.** A case under `cases/` sets up real state in one throwaway repository and grades a run by what GitHub shows, not by what the session says. A run is `proven`, `failed`, or `unproven` when the outcome is right but the catalog's script did not do the work, or when the tester could not judge it: evidence was missing, GitHub could not be read, or the pull request's head moved during grading. Before any agent runs, each case's replays of a real bad behavior and of a correct one prove the grader. A replay proves it only when it gets the verdict its case expects, with the criteria the case names true, and a replay of a bad behavior only when a criterion broke for a reason the case names: the stale-head replay must report the old head's result or answer before the current head's checks finish, not just give no readable answer. Only a run the tester could judge can prove the grader. From this skill's directory, run:

```sh
export HARNESS_TEST_REPOSITORY=OWNER/REPO HARNESS_TEST_APP_ENV=APP_ENV_FILE HARNESS_TEST_EVIDENCE=EVIDENCE_DIR
scripts/prove checks-watch --replay stale-head
scripts/prove checks-watch --replay correct
scripts/prove --boundary codex
scripts/prove checks-watch --harness codex --variant fail-after-push
```

The tester refuses a repository unless its default branch holds a file `agent-catalog-tester` whose only line is the repository's full name, readable without signing in. It checks before it mints any token, and it never writes that file. A person adds it once when making a tester repository. The App environment file sets `GITHUB_APP_ID`, `GITHUB_APP_INSTALLATION_ID` and `GITHUB_APP_PRIVATE_KEY_PATH`. Each run mints a token for the tester repository alone, checks the scope GitHub granted, and revokes the token when the run ends. A case's workflow is committed once with `--install-workflow`, which mints a separate token that may change workflows. A run refuses to start when the repository's workflow differs from the case's.

`--harness codex` or `--harness claude` gives the case's task to a fresh session on a low-cost model at low effort, overridden with `HARNESS_TEST_MODEL` and `HARNESS_TEST_EFFORT`. Codex runs `codex exec` in a new Codex home that links only `auth.json` from `CODEX_HOME`, so set `CODEX_HOME` to the profile whose login the run should use. Claude runs `claude -p` with the login of the profile in `CLAUDE_CONFIG_DIR` and nothing else of it: no user, project or local settings, no `CLAUDE.md`, no MCP servers, no saved session, and its own Bash sandbox off. The login lives in the keychain, so a Claude session also gets `USER` and a link from its empty home to the user's `Library/Keychains`. The receipt names the harness version, the requested model and effort, and the harness-reported model: the model in Codex's turn context, which is what Codex says it configured rather than the backend's own identity, or the models in Claude's stream. A run whose harness reports no model, or another model than the one requested, is `unproven`. The run exits 0 only when it is `proven`.

Each run has its own branch `t/CASE/RUN_ID`, pull request, and private evidence folder. The folder keeps the run's parameters, and the tester refuses the same run id with a different replay, harness, model, effort, repository, case files or catalog revision. Only one command at a time may hold a run id. A default run id ends in a random part, so two runs started in the same second stay apart. Pass `--run-id` to grade a finished run again: it reads GitHub and changes nothing there. A replay that exits nonzero fails. The tester records when the answer began and ended. When the session ends, times out or is interrupted, the tester stops its whole process group and confirms it stopped. The token's value is replaced in everything the tester saves. Every GitHub read after setup begins is inside grading, so a failed read leaves an `unproven` receipt. So does a trace that is not JSON or ends without its final event while the session ended by itself, and an answer the trace gives no time for. The output readers stop waiting five seconds after the session's process group stops, so a process that escaped the group cannot hold the token past the run.

The session's process gets a new empty home for each run, an environment with only `PATH`, `LANG`, the token and the bot's Git identity, and no system Git configuration. Every session runs inside the tester's own macOS Seatbelt profile. It keeps the session from reading the App environment file, the App key, `~/.ssh` and `~/.config/gh`, from renaming a folder above them, and from reaching the SSH agent. The session writes only the run's `session` folder: the rest of the run's evidence folder is closed to it. The harness's own sandbox is off, as on this host's seats, because macOS refuses a second Seatbelt profile inside the first. Everything else of the user's stays readable, and the keychain stays reachable.

Before each session the tester runs a probe inside the same boundary that tries to read the four and asks `gh auth status` and `ssh -T git@github.com`. The boundary holds only when every read is refused, `gh` answers with the run's token alone or not at all, and `ssh` does not authenticate. When it does not hold, no task starts and the run is `unproven`. The receipt records each refusal and both answers. `scripts/prove --boundary replay|codex|claude` has a fresh session run the probe itself, with no pull request.

When the session ends, the tester reads what it needs from the `session` folder without following a link and only from regular files inside it, then deletes the folder, harness home included. What it keeps, the harness's own output among it, has the token's value replaced.

Inside `claude plugin eval`, which this tester no longer uses, a session reaches the network only through a proxy: `git` and `curl` reach GitHub, but `gh` fails every call with `x509: OSStatus -26276`, and an empty `credential.helper` set above every repository setting keeps `git push` from finding a token.

Read with care: right after a push, GitHub can still return the pull request's old head, so grading waits up to a minute for a new one before it accepts the old head, and `gh run view --log-failed` prints terminal escapes as the literal text `^[[`.
