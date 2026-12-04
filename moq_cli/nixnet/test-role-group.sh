#!/usr/bin/env bash
# shellcheck shell=bash
# shellcheck source=moq_cli/nixnet/kill-role-group.sh
set -euo pipefail
source "$1"
worker_file=$2
role_group=$PPID

bash -c 'trap "" TERM; printf "%s\n" "$$" > "$1"; exec sleep 60' _ "$worker_file" &
worker=$!
until [[ -s "$worker_file" ]]; do sleep 0.01; done
# Controller EOF takes the role wrapper through its TERM-then-group-KILL cleanup.
while IFS= read -r; do :; done
kill_role_group_after_grace "$role_group"
kill -TERM "$worker"
wait "$worker"
