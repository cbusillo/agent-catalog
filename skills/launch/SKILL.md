---
name: launch
description: Hand a task to a separate agent session with this skill's launcher, which records the session, and close it with the launcher's closeout once it has ended. Use whenever work should run in another agent session, never in the background, in a terminal of your own or as a subagent of your harness.
---

Start every separate agent session with `scripts/launch.py` in the folder this SKILL.md was loaded from, not the `local-path` its metadata may name, and run it with `python3`, because an installed copy is not executable. Call that folder `SKILL_FOLDER` below. Never start one any other way: not `claude` or `codex` with `&`, `nohup` or `setsid`, not in a tmux session or terminal window of your own, and not as a subagent or task of your own harness. Never end one by hand either, with `kill`, `tmux kill-session` or `/exit`. Never run `tmux` without `-S` or `-L` inside a tmux session: it acts on the server in `$TMUX`, which other sessions share.

**Start.** Write the session's whole task into a brief file, then run:

```sh
python3 SKILL_FOLDER/scripts/launch.py start NAME --brief BRIEF [--harness claude|codex] [--model MODEL] [--cwd FOLDER]
```

`NAME` is short, such as `fix-login`, in lowercase letters, digits and dashes. The launcher first writes the session's record, `NAME.json`, in the folder the seat names in `AGENT_SESSION_ROOT`, and refuses when that is not set or a session of that name was already launched. Then it runs the agent headless on the brief (`claude -p` or `codex exec`, reading the brief on its standard input) in a tmux session of that name, on a tmux server of its own for that root, and prints how to watch it. Every tmux call it makes names that server's socket with `-S`, and runs without `TMUX` and `TMUX_PANE`, so it never acts on a tmux server this session runs in; the session it starts gets neither variable either. The session works until it has done its brief and then ends by itself; its terminal stays so its output can be read.

**Check.** `python3 SKILL_FOLDER/scripts/launch.py status NAME` says whether the session is `running`, has `ended` (with its exit status and its last lines) or is `closed`, read from tmux each time. Without `NAME` it lists every recorded session.

**Close.** When status says it ended, run:

```sh
python3 SKILL_FOLDER/scripts/launch.py close NAME
```

It keeps the session's whole output in `NAME.log` beside its record, ends its tmux session, checks that tmux no longer shows it, marks the record closed and prints the last lines. Report the result from those lines. It refuses and exits 1, changing nothing, when no session of that name was started with the launcher, or while the session is still running; the refusal says what to do. It exits 2 when tmux did not answer or still shows the session; run it again. Closing a closed session says so and changes nothing. Never report a session closed unless close printed `closed NAME`.

Its blocker, `scripts/refuse-bare-tmux.py`, runs as a `PreToolUse` hook on `Bash` and refuses, inside a session whose environment sets `TMUX`, every `tmux` command that names no server with `-S` or `-L`, `tmux kill-server` among them, and names this launcher. Install it as the catalog's README says for blockers.

Known limits are in [docs/launch.md](../../docs/launch.md).
