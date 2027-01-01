# The daily timer

`seat/timer.py` puts one launchd agent of the user on the Mac. Every morning at 9:00 on the Mac's own clock it runs what this catalog lists for the day. No session has to be open. Chris decided on it on December 31, 2026 (Q1830, cbusillo/agent-catalog#258), because a restart lost the rounds that a seat's session started.

| Call | What it does |
| --- | --- |
| `seat/timer.py install` | Installs it, or replaces one with other settings. When nothing differs, it changes nothing. It starts a run at once, which does nothing before 9:00 or when the day's work is done. |
| `seat/timer.py show` | Whether it is installed, when it starts, how the last run ended and the end of its log. |
| `seat/timer.py remove` | Stops and removes it, with a run that is going on. The log stays. |

Install it from the checkout on main in the home folder. `--label NAME --at HH:MM` tries another one beside it.

## When it starts

- **Why 9:00:** the run may file a question to Chris, and a filed question rings on his devices.
- **Asleep at 9:00:** launchd starts it when the Mac wakes.
- **Off at 9:00:** it starts at the next login. launchd does not catch up by itself after a start, so the agent also runs whenever it is loaded. Before 9:00 such a run does nothing.
- **Twice on one day:** each job looks for itself whether its work is done. The stranger's round asks nobody twice.

## What it runs

- **The list** is `seat/daily.json`: each entry is a script of this catalog and its arguments. `seat/daily.py` runs them in order, and one that fails keeps no later one from running. Starting and listing are apart, because later Launchplane keeps the list (Q1830).
- **Main, whatever the checkout looks like.** Each run fetches main, unpacks it into a temporary folder and runs the list and the scripts from there. A checkout that is behind, changed or in the middle of a merge makes no difference and is not touched. When GitHub does not answer after four tries in about five minutes, it uses main as last fetched. Only `as-bot`, what it loads and `daily.py` come from the checkout itself. If one of those is broken there, nothing runs, and the round is late.
- **The bot and the tools.** It starts through [`as-bot`](bot-identity.md#a-command-outside-a-session), which finds `uv`, Python 3.15, `gh`, `agy` and `gitleaks` anew each time. The agent's file names no Python and no versioned path, so an update cannot take it away.
- **The login.** Each job gets this checkout as `AGENT_SEAT`, so Launchplane sees agent-catalog's seat.
- **Only the internal disk.** macOS refuses a launchd job every file on another disk. Checked on December 31, 2026: `ls` and a write in `AGENT_EVIDENCE_ROOT` were each "Operation not permitted". So a job keeps what it makes in the home folder, and `install` refuses a checkout on another disk. The folders in the seat's settings file are of no use to it.

## When it fails

The product's seat sees it in `look.py` and `stranger.py read`: a round with a problem by name, and `LATE` when none was saved for 25 hours, a day and the time a round takes. `timer.py show` then says why. A product without any saved round is not late, because most products have none yet.
