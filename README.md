# agent-catalog

Tools and instructions that Chris's coding agents share across repositories.

It is built for Chris's own system. It may assume that system, including Launchplane. It does not try to work the same for someone who runs a different one.

## What gets in

A piece enters only after a real repository has used it for real work. Nothing is added because it might be useful.

Every piece follows the same four rules as Launchplane: [Guard, Look, Real use and Twice](AGENTS.md#the-design).

## What stays out

- Anything a harness already does by itself.
- Records kept on GitHub for agents to read back. What needs remembering lives in Launchplane.
- Private details: host names, addresses, keys, people. This repository is public.

## Pieces

- **Python inspection** (`inspect-python`): runs PyCharm's inspector on a repository and answers `clean`, the findings, or `UNKNOWN`. It proves its plugins and many of its checks on planted mistakes before it may say `clean`. First used by `launchplane-next`. See [docs/python-inspection.md](docs/python-inspection.md).
- **[Outside review](skills/outside-review/SKILL.md)**: ask a different provider to read a local change, then check its findings in the requesting session. First used to weigh an independent review of this catalog's Python inspector.
- **[Worktree](skills/worktree/SKILL.md)** (`scripts/worktree.py`) starts each repository change in its own linked worktree under the seat's `AGENT_WORKTREE_ROOT`, and retires it only when nothing in it exists anywhere else: no uncommitted, untracked or ignored file, no commit a remote lacks, no merge or rebase in progress. Otherwise, it removes nothing and says how to keep the work. Rebuildable folders such as `.venv` and `node_modules` do not block it where the repository ignores the folder itself; an ignored `.env` does, even inside one. Its blocker, `scripts/refuse-raw-worktree.py`, refuses `git worktree add`, `remove`, `move` and `prune`, and `rm` of a worktree or a folder holding one, by hand and names the script. It also refuses a commit or branch switch, `gh pr checkout` included, in a primary checkout and names the script's `add`. Known limits: [docs/worktree.md](docs/worktree.md). Proven in tester sessions only; no real seat has it yet. First used to replace worktrees made inside primary checkouts by a harness, and removals with `--force` that could not rule out a lost ignored `.env`.
- **[Launch](skills/launch/SKILL.md)** (`scripts/launch.py`) starts a separate agent session on a brief, headless on a tmux server of the session's own, after writing its record under the seat's `AGENT_SESSION_ROOT`, and closes it only once its agent's process has ended, keeping its output. Its closeout refuses a session that is unrecorded, still running or holding work it did not start, and names the fix. Every tmux call it makes names its socket with `-S`, runs without `TMUX` and acts only on the server it recorded, it signals no process, and the sessions it starts get no `TMUX`. Its blocker, `scripts/refuse-bare-tmux.py`, refuses inside a tmux session every `tmux` command that names no server and changes something. Known limits: [docs/launch.md](docs/launch.md). Proven in tester sessions only; no real seat has it yet. First used to replace sessions a Supervisor launched with no record and closed by hand while they still ran, and built on a `tmux kill-server` that an inherited `$TMUX` sent to a shared server, ending every worker session on it.
- **[Harness test](skills/harness-test/SKILL.md)** (`scripts/prove`) gives a case's task to a fresh Claude Code or Codex session, or replays a recorded one, and grades the run by what GitHub and the session's own records show, not by what the session says. Each case's replays of a real bad behavior and a correct one prove its grader first. First used to prove the checks watch's grader against replays of real failures.
- **[Thread read](skills/thread-read/SKILL.md)** reads a pull request's or issue's whole thread: every page of its comments, its reviews and their inline comments. First used to replace own reads of a thread that left out inline review comments or comments past the first page.
- **[Bot identity](docs/bot-identity.md)** (`seat/bot-identity.json`): the environment that makes a seat's raw `git commit`, `git push` and `gh` act as the bot, with no wrapper. Proven in tester sessions only; no real seat has it yet. First used to replace commits that raw `git` made as the owner.
  It also refuses a commit message line that credits a specific AI product, as a co-author line, a `Generated with` footer or prose, and names the fix and the one plain credit sentence to use instead. First used to replace the co-author trailers a seat with no catalog added to 28 of 351 commits.
- **[Checks watch](skills/checks-watch/SKILL.md)** waits for a pull request's checks on its current head. Its blocker, `scripts/refuse-hand-built-wait.py`, refuses `gh pr checks --watch` and a hand-built wait on a pull request, and names the watch. It also refuses `gh pr merge` without `--match-head-commit`, and names Ready, then the pinned merge. First used to replace hand-built waits that reported an old head's checks. Its `ready.py` is a live check, not a record: it waits with the watch and hands off only a head on which every required check passed, on an open, non-draft pull request that GitHub has found free of conflicts, unless this checkout's branch for the pull request holds work that head lacks. It posts a `Ready on SHA` comment for people, which nothing reads back. Whoever merges runs it again right before merging and merges only that SHA, with `gh pr merge URL --merge --match-head-commit SHA` or the repository's own merge method. First used to replace a handoff that a seat with no catalog never made, and handoffs naming a head that had since moved. Known limits: [docs/ready.md](docs/ready.md). Proven in tester sessions only.

Set `catalog` to this checkout and `skill` to the selected skill directory name.

For a seat that works across checkouts, set `seat_config` to its configured profile directory (`CLAUDE_CONFIG_DIR` for Claude Code or `CODEX_HOME` for Codex). Check where the profile’s `skills` directory resolves. Every seat sharing that directory gets the installation. In Codex, `skills.include_instructions` controls whether the skill description appears in the prompt.

```sh
gh skill install "$catalog" "$skill" --from-local --dir "${seat_config:?set the intended profile directory}/skills"
```

For a single checkout, run the command for your harness from that checkout. A project install writes local files there. A fresh linked checkout only inherits tracked files, and a local skill install records its source path.

```sh
gh skill install "$catalog" "$skill" --from-local --scope project --agent codex
gh skill install "$catalog" "$skill" --from-local --scope project --agent claude-code
```

`gh skill install` copies a skill's files without their executable bit, so a skill says how to run its scripts, for example with `bash`.

A seat that installs `worktree` sets `AGENT_WORKTREE_ROOT` in its environment, and one that installs `launch` sets `AGENT_SESSION_ROOT`, the way it sets the [bot identity](docs/bot-identity.md), to a folder outside every checkout.

A blocker runs as a `PreToolUse` hook on `Bash`, with `uv run --script --quiet` and the installed script's path, because `uv` brings the shell parser it uses. For Claude Code, put the hook in the checkout's `.claude/settings.json` and name the script as `"$CLAUDE_PROJECT_DIR"/.claude/skills/checks-watch/scripts/refuse-hand-built-wait.py`. For Codex, put it in the profile's `hooks.json` with the script's absolute path under the profile's `skills`, then trust it in `/hooks`. Codex runs a hook only after its exact definition is trusted.

The checks watch's blocker reads the Bash command itself, with tree-sitter's shell grammar, including scripts given to `bash`, `sh`, `zsh` or `dash` with `-c`, to `eval`, and commands behind `timeout`, `env`, `nohup`, `nice`, `time`, `command`, `exec`, `xargs`, `stdbuf` and `watch`, past those wrappers' own options, clustered or with their values attached, `env`'s `NAME=value` settings, `env -` and the words of `env -S`, and `timeout`'s duration. It reads each word as the shell passes it: line continuations removed, then quotes, with a double-quoted script's escapes undone before that script is read in turn. A pull request read is `gh pr view`, `checks`, `status` or `list`, `gh api` on a `repos/OWNER/REPO/` path whose next part is `pulls`, `check-runs`, `check-suites`, `statuses` or `commits/REF/` followed by one of those or `status`, or a GraphQL query naming pull requests or checks. `curl`, `wget` or `http` on such a path is one too, on any host, GitHub Enterprise included. Only the path's parts count, so a repository named `status` is not a read. Workflow runs are not pull request reads, and no command with `--help`, `-h` or `help` is. It refuses `gh pr checks --watch` and a `while` or `until` loop that reads a pull request, `until read`, `while ! read` and a condition that does more than `read` included. Of those loops it allows only a plain `while read`, which reads its input line by line. It allows everything else: a single read, a `for` loop, `watch` around a read and a sleep before or after a read. It does not see through shell aliases, functions, other scripts or other interpreters, such as a Python script that polls. It reads `gh`'s flags the way `gh` does: in any place, `-R` with its value attached or not, and the last value of a repeated flag. A `gh pr merge` is refused unless its last `--match-head-commit` is a commit SHA written out in the command: 4 to 64 hexadecimal digits, as long as Git's short or full object names. Anything else is refused, because nothing can check first which head it lets land: a pin the shell or another program fills in, such as `"$head"` or `$(git rev-parse HEAD)`, and a name such as `HEAD` or a branch. Behind `xargs -I` or `-J`, a pin that is or holds the token `xargs` replaces is refused even when that token is hexadecimal, such as `FACE`. Help and `--disable-auto` are not merges. A merge made another way, such as `gh api` on the merge endpoint, is not refused.
