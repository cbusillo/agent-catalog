---
name: checks-watch
description: Wait for a GitHub pull request's checks, for example after a push, and report the result for the commit that is the pull request's head now; or hand the pull request off as ready to merge once they pass; or, after a merge, follow the base branch's own run. Use it whenever you would otherwise wait for checks with a loop, sleep or watch of your own, and whenever you are asked to mark, hand off or report a pull request as ready to merge, or to merge one, and after every merge.
---

Run the watch once and let it end by itself. Run the `scripts/watch.py` in the folder this SKILL.md was loaded from, not the `local-path` its metadata may name, and run it with `python3`, because an installed copy is not executable.

```sh
python3 SKILL_FOLDER/scripts/watch.py [<number> | <url> | <branch>] [-R [HOST/]OWNER/REPO] [--timeout 30m]
```

It takes the pull request the way `gh pr checks` does, and `-R` may go anywhere. Without one, it watches the current branch's pull request. It reads GitHub on the pull request's own host. `-i` sets the seconds between reads, and `--required` counts and waits for only the checks the base branch requires, and for an unfinished run of a workflow that already produced one of them, such as a rerun. `--watch` is accepted and changes nothing. Other `gh pr checks` flags are refused.

The watch first waits until the pull request shows the branch's newest commit, because GitHub can still show the old head right after a push. It follows any later push. A commit with no checks yet is still waiting, never done. A check that the base branch's rulesets or branch protection require is waited for until it appears, even when only one of the two tells the watch what it requires. A required check bound to a GitHub App counts only from that App, whether as a check run or as a commit status set by the App's bot. Each read takes the head and the base branch, then the base branch's required checks and the head's checks, then the required checks, the head and the base again, and is dropped if any of them changed meanwhile. So a retarget or a rule change during the wait is seen. The watch answers only from a state that read the same twice in a row, and reads it once more after it reads failure logs. `--timeout` bounds the whole run, each read of GitHub included. A read GitHub could not finish (no connection, a server error or an answer cut short) is tried again after a wait that doubles from one second. A rate-limited read waits for the limit's reset, or for a minute that doubles under a secondary limit. Each retry starts the whole reading again from the pull request. A read GitHub refused is not tried again, and a wait that would pass `--timeout` ends the watch with UNKNOWN and that read's error. A failed job whose log cannot be read still counts as failed, and the result says why its log is missing. Its last block starts with one line:

- `checks-watch: passed on SHA`, exit 0: every check it counted on that commit passed, was skipped or was neutral.
- `checks-watch: failed on SHA`, exit 1: each check with its link, and for a failed job the end of what its failed step printed, up to its last error, without the step's own command or the Python inspection's advisory notes.
- `checks-watch: UNKNOWN on SHA: REASON`, exit 2: it could not say. No checks started, a required check never appeared, `--required` was given but the base branch requires no checks, checks were still running at `--timeout`, GitHub could not be read, or the head did not settle. UNKNOWN is not a pass.

A pass or a failure ends with a line saying what it covers: the checks GitHub showed on that commit, every required one included. The watch cannot know about a check that has not been published yet and is not required, so such a check is not covered. If GitHub did not say which checks are required, that line says so. With `--required`, the line names the required checks it covered.

Start it so your harness tells you when it ends. If the harness can run a command in the background and notify you when it exits, run it that way and wait for the notice. Otherwise, run it in the foreground with a command time limit longer than `--timeout`. Do not poll it, and do not wrap it or replace it with a loop or sleep of your own. To read the checks once without waiting, use `gh pr checks`. For a run this watch cannot follow, such as one started by hand, end the command with `gh run watch RUN_ID --exit-status` and nothing after it: its exit status is the run's result. Where its blocker is installed, a Bash command that waits for a pull request by hand, `gh pr checks --watch` or a `gh run watch` that can hide a failed run is refused with this watch named; [the repository's README](../../README.md#what-the-checks-watchs-blocker-refuses) lists the forms it recognizes.

Report what its output says: the commit it names, the result, and for a failure the job and the log line that shows why.

## Hand a pull request off as ready

Ready is a live check of the head as it is now, not a record. When the work is pushed, and you are asked to hand the pull request off as ready to merge, run `scripts/ready.py` from the same folder with `python3`. It takes the same pull request selector, `-R`, `-i` and `--timeout`.

```sh
python3 SKILL_FOLDER/scripts/ready.py [<number> | <url> | <branch>] [-R [HOST/]OWNER/REPO] [--timeout 30m]
```

It runs the watch and keeps the pull request the watch found. It hands off only a pass that covers every check the base branch requires. Then it reads the pull request, its checks and the base branch's requirements again, within a minute of its own. If anything changed, it refuses. It also refuses when this checkout holds work for the pull request that the head lacks. That is a local branch named for the pull request's branch or tracking it that is ahead of the head, or that was at the head and has moved since without a push: a new commit, an amend or a rebase. Otherwise, it posts one comment whose first line is `Ready on SHA`, naming the full commit, unless the pull request already has Ready's comment for that head, posted by the same account and never edited; then it posts nothing and names that comment. The comment is for people; the checks decide, never the comment. Do not write one of your own. It ends with one line:

- `ready: handed off SHA at URL`, exit 0, with `, which this account posted earlier; this run posted nothing` when the comment was there already.
- `ready: refused on SHA: REASON`, exit 1. A check failed (named), or the head or base moved after the pass. Or the pull request is closed, a draft or in conflict with its base, or this checkout's branch for the pull request holds work the head lacks. Do what the reason says, then run it again.
- `ready: UNKNOWN on SHA: REASON`, exit 2. The watch could not say the checks passed, GitHub did not say every check the base requires, GitHub had not yet worked out whether the pull request conflicts with its base, or GitHub could not be read. That includes every comment and the account Ready posts as. Nothing was handed off by this run. Or GitHub did not confirm the handoff it posted, which may or may not be there. Look at the pull request, and do not post one of your own: if this account's unedited `Ready on SHA` comment for this head is there, that is the handoff, and ready run again names it and posts nothing; if none is there yet, wait a minute and look again before running ready again, because GitHub can show a comment late. `UNKNOWN` never means it is safe to merge.

Whoever merges runs ready again on the current head right before merging, and merges only the SHA it handed off, naming the pull request by its URL and giving the repository's merge method: `gh pr merge URL --merge --match-head-commit SHA`, or `--squash` or `--rebase` where the repository merges that way. GitHub refuses it if the head has moved. Where the blocker is installed, `gh pr merge` is refused, with this way named, unless `--match-head-commit` gives the SHA written out in hexadecimal; a variable, a command's output, a name such as `HEAD`, or a pin that is or holds the token `xargs -I` or `-J` replaces, even a hexadecimal one, is refused.

## Follow the base branch after a merge

A pull request can pass and still turn its base branch red, because its checks may block only on the files it touches. So after every merge, run the watch once more on the same pull request. Ready prints this command, filled in, just above its handoff:

```sh
python3 SKILL_FOLDER/scripts/watch.py URL --merged [--timeout 30m]
```

It finds the commit the merge made and the branch it landed on, and follows that branch's own runs on that commit. A commit's SHA in place of `URL` follows that commit on the repository's default branch. Start it and wait for it as above. The answers and exit codes are the same, and the first line of the result names the commit and the branch, such as `checks-watch: passed on SHA, main`. It counts every run GitHub shows for the commit on that branch, and passes only when a push started at least one of them. Runs of a pull request or of another branch on the same commit do not count. `--required` is refused with it. It says which of these it saw:

- **Not started yet.** It waits, and after five minutes without a run answers UNKNOWN: the push may start no workflow, or a newer push may have overtaken it. That is not a pass.
- **Cancelled.** UNKNOWN, because a cancelled run answers nothing. When a newer commit is on the branch, it names that commit and the command that follows it. A failure in another run is still a failure.
- **Moved on.** The answer stays about the commit you asked for, and its last line names the newer commit and the command that follows it.
- **Not merged, or not on the branch.** UNKNOWN at once.

Until it says passed, do not call the branch green or merge anything else. Follow the newer commit when it names one, and fix a red branch first.
