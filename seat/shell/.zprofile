if [ -r "$HOME/.zprofile" ]; then . "$HOME/.zprofile"; fi
export PATH="${AGENT_GH_FOLDER:+$AGENT_GH_FOLDER:}$PATH"
