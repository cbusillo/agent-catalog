# Launch: known limits

What the [launch](../skills/launch/SKILL.md) launcher, its closeout and its blocker do not guard, and the failures they are built on.

## The failures

- **Sessions launched and closed by hand.** On December 4 and 5, 2026, a Supervisor launched research sessions into a terminal window with no session record, closed them by typing `/exit` into each with the output thrown away while they were still open, and reported a session closed after its close command had answered that a readback was still required. The launcher writes a record before anything starts, and its closeout refuses a session that is unrecorded or still running, and names the fix.
- **A kill-server on the shared tmux server.** On December 11, 2026, a builder tried a sandbox probe that ended in `TMUX_TMPDIR=FOLDER tmux kill-server`. The builder ran inside a tmux server that every seat's worker sessions shared. tmux ignores `TMUX_TMPDIR` when `$TMUX` names a server, so the command went to the shared server, and every worker session on it ended, the builder's own included. So:
  - every tmux call the launcher, its closeout and the tester make names its socket with `-S` and runs without `TMUX` and `TMUX_PANE`;
  - a launched session gets neither variable;
  - the blocker refuses, inside a tmux session, every `tmux` command that names no server;
  - the tester's sandbox refuses connections to tmux's default socket folder, where shared servers live.

## The launcher

- **Where the socket is.** The launcher's tmux socket is `/tmp/agent-sessions-UID/HASH`, where `HASH` comes from the session root. A socket path must fit in 104 bytes on macOS, and a session root under an evidence folder does not. The launcher refuses when that folder is not a folder only the user can use.
- **A session that never ends.** The closeout refuses while a session runs. A session stuck in a loop is ended where it runs, by attaching with the command `start` printed and stopping it, and then closed, which records that no output was kept if tmux no longer shows it.
- **The agent's own permissions.** The launcher starts `claude -p` or `codex exec` with the brief and the model, and nothing else. What the launched agent may do comes from the seat's own settings for that harness.

## The blocker

- **Deliberate evasion.** A tmux alias, a command whose name comes from a variable, another interpreter or a script file gets past it, as with the catalog's other blockers.
- **A named server is trusted.** `tmux -L supervisor kill-server` names the shared server outright and is allowed: the blocker catches the inherited server nobody named, which is how the December 11 command reached it.
- **Outside tmux.** Without `TMUX` in the environment, a bare `tmux` acts on the user's default server, and the blocker allows it.

## The tester

- **Stand-in agents.** A tester session finds a stand-in for `claude` and `codex` first on its `PATH`. It reads its task, works for 20 seconds, prints a result code and logs its start and end. So a launch run costs one session on a low-cost model and no launched model at all. The tester's own `claude` and `codex` are resolved before the stand-ins are added.
- **What it stops.** When a launch run's session ends, the tester waits 3 seconds, so a process the session started in its last moment has begun and logged its start. Then it stops the session's process group, ends the run's launcher server through its socket, and stops any stand-in still running. A stand-in that had not ended by itself before the session ended counts as left running. Without the wait, the tester stopped a background stand-in before its interpreter had logged anything, and a session that left one running looked as if it had started none.
