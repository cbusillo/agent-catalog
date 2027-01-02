# The stranger: why is this still open?

`skills/supervise/scripts/stranger.py` asks an agent that does not know a product why each of its open issues and pull requests that nobody touched for a day is still open. A seat gets tunnel vision and misses what is done, no longer true or waits for something that has happened. Chris decided on it on December 31, 2026 (Q1817 and Q1830, cbusillo/agent-catalog#258). [One timer](daily-timer.md) starts it every morning. It can also be started by hand.

| Call | What it does |
| --- | --- |
| `round PRODUCT` | Asks about every untouched open item and saves the answers. It exits 1 when any part failed. A day whose round is whole is not asked again; one with a problem is. |
| `read [PRODUCT]` | What still waits for the seat's answer, the longest first. Without a name, the product of the checkout you are in. It says `LATE` when no round was saved for a day. |
| `silence PRODUCT` | Asks Chris once about a seat that left something unanswered for three days, or takes that question back. Only agent-catalog's seat may. |

`look.py` counts in one line what waits, and says when the newest round failed or is late. `PRODUCTS` in the script lists what can be asked about, with one word for who reads it. What runs each day is the timer's list.

## What it asks and keeps

- **Nothing keeps a list of answers.** What the seat does on GitHub is its answer: an item it closed, edited or commented on since the round no longer waits. Being mentioned elsewhere is not a touch.
- **Waiting since.** The first saved round that asked about the item as it stands now. So a touched item starts anew.
- **A failed round hides nothing.** What an earlier round asked still waits until the seat answers it or a later round answers "keep".
- **The result** is `~/.local/state/agent-catalog/stranger-rounds/PRODUCT/DAY.json`, on the internal disk, because [macOS lets no launchd job write to another](daily-timer.md#what-it-runs): `asked`, `items` with verdict, reason, evidence and `waiting_since`, and `problems`. An item that could not be read, a reader that failed or hit its limit, and an answer not in the form asked for are each a problem by name, never an empty list.
- **Never proposed for closing:** what anyone but the owner, his bot or Renovate filed, what has the label `client-request`, and what has a GitHub milestone. GitHub shows those. It does not show a client's request that the bot filed without the label, a security finding or live breakage. For these the script relies on the reader, whose word can only add protection. A "close" for a protected item becomes "ask".
- **"Ask" waits for the seat too.** In the measurement most closings the reader missed were an "ask" with the right question.

## Waits for Chris, and nobody asked him

A seat writes "ask Chris" on an issue and forgets to ask. So each round also looks, without a model, for an untouched open item whose text or newest comment says that it waits for him. `read` then asks Launchplane, with the seat's own login, for the open questions of every seat. An item stays on the list when none of them names it and it names none of them. To answer, ask him and link the item in the question's `checked`, or correct the item's text. When Launchplane does not answer, `read` says that it does not know.

What counts as saying so is narrow: "waits for Chris to ..." or "for Chris's answer", "Chris's to decide", or a next action such as "ask Chris", "bring it to Chris for ..." and "until Chris". "The Director" counts like "Chris". Quotes, code and hidden comments do not. Any sentence that names him would not do: on December 31, 2026, such a search found 31 of launchplane-next's 66 open items, mostly descriptions of what Launchplane does. The narrow wording found five, all right, and four of them had been untouched for a day. The wording was settled on those items. On two other products it then found two more: one right, and one where an agent has a step to do first.

## Three days without an answer

`silence` looks at what has waited for three days and files one question to Chris about the seat (Q1830). It uses agent-catalog's login, so Launchplane shows agent-catalog's seat as the one who asks, and that seat acts on his answer. The product's own seat is refused.

- **Never twice.** Nothing is stored. Launchplane has the last such question and its day, which tells what it was about. While any of that still waits, no other is filed, also when he answered it or it was withdrawn.
- **Taken back** at the next daily run after the seat answered everything it was about. If he wrote on it meanwhile, it stays for agent-catalog's seat to reply.
- **When Launchplane does not answer,** the product's `read` and `look.py` show that as a problem until a later run succeeds.

## What the reader gets

Each group of five items gets its own fresh reader in a temporary folder: the whole threads, the titles and states of what they name and what names them, the public comments they cite, the titles of all open items, what merged in the last 45 days, and main's files. `DIRECTION.md`, `AGENTS.md`, `CLAUDE.md` and `GEMINI.md` are left out, since the stranger must not know the product. `files.txt` names every file.

| Reader | For | What holds it |
| --- | --- | --- |
| `google` | What is public | Its settings deny writing, commands, MCP and web fetches. Without commands it cannot list a folder, and 5 of the first 15 readers gave up over that before `files.txt`. |
| `codex` | A product with a private repository, whose seat is on Claude Code (Q2021) | The launcher's [`--only-reads`](launch.md#a-session-that-only-reads): it reads that folder, writes nowhere and has no network, no `gh` and no login. |

The reader is another provider than the product's seat. When a seat changes sides, change its word. `claude` is not a reader yet: no seat needs it, and `--only-reads` holds only for Codex.

- **Private text, with Google.** At each round GitHub says which repositories are public. A private product is not asked about, and what a public thread names in a private repository appears as "private, not shown". What GitHub does not say is public counts as private.
- **Private text, with a reader of ours.** It also gets the product's own repository, and the comments in `cbusillo/direction` that a thread cites. Every other private repository stays "private, not shown", so no product's text reaches another's round.
- **Nothing stays.** A session of ours is closed through the launcher, and its folder in `~/.local/state/agent-catalog/stranger-readers` is deleted. One that could not be closed keeps its folder, and the round names it.
- **Secrets.** `gitleaks` scans the threads, the list of open titles and the files before the reader gets them. A finding leaves out the thread, title list or file that contains it. The round names thread and title list findings without quoting them. Without `gitleaks` nothing is sent.
- **The login's own instructions.** A reader of ours gets none. `agy` has no option to skip the person's `GEMINI.md` or the list of their skills. Asked on December 31, 2026, it knew one line about Launchplane from that list and no milestone.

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
