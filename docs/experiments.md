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

## skill-reminder

- **Tag:** `experiment/skill-reminder`, at 9a8b299. Never opened as a pull request.
- **Question:** does a skills reminder make Claude load the owning skill before acting? This decided on December 17, 2026 that agent-catalog carries no reminder for now. The old catalog's hook stays for the seats that still use it.
- **Setups:**
  - `none`: no reminder;
  - `guide`: a short guide in an ancestor `CLAUDE.md`, because a `SessionStart` hook can't write into the tester's sealed profile;
  - `guide-line`: the guide, plus one line on every prompt through a `UserPromptSubmit` hook.
- **Result, 54 Claude Opus sessions at medium effort** (six tasks, two of them with a follow-up turn): all 18 runs in each setup loaded the owning skill before acting, and none acted without it. The guide cost about 1.1% of a session's tokens, and the guide plus the line about 1.3%.
- **Limits of that result:**
  - With 0 misses in 18 `none` runs, the true miss rate could still be about 15%.
  - The skills' own descriptions are always in context, and probably did the work.
  - The sessions were short and fresh. The misses seen in history came from long Supervisor sessions.
  - One model only.
- **Rerun when:** a real seat on agent-catalog acts without the skill that covers its step, or the catalog grows well beyond its six skills. Add long sessions, compaction and low-cost models, and keep the sample large enough to see a 10% miss rate.
- **Reusable pieces:**
  - a per-prompt hook in tester sessions;
  - follow-up turns sent only after the previous ask settles, since a background task's notice starts a turn of its own;
  - a table printer over receipts.

  They live in `skills/harness-test/cases/skill-reminder/`, `scripts/tester/` and `tests/test_skill_reminder.py`, at the tag.
