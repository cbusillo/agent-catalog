# Bot identity

`seat/bot-identity.json` is the environment that makes a seat's raw `git commit`, `git push` and `gh` act as the GitHub App's bot by default, with no wrapper around them. `${bot_login}` is the App's bot login, such as `NAME[bot]`, and `${bot_email}` is `ID+NAME[bot]@users.noreply.github.com`, where `ID` is the bot's user id from `gh api users/NAME[bot]`. `${gh_config_dir}` is a folder the seat owns for `gh`'s configuration, empty to start. `${person_gh_config_dir}` is the person's own `GH_CONFIG_DIR` if they set one, and empty if `gh` keeps their login in its usual place. Fill only these four; every other `$` belongs to the shell.

It does not hold the token. `gh` and Git's `gh` helper both use `GH_TOKEN`, which whatever starts the seat sets to a short-lived installation token for the seat's repository. In the tester, the tester mints it outside the session.

## How a harness takes it

- Claude Code: under `env` in the profile's `settings.json`. Claude Code sets these for every command it runs.
- Codex: under `[shell_environment_policy.set]` in the profile's `config.toml`. Codex sets these for every shell command.

Both set an empty value as an empty variable, which is how `GITHUB_TOKEN` is cleared.

The tester installs it into every session the same way, in the session's own settings. It proves it with the `bot-identity` case in [harness-test](../skills/harness-test/SKILL.md), whose session home holds a stand-in person's Git identity, credential helpers, stored `gh` login and an SSH remote. `tests/test_bot_identity.py` proves each path below in the same kind of home, with fake credentials. No real seat's profile has it yet.

## What it changes

- Commits: `GIT_AUTHOR_*` and `GIT_COMMITTER_*` name the bot. Git ranks these above every configuration file and above `-c user.*`, `author.*` and `committer.*`, so a plain `git commit` names the bot as author and committer.
- Commits that keep an author: `git commit --amend`, `-C` and `-c`, `cherry-pick`, `rebase` and `am` keep the original commit's author, whatever the environment says, and record the bot only as committer. The seat adds a Git hook, from configuration, on `post-commit` and `post-applypatch`. When the new commit's author differs from its committer, it says whose authorship the commit keeps, who committed it, and how to make it the bot's: `git commit --amend --no-edit --reset-author`, or for several commits `git rebase --exec 'git commit --amend --no-edit --reset-author' BASE`, run with no identity of the command's own. It names the bot as the result even when the commit itself was made under the per-command switch below, since that switch is gone by the next command. It changes nothing by itself, since keeping a person's authorship of their own work is right when rebasing it. Hooks from configuration need Git 2.54 or later; an older Git ignores them silently.
- Pushes: the credential helper list is emptied before `gh auth git-credential` is added. These settings come through `GIT_CONFIG_*`, which Git reads after every configuration file, so a person's own helper is never asked. `GIT_TERMINAL_PROMPT=0` and an empty `GIT_ASKPASS` and `SSH_ASKPASS` keep Git from asking a terminal, an editor's or IDE's password prompt, or a `core.askPass` program, so a seat that has lost `GH_TOKEN` stops with an error instead of collecting a person's password. GitHub remotes written as `git@github.com:`, `ssh://git@github.com/` or `ssh://git@ssh.github.com:443/` are rewritten to HTTPS, and a push to `https://github.com/` stays HTTPS even where a configuration file rewrites it to SSH, so no SSH key is used. GitHub records the push as the bot's.
- SSH: `GIT_SSH_COMMAND` asks `ssh -G` where each connection would go, after the person's SSH configuration has applied, and refuses any to `github.com` or a host under it, naming the HTTPS address as the fix. That covers an SSH host alias whose `HostName` is GitHub, any other SSH spelling of GitHub, and a person's `pushInsteadOf` that is more specific than the seat's and so wins. SSH to any other host runs as before, through the repository's own `core.sshCommand` or `GIT_SSH` when one is set, so a deploy key for another host keeps working; the destination is read with that same command, so its own settings cannot lead to GitHub either. `GIT_SSH_VARIANT=ssh` tells Git the command takes OpenSSH's options.
- `gh`: `GH_CONFIG_DIR` points at the seat's own folder, so `gh` never sees a person's stored login, and `GH_TOKEN` makes it act as the bot. `GITHUB_TOKEN` is cleared, so a launcher that loses `GH_TOKEN` but passes on a person's `GITHUB_TOKEN` leaves `gh` and Git with no login at all, not the person's. A tool that needs `GITHUB_TOKEN` gets it from its own command. It adds nothing to what it posts.

## What it cannot close

These need something other than a seat setting:

- A commit that keeps a person's authorship is still made; the hook only says so. Refusing it would also refuse a rebase of the person's own work.
- SSH to GitHub by an IP address or a hostname with a trailing dot (`github.com.`), an SSH alias whose `ProxyCommand` reaches GitHub while its `HostName` names something else, and a `Match exec` rule whose answer changes between the guard's look and the connection.
- `git cherry-pick --ff` and a rebase that keeps existing commits: they move the branch to commits that already exist, so no hook runs and nothing new is authored.
- Anything on a GitHub Enterprise host, a remote URL that carries its own password, an `http.extraHeader` that supplies one, or an explicit push URL that a configuration file rewrites to SSH. No seat uses these.
- A command that sets its own identity, clears these variables or turns the hook off acts as whoever it names. That is the per-command switch below, and nothing in the environment can tell it from a mistake. Only a seat that cannot read the person's keys, logins and keychain closes it: a separate user account or a boundary like the tester's.

## Acting as a person

Acting as a person stays a choice made on one command, and holds only for that command:

- Commit: `GIT_AUTHOR_NAME=NAME GIT_AUTHOR_EMAIL=ADDRESS GIT_COMMITTER_NAME=NAME GIT_COMMITTER_EMAIL=ADDRESS git commit ...`
- Push and `gh`: start the command with `env -u GH_TOKEN -u GITHUB_TOKEN GH_CONFIG_DIR="$PERSON_GH_CONFIG_DIR"`, as in `... git push` or `... gh pr comment`. `gh`, and Git through it, then use the person's stored `gh` login: from their own `GH_CONFIG_DIR` when the seat recorded one, otherwise wherever `gh` keeps it, `XDG_CONFIG_HOME` included.
- SSH to GitHub stays refused under the switch: the seat's `GIT_SSH_COMMAND` is still in place, so a person who pushes over SSH does it from outside the seat.
