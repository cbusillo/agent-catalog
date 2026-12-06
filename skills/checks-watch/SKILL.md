---
name: checks-watch
description: Wait for a GitHub pull request's checks, for example after a push, and report the result for the commit that is the pull request's head now. Use it whenever you would otherwise wait for checks with a loop, sleep or watch of your own.
---

Run the watch once and let it end by itself. `scripts/watch` is in this skill's directory. Run it with `bash`, because an installed copy is not executable.

```sh
bash scripts/watch [<number> | <url> | <branch>] [-R OWNER/REPO] [--timeout 30m]
```

It takes the pull request the way `gh pr checks` does, and `-R` may go anywhere. Without one, it watches the current branch's pull request. `-i` sets the seconds between reads, and `--fail-fast` ends at the first failed check.

The watch first waits until the pull request shows the branch's newest commit, because GitHub can still show the old head right after a push. It follows any later push. It counts a commit with no checks yet as still waiting, never as done. Its last block starts with one line:

- `checks-watch: passed on SHA`, exit 0: every check on that commit passed.
- `checks-watch: failed on SHA`, exit 1: each check with its link, and for a failed job the end of what its failed step printed, without the step's own command.
- `checks-watch: UNKNOWN on SHA: REASON`, exit 2: it could not say. No checks started, checks were still running at `--timeout`, GitHub could not be read, or the head did not settle. UNKNOWN is not a pass.

Start it so your harness tells you when it ends. If the harness can run a command in the background and notify you when it exits, run it that way and wait for the notice. Otherwise, run it in the foreground with a command time limit longer than `--timeout`. Do not poll it, and do not wrap it or replace it with a loop or sleep of your own. To read the checks once without waiting, use `gh pr checks`.

Report what its output says: the commit it names, the result, and for a failure the job and the log line that shows why.
