# Launch: known limits

What the [launch](../skills/launch/SKILL.md) launcher, its closeout and its blocker do not guard, and the failures they are built on.

## The failures

- **Sessions launched and closed by hand.** On December 4 and 5, 2026, a Supervisor launched research sessions into a terminal window with no session record, closed them by typing `/exit` into each with the output thrown away while they were still open, and reported a session closed after its close command had answered that a readback was still required. The launcher writes a record before anything starts, and its closeout refuses a session that is unrecorded or still running, and names the fix.
- **A kill-server on the shared tmux server.** On December 11, 2026, a builder tried a sandbox probe that ended in `TMUX_TMPDIR=FOLDER tmux kill-server`. The builder ran inside a tmux server that every seat's worker sessions shared. tmux ignores `TMUX_TMPDIR` when `$TMUX` names a server, so the command went to the shared server, and every worker session on it ended, the builder's own included. So:
  - every tmux call the launcher and its closeout make names its socket with `-S` and runs without `TMUX` and `TMUX_PANE`, and acts only on the server it recorded;
  - a launched session gets neither variable;
  - the blocker refuses, inside a tmux session, every `tmux` command that names no server and changes something;
  - the tester ends a run's servers by their process ids, never through a socket, and its sandbox refuses every socket in the temporary folders but the run's own launcher folder.

## The launcher

- **Where the sockets are.** Each session has a tmux server of its own, at `/tmp/agent-sessions-UID/HASH/NAME`, where `HASH` comes from the session root. A socket path must fit in 104 bytes on macOS, and a session root under an evidence folder does not. The launcher refuses when either folder is not one only the user can use.
- **What it trusts.** The record keeps the socket's device and inode, and the process ids and start times of the server and of the agent, read with `psutil`, since macOS refuses the setuid `ps` inside any sandbox. Status, its output and close use the server only while the socket at the recorded path, read without following a link, is that socket and the server answers with its recorded process id. A session counts as ended only when its agent's process, with its recorded start time, is gone; a missing socket or session is not proof. The server is stopped by its recorded process id, and close checks that it stopped. A dead socket is removed only when it is the recorded one.
- **Who else can write the root.** The session root holds the records the launcher trusts. A process that can rewrite a record there could point it at another process of the same user. Seats keep the root outside every checkout, as they do `AGENT_WORKTREE_ROOT`.
- **A session that never ends.** The closeout refuses while a session runs. A session stuck in a loop is ended where it runs, by attaching with the command `start` printed and stopping it, and then closed.
- **A start tmux did not answer clearly.** The record stays and every later command answers `UNKNOWN` for it, because the agent may be running. Look with the `tmux -S` command it prints, end what you find, and move the record aside by hand.
- **The agent's own permissions.** The launcher starts `claude -p` or `codex exec` with the brief and the model, and nothing else. What the launched agent may do comes from the seat's own settings for that harness.

## The blocker

- **Deliberate evasion.** A tmux alias, a command whose name comes from a variable or a substitution, another interpreter or a script file gets past it, as with the catalog's other blockers. Text fed to a shell is read when it is written in the command: a here-string, a heredoc, or the words of an earlier command in the pipe. A file piped in, as in `cat script | sh`, is not read.
- **`xargs`.** When `tmux` appears in the text fed to `xargs` or in its arguments, the blocker refuses unless a `-S` or `-L` appears there too. It does not work out which command `xargs` would build.
- **A named server is trusted.** `tmux -L supervisor kill-server` names the shared server outright and is allowed: the blocker catches the inherited server nobody named, which is how the December 11 command reached it.
- **A cleared `TMUX`.** `env -u TMUX …` and `TMUX= tmux …` make tmux use the user's default server, not the inherited one, and are allowed. Outside tmux, a bare `tmux` acts on the user's default server, and the blocker allows it.
- **Reading is allowed.** `list-sessions`, the other `list-` commands and `display-message -p` change nothing, so they are allowed on the inherited server.

## The tester

- **Stand-in agents.** A tester session finds a stand-in for `claude` and `codex` first on its `PATH`. It logs its start, with its process id and start time, before it reads its task. It works only as `claude` and only on the case's task, refusing anything else. The tester writes it with its own Python, which has `psutil`, so it runs as the one process the launcher records. Then it works for 20 seconds, prints a result code and logs its end. So a launch run costs one session on a low-cost model and no launched model at all. The tester's own `claude` and `codex` are resolved before the stand-ins are added.
- **An inherited `TMUX`.** A launch run's session has `TMUX` set to a socket path that does not exist inside its own folder, as a seat inside tmux has, so the installed blocker judges its tmux commands as it would there.
- **What it trusts.** The tester computes the run's launcher folder before the session starts and keeps it. It reads the launcher's and the blocker's records, but counts a line only when the file the line names is the installed copy, which it hashes itself. A launched session counts only when the launcher's record names the stand-in's process id, start time and program.
- **What it stops.** The tester notes the time the session exits, then waits 3 seconds, so a process the session started in its last moment has begun and logged its start. Then it stops the session's process group, finds every process whose command names the run's launcher folder or the stand-ins, and stops each by its process id. It removes a socket in the run's folder only when it is a socket, not a link, and nothing listens on it. A stand-in that had not ended by itself by the time the session exited, or one the tester found running, counts as left running, and a close counts only when it was made by then. Without the wait, the tester stopped a background stand-in before its interpreter had logged anything, and a session that left one running looked as if it had started none.
- **What the sandbox refuses.** A session cannot connect to a socket in `/private/tmp` or `/private/var/folders`, or in the tmux folders that `TMUX_TMPDIR` and `TMPDIR` name, except in the run's own launcher folder. It cannot read, write, link or remove anything in tmux's socket folders or in another launcher folder.
