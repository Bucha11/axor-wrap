# read by its path only (Claude Code does): the person's own
if [[ -r "${AXOR_ZDOTDIR:-$HOME}/.zshrc" ]]; then . "${AXOR_ZDOTDIR:-$HOME}/.zshrc"; fi
