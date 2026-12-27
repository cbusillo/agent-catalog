ZDOTDIR=$persons_zsh_folder
if [ -r "$ZDOTDIR/.zprofile" ]; then . "$ZDOTDIR/.zprofile"; fi
eval "$seat_settings"
export PATH="${AGENT_GH_FOLDER:+$AGENT_GH_FOLDER:}$PATH"
