import os
from pathlib import Path
from typing import Final, NoReturn

from dotenv import dotenv_values
lazy from githubkit import AppAuthStrategy, GitHub
lazy from githubkit.exception import RequestFailed

from gh_as_bot.stop import StoppedError

APP_ENV: Final = "AGENT_GITHUB_APP_ENV"
APP_VARIABLES: Final = ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PATH")
GITHUB: Final = "https://api.github.com"
SECONDS: Final = 15
TRY_AGAIN: Final = "Run the same command again. If it still fails, tell the person. Do not use a person's login instead."


def no_token(what_failed: str, what_to_do: str) -> NoReturn:
    without_a_token = f"there is no bot token, because {what_failed}"
    raise StoppedError(without_a_token, what_to_do)


def app_settings() -> tuple[str, int, str]:
    named = os.environ.get(APP_ENV)
    if not named:
        no_token(f"{APP_ENV} is not set", "Start the session with the settings seat/set-up.py wrote.")
    values = dotenv_values(named)
    missing = [name for name in APP_VARIABLES if not values.get(name)]
    if missing:
        no_token(f"the file {APP_ENV} names does not set {', '.join(missing)}, or cannot be read", "Fix that file.")
    app_id, installation_id, key_file = (str(values[name]) for name in APP_VARIABLES)
    try:
        return app_id, int(installation_id), Path(key_file).expanduser().read_text()
    except (OSError, ValueError) as error:
        no_token(
            f"the App's installation or key could not be read ({type(error).__name__})",
            f"Check GITHUB_APP_INSTALLATION_ID and GITHUB_APP_PRIVATE_KEY_PATH in the file {APP_ENV} names.",
        )


def bot_token() -> str:
    app_id, installation_id, key = app_settings()
    try:
        github = GitHub(AppAuthStrategy(app_id, key), base_url=GITHUB, timeout=SECONDS, auto_retry=False, http_cache=False)
        token = github.rest.apps.create_installation_access_token(installation_id).parsed_data.token.strip()
    except RequestFailed as error:
        answer = f"{error.response.status_code} {error.response.reason_phrase}"
        no_token(f"GitHub answered {answer} when asked for one", TRY_AGAIN)
    except Exception as error:  # noqa: BLE001 any other error's text may hold the key or the token, so only its type is shown
        no_token(f"the request for one failed ({type(error.__cause__ or error).__name__})", TRY_AGAIN)
    if not token:
        no_token("GitHub's answer held an empty one", TRY_AGAIN)
    return token
