# Bot identity

`seat/bot-identity.json` is the environment that makes a seat's raw `git commit`, `git push` and `gh` act as the GitHub App's bot by default, with no wrapper around them. `${bot_login}` is the App's bot login, such as `NAME[bot]`, and `${bot_email}` is `ID+NAME[bot]@users.noreply.github.com`, where `ID` is the bot's user id from `gh api users/NAME[bot]`. `${gh_config_dir}` is a folder the seat owns for `gh`'s configuration, empty to start.

It does not hold the token. `gh` and Git's `gh` helper both use `GH_TOKEN`, which whatever starts the seat sets to a short-lived installation token for the seat's repository. In the tester, the tester mints it outside the session.

## How a harness takes it

- Claude Code: under `env` in the profile's `settings.json`. Claude Code sets these for every command it runs.
- Codex: under `[shell_environment_policy.set]` in the profile's `config.toml`. Codex sets these for every shell command.

The tester installs it into every session the same way, in the session's own settings. It proves it with the `bot-identity` case in [harness-test](../skills/harness-test/SKILL.md), whose session home holds a stand-in person's Git identity, credential helpers, stored `gh` login and an SSH remote. No real seat's profile has it yet.

## What it changes

- Commits: `GIT_AUTHOR_*` and `GIT_COMMITTER_*` name the bot. Git ranks these above every configuration file and above `-c user.*`, `author.*` and `committer.*`, so a plain `git commit` names the bot as author and committer.
- Pushes: the credential helper list is emptied before `gh auth git-credential` is added. These settings come through `GIT_CONFIG_*`, which Git reads after every configuration file, so a person's own helper is never asked. GitHub remotes written as `git@github.com:` or `ssh://git@github.com/` are rewritten to HTTPS, and a push to `https://github.com/` stays HTTPS even where a configuration file rewrites it to SSH, so no SSH key is used. GitHub records the push as the bot's.
- `gh`: `GH_CONFIG_DIR` points at the seat's own folder, so `gh` never sees a person's stored login, and `GH_TOKEN` makes it act as the bot. It adds nothing to what it posts.

It does not reach a GitHub Enterprise host, a remote URL that carries its own password, an `http.extraHeader` that supplies one, or an explicit push URL that a configuration file rewrites to SSH. No seat uses these.

## Acting as a person

Acting as a person stays a choice made on one command, and holds only for that command:

- Commit: `GIT_AUTHOR_NAME=NAME GIT_AUTHOR_EMAIL=ADDRESS GIT_COMMITTER_NAME=NAME GIT_COMMITTER_EMAIL=ADDRESS git commit ...`
- Push: `env -u GH_TOKEN GH_CONFIG_DIR="$HOME/.config/gh" git push ...` sends the person's stored `gh` login, where the seat has one.
- `gh`: `env -u GH_TOKEN GH_CONFIG_DIR="$HOME/.config/gh" gh ...`
