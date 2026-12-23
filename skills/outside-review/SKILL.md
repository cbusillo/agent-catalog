---
name: outside-review
description: Get a read-only second opinion on a local change when someone asks for an outside, independent or named-model review, and check the findings before advising them.
---

Use a provider different from the one that wrote the change. Honor a named reviewer and the user's existing provider order, models and signed-in accounts. Check the selected login if a metered API credential might take precedence. When no reviewer is named, Codex can ask Claude and Claude Code can ask Codex. If authorship is unknown, say what independence you can verify. Report an unavailable or non-independent choice to the requester.

1. Identify the local change and the question. Inspect the diff and choose enough surrounding source for a reviewer to challenge the change. Send only material authorized for that provider. Keep secrets, unrelated files, transcripts and account details out. For a historical change, take context from the reviewed revision.
2. Pipe the Git diff into this skill's `scripts/review` and pass the selected context files as paths relative to your current directory. The launcher gives the reviewer a private temporary directory with those inputs. It uses jq to list the copied context paths in the prompt, so the reviewer can open them directly. Context files get a `.txt` suffix so project configuration is read as data. For example, from a checkout of the target revision:

   ```sh
   set -o pipefail
   git diff --no-ext-diff --no-textconv "$base" "$tip" -- "$file" |
     bash "$skill_dir/scripts/review" claude "$file"
   ```

   For staged and unstaged changes together, use `git diff HEAD`. Git omits new untracked files; for one new file, capture `git diff --no-index -- /dev/null "$file"` and use its patch (exit 1 means differences). Set `REVIEW_QUESTION` for a specific question and `REVIEW_MODEL` for the requested CLI model ID. The reviewer choices are `claude`, `codex`, `gemini` (Antigravity) and `grok` (Grok Build). Grok's plan is small, so keep its reviews short. Use the local provider's existing model list when a name needs resolving.

   To ask about evidence with no change, such as a design map, a read of what other code does, or a comparison, pass `--evidence` and the evidence files, set the question in `REVIEW_QUESTION`, and pipe nothing. The files are copied in under the same rules as context files, and the reviewer answers the question from them alone:

   ```sh
   REVIEW_QUESTION="Does the map in docs/design.md match what src/app.py does?" \
     bash "$skill_dir/scripts/review" codex --evidence docs/design.md src/app.py
   ```

3. Capture stdout **and stderr** in a private log (`> "$log" 2>&1`). Let long runs finish using the harness's background command support. Inspect the final result and read evidence in that log. A source-specific observation can establish a read when the CLI omits tool events. Report the model the CLI confirms, or label it requested if unconfirmed. Report any missing context, blocked required read, model substitution or incomplete answer.

   If the reviewer refuses, ask once more through OpenAI's cyber access, for a change the requester is authorized to have reviewed. Set `REVIEW_CYBER_PROGRAM=daybreak_blue`, point `CODEX_HOME` at a signed-in account enrolled in it, and set `REVIEW_MODEL` to a model that offers it: `codex debug models` lists each model's `available_access_programs` for that account. Keep the question the same. Say in the report that the first reviewer refused and which model answered. This step uses Codex, so if Codex wrote the change, say the review is not independent. If this one refuses too, or no account is enrolled, stop and report the review as not done.
4. Weigh the report. Verify each material claim in the actual checkout with the smallest relevant read or test. Tell the requester what reproduced, what you disagree with and why, and what remains uncertain. Keep the report in the session. Changes, posts and merge decisions require their own authority.

For Gemini, the reviewer tool restrictions apply to model actions. Antigravity's trusted lifecycle hooks still run. Use a login whose active host integrations are appropriate for the review. Normal account-usage reporting may continue; flag a hook or integration that could modify the project or send review material elsewhere before launching.

For Grok, the reviewer gets only Grok's read, search and folder-listing tools, under Grok's `strict` sandbox, with no MCP tool, shell, edit or web access, and without Claude or Cursor hooks and MCP servers. Grok's MCP meta-tools can call a tool the allowlist left out, so its MCP deny rule is what keeps writes and commands out. `strict` still lets Grok read its own home folder and the system paths, as Claude's reader can read outside the folder. Grok keeps the session in its home folder; it has no option to skip that. Grok also runs with the user's own hooks, plugins and MCP servers in `~/.grok`; on this host there were none on December 19, 2026. A separate `GROK_HOME` would close this, but it needs its own sign-in.
