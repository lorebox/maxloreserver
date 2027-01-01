#!/usr/bin/env bash
set -eu
cd -P -- "$(dirname -- "$0")"
./stop.sh
exec ./start.sh "$@"
