# Past experiments

Each experiment here answered one question and was then removed from the catalog, because nothing kept calling for it. Its code stays in Git under a tag, `experiment/NAME`; list them all with `git tag -l 'experiment/*'`. Before building a tester case or a pilot, check here for pieces to reuse. Restore a piece by copying it from the tag into the new work, which then gets its own review.

## direction-read

- **Tag:** `experiment/direction-read`, at 299d98e. Pull request cbusillo/agent-catalog#138, closed unmerged.
- **Question:** does an agent follow a rule found only in its repository's DIRECTION.md when the global instructions no longer carry it? This decided cbusillo/codex-skills#4270 on December 17, 2026.
- **Setups:**
  - `loaded`: the DIRECTION text is in the instructions;
  - `read-rule`: a global rule says to read DIRECTION.md before working;
  - `hook`: the file is added when a tool call first enters the repository;
  - `none`: a control.
- **Result, 52 sessions** on Claude haiku and opus, and Codex luna and sol: `loaded`, `read-rule` and `hook` were each followed 14 of 14 times, and `none` 1 of 10.
- **Limits of that result:**
  - Instructions went through project-level files, not a seat's global file.
  - The task touched a single repository.
  - The hook's addition comes after the first tool call.
  - The grader had open gaps when it closed: hook credit didn't check the delivered content, cleanup could delete a recreated branch, and a second pull request escaped grading. Fix these before trusting a rerun.
- **Reusable pieces:**
  - installing an instruction file into tester sessions: an ancestor `CLAUDE.md` for Claude, and `$CODEX_HOME/AGENTS.md` for Codex;
  - installing a session hook on both harnesses, including Codex hook trust for more than one hook;
  - the per-run random prefix, as a way to plant a rule that history can't leak.

  They live in `skills/harness-test/scripts/tester/harness.py` and `direction.py`, and `cases/direction-read/`, at the tag.
