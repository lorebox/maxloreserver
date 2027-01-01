#!/usr/bin/env bash
set -eu
read_pid() {
    pid=$(cat server.pid 2>/dev/null || :)
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] && owned
}
owned() {
    local actual expected="$PWD/bin/loreserver --config $PWD"
    actual=$(ps -ww -p "$pid" -o command= 2>/dev/null) || return 1
    # Recognize the previous launcher only for managing an existing process.
    [[ "$actual" == "$expected" || "$actual" == "$expected --env config" ]]
}
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then return 0; fi
cd -P -- "$(dirname -- "$0")"
if read_pid; then
    kill -TERM "$pid"
    for ((i=0; i<300; i++)); do
        if ! owned; then break; fi
        sleep 0.1
    done
    if owned; then
        echo "Shutdown still pending for $pid" >&2
        exit 1
    fi
fi
if [[ "$(cat server.pid 2>/dev/null || :)" == "$pid" ]]; then rm -f server.pid; fi
