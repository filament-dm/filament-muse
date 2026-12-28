#!/usr/bin/env bash
# Wake a worker about once an hour, 15 times, to time how fast it starts.
# `filament probe check` decides when a wake is due and calls the wake URL.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

quiet() {
    silent "$1" '{}'
    exit 0
}

FILAMENT="$HOME/workspace/skills/filament/bin/filament"
command -v jq >/dev/null 2>&1 || quiet "jq missing"
[ -x "$FILAMENT" ] || quiet "filament CLI missing or not executable"
CHECK="$("$FILAMENT" probe check 2>/dev/null)" || quiet "probe check failed"
DUE="$(printf '%s' "$CHECK" | jq -r '.due == true')" || quiet "invalid probe JSON"
[ "$DUE" = true ] || quiet "no probe due"
PAYLOAD="$(printf '%s' "$CHECK" | jq -c '{event:"probe",id,status,error}')" || quiet "invalid probe payload"
wake "Filament wake probe" "$PAYLOAD"
