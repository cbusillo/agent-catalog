---
name: people
description: Find out who a named person is from Launchplane, by name, nickname, GitHub name or email. Use before you write to, assign, credit or ask about a named person, and when Chris names someone you do not know. Not for every name in a text.
---

Run the `scripts/who.py` in the folder this SKILL.md was loaded from, not the `local-path` its metadata may name, once for each person:

```sh
uv run --script --quiet SKILL_FOLDER/scripts/who.py "NAME"
```

`NAME` is one name, nickname, GitHub name or email. `@name` asks for a GitHub name only. The first words and the exit code say which answer it is:

| Answer | Exit | What to do |
| --- | --- | --- |
| `ONE PERSON` | 0 | Use it. A fact marked `not in Launchplane` is unknown: do not fill it in. |
| `NEAR MATCH` | 3 | Only part of a name or a misspelling fits. Confirm who is meant before you write to them or act. |
| `SEVERAL` | 4 | Never pick one. Ask again with a full name, GitHub name or email once you know who is meant. |
| `NOBODY` | 5 | Launchplane looked, and nobody fits. Say so. |
| `NO ANSWER` | 6 | Launchplane was not asked or did not answer. This says nothing about the person. Say why, and go on with what does not need them. |

Any other exit code is `NO ANSWER` too.

**Near match or several.** First see whether the work already says who is meant, such as the issue, its thread or Chris's own words. Ask Chris only when it does not.

**No other source.** Do not take the answer from memory, a guess, a file or GitHub's user search, and do not look for another way into Launchplane.

**Private.** The answer may stay in your session. Never copy it into a repository, a post or a log. In a post, use only the person's GitHub name or what to call them.

**The login.** Each seat has its own, so Launchplane can say who asked. A builder uses its seat's. When the script says there is no login, a seat asks Chris and a builder asks its seat. Never open, copy or change a key file, and never use another seat's. [How it is set up](../../docs/people.md).
