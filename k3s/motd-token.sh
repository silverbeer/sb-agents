#!/usr/bin/env bash
# Ensure the Secret motd-writer exists (SB-1928): the MissingTable token motd-agent reads
# with and sb-support writes Match of the Day picks with (`manage_motd`).
#
#   bash k3s/motd-token.sh
#
# Source: 1Password `op://agents/mt-motd-agent/token`. Until that item exists the
# Secret is left as it is (or absent): sb-support still starts, and a pick answers
# "writes aren't configured". The value never reaches argv, a file, or this output.
set -euo pipefail
cd "$(dirname "$0")/.."
CONTEXT="${KUBE_CONTEXT:-rancher-desktop}"
REF="op://agents/mt-motd-agent/token"

if op read "$REF" >/dev/null 2>&1; then
    op read "$REF" | python3 -c '
import base64, json, sys
token = sys.stdin.read().strip()
if not token:
    sys.exit("empty token")
json.dump({"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
           "metadata": {"name": "motd-writer", "namespace": "sb-agents"},
           "data": {"MT_MOTD_TOKEN": base64.b64encode(token.encode()).decode()}}, sys.stdout)
' | kubectl --context "$CONTEXT" apply -f - >/dev/null
    echo "motd-writer: from 1Password"
else
    echo "motd-writer: skipped (no 1Password item $REF yet; MOTD can't read or save picks)"
fi
