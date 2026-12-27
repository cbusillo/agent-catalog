# Seat

`seat/start.py` starts the Claude Code session a person talks to. Run it in a checkout:

```sh
CATALOG/seat/start.py
```

The session runs on the login the terminal already uses (`CLAUDE_CONFIG_DIR`, or `~/.claude`). It acts as the bot through the [bot identity](bot-identity.md). It has the merged DIRECTION.md of `cbusillo/direction` and of the checkout's repository, every skill of this catalog and every blocker. It loads the repository's own files and nothing of the person's own setup.

**The first time**, add `--app-env FILE`, the App settings file that [bot identity](bot-identity.md#setting-up-a-session) describes. Nothing else is asked. The bot's folder is made in `~/.agent-seat`, or in the folder `AGENT_SEAT_ROOT` names. When a file in `seat` is newer than that folder's settings, or the settings point to another checkout of this catalog, the next start sets the bot up again by itself. A session that is running then may find its `gh` missing for a moment.

**Resume** with `CATALOG/seat/start.py --resume`, which shows Claude Code's list, `--resume SESSION`, or `--continue` for the checkout's latest, which may be one still open in another window. A resume is checked like a start and gets the same settings and today's DIRECTION.md files. When a session ends, Claude Code prints `claude --resume SESSION`. That is the old way: it brings back the person's own setup, without the bot or the directions. The command prints the right line below it.

**The old way** needs nothing undone. The command changes neither the checkout nor the login's settings. As always, Claude Code keeps the session's transcript and its own state in the login's folder.

## The check

It takes a few seconds and no model call. Claude Code answers three control requests, started with the same flags but without a terminal. A failed check starts nothing, names the cause and says how to work the old way. It stops when:

- `gh` answers as anyone but the bot, or not at all;
- either DIRECTION.md cannot be read as the bot. A repository without one is not a failure, and the start says so. The bot's App needs read access to `cbusillo/direction`;
- a blocker does not run on a harmless command, since a hook that cannot start blocks nothing;
- Claude Code would load an MCP server, a skill or an instruction file from outside this catalog and the checkout, or the person's own settings, which is where their hooks and plugins are;
- Claude Code did not load one of the catalog's skills, or dropped the blockers. Without a terminal it ignores a settings value it cannot read and says nothing.

## How it is put together

- **One rule, one place.** What a clean start leaves out, what it keeps from the login and how it reads the directions are the [launch](../skills/launch/SKILL.md) skill's, imported from its script. That skill is installed as a copy and must run alone, so the shared code lives there, and `seat`, which runs only from this checkout, reads it.
- **Skills** load as a plugin for that session only, so their names start with `agent-catalog:`. The plugin links to this checkout's `skills`, so nothing is installed and nothing goes stale. `--add-dir` loads them too, but in a terminal Claude Code then asks at every start whether to trust the folder, with "No, start without it" chosen.
- **The directions** are appended to the system prompt with `--system-prompt-snapshot off`. With Claude Code's default, a resumed conversation keeps the prompt recorded at its first request until its next summary, so a session begun the old way would have no direction.
- **The person's browser** is off with `--no-chrome`. In a terminal, Claude Code otherwise offers the Chrome the person is signed in to, and a check without a terminal does not show it.
- **Files.** Each start writes its settings, the direction text and the link into a folder in `~/.agent-seat/starts`, named after their content, so the same start twice makes one folder. No later start reads them.

Checked on Claude Code 2.1.358 on December 27, 2026, with the real App: a start, the bot's `gh`, a blocker, both directions after a real `/compact`, and a resume. Ctrl-Z was checked with a stand-in for the bot.

## Known limits

- **Claude Code's own servers** still load in a terminal: `claude-artifacts`, `easel` and `computer-use`, which is off until the person turns it on. The check cannot see them.
- **A repository's skill** with the same name as one of the catalog's loads beside it.
- **Claude Code only.** Codex is a later step.
