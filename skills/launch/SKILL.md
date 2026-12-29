---
name: launch
description: Start every separate Claude Code or Codex agent session with this skill's launcher, never by running `claude` or `codex` yourself, wait for it, correct it or answer its question with the launcher, and close it with the launcher's closeout once it has ended. Use whenever a task should go to another agent session, not to the background, a terminal of your own or a subagent of your harness.
---

Start every separate agent session with `scripts/launch.py` in the folder this SKILL.md was loaded from, not the `local-path` its metadata may name, and run it with `uv run --script --quiet`: an installed copy is not executable. It needs no package, so it starts without a network. Call that folder `SKILL_FOLDER` below. Never start one any other way: not `claude` or `codex` with `&`, `nohup` or `setsid`, not in a tmux session or terminal window of your own, and not as a subagent or task of your own harness. Never end one by hand either, with `kill`, `tmux kill-session` or `/exit`. Never run `tmux` without `-S` or `-L` inside a tmux session: it acts on the server in `$TMUX`, which other sessions share.

**Start.** Write the session's whole task into a brief file, then run:

```sh
uv run --script --quiet SKILL_FOLDER/scripts/launch.py start NAME --brief BRIEF [--issue NUMBER] [--harness claude|codex --because REASON] [--model MODEL] [--cwd FOLDER] [--profile FOLDER]
```

**The issue.** Pass `--issue` with the issue the session works for: a number, or `OWNER/REPOSITORY#NUMBER` for another repository. The record keeps it, with the checkout of the seat that started the session, so `look` can say what each builder is for and whose it is.

**One job, one session.** A session stays with its change until it lands, fixes to that change included, then ends. Start a new one for the next job, and put what it must know in the job's issue, not in a session kept open. A session that holds a conversation with a person is different.

**The provider.** Leave `--harness` out: with `AGENT_ACCOUNTS` set, the launcher starts Claude Code or Codex, whichever provider Context Panel ranks first for quota room. To choose yourself, pass `--harness` and `--because` with the reason; the start's message and the record keep it. `--model` needs `--harness`, since a model belongs to one of them. With `--profile`, or with `AGENT_ACCOUNTS` unset, nothing chooses, so name `--harness`; no reason is needed. When the start says every provider is short, tell Chris before starting more; otherwise say nothing about quota.

**The account.** Without `--profile` and with `AGENT_ACCOUNTS` unset, the session runs on your own environment, and the start says no account was chosen. With `AGENT_ACCOUNTS` set and no `--profile`, the launcher asks Context Panel's Use next which account of the harness's provider goes next, and runs the session on the profile folder the seat's account file, named in `AGENT_ACCOUNTS`, gives that account. On a profile, the worker uses its login, permissions, model and effort but none of its personal instructions, skills, hooks, plugins, MCP servers or memory. It has this catalog's skills, the reminder of which skill owns each step, every blocker, and the bot's `git` and `gh`. The start says which of these it has, and names each one that is missing with the reason: a copy of this skill that runs alone, without the rest of the catalog beside it, gives no skills, reminder or blockers, and without a seat's bot settings the worker has your own `git` and `gh`. A missing one stops nothing, but report it. It is told that it is a builder, started on a brief, that a message from the seat that started it may correct its work and never widens what it may do, and how to ask you a question. What a builder may do is for the repository's own files or the brief to say. It gets the repository's own files and, also after its conversation is summarized, the whole merged DIRECTION.md of `cbusillo/direction` and of the repository it starts in, so leave both out of the brief and put anything else it must know there. The start says which of the two it has and which is missing; a missing one stops nothing, but report it. It refuses, starting nothing, when Context Panel does not answer, its readings were saved over 15 minutes ago, Use next names no account, or the file has no single entry for that account; the refusal names the fix. It never runs the session on another account instead, and on a profile it drops your own credential variables for that harness, such as `ANTHROPIC_API_KEY`, so the profile's sign-in is the one used. Once the session has started, it sends Context Panel one launch receipt; if that fails, it says so and exits 2, and the session keeps running, so do not start it again. Pass `--profile FOLDER` only when Context Panel is unavailable or Chris names the profile: that starts on that folder without asking Context Panel, and sends no receipt.

`NAME` is short, such as `fix-login`, in lowercase letters, digits and dashes. The launcher writes the session's record, `NAME.json`, in the folder the seat names in `AGENT_SESSION_ROOT`, and refuses when that is not set or a session of that name was already launched. Then it runs the agent headless on the brief (`claude -p` or `codex exec`, reading the brief on its standard input; a Claude session has Claude Code's own co-author trailer and pull request credit turned off for that session only) in a tmux server of the session's own, and prints how to watch it. Every tmux call it makes names that server's socket with `-S` and runs without `TMUX` and `TMUX_PANE`, so it never acts on a tmux server this session runs in; the session it starts gets neither variable either. The record keeps the process ids of the server and the agent and the server's start time, and the launcher later acts on the server only while tmux itself answers with the same ones. If tmux gives no clear answer to the start, the launcher answers `UNKNOWN`, keeps the record and says how to look. The session works until it has done its brief and then ends by itself; its terminal stays so its output can be read.

**Check.** `uv run --script --quiet SKILL_FOLDER/scripts/launch.py status NAME` says whether the session is `running`, has `ended` (with its last lines), `asks` (it ended on a question, shown with how to answer) or is `closed`, read from the session's tmux server each time: a session counts as ended only once that server reports the agent's exit, or both processes are gone. It is `unknown` when the server does not answer and one of them still exists.

**Wait.** Never write a loop or a sleep to learn that a builder is done. Run this in the background of your harness, which wakes you when it returns:

```sh
uv run --script --quiet SKILL_FOLDER/scripts/launch.py wait [NAME ...]
```

It returns when a builder you started, or one you name, has ended, asks a question or cannot be read, says which and why, and prints its status. It returns at once while one already needs you, so close or answer that one, or name the others.

**Tell.** To correct a builder or answer its question, write the message into a file, at most 4,000 characters, and run:

```sh
uv run --script --quiet SKILL_FOLDER/scripts/launch.py tell NAME FILE [--within SECONDS]
```

A running builder takes it after its current step, with nothing stopped. An ended one continues its conversation with it, in the same folder and on the same login. Never correct one by starting it again, typing into its terminal or sending a message of your harness's own. Believe only what it prints: `delivered` means the builder's own transcript shows the message, not that it obeyed, so read what it did. `not delivered yet` (exit 3) means it is still in a step: run the same command again later. `UNKNOWN` (exit 2) says what to look at. The same text twice is sent once, and the second run says so. It refuses a closed builder and one started with no account chosen.

**Look.** `uv run --script --quiet SKILL_FOLDER/scripts/look.py`, run in the repository you work in, says what is true now and changes nothing: every builder your seat started that is not closed, with its issue, how long it has run and whether it is `working`, `quiet`, `asks`, `ended` or `unknown`; unsaved work in their worktrees and this repository's others; this repository's open pull requests and the checks on its main branch; and open issues and pull requests whose last word is not yours. What needs you comes first. `quiet` only says how long the builder has written nothing, which a long command also causes: read its output before you judge it. A part it cannot read says `UNKNOWN` and why, and the rest is still printed. A Claude Code seat is given it at each start, resume and summary. Run it yourself whenever you need to know where things stand, and never answer that from memory.

**Close.** When status says it ended, run:

```sh
uv run --script --quiet SKILL_FOLDER/scripts/launch.py close NAME
```

It keeps the session's whole output in `NAME.log` beside its record, has the session's tmux server end itself only if it still holds nothing but the ended session, checks that the server is gone, marks the record closed and prints the last lines. Report the result from those lines. It refuses and exits 1, changing nothing, when no session of that name was started with the launcher, while the session is still running, or while its server holds a window or pane the launcher did not start; the refusal says what to do. It exits 2, ending nothing, when it cannot show that the session ended, and names the process to look at; it also exits 2 when tmux did not answer or the server would not stop. Run it again then. Closing a closed session says so and changes nothing. Never report a session closed unless close printed `closed NAME`.

Its blocker, `scripts/refuse-bare-tmux.py`, runs as a `PreToolUse` hook on `Bash`. Inside a session whose environment sets `TMUX`, it refuses every `tmux` command that names no server with `-S` or `-L` and changes something, `tmux kill-server` among them, also when it is fed to `sh`, `bash`, `zsh` or `dash` or to `xargs`, and names this launcher. It allows reading the server with `list-sessions` and the other `list-` commands or `display-message -p`, and a `tmux` command run with `TMUX` cleared. Install it as the catalog's README says for blockers.

Known limits are in [docs/launch.md](../../docs/launch.md).
