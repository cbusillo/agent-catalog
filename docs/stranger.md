# The stranger: why is this still open?

`skills/supervise/scripts/stranger.py` asks an agent that does not know a product why each of its open issues and pull requests that nobody touched for a day is still open. A seat gets tunnel vision and misses what is done, no longer true or waits for something that has happened. Chris decided on it on December 31, 2026 (Q1817 and Q1830, cbusillo/agent-catalog#258). So far a round is started by hand.

| Call | What it does |
| --- | --- |
| `round PRODUCT` | Asks about every untouched open item and saves the answers. It exits 1 when any part failed. A day whose round is whole is not asked again; one with a problem is. |
| `read [PRODUCT]` | What of the newest round still waits for the seat's answer, the longest first. Without a name, the product of the checkout you are in. |

`look.py` counts in one line what waits. `PRODUCTS` in the script is the list of what runs; nothing in it says when or how a round starts.

## What it asks and keeps

- **Nothing keeps a list of answers.** What the seat does on GitHub is its answer: an item it closed, edited or commented on since the round no longer waits. Being mentioned elsewhere is not a touch.
- **Waiting since.** The first saved round that asked about the item as it stands now. So a touched item starts anew.
- **The result** is `agent-catalog/stranger-rounds/PRODUCT/DAY.json` in `AGENT_EVIDENCE_ROOT`: `asked`, `items` with verdict, reason, evidence and `waiting_since`, and `problems`. An item that could not be read, a reader that failed or hit its limit, and an answer not in the form asked for are each a problem by name, never an empty list.
- **Never proposed for closing:** what anyone but the owner, his bot or Renovate filed, what has the label `client-request`, and what has a GitHub milestone. GitHub shows those. It does not show a client's request that the bot filed without the label, a security finding or live breakage. For these the script relies on the reader, whose word can only add protection. A "close" for a protected item becomes "ask".
- **"Ask" waits for the seat too.** In the measurement most closings the reader missed were an "ask" with the right question.

## What the reader gets

Each group of five items gets its own fresh reader in a temporary folder: the whole threads, the titles and states of what they name and what names them, the public comments they cite, the titles of all open items, what merged in the last 45 days, and main's files. `DIRECTION.md`, `AGENTS.md`, `CLAUDE.md` and `GEMINI.md` are left out, since the stranger must not know the product. It may only read: writing, commands, MCP and web fetches are denied. Without commands it cannot list a folder, and 5 of the first 15 readers gave up over that, so `files.txt` names every file.

- **Private text stays here.** The reader is an outside provider. At each round GitHub says which repositories are public. A private product is not asked about, and what a public thread names in a private repository appears as "private, not shown". What GitHub does not say is public counts as private.
- **Secrets.** `gitleaks` reads every thread and file first. A thread with a finding is left out and named as a problem, a file with one is left out. Without `gitleaks` nothing is sent.
- **The login's own instructions.** `agy` has no option to skip the person's `GEMINI.md` or the list of their skills. Asked on December 31, 2026, it knew one line about Launchplane from that list and no milestone.

## Why this provider, with the code

Twenty items of the first round on launchplane-next, made by hand, were asked again on December 31, 2026, as they stood when it began: ten to close, six false waits and four to keep. What counts as right is what its seat did with each (cbusillo/launchplane-next#1062), for two items corrected by what main and the thread show. Each way ran once, so a difference of one or two means nothing.

| Reader | Right | Closings found | False waits found | Wrong "close" |
| --- | --- | --- | --- | --- |
| Google, with main, five at a time | 14 | 6 | 4 | 0 |
| Google, with main, all at once | 15 | 7 | 4 | 0 |
| Google, threads only, five at a time | 11 | 4 | 3 | 0 |
| Google, threads only, all at once | 11 | 4 | 3 | 0 |
| Codex, with main, five at a time | 12 | 4 | 4 | 0 |
| Codex, with main, all at once | 14 | 5 | 5 | 0 |

Main's code makes the difference, the size of a group does not. Groups stay at five because a reader that fails then costs five answers, not all. Three of the four closings Google missed that way were an "ask". No reader proposed closing the two items that other items already covered. Grok was signed out and is not measured.

A whole round over 39 items took 11 minutes and 4% of Google's weekly limit.
