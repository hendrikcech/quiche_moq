#!/usr/bin/env bash
# shellcheck shell=bash
kill_role_group_after_grace() {
  local role_group=$1
  (
    trap '' TERM
    sleep 5
    kill -KILL -- "-$role_group" 2>/dev/null || true
  ) </dev/null >/dev/null 2>&1 &
}
