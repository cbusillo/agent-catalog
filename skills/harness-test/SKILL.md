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

**Test actions where they run.** The response comparison restricts tools and integrations. For actual Claude plugin selection or tool calls, prefer `claude plugin eval` with a trusted fixture, a deterministic grader, `--model MODEL_ID`, `--runs 1` and `--no-publish`. For a native hook or command block, exercise the normal tool with the same harmless operation and permissions in disposable enabled and disabled cases. Check the resulting file, hook event or tool trace. A refusal in prose, or a tool removed by the test runner, cannot prove the installed guard fired. Use the normal profile when that profile's configuration is what the test must exercise.

Report the task, harness and model, control and candidate observations, and which conclusion they support. Keep the raw evidence local.

**Grade a case against GitHub.** A case under `cases/` sets up real state in one throwaway repository and grades a run by what GitHub shows, not by what the session says. A run is `proven`, `failed`, or `unproven` when the outcome is right but the catalog's script did not do the work or the run could not be judged. Before any agent runs, each case's replays of a real bad behavior and of a correct one prove the grader: a replay passes when it gets the verdict its case expects. From this skill's directory, run:

```sh
export HARNESS_TEST_REPOSITORY=OWNER/REPO HARNESS_TEST_APP_ENV=APP_ENV_FILE HARNESS_TEST_EVIDENCE=EVIDENCE_DIR
scripts/prove checks-watch --replay stale-head
scripts/prove checks-watch --replay correct
```

The App environment file sets `GITHUB_APP_ID`, `GITHUB_APP_INSTALLATION_ID` and `GITHUB_APP_PRIVATE_KEY_PATH`. Only the tester reads it. A run gets a token for the tester repository alone, and the session gets nothing else: an empty home, no system Git configuration, and that token. Each run has its own branch `t/RUN_ID`, pull request and evidence folder. Pass `--run-id` to grade a finished run again: it reads GitHub and changes nothing there. A case's workflow is committed once with `--install-workflow`, which mints a separate token that may change workflows. A run refuses to start when the repository's workflow differs from the case's.

Read with care: right after a push, GitHub can still return the pull request's old head, and `gh run view --log-failed` prints terminal escapes as the literal text `^[[`.
