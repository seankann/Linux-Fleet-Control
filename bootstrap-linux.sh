#!/usr/bin/env bash
# Prepare a Linux server to be managed by fleetctl. Run as root on the target:
#   bash bootstrap-linux.sh 'ssh-ed25519 AAAA... fleetctl@control'
# Creates user 'fleetctl' with passwordless sudo that can only log in with the given key.
# Works on Debian/Ubuntu, Rocky/RHEL/Alma/Fedora and openSUSE/SLES.
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "Run as root"; exit 1; }
KEY="${1:-}"
[[ "$KEY" == ssh-* ]] || { echo "Usage: bash $0 '<fleetctl public key>'"; exit 1; }

U=fleetctl
if ! command -v sudo >/dev/null; then
  if   command -v apt-get >/dev/null; then apt-get update -qq && apt-get install -y -qq sudo
  elif command -v dnf     >/dev/null; then dnf install -y -q sudo
  elif command -v yum     >/dev/null; then yum install -y -q sudo
  elif command -v zypper  >/dev/null; then zypper -n -q install sudo
  else echo "sudo is not installed and no known package manager was found"; exit 1
  fi
fi
id "$U" >/dev/null 2>&1 || useradd -m -s /bin/bash "$U"
passwd -l "$U" >/dev/null            # no password login, key only

install -d -m 700 -o "$U" -g "$U" "/home/$U/.ssh"
AK="/home/$U/.ssh/authorized_keys"
touch "$AK"
grep -qxF "$KEY" "$AK" || echo "$KEY" >> "$AK"
chown "$U:$U" "$AK"; chmod 600 "$AK"
command -v restorecon >/dev/null && restorecon -R "/home/$U/.ssh"   # SELinux (RHEL family)

echo "$U ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/fleetctl
chmod 440 /etc/sudoers.d/fleetctl
visudo -cf /etc/sudoers.d/fleetctl >/dev/null

# The SSH service is "ssh" on Debian/Ubuntu and "sshd" elsewhere.
systemctl is-active --quiet ssh || systemctl is-active --quiet sshd \
  || systemctl enable --now sshd 2>/dev/null || systemctl enable --now ssh

echo "Done. Tailscale IP of this server: $(tailscale ip -4 2>/dev/null | head -n1 || echo '(tailscale not up?)')"
echo "Add it in fleetctl with user '$U', then click Test."
