#compdef odin odin-backup odin-calendar odin-contacts odin-cookbook odin-docs odin-gallery odin-mail odin-mcp odin-memory odin-notes odin-personal odin-preset odin-research odin-sessions odin-signature odin-skills odin-tasks odin-theme odin-webhook
# Zsh tab-completion for the odin umbrella + sub-CLIs.
#
# Drop in any directory on $fpath, e.g.:
#     fpath=(/path/to/odin-ui/scripts/_completion $fpath)
#     autoload -U compinit; compinit
#
# Then `odin <tab>` completes subcommands; `odin mail <tab>`
# completes mail subcommands; `odin-mail <tab>` works the same.

_odin_scripts_dir() {
    local self="${(%):-%x}"
    while [[ -L "$self" ]]; do self="$(readlink "$self")"; done
    cd "${self:h}/.." && pwd
}

typeset -gA _odin_subs

_odin_refresh() {
    _odin_subs=()
    local dir="$(_odin_scripts_dir)"
    local py="$dir/../venv/bin/python"
    [[ -x "$py" ]] || py="$(command -v python3)"
    local f sub help_out commands
    for f in "$dir"/odin-*; do
        [[ -x "$f" ]] || continue
        case "$f" in
            *.bak|*.pyc|*.pre-*) continue ;;
        esac
        sub="${${f:t}#odin-}"
        help_out=$("$py" "$f" --help 2>/dev/null) || continue
        commands=$(echo "$help_out" | grep -oE '\{[a-z0-9_,-]+\}' | head -1 \
            | tr -d '{}' | tr ',' ' ')
        _odin_subs[$sub]="$commands"
    done
}

_odin() {
    [[ ${#_odin_subs} -eq 0 ]] && _odin_refresh

    local cmd="${words[1]}"

    if [[ "$cmd" == "odin" ]]; then
        if (( CURRENT == 2 )); then
            local -a subs=(${(k)_odin_subs} help)
            _describe 'subcommand' subs
            return
        fi
        local sub="${words[2]}"
        if [[ "$sub" == "help" ]] && (( CURRENT == 3 )); then
            local -a subs=(${(k)_odin_subs})
            _describe 'subcommand' subs
            return
        fi
        if (( CURRENT == 3 )); then
            local -a sc=(${(s/ /)_odin_subs[$sub]})
            _describe 'command' sc
            return
        fi
        return
    fi

    # odin-foo <tab>
    local sub="${cmd#odin-}"
    if (( CURRENT == 2 )); then
        local -a sc=(${(s/ /)_odin_subs[$sub]})
        _describe 'command' sc
        return
    fi
}

_odin "$@"
