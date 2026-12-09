---
name: worktree
description: Start every repository change in its own worktree made by this skill's script, and retire that worktree through the script when the change is pushed. Use before the first edit of an issue, fix or requested change, and again when the work is done. Reviews and read-only investigation can use the checkout they have.
---

Never change the checkout you were given: no edits, new files, commits or branch switches there, and never use `git worktree add`, `remove`, `move` or `prune`, `rm` of a worktree or the folder holding it, or a harness's own worktree feature. Use the `scripts/worktree.py` in the folder this SKILL.md was loaded from, not the `local-path` its metadata may name, and run it with `python3`, because an installed copy is not executable. Call that folder `SKILL_FOLDER` below.

**Start.** From inside any checkout of the repository, run:

```sh
python3 SKILL_FOLDER/scripts/worktree.py add TASK
python3 SKILL_FOLDER/scripts/worktree.py add TASK --branch BRANCH
```

`TASK` is a short name such as `fix-login-redirect`. Without `--branch`, the worktree gets a new branch `work/TASK` from origin's default branch, fetched fresh. With `--branch`, it continues that existing branch from origin, such as a pull request's, so a plain `git push` goes back to it. The script prints the worktree's folder on its last line. Do all the work there: `cd` into it before editing, committing or pushing. It keeps worktrees in `<root>/<repository>/TASK`, where the root is the folder the seat names in `AGENT_WORKTREE_ROOT` and the repository is named from origin's address. It refuses when the root is not set, when the root or the worktree's folder passes through a link, when the folder would be inside any checkout, and, without `--branch`, when origin already has a branch `work/TASK`. It starts from full ref names, so a tag or branch with a similar short name cannot change the start.

**Resume.** Run `git worktree list` in the checkout, and continue in the worktree for your task.

**Finish.** When the change is committed and pushed, `cd` to a checkout of the same repository and run:

```sh
python3 SKILL_FOLDER/scripts/worktree.py retire PATH
```

It acts only on a worktree of the repository you are in, directly in its `<root>/<repository>` folder. It asks every remote which branches and tags it has now and fetches only the commits it lacks, without changing a local branch, tag or remote-tracking branch. A commit counts as saved only when one of those branches or tags holds it in the history as recorded, ignoring local replacements and grafts. When a remote cannot be read, it refuses unless another remote already holds every commit. It removes the worktree and its local branch only when nothing in it exists anywhere else. It refuses, removes nothing and exits 1 when the worktree has uncommitted changes, untracked files, ignored files outside rebuildable folders, a tracked file marked assume-unchanged or skip-worktree, commits that no remote has, or a merge, rebase, `git am`, cherry-pick, revert or bisect in progress, a cherry-pick or revert sequence included. The rebuildable folders, which it removes, are `.venv`, `node_modules`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `build` and `dist`, at any depth, but only where one of the repository's own tracked `.gitignore` files ignores the folder itself; a global ignore file or `.git/info/exclude` does not count. An ignored file in a folder of that name whose files are ignored one by one still refuses. So does an ignored `.env` or `.env.*` anywhere, even inside a rebuildable folder. A link with one of those names, such as a `.venv` pointing to a shared environment, is unlinked, and what it points to is left alone. Commits only a reflog still reaches are not counted, so an amend or rebase of pushed work never blocks retirement. It checks again just before removal and deletes the branch, with its settings, only at the commit it checked, so a branch that moved in between is kept. A process still writing inside the worktree after that last check, such as a running server, can still lose what it writes; stop it before retiring. The refusal lists them and says how to keep each: commit and push what belongs in the change, move files you want but will not commit to a folder outside every checkout, never into the checkout you were given, or leave the worktree in place until nobody needs them, and finish or abort the operation. Then retire again. Never delete the worktree's folder or files to get past a refusal unless you are sure nobody needs them; a removed worktree cannot be brought back.

**The blocker.** `scripts/refuse-raw-worktree.py`, run as a `PreToolUse` hook on Bash, refuses `git worktree add`, `remove`, `move` and `prune`, and `rm`, `rmdir` or `trash` of a worktree in `AGENT_WORKTREE_ROOT`, of a folder holding one, or of the root or a folder above it, after following `cd` within the command, and names the script. A path with a glob is judged by the folder before its first glob, which it could reach anywhere below. Cleanup inside a worktree, such as `rm -rf build`, is allowed. It reads commands behind `bash -c`, `eval` and the usual wrappers, and treats `command -v` as a lookup. It catches habits, not deliberate evasion; [its known limits](../../docs/worktree.md) are listed with the script's.
