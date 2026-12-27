# ZDOTDIR of a sandboxed agent: the sandbox's proxy, then the person's own files
. "${${(%):-%x}:h}/proxy"
if [[ -n "${AXOR_ZDOTDIR:-}" ]]; then ZDOTDIR=$AXOR_ZDOTDIR; else unset ZDOTDIR; fi
if [[ -r "${ZDOTDIR:-$HOME}/.zshenv" ]]; then . "${ZDOTDIR:-$HOME}/.zshenv"; fi
