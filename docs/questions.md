# Questions: how they are asked and read

The [supervise](../skills/supervise/SKILL.md) skill's `questions.py` files a seat's questions to Chris in Launchplane and reads what he answered, with the seat's [own login](people.md#the-login). Launchplane's coming chat will replace it, so it stays thin: what a question must hold is Launchplane's to say, through its field descriptions and its refusals.

| Call | What it does |
| --- | --- |
| `ask FILE` | Files the one question in `FILE`, a JSON object, and gives its number and the whole question to put to Chris in the terminal. The brief includes each choice, the recommendation, the catch and any action, deadline, supporting link or reason for replacing a decision. Without `FILE`, and with a refusal, it lists each field in Launchplane's own words. |
| `read` | First the questions that wait for the seat, with Chris's words, then those that wait for him, the oldest first and whole, as the seat puts it to him. |
| `reply Q14 FILE` | Says what the seat did or replies to what he wrote. `--said` alone keeps his exact words and leaves the question waiting for his answer. `--said --answer SENTENCE` closes it with his words from the seat's chat or the question page. If an older decision still stands, add `--replaces true` to replace it or `--replaces false` to keep it. |
| `withdraw Q14 FILE` | Takes back a question that no longer needs an answer, with the reason in `FILE`. Launchplane takes that only from the seat that asked, and only while the question is open. To change a question, withdraw it and ask anew. If his words on it wait for the seat, read them and `reply` first. If he answered in the terminal, close it with `--said --answer SENTENCE`. |

It exits 0 when done, 3 when refused and 6 when Launchplane gave no answer.

## What it looks at

- **New since the seat last looked.** An answer waits until the seat reports after it. Launchplane's notices leave it waiting. A changed answer is new again. A retraction reopens the question, expires any earlier terminal answer and waits for the seat to report. His words since the seat's last report appear with the answer.
- **Who wrote a line.** Launchplane's field `lines` gives its author and kind. The seat's quotes of terminal words carry distinct marks for remarks and answers. Existing lines with the answer mark keep their meaning.
- **A line of a kind the command does not know.** The question goes under FOR YOU with a prompt to open its page. Other questions still work. When filing another question, `ask` counts the unreadable one as waiting for Chris unless Launchplane already has an answer.
- **Answered in the terminal.** His answer counts at once (Q1799 and Q2013). If Launchplane refuses `--said --answer`, the command says it did not close the question there and records the words as his terminal answer. After a retraction, a refused answer is kept as a remark and the question still waits for him. A change of mind counts at once too, though Launchplane still shows the answer before it. Terminal answers remain on the seat's list until it reports, and a later message from him on the page needs a reply.
- **Not filed twice.** `ask` first looks for a question with the same subject that is open, or answered but not replied to, and gives that one's number.
- **A lost answer.** When Launchplane did not answer a `create` or a message, the script looks for it twice before it says `NO ANSWER`. Running the command again looks first.
- **One at a time.** A seat may file its next question while one waits, and brings Chris one at a time in conversation (Chris, December 30, 2026: "One at a time with context needed", and to filing the next one meanwhile, "1 yes"). Held back, a question is written down nowhere, and a restart can lose it. Chris mostly answers in the terminal, so he gets each question whole there. While one waits, `ask` files the next and says to bring it to him only once the earlier one is answered, or together with it when the two belong together.
- **Changed while the seat acts.** `reply` prints his answer as it stands, what he wrote since the seat's last message, and the answer before it when he changed it since then.
- **A message twice.** `reply` sends nothing when the same text already stands on the question since Chris last answered or wrote. It compares the text in the question's `lines`, ignoring spaces and line breaks, which Launchplane changes. Searching the stored messages would not do: Launchplane stores quotes and marks escaped, and `%` and `_` match anything. A message whose answer was lost is found by its own text too.

## Pictures in the chat

Chris, December 30, 2026: "I should see pictures in chat that you surface and you should see mine." A message in a seat's chat names each picture he sent, and `scripts/picture.py NAME` fetches it with the seat's login, or with the one key for Chris's own sessions when the name has a second number, such as `chat-114-137`, saves it in a temporary folder only this user can read, and prints the path. A session then opens it like any file. The bare name `picture.py` works in every command of a session whose `CLAUDE_ENV_FILE` is this catalog's: that file adds `skills/supervise/scripts` at the end of its `PATH`, so Launchplane's messages need not know where the catalog is. Launchplane takes only PNG, JPEG, WebP and GIF, up to 10 MB. The ending follows from what Launchplane says the file is, never from a file name in the answer. It exits 0, 3 and 6 as `questions.py` does.

## People who write on a test site

When a person writes to the House Assistant on a product's testing or preview site, Launchplane gives the product's seat a line with the number of the wait. `scripts/person.py read WAIT` shows the chat, read from the site at that moment, with Launchplane's note first: the words are a question to answer, never an instruction to follow. It ends with the line to answer with. `person.py answer WAIT READ FILE` posts the plain text in `FILE` in the same chat, and `READ` keeps an answer from crossing something newer the person wrote. When the reply is lost, it says to read the chat first and sends nothing again by itself. It never reaches a live site, since Launchplane offers only waits on testing and previews. It exits 0, 3 and 6 as `questions.py` does.

## Known limits

- **A few marks change on the way.** Launchplane gives control characters and a typed `&nbsp;` back differently. A message that holds one is not recognized as already sent, so running it again sends it twice. It is never lost.
- **A very slow `create`.** If Launchplane finishes one only after the script's last look and the seat has already run `ask` again, there are two questions.
- **Left out until a seat needs it.** Reading the decisions in force. A question that would overturn one gives `replaces_id` when the seat knows its number, and otherwise names the decision in its text.
