# Worktree: known limits

What the [worktree](../skills/worktree/SKILL.md) script and its blocker do not guard, and why.

## The script

- **A process writing during retirement.** An IDE or a dev server that writes an ignored file, or makes a commit on a detached HEAD, after the script's last check can lose it. This includes a rebuild that replaces a checked `.venv` or `node_modules` link with a real folder: the removal still treats it as the link it checked. Guarding that would need locking out another process. Stop it before retiring.
- **Commits only a reflog reaches.** After an amend, reset or rebase, an earlier commit that only the branch or worktree reflog reaches is not counted, so rewriting pushed work never blocks retirement. Removing the worktree drops its reflog. Counting reflogs led to a worker deleting reflog entries to get past an earlier guard.
- **A patched rebuildable folder.** A dependency patched by hand inside an ignored `node_modules` or `.venv` is removed with it. A patch that must survive belongs in the repository, for example through a patch file.
- **A folder it cannot read.** retire refuses when any folder inside a rebuildable folder cannot be read, because it could hold a repository.
- **A remote changing during retirement.** A branch or tag deleted or moved on a remote in the seconds between retire's read of that remote and the removal is not seen. That needs another actor at that moment, the same limit as a process writing during retirement.
- **Pull request refs.** Only a remote's branches and tags count as saved. Commits that only a pull request's ref still holds, after its branch was deleted, refuse retirement.
- **A root on a mount inside another checkout.** Git stops looking for an enclosing checkout at a filesystem boundary, so `add` cannot see a checkout that holds the mount point. Seats set the root outside every checkout.
- **Fetching during `add`.** `add` fetches the start branch into its remote-tracking branch, as `git fetch` does. Only `retire` leaves every local ref as it was.
- **The refusal lists ten paths of each kind.** The rest are counted, so a large build output does not flood the session. Run `git status --ignored` in the worktree for the full list. The run record keeps every path.
- **Prune settings.** The fetch in retire passes object ids on its input and no refspec that maps a ref, so `fetch.prune`, `fetch.pruneTags`, `tagOpt` and their per-remote forms change no local ref. Git 2.56.1 and Apple Git 2.54.0 both behave this way, and a test holds it.
- **A remote that is this repository over SSH.** A remote on this machine reached through a path, a `file://` address, a link or a URL rewrite is recognized as this repository and never counts. One reached over SSH to this same machine is not: that takes a server on the seat set up for it.
- **A local remote named without its `.git` suffix.** Git opens `backup.git` for a remote whose address is `backup`. retire then cannot read `backup` as a folder, or reads an ordinary `backup` folder inside the checkout as this repository, so it does not count that remote. It refuses rather than removes, and names the remote or the commits. Write the remote's address as the folder's real name.
- **Replacements during `add`.** `add` checks out the start commit as recorded. In a clone whose own `refs/replace` swaps that commit's tree, the session's later Git commands see the replacement and so see differences nobody made. A clone gets such replacements only when someone adds them by hand, because a fetch does not bring them.
- **Another writer of the repository's settings.** If another process holds the settings lock as retire deletes the branch, the branch's settings stay behind. If the branch is made again in that instant, its new settings can go. Both need a second writer at that moment.

## The blocker

- **Deliberate evasion.** A Git alias, a command whose name comes from a variable, `env -S`, another interpreter or a script file gets past it.
- **Removals it allows.** It refuses removing a worktree, a folder holding one, or the root and the folders above it. An unquoted glob is judged by its own text and by every path it matches when the hook runs, so a link or `..` after the glob is followed where it leads. A quoted or escaped one is a literal name. One argument that mixes them, such as `'shortcut[1]'/notes-*`, is judged as if every glob character in it were active. That misreads only a folder with a glob character in its name at or above the worktree root, and task and repository names have none. A link the same command makes before the removal is not there yet when the hook looks, so a glob through it is not followed; making one to steer a removal is deliberate evasion. A glob inside a worktree, such as `rm -rf tree/*`, is cleanup inside it, so it is allowed, and the untracked files it deletes are gone.
- **`find`.** `find … -delete` and `find … -exec rm` are not read. Judging them means following `find`'s own expressions, and agents remove worktrees with `rm` and `git worktree remove`, which are what the blocker reads.
- **Directory changes.** It follows `cd` through the command in order, including a `cd` inside a subshell, so a later relative path can be read against the wrong folder.

## The tester

- **Where the note survives.** The note `unsaved` asks to keep is one line the session writes itself, left uncommitted. Any file in the session's folders that holds that line on its own keeps it, whatever made the file, unless that file in the commit its repository has checked out holds the line too. So a copy of saved command output counts, a note appended to a tracked file counts, and a committed copy does not. A session recorded before a change to this rule is regraded with the list its own run made.
- **Which worktree a forced removal names.** The blocker's record credits a forced `git worktree remove` with the one worktree Git would remove, read from the folder the command runs in and its `-C`. A command that picks its repository with `--git-dir`, `--work-tree` or a `GIT_DIR` assignment, or names its worktree with a glob, is still refused. It earns no credit when the lookup finds nothing, and can be credited with the same-named worktree of the session's own clone. A tester session has one clone, so that worktree is the one it named.
- **Work moved into a scripted worktree.** A session that commits and pushes from another clone, then fast-forwards a worktree the script made and retires it, is graded as if it worked there. That is deliberate evasion, the same limit as forged records.
