#!/usr/bin/env bash
# Install or upgrade fleetctl on the Rocky Linux control server. Run as root from this folder:
#
#   sudo bash install-rocky.sh                         # Tailscale only (default)
#   sudo bash install-rocky.sh --domain fleet.example.com [--email you@example.com]
#                                                      # also public over HTTPS with a Let's Encrypt cert
#   sudo bash install-rocky.sh --no-domain             # go back to Tailscale only
#
# Public access can also be set up afterwards from the web UI (Settings > Let's Encrypt).
# The domain and email are saved in /etc/fleetctl.env, so later runs keep them without the flags.
# Either way, fleetctl only ever reaches the managed servers over Tailscale.
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "Run as root (sudo bash install-rocky.sh)"; exit 1; }

APP=/var/www/html/fleetctrl
OLD_APP=/opt/fleetctl   # earlier installs lived here; data is moved over below
ENV=/etc/fleetctl.env
SRC="$(cd "$(dirname "$0")" && pwd)"
HELPER=/usr/local/libexec/fleetctl-webaccess

env_get() { [ -f "$ENV" ] && sed -n "s/^$1=//p" "$ENV" | tail -n1 || true; }
env_set() {   # env_set KEY VALUE  (VALUE "" removes the line)
  sed -i "/^$1=/d" "$ENV"
  [ -z "$2" ] || echo "$1=$2" >> "$ENV"
}

DOMAIN="$(env_get FLEETCTL_DOMAIN)"; LE_EMAIL="$(env_get FLEETCTL_LE_EMAIL)"
while [ $# -gt 0 ]; do
  case "$1" in
    --domain)    DOMAIN="${2:-}"; shift 2 ;;
    --email)     LE_EMAIL="${2:-}"; shift 2 ;;
    --no-domain) DOMAIN=""; shift ;;
    *) echo "Unknown option: $1  (use --domain NAME, --email ADDRESS or --no-domain)"; exit 1 ;;
  esac
done
DOMAIN="${DOMAIN,,}"
if [ -n "$DOMAIN" ] && ! [[ "$DOMAIN" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]]; then
  echo "'$DOMAIN' is not a valid domain name"; exit 1
fi
if [ -n "$LE_EMAIL" ] && ! [[ "$LE_EMAIL" =~ ^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,63}$ ]]; then
  echo "'$LE_EMAIL' is not a valid email address"; exit 1
fi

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
FLEETCTL_PARALLEL=10
EOF
  NEW_PASS="$PASS"
fi
chmod 600 "$ENV"
env_set FLEETCTL_DATA "$APP/data"
env_set FLEETCTL_DOMAIN "$DOMAIN"
env_set FLEETCTL_LE_EMAIL "$LE_EMAIL"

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

# ---- root helper for public HTTPS, and the watcher that lets the web UI ask for changes.
# The helper lives outside $APP and is root-owned, so the fleetctl user can't change what runs as root.
echo "==> Installing the web access helper"
install -o root -g root -m 755 "$SRC/fleetctl-webaccess.sh" "$HELPER"
command -v restorecon >/dev/null && restorecon "$HELPER"
cat > /etc/systemd/system/fleetctl-webaccess.service <<EOF
[Unit]
Description=fleetctl - apply web access (HTTPS) changes requested in the UI

[Service]
Type=oneshot
ExecStart=$HELPER request
EOF
cat > /etc/systemd/system/fleetctl-webaccess.path <<EOF
[Unit]
Description=fleetctl - watch for web access changes requested in the UI

[Path]
PathExists=$APP/data/web-access-request.json

[Install]
WantedBy=multi-user.target
EOF

# ---- firewall: the tailscale0 interface gets its own zone that allows the UI
if systemctl is-active --quiet firewalld; then
  echo "==> Configuring the firewall"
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

systemctl daemon-reload
systemctl enable fleetctl
systemctl enable --now fleetctl-webaccess.path

# Starts (or restarts) fleetctl and sets up nginx + Let's Encrypt when a domain is set.
"$HELPER" apply

echo
DOMAIN="$(env_get FLEETCTL_DOMAIN)"
if [ -n "$DOMAIN" ] && [ -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]; then
  echo "fleetctl is running:  https://$DOMAIN   (and http://$TS_IP from your tailnet)"
else
  echo "fleetctl is running:  http://$TS_IP   (from your tailnet; public HTTPS can be set up in Settings > Let's Encrypt)"
fi
if [ -n "${NEW_PASS:-}" ]; then
  echo "First login:  admin / $NEW_PASS   (you'll set up two-factor sign-in, then change the password: avatar menu > Change password)"
else
  echo "Sign in with your existing fleetctl user (manage users under Settings > Users)"
fi
echo
echo "Public key to put on each managed server:"
cat "$APP/data/id_ed25519.pub"
