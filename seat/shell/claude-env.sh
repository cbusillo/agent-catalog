export PATH="${AGENT_GH_FOLDER:+$AGENT_GH_FOLDER:}$PATH"
[ -z "${DISCORD_BLUE_CHANNEL_CONFIG-}${LAUNCHPLANE_CHAT_CONFIG-}" ] || unset DISCORD_BLUE_CHANNEL_CONFIG LAUNCHPLANE_CHAT_CONFIG DISCORD_BLUE_SESSION_KIND
case ${CLAUDE_ENV_FILE-} in */seat/shell/claude-env.sh) export PATH="$PATH:${CLAUDE_ENV_FILE%/seat/shell/claude-env.sh}/skills/supervise/scripts" ;; esac
