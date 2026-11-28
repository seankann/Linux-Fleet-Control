#!/usr/bin/env bash
# Install fleetctl on the Rocky Linux control server. Run as root from this folder:  sudo bash install-rocky.sh
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "Run as root (sudo bash install-rocky.sh)"; exit 1; }

APP=/var/www/html/fleetctrl
OLD_APP=/opt/fleetctl   # earlier installs lived here; data is moved over below
ENV=/etc/fleetctl.env
SRC="$(cd "$(dirname "$0")" && pwd)"

command -v tailscale >/dev/null || { echo "Tailscale is not installed. See https://tailscale.com/download/linux/rhel"; exit 1; }
TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
[ -n "$TS_IP" ] || { echo "Tailscale is not up (no 100.x address). Run 'tailscale up' first."; exit 1; }

echo "==> Installing packages"
dnf install -y python3 openssh-clients openssl policycoreutils-python-utils
# Rocky 10 ships Python 3.12; Rocky 9 ships 3.9, so install 3.11 alongside it there.
if python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  PY=python3
else
  dnf install -y python3.11
  PY=python3.11
fi

echo "==> Creating service user and files"
id fleetctl >/dev/null 2>&1 || useradd --system --home-dir "$APP" --shell /sbin/nologin fleetctl
systemctl stop fleetctl 2>/dev/null || true   # restarted at the end; also needed for usermod and the data move
if [ "$(getent passwd fleetctl | cut -d: -f6)" != "$APP" ]; then
  usermod --home "$APP" fleetctl
fi
mkdir -p "$APP/data" "$APP/static"

# Move the database and SSH key over from an earlier /opt/fleetctl install.
if [ -d "$OLD_APP/data" ] && [ ! -f "$APP/data/fleetctl.db" ]; then
  echo "==> Moving data from $OLD_APP/data to $APP/data"
  cp -a "$OLD_APP/data/." "$APP/data/"
fi
[ -f "$ENV" ] && sed -i -e "s|^FLEETCTL_DATA=.*|FLEETCTL_DATA=$APP/data|" \
                        -e "s|^FLEETCTL_PORT=8080$|FLEETCTL_PORT=80|" "$ENV"
install -m 644 "$SRC/app.py" "$SRC/requirements.txt" "$APP/"
rm -rf "$APP/static" && cp -r "$SRC/static" "$APP/static"   # pages + vendored Tabler (no CDN)

[ -d "$APP/venv" ] || "$PY" -m venv "$APP/venv"
"$APP/venv/bin/pip" install --quiet --upgrade pip
"$APP/venv/bin/pip" install --quiet -r "$APP/requirements.txt"

if [ ! -f "$APP/data/id_ed25519" ]; then
  echo "==> Generating SSH key for connecting to managed servers"
  ssh-keygen -q -t ed25519 -N "" -C "fleetctl@$(hostname -s)" -f "$APP/data/id_ed25519"
fi
chown -R fleetctl:fleetctl "$APP"
# $APP sits in the web root: keep it unreadable to the web server (apache/nginx) so the
# SSH key and database can never be served, even if a web server is running.
chmod 750 "$APP"; chmod 700 "$APP/data"; chmod 600 "$APP/data/id_ed25519"

# Files under /var/www/html get the httpd_sys_content_t label, which systemd may not
# be allowed to execute. Label the venv's binaries as normal executables.
if command -v selinuxenabled >/dev/null && selinuxenabled; then
  echo "==> Setting SELinux labels"
  semanage fcontext -a -t bin_t "$APP/venv/bin(/.*)?" 2>/dev/null \
    || semanage fcontext -m -t bin_t "$APP/venv/bin(/.*)?"
  restorecon -R "$APP"
fi

if [ ! -f "$ENV" ]; then
  PASS="$(openssl rand -base64 18 | tr -d '/+=')"
  cat > "$ENV" <<EOF
FLEETCTL_USER=admin
FLEETCTL_PASSWORD=$PASS
FLEETCTL_BIND=$TS_IP
FLEETCTL_PORT=80
FLEETCTL_PARALLEL=10
FLEETCTL_DATA=$APP/data
EOF
  chmod 600 "$ENV"
  NEW_PASS="$PASS"
fi

cat > /etc/systemd/system/fleetctl.service <<EOF
[Unit]
Description=fleetctl - server update console
After=network-online.target tailscaled.service
Wants=network-online.target tailscaled.service

[Service]
User=fleetctl
Group=fleetctl
EnvironmentFile=$ENV
WorkingDirectory=$APP
ExecStart=$APP/venv/bin/python $APP/app.py
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$APP/data
PrivateTmp=yes
# Lets the unprivileged fleetctl user listen on port 80 (ports below 1024 normally need root).
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE

[Install]
WantedBy=multi-user.target
EOF

if systemctl is-active --quiet firewalld; then
  echo "==> Opening port 80 on the tailscale0 interface only"
  OLDZONE="$(firewall-cmd --get-zone-of-interface=tailscale0 2>/dev/null || firewall-cmd --get-default-zone)"
  if [ "$OLDZONE" != "tailscale" ]; then
    # Give tailscale0 its own zone, carrying over what it allowed before (ssh, cockpit, ...) so nothing loses access.
    firewall-cmd --permanent --new-zone=tailscale >/dev/null 2>&1 || true
    for s in $(firewall-cmd --permanent --zone="$OLDZONE" --list-services); do
      firewall-cmd --permanent --zone=tailscale --add-service="$s" >/dev/null; done
    for p in $(firewall-cmd --permanent --zone="$OLDZONE" --list-ports); do
      firewall-cmd --permanent --zone=tailscale --add-port="$p" >/dev/null; done
    firewall-cmd --permanent --zone=tailscale --add-service=ssh >/dev/null
    firewall-cmd --permanent --zone=tailscale --change-interface=tailscale0 >/dev/null
  fi
  firewall-cmd --permanent --zone=tailscale --remove-port=8080/tcp >/dev/null 2>&1 || true   # from older installs
  firewall-cmd --permanent --zone=tailscale --add-service=http >/dev/null
  firewall-cmd --reload >/dev/null
fi

# Port 80 must be free. A web server (httpd/nginx) listening on all addresses would block fleetctl.
systemctl stop fleetctl 2>/dev/null || true
if ss -Hltn 'sport = :80' | grep -q .; then
  echo "Port 80 is already in use on this machine:"
  ss -Hltnp 'sport = :80'
  echo "Stop or reconfigure that service (e.g. 'systemctl disable --now httpd'), then run this script again."
  exit 1
fi

systemctl daemon-reload
systemctl enable --now fleetctl
systemctl restart fleetctl

echo
echo "fleetctl is running:  http://$TS_IP   (reachable only from your tailnet)"
if [ -n "${NEW_PASS:-}" ]; then
  echo "First login:  admin / $NEW_PASS   (change it in the UI: avatar menu > Change password)"
else
  echo "Sign in with your existing fleetctl user (manage users on the Users page)"
fi
echo
echo "Public key to put on each managed server:"
cat "$APP/data/id_ed25519.pub"
