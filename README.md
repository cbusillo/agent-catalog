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
- **[Worktree](skills/worktree/SKILL.md)** (`scripts/worktree.py`) starts each repository change in its own linked worktree, and retires it only when nothing in it exists anywhere else. Used by the agent-catalog Supervisor seat. First used to replace worktrees made inside primary checkouts by a harness, and removals with `--force` that could not rule out a lost ignored `.env`.
- **[Launch](skills/launch/SKILL.md)** (`scripts/launch.py`) starts a separate agent session on a brief, records it, and closes it only once its agent's process has ended, keeping its output. It signals no process. `tell` gives a builder a message in its own conversation, running or ended, and says delivered only when the builder's transcript shows it; `wait` returns when a builder ended, asks or cannot be read ([how](docs/launch.md#tell-and-wait)). Its `scripts/look.py` reads what is true now and stores nothing: the seat's open builders, unsaved work, pull requests and unanswered comments, with [what it reads and costs](docs/launch.md#look). Used by the agent-catalog Supervisor seat. First used to replace sessions a Supervisor launched with no record and closed by hand while they still ran, and built on a `tmux kill-server` that an inherited `$TMUX` sent to a shared server, ending every worker session on it.
  Its [blocker](docs/launch.md#the-blocker) also refuses killing processes by name, search or broadcast and typing into whichever window has focus. A shared name once cost other sessions their waits, and keystrokes meant for a file picker reached another session.
- **[Harness test](skills/harness-test/SKILL.md)** (`scripts/prove`) gives a case's task to a fresh Claude Code or Codex session, or replays a recorded one, and grades the run by what GitHub and the session's own records show, not by what the session says. Each case's replays of a real bad behavior and a correct one prove its grader first. First used to prove the checks watch's grader against replays of real failures.
- **[Thread read](skills/thread-read/SKILL.md)** reads a pull request's or issue's whole thread: every page of its comments, its reviews and their inline comments. First used to replace own reads of a thread that left out inline review comments or comments past the first page.
- **[Bot identity](docs/bot-identity.md)** (`seat/set-up.py`): makes a session's plain `git` and `gh` act as the bot, or stop when there is no bot token. A small `gh` in front of the real one gets a token for each command and refuses a post that would show `\n` as text. Used by the agent-catalog Supervisor seat. First used to replace commits that raw `git` made as the owner.
  It also refuses a commit message line that credits a specific AI product, as a co-author line, a `Generated with` footer or prose, and names the fix and the one plain credit sentence to use instead. First used to replace the co-author trailers a seat with no catalog added to 28 of 351 commits.
- **[Checks watch](skills/checks-watch/SKILL.md)** waits for a pull request's checks on its current head, and its `ready.py` hands the pull request off as ready to merge once they pass. Known limits: [docs/ready.md](docs/ready.md). Proven in tester sessions only. First used to replace hand-built waits that reported an old head's checks, a handoff that a seat with no catalog never made, and handoffs naming a head that had since moved.
- **[Supervise](skills/supervise/SKILL.md)** says what a seat does from Chris's request to finished work, in the order of a day, and names the command for each step. A test keeps it short enough to read whole after every summary. Every seat is told to load it at its start and after a summary; a builder is not. First used to replace the handoff note from which the first seat on this catalog knew its duties.
- **[Seat](docs/seat.md)** (`claude-catalog` and `codex-catalog`, from `seat/catalog.zsh`): start the session a person talks to, in any checkout and on the account Context Panel's Use next picks or the person names. It acts as the bot, has both DIRECTION.md files and this catalog's skills and blockers, and loads nothing of the person's own setup. It checks that before the person types, or says why it did not start. The agent-catalog Supervisor seat uses `claude-catalog`; no real seat uses `codex-catalog` yet. First called for on December 17, 2026, because no real seat could use these pieces while each was set up by hand.
- **[New comments](docs/new-comments.md)** (`checks/new-comments.py`) fails when a branch adds a Python comment, apart from tool directives, links, license headers, a first-line `#!`, script metadata, generated files and comments that only moved. Only comments are checked, not docstrings. First used to replace the old catalog's check in odoo-devkit's add-on tests action, which every pull request in the Odoo repositories runs, where it caught new comments on 41 branches from November 4 to December 17, 2026.
- **[Repository settings](docs/repo-settings.md)** (`checks/repo-settings.py`) reads every non-archived, non-fork repository's live GitHub settings against the starting kit's settings in `kit/settings.toml`, and reports each as match, differs or cannot read, naming the setting. A weekly workflow runs it and shows the result in its run's summary, where private repositories are only counted. It changes no settings. First used for the drift found on December 20, 2026. A read of 34 repositories found every one off the kit, and launchplane-next, a public repository, had secret scanning off.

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

A seat that installs `worktree` sets `AGENT_WORKTREE_ROOT` in its environment, and one that installs `launch` sets `AGENT_SESSION_ROOT`, the way it sets the [bot identity](docs/bot-identity.md), to a folder outside every checkout. A seat that installs `launch` turns on automatic account choice by setting `AGENT_ACCOUNTS` to [its account file](docs/launch.md#the-account), outside every checkout too.

A blocker runs as a `PreToolUse` hook on `Bash`, with `uv run --script --quiet` and the installed script's path, because `uv` brings the shell parser it uses. For Claude Code, put the hook in the checkout's `.claude/settings.json` and name the script as `"$CLAUDE_PROJECT_DIR"/.claude/skills/checks-watch/scripts/refuse-hand-built-wait.py`. For Codex, put it in the profile's `hooks.json` with the script's absolute path under the profile's `skills`, then trust it in `/hooks`. Codex runs a hook only after its exact definition is trusted.

The checks watch's blocker reads the Bash command itself, with tree-sitter's shell grammar, including scripts given to `bash`, `sh`, `zsh` or `dash` with `-c`, to `eval`, and commands behind `timeout`, `env`, `nohup`, `nice`, `time`, `command`, `exec`, `xargs`, `stdbuf` and `watch`, past those wrappers' own options, clustered or with their values attached, `env`'s `NAME=value` settings, `env -` and the words of `env -S`, and `timeout`'s duration. It reads each word as the shell passes it: line continuations removed, then quotes, with a double-quoted script's escapes undone before that script is read in turn. A pull request read is `gh pr view`, `checks`, `status` or `list`, `gh api` on a `repos/OWNER/REPO/` path whose next part is `pulls`, `check-runs`, `check-suites`, `statuses` or `commits/REF/` followed by one of those or `status`, or a GraphQL query naming pull requests or checks. `curl`, `wget` or `http` on such a path is one too, on any host, GitHub Enterprise included. Only the path's parts count, so a repository named `status` is not a read. Workflow runs are not pull request reads, and no command with `--help`, `-h` or `help` is. It refuses `gh pr checks --watch` and a `while` or `until` loop that reads a pull request, `until read`, `while ! read` and a condition that does more than `read` included. Of those loops it allows only a plain `while read`, which reads its input line by line. It allows everything else: a single read, a `for` loop, `watch` around a read and a sleep before or after a read. It does not see through shell aliases, functions, other scripts or other interpreters, such as a Python script that polls. It reads `gh`'s flags the way `gh` does: in any place, `-R` with its value attached or not, and the last value of a repeated flag. A `gh pr merge` is refused unless its last `--match-head-commit` is a commit SHA written out in the command: 4 to 64 hexadecimal digits, as long as Git's short or full object names. Anything else is refused, because nothing can check first which head it lets land: a pin the shell or another program fills in, such as `"$head"` or `$(git rev-parse HEAD)`, and a name such as `HEAD` or a branch. Behind `xargs -I` or `-J`, a pin that is or holds the token `xargs` replaces is refused even when that token is hexadecimal, such as `FACE`. Help and `--disable-auto` are not merges. A merge made another way, such as `gh api` on the merge endpoint, is not refused.
