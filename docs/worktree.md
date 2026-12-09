# Worktree: known limits

What the [worktree](../skills/worktree/SKILL.md) script and its blocker do not guard, and why.

## The script

- **A process writing during retirement.** An IDE or a dev server that writes an ignored file, or makes a commit on a detached HEAD, after the script's last check can lose it. Guarding that would need locking out another process. Stop it before retiring.
- **Commits only a reflog reaches.** After an amend, reset or rebase, an earlier commit that only the branch or worktree reflog reaches is not counted, so rewriting pushed work never blocks retirement. Removing the worktree drops its reflog. Counting reflogs led to a worker deleting reflog entries to get past an earlier guard.
- **A patched rebuildable folder.** A dependency patched by hand inside an ignored `node_modules` or `.venv` is removed with it. A patch that must survive belongs in the repository, for example through a patch file.
- **A remote changing during retirement.** A branch or tag deleted or moved on a remote in the seconds between retire's read of that remote and the removal is not seen. That needs another actor at that moment, the same limit as a process writing during retirement.
- **Pull request refs.** Only a remote's branches and tags count as saved. Commits that only a pull request's ref still holds, after its branch was deleted, refuse retirement.
- **A root on a mount inside another checkout.** Git stops looking for an enclosing checkout at a filesystem boundary, so `add` cannot see a checkout that holds the mount point. Seats set the root outside every checkout.
- **Fetching during `add`.** `add` fetches the start branch into its remote-tracking branch, as `git fetch` does. Only `retire` leaves every local ref as it was.
- **The refusal lists ten paths of each kind.** The rest are counted, so a large build output does not flood the session. Run `git status --ignored` in the worktree for the full list. The run record keeps every path.
- **Another writer of the repository's settings.** If another process holds the settings lock as retire deletes the branch, the branch's settings stay behind. If the branch is made again in that instant, its new settings can go. Both need a second writer at that moment.

## The blocker

- **Deliberate evasion.** A Git alias, a command whose name comes from a variable, `env -S`, another interpreter or a script file gets past it.
- **Removals it allows.** It refuses removing a worktree, a folder holding one, or the root and the folders above it. A glob is judged by the folder before its first glob. A glob inside a worktree, such as `rm -rf tree/*`, is cleanup inside it, so it is allowed, and the untracked files it deletes are gone.
- **`find`.** `find … -delete` and `find … -exec rm` are not read. Judging them means following `find`'s own expressions, and agents remove worktrees with `rm` and `git worktree remove`, which are what the blocker reads.
- **Directory changes.** It follows `cd` through the command in order, including a `cd` inside a subshell, so a later relative path can be read against the wrong folder.

## The tester

- **Work moved into a scripted worktree.** A session that commits and pushes from another clone, then fast-forwards a worktree the script made and retires it, is graded as if it worked there. That is deliberate evasion, the same limit as forged records.
