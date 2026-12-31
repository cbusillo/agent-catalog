_agent_catalog_start=${0:A:h}/start.py

claude-catalog() {
  "$_agent_catalog_start" claude-catalog "$@"
}

codex-catalog() {
  "$_agent_catalog_start" codex-catalog "$@"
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

if command -v compdef >/dev/null; then compdef _agent_catalog claude-catalog codex-catalog; fi
