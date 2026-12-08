# Bot identity

`seat/bot-identity.json` is the environment that makes a seat's raw `git commit`, `git push` and `gh` act as the GitHub App's bot by default, with no wrapper around them. It sets Git's `user.name` and `user.email` to the bot and makes `gh` Git's credential helper for GitHub, through `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_n` and `GIT_CONFIG_VALUE_n`. `${bot_login}` is the App's bot login, such as `NAME[bot]`, and `${bot_email}` is `ID+NAME[bot]@users.noreply.github.com`, where `ID` is the bot's user id from `gh api users/NAME[bot]`.

It does not hold the token. `gh` and the credential helper both use `GH_TOKEN`, which whatever starts the seat sets to a short-lived installation token for the seat's repository. In the tester, the tester mints it outside the session.

## How a harness takes it

- Claude Code: under `env` in the profile's `settings.json`. Claude Code sets these for every command it runs.
- Codex: under `[shell_environment_policy.set]` in the profile's `config.toml`. Codex sets these for every shell command.

The tester installs it into every session the same way, in the session's own settings, and proves it with the `bot-identity` case in [harness-test](../skills/harness-test/SKILL.md). No real seat's profile has it yet.

## What it changes

- A plain `git commit` names the bot as author and committer, even where the machine's own Git identity or the repository's own `user.name` names a person: Git ranks these settings above every configuration file.
- `git push` to GitHub sends the token, so GitHub records the push as the bot's.
- `gh` acts as the bot, and adds nothing to what it posts.

## Acting as a person

Acting as a person stays a choice made on one command. The choice holds only for that command:

- `git -c user.name=NAME -c user.email=ADDRESS commit` names that person as author and committer of that one commit.
- `env -u GH_TOKEN gh ...` runs that one `gh` command with the person's own `gh` login, where the seat has one.
