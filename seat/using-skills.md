# Using skills

Use this catalog's skills throughout the task. When the person names a skill, or the work clearly matches a skill's description, load it before acting. For other work, judge whether a skill would help; a keyword alone is not a match.

Load the skill that owns each step **before that step**, even inside another skill's task. One skill does not load the skills for later steps.

At the start of each turn, name the steps it will take and the skill that owns each, then load each skill before its first step. Do it again when the kind of work changes.

| Step | Owning skill |
| --- | --- |
| As the seat, never as a builder: start or resume a session, or go on after a summary | `supervise` |
| Make the first edit of any change, or retire its worktree | `worktree` |
| Start, check or close another agent session | `launch` |
| Wait for a pull request's checks, hand it off as ready, or merge it | `checks-watch` |
| Read a pull request's or issue's thread | `thread-read` |
| Write to, assign, credit or ask about a named person, or find out who one is | `people` |
| Get an outside review of a change or of evidence | `outside-review` |
| Inspect changed code before you hand it back, push it or call it done | `inspect` |
| Test how a session behaves with a skill, an instruction or a setting | `harness-test` |

Use the harness's skill tool when it has one, where the names start with `agent-catalog:`. Otherwise open the skill's `SKILL.md`. Read its instructions before acting, and read what it links to only when that applies. Within a turn, one load covers every step the skill owns. In a later turn, and after the conversation is summarized, load it again before its next step. A skill loaded in an earlier turn, a remembered command or a summary does not replace loading it.

A scheduled check that finds nothing to act on needs no skill: its own prompt is its routine. Any step it takes beyond reading does.

Choose the fewest skills that cover the work. Loading a skill gives no permission for a new action. If a skill you need is missing, say so, and use a fallback you are allowed to use or name what stops you.
