#!/usr/bin/env bash
set -eu
umask 077
cd -P -- "$(dirname -- "$0")"
source ./stop.sh
if [[ $# -gt 1 || ( $# -eq 1 && "$1" != "-f" ) ]]; then
    echo "Usage: start.sh [-f]" >&2
    exit 2
fi
if [[ ! -f local.toml || ! -r local.toml ]]; then
    echo "Requires a readable $PWD/local.toml" >&2
    exit 1
fi
mkdir .starting || exit 1
trap 'rmdir .starting' EXIT
if read_pid; then
    echo "Already running as $pid" >&2
    exit 1
fi
rm -f server.pid
mkdir -p logs
touch logs/app.log
cmd=("$PWD/bin/loreserver" --config "$PWD")
if [[ $# -eq 1 ]]; then
    "${cmd[@]}" &
    pid=$!
    echo "$pid" > server.pid
    rmdir .starting
    trap - EXIT
    trap 'kill -TERM "$pid" 2>/dev/null || :' INT TERM
    status=0
    wait "$pid" || status=$?
    if kill -0 "$pid" 2>/dev/null; then
        status=0
        wait "$pid" || status=$?
    fi
    if [[ "$(cat server.pid 2>/dev/null || :)" == "$pid" ]]; then rm -f server.pid; fi
    exit "$status"
fi
probe() { "$PWD/bin/loreserver" --check-listener >/dev/null; }
if probe; then
    echo "Configured gRPC listener is already in use" >&2
    exit 1
elif [[ $? -ne 3 ]]; then
    exit 1
fi
nohup "${cmd[@]}" </dev/null >>logs/server.log 2>&1 &
pid=$!
echo "$pid" >server.pid
for ((i=0; i<200; i++)); do
    sleep 0.1
    if ! kill -0 "$pid" 2>/dev/null; then break; fi
    if owned && probe; then echo "Started $pid"; exit 0; fi
done
if owned; then ./stop.sh; else rm -f server.pid; fi
echo "Startup failed. See $PWD/logs/server.log" >&2
exit 1
