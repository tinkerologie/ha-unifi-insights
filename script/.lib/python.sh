#!/bin/bash
# Select one interpreter for every canonical Python validation command.
select_project_python() {
    local project_root="$1"
    local candidate
    if [[ -n "${VIRTUAL_ENV:-}" ]]; then
        candidate="$VIRTUAL_ENV/bin/python"
        if [[ ! -x "$candidate" ]]; then
            echo "Active virtual environment has no executable Python: $VIRTUAL_ENV" >&2
            return 1
        fi
        PROJECT_PYTHON="$candidate"
    else
        local -a candidates=(
            "$project_root/.local/ha-venv/bin/python"
            "$project_root/.venv/bin/python"
        )
        local git_common_dir=""
        if git_common_dir="$(git -C "$project_root" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
            && [[ -n "$git_common_dir" ]] \
            && [[ "$(basename "$git_common_dir")" == ".git" ]]; then
            local common_repo_root
            common_repo_root="$(dirname "$git_common_dir")"
            if [[ "$common_repo_root" != "$project_root" ]]; then
                candidates+=(
                    "$common_repo_root/.local/ha-venv/bin/python"
                    "$common_repo_root/.venv/bin/python"
                )
            fi
        fi
        candidates+=("$HOME/.local/ha-venv/bin/python")
        PROJECT_PYTHON=""
        for candidate in "${candidates[@]}"; do
            if [[ -x "$candidate" ]]; then
                PROJECT_PYTHON="$candidate"
                break
            fi
        done
        if [[ -z "$PROJECT_PYTHON" ]]; then
            echo "Project environment unavailable. Run ./script/setup/bootstrap." >&2
            return 1
        fi
    fi
    "$PROJECT_PYTHON" -c 'import sys; assert sys.version_info >= (3, 14)' || return 1
    VIRTUAL_ENV="$(dirname "$(dirname "$PROJECT_PYTHON")")"
    export PROJECT_PYTHON VIRTUAL_ENV
    export PATH="$VIRTUAL_ENV/bin:$PATH"
    case "${PYTHONPATH:-}" in
        "$project_root"|"$project_root":*) ;;
        *) export PYTHONPATH="${project_root}${PYTHONPATH:+:$PYTHONPATH}" ;;
    esac
}
