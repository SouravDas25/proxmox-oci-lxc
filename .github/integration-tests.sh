#!/usr/bin/env bash
# Installs pve-oci like a user does, and runs its tests against the Proxmox VE that
# workflows/integration.yml has started. ENDPOINT and SSH_KEY are outputs of that step.
set -euo pipefail
cd "$(dirname "$0")/.."

address=${ENDPOINT#https://}
address=${address%/}
port=$((${address##*:} + 100))  # SSH is forwarded 100 ports above the API
export PVE_TEST_HOST=$address
export PVE_TEST_SSH="ssh -i $SSH_KEY -p $port -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR root@127.0.0.1"

$PVE_TEST_SSH pveversion -v | grep -E '^(proxmox-ve|pve-manager|pve-container|pve-firewall|lxc-pve):'
bash install.sh
pip install --quiet pytest
pytest pve-oci-upgrade/tests -v --durations=0
