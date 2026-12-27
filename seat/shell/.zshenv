seat_settings=$(typeset -pxm '*GH_*' '*GIT*' '*ASKPASS' CLAUDE_ENV_FILE ZDOTDIR)
unset ZDOTDIR
if [ -r "$HOME/.zshenv" ]; then . "$HOME/.zshenv"; fi
persons_zsh_folder=${ZDOTDIR:-$HOME}
eval "$seat_settings"
export PATH="${AGENT_GH_FOLDER:+$AGENT_GH_FOLDER:}$PATH"
