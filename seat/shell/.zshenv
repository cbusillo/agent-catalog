if [ -r "$HOME/.zshenv" ]; then . "$HOME/.zshenv"; fi
export PATH="${AGENT_GH_FOLDER:+$AGENT_GH_FOLDER:}$PATH"
