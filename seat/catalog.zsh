_agent_catalog_start=${0:A:h}/start.py
_agent_catalog_seat=${0:A:h}/seat.py
_agent_catalog_own=${0:A:h}/own.py
_agent_catalog_takes_the_label_out=${0:A:h}/shell/claude-env.sh

claude-catalog() {
  "$_agent_catalog_start" claude-catalog "$@"
}

codex-catalog() {
  "$_agent_catalog_start" codex-catalog "$@"
}

# In a subshell, so that his own shell stays where it is and the folder's own environment loads as with any cd.
seat() {
  local folder
  folder=$("$_agent_catalog_seat" --folder "$@" 2>/dev/null)
  ( [[ -d $folder ]] && cd -- "$folder"; "$_agent_catalog_seat" "$@" )
}

# "function", because he has an alias of this name, which "claude()" would expand.
function claude {
  local chat=$HOME/.config/launchplane-next/agent/own-sessions.chat.toml
  if [[ -t 0 && -t 1 && -f $chat && -z ${CLAUDE_ENV_FILE-} && -n ${_agent_catalog_own-} ]]; then
    "$_agent_catalog_own" "$@" </dev/null >/dev/null 2>&1
    case $? in
      0)
        DISCORD_BLUE_CHANNEL_CONFIG=$chat DISCORD_BLUE_SESSION_KIND=director \
          CLAUDE_ENV_FILE=$_agent_catalog_takes_the_label_out command claude "$@"
        return ;;
      3) ;;
      *) print -u2 "This session will not show in Launchplane's chat: $_agent_catalog_own could not run." ;;
    esac
  fi
  command claude "$@"
}

_agent_catalog_accounts() {
  local name names
  names=$("$_agent_catalog_start" "${service:?}" --account-names 2>/dev/null) || return
  while IFS= read -r name; do compadd -- "$name"; done <<< "$names"
}

_agent_catalog() {
  local -a trial
  [[ $service = claude-catalog ]] && trial=("--trial[a session an agent starts to try: never counts as Chris's]")
  _arguments "${trial[@]}" \
    '--account[run on this account instead of the one Use next picks]:account:_agent_catalog_accounts' \
    '--resume[resume a session, by its ID or from the list]::session ID: ' \
    "--app-env[the bot's App settings file, needed only the first time]:file:_files" \
    '--help[show what the command does]'
}

_agent_catalog_seats() {
  local name names
  names=$("$_agent_catalog_seat" --names 2>/dev/null) || return
  while IFS= read -r name; do compadd -- "$name"; done <<< "$names"
}

_agent_catalog_seat_words() {
  _arguments '1:seat:_agent_catalog_seats' \
    '(--list)--new[start a fresh conversation]' \
    "(--new)--list[choose from every conversation in its folder, helpers' too]" \
    '--account[run on this account this once]:account: ' \
    '--help[show what the command does]'
}

if command -v compdef >/dev/null; then compdef _agent_catalog claude-catalog codex-catalog; compdef _agent_catalog_seat_words seat; fi
