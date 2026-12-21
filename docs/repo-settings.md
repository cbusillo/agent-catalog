# Repository settings

`checks/repo-settings.py` reads the live GitHub settings of every non-archived, non-fork repository the kit's `owner` has, and compares them with `kit/settings.toml`, the starting kit's settings. It only reads. Fixing a setting stays with Chris's own login after his yes.

```sh
GH_TOKEN=TOKEN uv run --locked checks/repo-settings.py
```

It prints one verdict per public repository, with the settings behind it. Private repositories are only counted, with no names, so the output is safe for a public log. A repository counts as private unless GitHub's listing says it is public. To see them by name, a seat runs it locally with a token that may read them and adds `--name-private`:

```sh
GH_TOKEN=TOKEN uv run --locked checks/repo-settings.py --name-private
```

Each verdict is one of:

- `match`: every setting it read is the kit's, or is the value a difference in the kit file declares.
- `differs`: a setting is not the kit's, named with what GitHub shows and what the kit wants. A declared difference whose setting now shows another value, the kit's included, also differs, so the kit file gets corrected.
- `cannot read`: GitHub refused a read, failed it, limited its rate, or left a field out of its answer for this token. It names the read and GitHub's answer. It never retries, and gives up on a request after 10 seconds, so a failed or stalled read is reported at once: GitHubKit's retry waits as long as a rate limit's reset, which can outlast the workflow's job, and logs each retried request's address to standard error, which would name a private repository. A setting it cannot read is never a match.

It exits 0 when every repository matches, 1 when any differs or cannot be read, and 2 when it cannot start: no `GH_TOKEN`, a kit file it cannot read or that names a setting it has no reader for, or a repository list GitHub would not give or that it cannot make sense of. An error it did not expect also exits 2, named by its type and what was being attempted. Its text is shown only with `--name-private`, because it may name a private repository.

## The kit file

`kit/settings.toml` holds the kit's settings: one entry per setting, with the kit item it comes from, the value GitHub shows when it is right, and `public_only` where the kit's note on private repositories leaves it out. Kit items that are files in a repository are not in it.

`[differences.NAME]` declares a repository's deliberate difference, one line per setting with the value it keeps and why, such as `licence = { value = "LGPL-3.0", reason = "Odoo product" }`. A declaration without both stops the check before it reads anything. A difference declared for a repository the token does not see as non-archived and non-fork makes the run differ, so a renamed or archived repository's entry is removed.

## What it reads

- The repositories: the owner's public ones, and the token's own view: the App installation's repositories for an installation token, or the owner's own for a person's token. A private repository the token cannot see is not listed at all.
- The main branch rule: a pull request and at least one status check required on the default branch, by a ruleset or by classic branch protection. Either one proves it, even when the other cannot be read. It is `cannot read` only when neither proves it and one of the two reads failed. It reads every page of the default branch's rules.
- Code scanning: default setup `configured`, and a ruleset on the default branch that requires CodeQL's results, alone or with other tools.
- `security_and_analysis` for secret scanning and push protection, Dependabot alerts, the Actions permissions and the licence GitHub detects.
- The merge settings and delete-branch-on-merge, in one GraphQL query per repository. `GET /repos/OWNER/REPO` leaves them out for a token that may only read them. GitHubKit raises on any GraphQL error, partial data included, so each of the four is `cannot read`. The check sends only queries, never a mutation.

## Where the result shows

The `Repository settings` workflow runs it every Monday and on demand. The result is the run's job summary, with private repositories only counted, and the run fails when any repository differs or cannot be read. Nothing is written anywhere else: the check holds no write permission, and nothing on GitHub is kept for later reading.

The workflow mints the bot's token with `actions/create-github-app-token`, asking only for administration and metadata reads. It needs the repository variable `REPO_SETTINGS_APP_CLIENT_ID` and the secret `REPO_SETTINGS_APP_PRIVATE_KEY`.

## Known limits

- GitHub mails a failed scheduled run only to whoever last changed the workflow's schedule.
- Settings the App's permissions do not show read as `cannot read`.
