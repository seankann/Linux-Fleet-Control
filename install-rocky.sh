#!/usr/bin/env bash
# Install or upgrade fleetctl on the Rocky Linux control server. Run as root from this folder:
#
#   sudo bash install-rocky.sh                         # Tailscale only (default)
#   sudo bash install-rocky.sh --domain fleet.example.com [--email you@example.com]
#                                                      # also public over HTTPS with a Let's Encrypt cert
#   sudo bash install-rocky.sh --no-domain             # go back to Tailscale only
#
# The domain and email are saved in /etc/fleetctl.env, so later runs keep them without repeating the flags.
# Either way, fleetctl only ever reaches the managed servers over Tailscale.
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "Run as root (sudo bash install-rocky.sh)"; exit 1; }

APP=/var/www/html/fleetctrl
OLD_APP=/opt/fleetctl   # earlier installs lived here; data is moved over below
ENV=/etc/fleetctl.env
SRC="$(cd "$(dirname "$0")" && pwd)"
INTERNAL_PORT=8008       # fleetctl behind nginx; already an http_port_t port in SELinux, so nginx may connect
ACME_ROOT=/var/www/letsencrypt
NGINX_SITE=/etc/nginx/conf.d/fleetctl.conf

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
if [ -n "$DOMAIN" ] && ! [[ "$DOMAIN" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$ ]]; then
  echo "'$DOMAIN' is not a valid domain name"; exit 1
fi
if [ -n "$LE_EMAIL" ] && ! [[ "$LE_EMAIL" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]]; then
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
if [ -n "$DOMAIN" ]; then
  dnf install -y epel-release      # certbot lives in EPEL
  dnf install -y nginx certbot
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
if [ -n "$DOMAIN" ]; then
  env_set FLEETCTL_BIND 127.0.0.1; env_set FLEETCTL_PORT "$INTERNAL_PORT"   # only nginx talks to it
else
  env_set FLEETCTL_BIND "$TS_IP";  env_set FLEETCTL_PORT 80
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

# ---------------------------------------------------------------- firewall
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
  PUBZONE="$(firewall-cmd --get-default-zone)"
  if [ -n "$DOMAIN" ]; then
    # Public web access: 80 (Let's Encrypt + redirect to HTTPS) and 443 on the normal network.
    firewall-cmd --permanent --zone=tailscale --add-service=https >/dev/null
    firewall-cmd --permanent --zone="$PUBZONE" --add-service=http --add-service=https >/dev/null
  else
    firewall-cmd --permanent --zone=tailscale --remove-service=https >/dev/null 2>&1 || true
    firewall-cmd --permanent --zone="$PUBZONE" --remove-service=http --remove-service=https >/dev/null 2>&1 || true
  fi
  firewall-cmd --reload >/dev/null
fi

# ---------------------------------------------------------------- ports
# Something other than our nginx must not hold the ports we need.
NEED_PORTS="80"; [ -n "$DOMAIN" ] && NEED_PORTS="80 443"
if [ -z "$DOMAIN" ] && [ -f "$NGINX_SITE" ]; then
  echo "==> Turning off public web access (nginx)"
  rm -f "$NGINX_SITE"
  systemctl disable --now nginx 2>/dev/null || true
fi
OURS='^$'; [ -n "$DOMAIN" ] && OURS='"nginx"'   # with a domain, nginx on these ports is our own
for p in $NEED_PORTS; do
  if ss -Hltnp "sport = :$p" | grep -v "$OURS" | grep -q .; then
    echo "Port $p is already in use on this machine:"
    ss -Hltnp "sport = :$p"
    echo "Stop or reconfigure that service (e.g. 'systemctl disable --now httpd'), then run this script again."
    exit 1
  fi
done

systemctl daemon-reload
systemctl enable --now fleetctl
systemctl restart fleetctl

# ---------------------------------------------------------------- public HTTPS (nginx + Let's Encrypt)
CERT_OK=""
if [ -n "$DOMAIN" ]; then
  CERT="/etc/letsencrypt/live/$DOMAIN"
  mkdir -p "$ACME_ROOT"
  command -v restorecon >/dev/null && restorecon -R "$ACME_ROOT"
  [ -f /etc/nginx/nginx.conf.rpm-orig ] || cp -a /etc/nginx/nginx.conf /etc/nginx/nginx.conf.rpm-orig
  V6=""; [ -f /proc/net/if_inet6 ] && V6=1

  # Our own nginx.conf: the stock one has a default server on port 80 that would clash with ours.
  cat > /etc/nginx/nginx.conf <<'EOF'
# Managed by fleetctl's install-rocky.sh (the original is in nginx.conf.rpm-orig).
user nginx;
worker_processes auto;
error_log /var/log/nginx/error.log notice;
pid /run/nginx.pid;
include /usr/share/nginx/modules/*.conf;
events { worker_connections 1024; }
http {
    log_format main '$remote_addr - $remote_user [$time_local] "$request" $status $body_bytes_sent '
                    '"$http_referer" "$http_user_agent"';
    access_log /var/log/nginx/access.log main;
    sendfile on;
    tcp_nopush on;
    keepalive_timeout 65;
    types_hash_max_size 4096;
    server_tokens off;
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    include /etc/nginx/conf.d/*.conf;
}
EOF

  cat > /etc/nginx/fleetctl-proxy.conf <<EOF
# Managed by fleetctl's install-rocky.sh.
proxy_pass http://127.0.0.1:$INTERNAL_PORT;
proxy_http_version 1.1;
proxy_set_header Connection "";
proxy_set_header Host \$host;
# Overwrite (never append to) what the client sent, so the sign-in limits see the real address.
proxy_set_header X-Forwarded-For \$remote_addr;
proxy_set_header X-Forwarded-Proto \$scheme;
proxy_read_timeout 120s;
EOF

  write_site() {   # write_site with-https|http-only
    {
      echo "# Managed by fleetctl's install-rocky.sh. Rerun the installer instead of editing this file."
      echo "limit_req_zone \$binary_remote_addr zone=fleetctl_login:10m rate=10r/m;"
      echo "# Tailscale addresses. WireGuard already encrypts that traffic, so plain HTTP is fine there."
      echo "geo \$fleetctl_tailnet { default 0; 100.64.0.0/10 1; fd7a:115c:a1e0::/48 1; }"
      cat <<EOF

server {
    listen 80 default_server;
    ${V6:+listen [::]:80 default_server;}
    server_name _;
    location ^~ /.well-known/acme-challenge/ { root $ACME_ROOT; default_type text/plain; }
    # No nested locations here on purpose: nginx doesn't apply this "if" inside nested ones, and every
    # non-Tailscale request (sign-in included) must be sent to HTTPS rather than served over plain HTTP.
    location / {
        if (\$fleetctl_tailnet = 0) { $( [ "$1" = with-https ] && echo "return 301 https://$DOMAIN\$request_uri;" || echo "return 503;" ) }
        include /etc/nginx/fleetctl-proxy.conf;
    }
}
EOF
      if [ "$1" = with-https ]; then
        cat <<EOF

# Refuse TLS for any other name (scanners hitting the bare IP get nothing).
server {
    listen 443 ssl default_server;
    ${V6:+listen [::]:443 ssl default_server;}
    ssl_reject_handshake on;
}

server {
    listen 443 ssl;
    ${V6:+listen [::]:443 ssl;}
    http2 on;
    server_name $DOMAIN;
    ssl_certificate     $CERT/fullchain.pem;
    ssl_certificate_key $CERT/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;
    ssl_session_cache shared:fleetctl_tls:10m;
    ssl_session_timeout 1d;
    add_header Strict-Transport-Security "max-age=31536000" always;
    add_header X-Frame-Options DENY always;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy same-origin always;
    location = /api/login { limit_req zone=fleetctl_login burst=10 nodelay; include /etc/nginx/fleetctl-proxy.conf; }
    location ^~ /api/login/ { limit_req zone=fleetctl_login burst=10 nodelay; include /etc/nginx/fleetctl-proxy.conf; }
    location / { include /etc/nginx/fleetctl-proxy.conf; }
}
EOF
      fi
    } > "$NGINX_SITE"
    nginx -t -q
  }

  echo "==> Starting nginx for $DOMAIN"
  if [ -f "$CERT/fullchain.pem" ]; then write_site with-https; else write_site http-only; fi
  systemctl enable --now nginx
  systemctl reload nginx

  if [ ! -f "$CERT/fullchain.pem" ]; then
    RESOLVED="$(getent ahostsv4 "$DOMAIN" | awk 'NR==1{print $1}')"
    if [ -z "$RESOLVED" ]; then
      echo "!! $DOMAIN doesn't resolve yet, so no certificate was requested."
      echo "   Create a DNS A record for it pointing at your public IP, then run this script again."
    else
      echo "==> Requesting a Let's Encrypt certificate for $DOMAIN (resolves to $RESOLVED)"
      if certbot certonly --webroot -w "$ACME_ROOT" -d "$DOMAIN" --non-interactive --agree-tos \
           $( [ -n "$LE_EMAIL" ] && echo "--email $LE_EMAIL" || echo "--register-unsafely-without-email" ) \
           --deploy-hook "systemctl reload nginx"; then
        write_site with-https
        systemctl reload nginx
      else
        echo "!! Let's Encrypt couldn't issue the certificate. Usually that means port 80 isn't reachable from"
        echo "   the internet yet: check the router forwards 80 and 443 to this server, then run this script again."
      fi
    fi
  fi
  if [ -f "$CERT/fullchain.pem" ]; then
    CERT_OK=1
    systemctl enable --now certbot-renew.timer   # renews ~30 days before expiry, then reloads nginx
  fi
fi

echo
if [ -n "$DOMAIN" ]; then
  [ -n "$CERT_OK" ] && echo "fleetctl is running:  https://$DOMAIN   (and http://$TS_IP from your tailnet)" \
                    || echo "fleetctl is running:  http://$TS_IP   (tailnet only until the certificate for $DOMAIN is issued)"
else
  echo "fleetctl is running:  http://$TS_IP   (reachable only from your tailnet)"
fi
if [ -n "${NEW_PASS:-}" ]; then
  echo "First login:  admin / $NEW_PASS   (you'll set up two-factor sign-in, then change the password: avatar menu > Change password)"
else
  echo "Sign in with your existing fleetctl user (manage users on the Users page)"
fi
echo
echo "Public key to put on each managed server:"
cat "$APP/data/id_ed25519.pub"
