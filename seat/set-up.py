#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# ///
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from string import Template
from typing import Final

SEAT: Final = Path(__file__).resolve().parent
TEMPLATE: Final = SEAT / "bot-identity.json"
NOT_A_LOGIN: Final = """\
github.com:
    user: agent-catalog-refuses-this
    oauth_token: not-a-login-agent-catalog-refuses-this
    git_protocol: https
    users:
        agent-catalog-refuses-this:
            oauth_token: not-a-login-agent-catalog-refuses-this
"""
UP_TO_DATE_GH_SETTINGS: Final = 'version: "1"\ngit_protocol: https\n'


def filled_settings(values: dict[str, str]) -> dict[str, str]:
    template: dict[str, str] = json.loads(TEMPLATE.read_text())
    places = values | {"seat_folder": str(SEAT)}
    return {name: Template(value).safe_substitute(places) for name, value in template.items()}


def codex_settings(environment: dict[str, str]) -> str:
    entries = (
        f"{json.dumps(name, ensure_ascii=False)} = {json.dumps(value, ensure_ascii=False)}" for name, value in environment.items()
    )
    return "\n".join(("[shell_environment_policy.set]", *entries, ""))


def install_program(folder: Path) -> None:
    command = ["uv", "tool", "install", "--quiet", "--force", "--reinstall-package", "gh-as-bot", "--compile-bytecode"]
    places = {"UV_TOOL_DIR": str(folder / "tools"), "UV_TOOL_BIN_DIR": str(folder / "bin")}
    subprocess.run([*command, "--python", "3.15", str(SEAT / "gh-as-bot")], env=os.environ | places, check=True)  # noqa: S603 uv from the caller's PATH


def install_shell_files(folder: Path) -> None:
    shutil.copytree(SEAT / "shell", folder, dirs_exist_ok=True)


def is_free_or_already_set_up(folder: Path) -> bool:
    login = folder / "gh" / "hosts.yml"
    return not folder.exists() or not any(folder.iterdir()) or (login.is_file() and login.read_bytes() == NOT_A_LOGIN.encode())


def bot_of_the_app(folder: Path, app_env: Path) -> tuple[str, str]:
    environment = os.environ | {"AGENT_GITHUB_APP_ENV": str(app_env), "GH_CONFIG_DIR": str(folder / "gh")}

    def said(*arguments: str) -> str:
        command = [str(folder / "bin" / "gh"), "api", *arguments]
        done = subprocess.run(command, env=environment, capture_output=True, text=True, check=False)  # noqa: S603 the program just installed
        if done.returncode != 0:
            sys.exit(f"GitHub did not say who the App's bot is, so nothing uses {folder} yet: {done.stderr.strip()}")
        return done.stdout.strip()

    login = said("graphql", "-f", "query={viewer{login}}", "--jq", ".data.viewer.login")
    return login, f"{said(f'users/{login}', '--jq', '.id')}+{login}@users.noreply.github.com"


def write_a_login_github_refuses(folder: Path) -> None:
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    for name, text in (("hosts.yml", NOT_A_LOGIN), ("config.yml", UP_TO_DATE_GH_SETTINGS)):
        file = folder / name
        file.unlink(missing_ok=True)
        file.write_text(text)
        file.chmod(0o400)
    folder.chmod(0o500)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Set up a folder whose settings make a session's gh and git act as the bot, or stop."
    )
    parser.add_argument(
        "--folder",
        type=Path,
        required=True,
        help="a new or empty folder outside every checkout, or one set up before, where this script writes its files anew",
    )
    parser.add_argument("--app-env", type=Path, required=True, help="the file that names the App's id, installation and key file")
    parser.add_argument("--person-gh-config-dir", default="", help="the person's own GH_CONFIG_DIR, only if they set one")
    options = parser.parse_args()
    folder: Path = options.folder.expanduser().resolve()
    if not is_free_or_already_set_up(folder):
        sys.exit(f"Nothing was set up, because {folder} holds files this script did not write. Name a new or empty folder.")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_a_login_github_refuses(folder / "gh")
    install_program(folder)
    install_shell_files(folder / "shell")
    app_env = options.app_env.expanduser().resolve()
    bot_login, bot_email = bot_of_the_app(folder, app_env)
    environment = filled_settings(
        {
            "app_env": str(app_env),
            "bot_login": bot_login,
            "bot_email": bot_email,
            "gh_config_dir": str(folder / "gh"),
            "gh_folder": str(folder / "bin"),
            "person_gh_config_dir": options.person_gh_config_dir,
            "shell_folder": str(folder / "shell"),
        }
    )
    (folder / "claude.json").write_text(json.dumps({"env": environment}, indent=2, ensure_ascii=False) + "\n")
    (folder / "codex.config.toml").write_text(codex_settings(environment))
    sys.stdout.write(f"Claude Code: claude --settings {folder / 'claude.json'}\n")
    sys.stdout.write(
        f"Codex: put {folder / 'codex.config.toml'} at $CODEX_HOME/agent-bot.config.toml, then codex --profile agent-bot\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
