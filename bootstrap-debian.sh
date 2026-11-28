#!/usr/bin/env bash
# Prepare a Debian server to be managed by fleetctl. Run as root on the target:
#   bash bootstrap-debian.sh 'ssh-ed25519 AAAA... fleetctl@control'
# Creates user 'fleetctl' with passwordless sudo that can only log in with the given key.
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "Run as root"; exit 1; }
KEY="${1:-}"
[[ "$KEY" == ssh-* ]] || { echo "Usage: bash $0 '<fleetctl public key>'"; exit 1; }

U=fleetctl
command -v sudo >/dev/null || { apt-get update -qq && apt-get install -y -qq sudo; }
id "$U" >/dev/null 2>&1 || useradd -m -s /bin/bash "$U"
passwd -l "$U" >/dev/null            # no password login, key only

install -d -m 700 -o "$U" -g "$U" "/home/$U/.ssh"
AK="/home/$U/.ssh/authorized_keys"
touch "$AK"
grep -qxF "$KEY" "$AK" || echo "$KEY" >> "$AK"
chown "$U:$U" "$AK"; chmod 600 "$AK"

echo "$U ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/fleetctl
chmod 440 /etc/sudoers.d/fleetctl
visudo -cf /etc/sudoers.d/fleetctl >/dev/null

systemctl is-active --quiet ssh || systemctl enable --now ssh

echo "Done. Tailscale IP of this server: $(tailscale ip -4 2>/dev/null | head -n1 || echo '(tailscale not up?)')"
echo "Add it in fleetctl with user '$U', then click Test."
