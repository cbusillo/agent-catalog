# Seat

`claude-catalog` and `codex-catalog` start the session a person talks to, in Claude Code or in Codex, in the current folder of any repository. Load them with one line in `.zshrc`, after everything else there, because a later `compinit` forgets the Tab completion:

```sh
source CATALOG/seat/catalog.zsh
```

```sh
claude-catalog                          # a new session, on the account Use next picks
codex-catalog --account work            # a new session, on the account named work
claude-catalog --resume                 # the tool's own list of sessions
codex-catalog --account work --resume ID
```

The session acts as the bot through the [bot identity](bot-identity.md). It is told that it is the seat and to load the [supervise](../skills/supervise/SKILL.md) skill at its start and after a summary, and has the merged DIRECTION.md of `cbusillo/direction` and of the checkout's repository, every skill of this catalog and every blocker. It is told which skill owns which step ([the text](../seat/using-skills.md)), which Claude Code repeats after a summary and points to with each prompt. Each seat is also shown [where its work stands](#where-its-work-stands) at each start, resume and summary. It loads the repository's own files and no instructions, skills, hooks or plugins of the person's own. The one add-on from outside is the client of [Launchplane's chat](#the-chat). Claude Code keeps how it looks: the login's status line, theme, screen, editing mode and time format, which put nothing before the model. It also keeps how the person works: `switchModelsOnFlag`, `crossSessionInbound`, `voice` and `voiceEnabled`, and from the login's `env` only `CLAUDE_CODE_DISABLE_ARTIFACT` and `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG`. The bot's own variables win over those two. Claude Code's idle compaction is off in a seat, whatever the login's settings say, because a seat loses detail with each summary. A Claude Code session starts with permissions bypassed, since the person uses it that way every time (Chris, December 27, 2026). Shift+Tab changes it for that session, and the login's own permission rules still apply.

**The account.** Without `--account`, Context Panel's Use next picks it from the launcher's [account file](launch.md#the-account), and the command says which and why before the session opens. The file is `~/.config/agent-catalog/accounts.json`, or the one `AGENT_ACCOUNTS` names. When Context Panel cannot answer, the command says so, lists the names and asks for one. It never guesses. An account's name is its profile folder's name up to any `@`, so `work@example.com` is `work`. `--account` takes it only whole, and does not ask Context Panel. A name that is unknown, or that two accounts of the tool share, stops the start and lists the names to use. The session does not get another login from the terminal: the command drops the same variables as the [launcher](launch.md#the-account). Once a session has started on an account Use next picked, Context Panel gets one receipt for it. If that fails, the command says so after the session.

**The first time**, add `--app-env FILE`, the App settings file that [bot identity](bot-identity.md#setting-up-the-folder) describes. Nothing else is asked. The bot's folder is made in `~/.agent-seat`, or in the folder `AGENT_SEAT_ROOT` names. When a file in `seat` is newer than that folder's settings, or the settings point to another checkout of this catalog, the next start sets the bot up again by itself. A session that is running then may find its `gh` missing for a moment.

**The first time with Codex**, it also asks for trust, because Codex runs a hook only after a person trusts its exact definition. The command says so and opens Codex for that alone, in a sandbox where commands can write nothing. Choose "Trust all and continue", then type `/quit`. The command checks again and starts the session. Without that trust it starts none. Codex keeps the answer for each login. At the next start or resume each login shows “Hooks need review” once. It lists three new commands, two for `SessionStart` (directions and `look.py`) and one for `UserPromptSubmit` (wake warnings). A fresh login also lists the three blockers. That one review covers every repository on that login. It asks again for a new or changed hook definition, including a changed command path when the catalog moves. Changing just the script contents, resuming and summarizing need no new hook trust. Codex also asks once for each repository whether to trust its folder.

**Its folders** are in one file, `~/.config/agent-catalog/settings.json`, beside the account file:

```json
{
  "worktrees": "/Users/example/agents/worktrees",
  "sessions": "/Users/example/agents/sessions",
  "evidence": "/Users/example/agents/evidence",
  "keep": "/Volumes/ExampleDisk/keep"
}
```

`worktrees` holds the worktrees and `sessions` the builders' records. `evidence` holds task evidence, in `REPOSITORY/TASK`, which `worktree.py add` [clears after 21 quiet days](worktree.md#old-evidence). `keep`, outside `evidence`, holds the few things that must outlast a task: what an open issue or a document relies on, or the only copy of something, each with a note saying why and until when. The start checks none of that; a seat and its builders are told it.

The file holds these four folders and nothing else: no key, no token, no rule for agents, and nothing a tool can look up. It is the only place a person sets them. Each start and resume reads it before anything is made or asked, and gives the session `AGENT_WORKTREE_ROOT`, `AGENT_SESSION_ROOT`, `AGENT_EVIDENCE_ROOT` and `AGENT_KEEP_ROOT`, which its builders inherit. The catalog's scripts read those variables and never the file. When the terminal already holds another value for one, the file wins and the start names both. It does not refuse, because a seat may be started from another seat's shell, which holds the values of that seat's start. A person's `.zshenv` cannot change them in the session's commands either.

The start stops, and shows a file to paste, when the file is missing or not JSON, when a key is missing or unknown, when a path is not absolute (`~` is not), and when a folder is not there. It makes none of the four, so a disk that is not mounted never gets a folder in its place. Make each once by hand.

**Its Launchplane login** is optional and separate: [a key file of its own](people.md). A seat starts without one. With one, a Claude Code seat also gets [the chat](#the-chat).

**Resume** with `--resume`, which shows the tool's own list, or `--resume ID`. In Claude Code any account can resume when the logins share one `projects` folder, as they do here, so Use next picks. Codex keeps the sessions of each login apart, so without `--account` the command lists the names and asks. A resume is checked like a start and gets the same settings and today's DIRECTION.md files immediately.

**The way back.** When a session ends, the command prints the line that resumes it: the command, the account and, when it is known, the session's ID. Claude Code reports the ID of the session that ended, also after a `/clear`, and keeps nothing of a session in which nothing was said. For Codex the seat asks its server as the terminal closes, and names the conversation only when it is the only one loaded. After a `/clear` or `/resume` several are, and Codex 0.180.0 does not say which was on screen, so the line has no ID and opens the list. The line above it is the tool's own, which is the old way: in Claude Code it brings back the person's own setup, without the bot or the directions, and in Codex it does not find the session.

**The old way** needs nothing undone. The command changes neither the checkout nor the login's settings. As always, Claude Code keeps the session's transcript and its own state in the login's folder. Codex keeps them in the seat's [Codex home](#how-it-is-put-together), so a session started here is not in the list of a plain `codex resume`, and an old one is not in this command's list.

## One word for each seat

```sh
seat                 # the seats
seat example         # open that seat in its folder, with its last conversation
seat example --new   # a fresh conversation that takes over from the last one
seat example --list  # choose from every conversation there, helpers' too
```

`--account NAME` names an account for once. Otherwise Context Panel's Use next picks it, as [above](#seat). The seats are in one file, `~/.config/agent-catalog/seats.toml`, with a block for each:

```toml
[example]
folder = "/Users/example/code/project"
tool = "claude"
catalog = "old"

[second]
folder = "/Users/example/code/second"
tool = "claude"
catalog = "new"
```

`tool` is `claude` or `codex`. `catalog` is `new` for a seat that starts through `claude-catalog` or `codex-catalog`, and `old` for one that starts on the person's own setup. The file holds nothing else, and no account (Chris, January 1, 2027). Anything else in it stops the start.

**The last conversation** is looked up each time and stored nowhere. Builders, trials and other sessions keep their transcripts in the same folder, so `seat` reads the two ends of each:

- One that a program started is never the seat's. Its `entrypoint` is not `cli`.
- One that begins with a prompt of 1,000 characters or more, and shows no sign of bypassed permissions, looks like a helper's. Only `--list` shows it, which lists up to 20, helpers last.
- The newest of the rest opens at once when it is the only one, or when it spans a day or more and no other was used within a day of it. Otherwise `seat` shows up to nine, with time and title, and asks.

It names the conversation it opens. On January 1, 2027 the seven seats then open were each the newest of their folder's 11 to 179 transcripts. Six would have opened at once. The seventh's folder had others used that day, so it would have asked. The slowest folder took a second.

**`--new` hands the seat over.** It finds the last conversation in the same way, asking when it is not sure, and stops while that one is open. Then it starts a fresh Claude Code session, on either catalog, whose first message says which seat it is, where the conversation before it is saved and how to look things up there. Chris carries nothing over. `--account` names only the account to run on: the last conversation is looked for on every account. With none there, the session starts empty and says so.

That first message is also how `seat` knows the new conversation. From then on, whatever began before it no longer counts as the seat's, even when it is used again, and only `--list` shows it. A later session of Chris's own in the folder still counts, under the rules above. Nothing about a handover is stored anywhere else.

There is no handoff note. On January 1, 2027, on three real handoffs with 26 facts each, a fresh session knew 46% of them from the note, 86% from the old conversation and 87% from both. Looking things up fills about 170,000 tokens. Telling it to read only what was said, and at most 200,000 characters, cut that to 67,000, but it then missed 8% instead of 5% and fully knew 78% instead of 84%, mostly losing open work. So the message sets no limit.

A new Codex seat also stops while the last one is open, but starts empty: Codex saves its conversations in another form, for which no instruction has been tested.

**An open conversation is not opened twice.** `claude agents --json` names the open sessions of each account. When it gives no clear answer, nothing opens. For Codex, `seat` looks at which transcripts a running Codex has open. Codex itself lists the conversations each account began, and one resumes there.

**A Claude Code seat on the old catalog** gets its chat from `~/.config/launchplane-next/agent/NAME-seat.chat.toml`, under [the same rule](#the-chat) for who started it. It also gets `AGENT_SEAT`, its folder, so that the commands it finds there, such as `person.py`, use its own Launchplane login. Opened by an agent, it says `spawned` and gets no chat file.

**Moving to Launchplane's own chat program.** The program behind the chat moves out of Discord Blue (Chris, January 1, 2027: "Yes, move it"). One seat goes first: `SEATS_ON_THE_NEW_CHAT` in `seat/seat.py` names it. It starts with the plugin `chat@launchplane`, which reads `LAUNCHPLANE_CHAT_CONFIG`, and without the old program's variable, so only one of the two connects. Where the new plugin is not installed and switched on, the seat starts with the old one and says so. `seat NAME --old-chat` goes back. Once every session has moved, the old program, the list and that option go.

## A session of his own

`claude` runs what it always did. `seat/catalog.zsh` adds two things to a session typed in a terminal window with [no sign of an agent](#the-chat): the account, and the label for Launchplane's chat. Pipes, `-p`, subcommands and agents' shells get neither. When the check cannot run, `claude` starts without them and says so. The commands for one account, such as `claude-work`, call the program directly and get neither.

**The account** is the one Context Panel's Use next picks (Chris, January 1, 2027), from the same [account file](launch.md#the-account) as a seat's, also with `--resume`, which finds the conversation because his accounts share one `projects` folder. One line says which and why. It never asks. Without an answer in 5 seconds, or without a pick, the session starts on the default account, and one line says why. When the terminal already sets `CLAUDE_CONFIG_DIR`, that account stays and nothing is picked. The account holds for that one process, which also gets none of the variables that would replace its login, such as `ANTHROPIC_API_KEY`. Context Panel is told of the start in the background. When that fails nothing says so, and Use next counts the start once it next reads that account.

On January 1, 2027, `claude` took 1.4 seconds to reach the program with the pick, nearly all of it Context Panel's, and 0.1 seconds for a subcommand. Ctrl-C during the pick starts nothing.

**The label** is `director`, with the chat file `~/.config/launchplane-next/agent/own-sessions.chat.toml`, when that file is there.

The label is set for that one process. `CLAUDE_ENV_FILE` takes it out again before each command in the session, as in a seat. Without that, an agent started there by hand would pass as Chris's. In a real session on Claude Code 2.1.358 a command saw the label without that file and not with it. Hooks still see it. When the terminal already sets `CLAUDE_ENV_FILE`, `claude` gets no label.

A new subcommand of Claude Code gets the account and the label until `seat/own.py` knows its name.

## Where its work stands

A seat forgets what it started: its conversation is summarized, it is restarted, or a new seat takes over. So both harnesses run the launch skill's [`look.py`](launch.md#look) from a `SessionStart` hook with no matcher, which fires at a start, a resume, a `/clear` and after a summary, and puts what it prints in front of the model. Nobody has to remember to run it, and there is no handoff note. The hook has 30 seconds and cannot fail a start: `look` always exits 0, and a hook that runs out of time is dropped. The seat's launcher gets `AGENT_SEAT`, the checkout the seat was started in, so a builder started from another folder is still this seat's.

Checked on Claude Code 2.1.358 on December 28, 2026, in a session started with a seat's own settings and two real builders: the hook took 1.0 second at the start, and the session then named both builders, their issue and their state without a tool call, and did so again after a real `/compact`, with what had changed in between.

Codex adds the printed text as developer context. The hook passes the whole answer because `look` already [limits its size](launch.md#look). Checked on Codex 0.180.0 with a stand-in for GitHub. A seat read three different remaining request counts at startup, after `/compact` and on resume without a tool call. On resume it also saw the question from a builder it had started. Codex asked for hook trust once.

## What a seat does

The [supervise](../skills/supervise/SKILL.md) skill is a seat's whole routine, from Chris's request to finished work, in at most 8,000 characters, so that it does not grow unnoticed. Over that, remove a whole rule that no longer earns its place, or raise the limit and say why; never trim a working rule to fit. Length is not what decides whether it is read whole after a summary: on December 29, 2026 the 11,215 characters of the launch skill came through whole in both harnesses. It gives no rule of its own where a DIRECTION file, the repository's `AGENTS.md` or another skill has one. The seat's first line tells it to load the skill, and the table of steps says so again after a summary; a builder gets the table too, where the row says it is never for a builder.

**The half-hour check** uses the prompt in the skill. Claude Code schedules it in the session. In Codex the seat launcher keeps time while the terminal runs. The check appears as a prompt in the conversation. When nothing needs attention, it costs one short turn every half hour, 16 turns in eight idle hours. Closing the terminal ends the checks.

**A repository's own recurring jobs** are listed in its `AGENTS.md`, which every session loads, so a new seat knows them without a note. The half-hour check starts one that is due, in both harnesses, so none needs a timer of its own. This repository's are the nightly and weekly reads in [`seat/jobs`](../seat/jobs).

**When a builder needs the seat**, Claude Code wakes at the end of [`launch.py wait`](launch.md#tell-and-wait). The Codex launcher uses the same checks every 15 seconds. It names builders that ended, asked a question, hit a limit or became unreadable, once per change. The startup `look` covers builders already waiting. While it watches, `launch.py wait` in that seat [ends at once](launch.md#tell-and-wait) instead of holding the turn open. Local polls cost no model calls. For both kinds of wake, the launcher picks the conversation most recently created or used, ignoring its own wake turns. It waits for that conversation to have no running turn and an empty queue. It uses the server's `thread/queue/add` with a message ID so it can check the result in `thread/turns/list`. A draft stays in the input box.

**If a wake fails**, the delay between attempts doubles up to five minutes. The launcher never repeats a submission just because its answer was lost. A confirmed failed wake gets one retry. Interrupting a wake counts as seeing it and triggers no warning or retry. When the conversation a wake went to is no longer loaded, the launcher reads there whether it arrived and moves on. It never sends that wake again, and warns if it cannot confirm it. A login limit pauses automatic turns until the person gets through again. The next prompt brings the seat any warning, and the launcher reports the last problem once after the terminal closes.

After `/resume` to an older loaded conversation, a wake can go to the conversation just left until you type in the resumed one, since Codex 0.180.0 does not say which is on screen.

**Why a private server.** A [background hook](https://developers.openai.com/codex/hooks) waits for the next turn to deliver its result. Sleep keeps a turn open. A shared background server keeps the environment it first got. The launcher starts a [Codex app server](https://developers.openai.com/codex/app-server) listening only on a Unix socket in a private directory. The checkout and session and worktree roots belong to that server's environment. In the shared settings a second seat on the same login replaced the first seat's checkout on `/clear`. The terminal connects with `--remote`. The OpenAI client uses `websocat` because `codex app-server proxy --sock` passes bytes without the WebSocket framing the socket requires. Each Codex process has a parent that stops it and its descendants if the launcher dies. Builders run on their own independent tmux servers.

## The chat

A Claude Code seat with a [Launchplane login](people.md) can talk with Chris in Launchplane, through the client from Discord Blue, `discord-blue-claude-channel`. What is typed in the terminal and each finished answer appear in the seat's chat there, and what Chris writes there wakes the session. It is the one add-on from outside that Chris allowed (December 31, 2026). There is no setting: the login is the switch, and Launchplane has its own for each seat.

- **What the start adds:** the plugin `dui@discord-blue`, as the person's own sessions have it, with `--channels plugin:dui@discord-blue`. The Mac's managed settings approve that plugin as a channel, so Claude Code shows no warning and asks for no Enter. The start changes no plugin, marketplace or managed setting.
- **Only that plugin.** `--strict-mcp-config` drops a plugin's server too, so a seat with the chat starts without it. Its settings allow one server command, the client's, and turn the login's claude.ai connectors off. They also count the repository's own `.mcp.json` servers as approved, because Claude Code otherwise asks about each at the start, and the allowed command then drops them. The check accepts the server only by its name, command and origin, and the plugin only while its files start that client and its hooks call nothing else. With another plugin turned on, also one of the same marketplace, the seat starts without the chat.
- **Its settings** are written for each start from the seat's address and the path of its key file, in a private folder that is gone when the session ends. The key is not copied. The client is always told which file to read, because without one it falls back to a file that posts to Discord. The same settings file that turns the plugin on names it, in `DISCORD_BLUE_CHANNEL_CONFIG`, so neither goes anywhere without the other. The file appears only after the check, so the client the check starts connects nowhere.
- **Its hooks** all come along, also those for commands and dialogs. The two around a command cost at most 0.04 seconds, the command included. Each may hold the session for 3 seconds at most. Only the one for dialogs may wait a day for an answer, and it holds nothing back: a question or permission dialog still opens in the terminal and is answered there, also while Launchplane is down or the client hangs. In a trial, the client declines one nobody answers within two minutes.
- **When it cannot connect**, one line says why, and the seat works. With a refused key, a client or plugin that is missing, broken or changed, or a Mac that does not approve the channel, it starts without the client. When Launchplane does not answer, the client stays and connects by itself later.
- **One session at a time.** While another session of this seat holds the conversation, the start still says that the chat takes the key, because Launchplane learns only later which session calls. The new one connects when that one ends, or up to two minutes after it crashed. What is typed meanwhile is sent then.
- **When an update removes the channel option**, a preview, the check fails with it, and the seat starts without the chat and says so.

**Only Chris's own words count as his.** The client tells Launchplane who started the session, and what is typed in one Chris started can answer his questions. So the start says `director` only when it runs in a terminal window, with nothing but a shell between the window's `login` and itself, and no variable of an agent's session is set. Anything else, tmux and `ssh` included, gets no client. An agent that tries a seat adds `--trial`: that session says `spawned`, which the live Launchplane refuses and a test copy takes without counting what is typed. The label is in the environment of the session, because the plugin passes the client nothing else. The file Claude Code reads before each command takes it and the settings file's name out again, so no command inherits them: not in Bash, with `!`, in a subagent or in Monitor. The hooks still see it, and those of this catalog start no session. A builder never gets the client.

What still gets past this: an agent that types into a window Chris opened, or has a terminal app open a new one.

Checked on Claude Code 2.1.358 on December 31, 2026, with `--trial` on a low-cost model. On a test copy of Launchplane the client connected by itself after the copy's restart. With a stand-in server a message woke the session, and lines typed while it was down arrived later. The time from a prompt to the model's request was 0.02 to 0.07 seconds, with and without the client. One that does not start costs 10 seconds at the start. One that has ended costs nothing. One that hangs costs 3 seconds at a prompt, 3 before and 3 after each command, and 3 at the end of a turn.

**Codex** has no chat yet. Its seat would need its own client in the private server, an exception in its check, which refuses every MCP server, and the same rule for who started it.

## The check

A folder that is not in a checkout, or whose repository has no `origin`, is named before anything else. The rest takes a few seconds and no model call. Claude Code answers three control requests, started with the same flags but without a terminal. The private server the Codex terminal will use reports its environment settings, hooks, skills, MCP servers and instruction files. The launcher compares the directions hook's output with the full text. A failed check starts nothing, names the cause and says how to work the old way. It stops when:

- `gh` answers as anyone but the bot, or not at all;
- either DIRECTION.md cannot be read as the bot. A repository without one is not a failure, and the start says so. The bot's App needs read access to `cbusillo/direction`;
- a blocker does not run on a harmless command, since a hook uv cannot start refuses every command, and one whose program is missing blocks nothing;
- the harness would load an MCP server other than [the chat's client](#the-chat), a skill or an instruction file from outside this catalog and the checkout, a hook of the person's in Codex, or the person's own settings in Claude Code, which is where their hooks and plugins are;
- the harness did not load one of the catalog's skills, or dropped the blockers. Without a terminal Claude Code ignores a settings value it cannot read and says nothing;
- the bot environment or either startup hook is missing, the directions are incomplete, or a hook is still not trusted or is turned off in `/hooks`.

## How it is put together

- **One rule, one place.** The bot, the directions, the list of blockers, the check that they run and the messages are the same code for both harnesses. What a clean start leaves out, which limits it keeps from the login, how it reads the directions, and what a seat and [a builder](launch.md#the-equipment) both get (the skills, the skill reminder, the blockers and where the bot's settings are) are the [launch](../skills/launch/SKILL.md) skill's, imported from its script. The look and the person's way of working are added here, since a worker has no one looking. That skill is installed as a copy and must run alone, so the shared code lives there, and `seat`, which runs only from this checkout, reads it.
- **The shell part**, `seat/catalog.zsh`, holds the commands and their Tab completion. It finds the scripts beside itself and asks them for the names, so it sets nothing.
- **The ID that ended** comes from a `SessionEnd` hook beside the blockers, which writes what Claude Code tells it into a temporary file of that start. An ID chosen at the start would be the wrong one after a `/clear`.
- **Skills in Claude Code** load as a plugin for that session only, so their names start with `agent-catalog:`. The plugin links to this checkout's `skills`, so nothing is installed and nothing goes stale. `--add-dir` loads them too, but in a terminal Claude Code then asks at every start whether to trust the folder, with "No, start without it" chosen.
- **The directions in Claude Code** are appended to the system prompt with `--system-prompt-snapshot off`. With Claude Code's default, a resumed conversation keeps the prompt recorded at its first request until its next summary, so a session begun the old way would have no direction.
- **The skill reminder** is in the instructions of both harnesses. It tells a scheduled check that finds nothing to act on to load no skill, since a quiet check would otherwise reload one each time. Claude Code also gets it from a `SessionStart` hook after a summary, and one line from a `UserPromptSubmit` hook with each prompt. The one line is Claude Code's alone because that is where the old catalog's was: real sessions there loaded the GitHub skill before acting 31% of the time before that reminder and 86% in the two weeks after, with the counting corrected in between (cbusillo/codex-skills#848), although short test sessions had always passed. Trim it only on evidence from real sessions.
- **The person's browser** is off with `--no-chrome`. In a terminal, Claude Code otherwise offers the Chrome the person is signed in to, and a check without a terminal does not show it.
- **Files for Claude Code.** Each start writes its settings, the direction text and the link into a folder in `~/.agent-seat/starts`, named after their content, so the same start twice makes one folder. No later start reads them.
- **The Codex home.** Nothing turns off the `AGENTS.md` in a Codex home, so the seat has one of its own for each login, in `~/.agent-seat/codex`. It lives as long as the login's folder keeps its place. It holds a link to the login's `auth.json`, a link to this checkout's `skills`, the sessions of every repository started here on that login, and the trust the person gave. Deleting it loses those sessions and that trust.
- **The Codex settings** are written into that home at each start by Codex's own app server, asked through OpenAI's `openai-codex` client. It replaces only the values this command sets, so the person's trust and what they set there stay. The client's package also asks for a Codex of its own, a download of about 160 MB. The script's metadata leaves that out, because the client is told to run the installed one. The first start then puts about 24 MB in uv's cache. A model picked with `/model` lasts until the next start.
- **The directions in Codex** come from a second `SessionStart` command with no matcher. Both commands use `additionalContextLimit: 0` so Codex passes the full output. Each server gets its own private file through `AGENT_SEAT_DIRECTIONS`. Only the path is in the environment. The hook command stays the same across repositories and starts. The remote server cannot use a repository profile, and instructions passed to `thread/start` disappear on `/clear`. Codex saves trust in its home. The launcher moves any answers from that repository's old profile into the home once and removes the obsolete file.
- **Updates** stay off because Codex's installer would put the new version in the seat's home. Update Codex the old way.

Checked on Codex 0.180.0 with a stand-in for the bot. Without tools the model named fresh markers on the first, middle and last lines of 25,329 characters at startup, on `/clear`, after a real `/compact` and on resume. In a terminal a seat started a builder and received its question and a timed check after its turn ended. The trial used a five-second poll and a 70-second check interval. Typing still worked. The shell found the bot’s `gh` and Git author, and a live blocker refused `gh pr checks --watch`. The terminal, server and a running `sleep 300` ended after `/quit`, a closed terminal window and a killed launcher. A builder kept running after `/quit` and finished on its own.

Checked on Claude Code 2.1.358 on December 27, 2026, with stand-ins for the bot and Context Panel: Tab completion of an account, a start on Use next's account, the way back after a `/clear` and after a session in which nothing was said, and a resume on the printed line.

Checked the same day with the real App: a start, the bot's `gh`, a blocker, both directions after a real `/compact`, and a resume. Ctrl-Z was checked with a stand-in for the bot.

Checked on Codex 0.180.0 on December 27, 2026, with a stand-in for the bot: trust refused and given, a start, the bot's name and `gh`, a blocker, both directions after a real `/compact`, a resume without another question, changed directions after its `/compact`, and a blocker turned off in a session, which the next start caught.

## Known limits

- **Claude Code's own servers** still load in a terminal: `claude-artifacts`, `easel` and `computer-use`, which is off until the person turns it on. The check cannot see them.
- **A repository's skill** with the same name as one of the catalog's loads beside it.
- **Any MCP server stops a Codex start**, a repository's own in `.codex/config.toml` too. No checkout here had one on December 27, 2026.
- **`sandbox_workspace_write`** and the other [limits the launcher cannot pass on](launch.md#the-worker) in a login's Codex settings stop a start.
