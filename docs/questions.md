# Questions: how they are asked and read

The [supervise](../skills/supervise/SKILL.md) skill's `questions.py` files a seat's questions to Chris in Launchplane and reads what he answered, with the seat's [own login](people.md#the-login). Launchplane's coming chat will replace it, so it stays thin: what a question must hold is Launchplane's to say, through its field descriptions and its refusals. The script adds only what `step` is, while Launchplane does not describe it.

| Call | What it does |
| --- | --- |
| `ask FILE [--with Q14]` | Files the one question in `FILE`, a JSON object, and gives its number and the line to tell Chris in the terminal. Without `FILE`, and with a refusal, it lists each field in Launchplane's own words. |
| `read` | First the questions that wait for the seat, with Chris's words, then those that wait for him. |
| `reply Q14 FILE` | Says on the question what the seat did, or answers what he wrote. With `--said`, the text is what he said in the terminal, kept word for word and marked so. It decides nothing: he still presses his answer. |

It exits 0 when done, 3 when refused and 6 when Launchplane gave no answer.

## What it looks at

- **New since the seat last looked.** Nothing is stored. An answer counts as new until the seat has replied after it, which Launchplane's order of messages shows. So an answer survives a restart, a summary or a lost session, and only acting on it and saying so takes it off the list. A changed answer is new again. What he wrote since the seat's last message is shown with it.
- **Not filed twice.** `ask` first looks for a question with the same subject that is open, or answered but not replied to, and gives that one's number.
- **A lost answer.** When Launchplane did not answer a `create` or a message, the script looks for it twice before it says `NO ANSWER`. Running the command again looks first.
- **One at a time.** While one of the seat's questions waits for Chris, `ask` refuses another unless `--with` says that they belong together (Chris, December 30, 2026: "One at a time with context needed"). In trials on low-cost models, the text alone did not keep Claude from filing two at once.
- **Changed while the seat acts.** `reply` prints his answer as it stands, what he wrote since the seat's last message, and the answer before it when he changed it since then.
- **A message twice.** While the last message is already the seat's, `reply` sends nothing without `--again`.

## Known limits

- **An answer from a reading.** When Chris confirms a seat's reading of his words, Launchplane adds a line after it. A message the seat sent between the two is taken for its reply to the answer. Nothing in this catalog makes a reading.
- **A very slow `create`.** If Launchplane finishes one only after the script's last look and the seat has already run `ask` again, there are two questions.
- **Left out until a seat needs it.** Withdrawing a question, and reading the decisions in force. A question that would overturn one gives `replaces_id` when the seat knows its number, and otherwise names the decision in its text.
