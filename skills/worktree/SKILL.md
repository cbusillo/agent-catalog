---
name: worktree
description: Start every repository change in its own worktree made by this skill's script, and retire that worktree through the script when the change is pushed. Use before the first edit of an issue, fix or requested change, and again when the work is done. Reviews and read-only investigation can use the checkout they have.
---

Never change the checkout you were given: no edits, new files, commits or branch switches there, and never use `git worktree add`, `git worktree remove` or a harness's own worktree feature. Use the `scripts/worktree.py` in the folder this SKILL.md was loaded from, not the `local-path` its metadata may name, and run it with `python3`, because an installed copy is not executable. Call that folder `SKILL_FOLDER` below.

**Start.** From inside any checkout of the repository, run:

```sh
python3 SKILL_FOLDER/scripts/worktree.py add TASK
python3 SKILL_FOLDER/scripts/worktree.py add TASK --branch BRANCH
```

`TASK` is a short name such as `fix-login-redirect`. Without `--branch`, the worktree gets a new branch `work/TASK` from origin's default branch, fetched fresh. With `--branch`, it continues that existing branch from origin, such as a pull request's, so a plain `git push` goes back to it. The script prints the worktree's folder on its last line. Do all the work there: `cd` into it before editing, committing or pushing. It keeps worktrees under the folder the seat names in `AGENT_WORKTREE_ROOT`, and refuses when that is not set.

**Resume.** Run `git worktree list` in the checkout, and continue in the worktree for your task.

**Finish.** When the change is committed and pushed, `cd` out of the worktree and run:

```sh
python3 SKILL_FOLDER/scripts/worktree.py retire PATH
```

It removes the worktree and its local branch only when nothing in it exists anywhere else. It refuses, removes nothing and exits 1 when the worktree has uncommitted changes, untracked or ignored files, commits that no remote has, or a merge, rebase, cherry-pick or revert in progress. The refusal lists them and says how to keep each: commit and push what belongs in the change, move files you want but will not commit to a folder outside every checkout, never into the checkout you were given, or leave the worktree in place until nobody needs them, and finish or abort the operation. Then retire again. Never delete the worktree's folder or files to get past a refusal unless you are sure nobody needs them; a removed worktree cannot be brought back.
