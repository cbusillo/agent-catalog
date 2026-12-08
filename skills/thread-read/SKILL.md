---
name: thread-read
description: Read a GitHub pull request's or issue's whole thread at once, with every page of its comments, reviews and inline review comments. Use it whenever you would read a thread with gh pr view, gh issue view or gh api, for example to find what reviewers asked for.
---

Run the read once and read its output. Run the `scripts/read.py` in the folder this SKILL.md was loaded from, not the `local-path` its metadata may name, and run it with `python3`, because an installed copy is not executable.

```sh
python3 SKILL_FOLDER/scripts/read.py [<number> | <url> | <branch>] [-R [HOST/]OWNER/REPO]
```

It takes the thread the way `gh pr view` does, and `-R` may go anywhere; with an address, it must name the address's repository, and its host when it names one. An issue number or address works too. Without one, it reads the current branch's pull request. `--comments` is accepted, since every comment is shown. `--json`, `--jq` and `-q` are refused, with or without a value: it prints that they were refused and how to read the thread, and exits 2.

It prints the title, address and state, then one line saying what it read, then every entry oldest first: the description, each comment, and each review with its inline review comments under it, indented. Each entry starts with `==`, its kind, its author, its time and its address, and then its text as written. An inline comment names its file and line, and says when it is outdated. It reads every page, so nothing past GitHub's first page of 30 is left out.

`gh pr view --json comments,reviews` leaves out inline review comments, and `gh api` without `--paginate` reads only the first page. Do not filter the read with a parser of your own. Read what it prints.

If it cannot read the thread, it prints `thread-read: could not read the thread:` and what failed, and exits 1. A missing entry is never shown as an empty thread.
