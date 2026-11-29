#!/usr/bin/env bash
# fleetctl-webaccess: switch fleetctl between Tailscale-only and public HTTPS (nginx + Let's Encrypt).
# Installed root-only at /usr/local/libexec/fleetctl-webaccess by install-rocky.sh. Runs as root.
#
#   fleetctl-webaccess apply           apply FLEETCTL_DOMAIN / FLEETCTL_LE_EMAIL from /etc/fleetctl.env
#   fleetctl-webaccess request         apply a change requested from the web UI (run by fleetctl-webaccess.path)
#   fleetctl-webaccess refresh-status  just update the status the UI shows (run after each renewal)
#
# The web UI can only drop a small JSON request ({"domain": ..., "email": ...}) in the data folder.
# This script validates both values strictly and never runs anything taken from the request.
set -eEuo pipefail   # -E: the ERR trap also fires inside functions
[ "$EUID" -eq 0 ] || { echo "Run as root"; exit 1; }

ENV=/etc/fleetctl.env
APP=/var/www/html/fleetctrl
REQ="$APP/data/web-access-request.json"
STATE=/var/lib/fleetctl-webaccess          # root-owned, readable by fleetctl: status + last log
STATUS="$STATE/status.json"
LOG="$STATE/last-run.log"
INTERNAL_PORT=8008        # fleetctl behind nginx; already an http_port_t port in SELinux, so nginx may connect
ACME_ROOT=/var/www/letsencrypt
NGINX_SITE=/etc/nginx/conf.d/fleetctl.conf
SELF=/usr/local/libexec/fleetctl-webaccess
DOMAIN_RE='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$'
EMAIL_RE='^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,63}$'

mkdir -p "$STATE"; chmod 755 "$STATE"

env_get() { [ -f "$ENV" ] && sed -n "s/^$1=//p" "$ENV" | tail -n1 || true; }
env_set() {   # env_set KEY VALUE  (VALUE "" removes the line)
  sed -i "/^$1=/d" "$ENV"
  [ -z "$2" ] || echo "$1=$2" >> "$ENV"
}

# write_status STATE MESSAGE: atomically write the JSON the web UI reads.
write_status() {
  local domain email expires="" timer=false
  domain="$(env_get FLEETCTL_DOMAIN)"; email="$(env_get FLEETCTL_LE_EMAIL)"
  if [ -n "$domain" ] && [ -f "/etc/letsencrypt/live/$domain/fullchain.pem" ]; then
    expires="$(date -d "$(openssl x509 -enddate -noout -in "/etc/letsencrypt/live/$domain/fullchain.pem" | cut -d= -f2)" +%s 2>/dev/null || true)"
  fi
  systemctl is-active --quiet certbot-renew.timer 2>/dev/null && timer=true
  /usr/bin/python3 -I - "$STATUS" "$1" "$2" "$domain" "$email" "$expires" "$timer" <<'PY'
import json, os, sys, time
path, state, msg, domain, email, expires, timer = sys.argv[1:]
data = {"state": state, "message": msg, "domain": domain, "email": email,
        "cert_expires": int(expires) if expires else None, "renew_timer": timer == "true", "updated": time.time()}
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(data, f)
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
}

# read_request: print "domain<TAB>email" from the UI's request file, validated; remove the file.
read_request() {
  /usr/bin/python3 -I - "$REQ" "$DOMAIN_RE" "$EMAIL_RE" <<'PY'
import json, os, re, sys
path, dom_re, mail_re = sys.argv[1:]
try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)   # never follow a symlink planted in the data folder
    with os.fdopen(fd) as f:
        raw = f.read(4096)
except OSError:
    sys.exit("no request")
finally:
    try:
        os.unlink(path)
    except OSError:
        pass
try:
    req = json.loads(raw)
    domain = str(req.get("domain") or "").strip().lower()
    email = str(req.get("email") or "").strip()
except (ValueError, AttributeError):
    sys.exit("the request was not valid")
if domain and not re.fullmatch(dom_re, domain):
    sys.exit("the domain name is not valid")
if email and not re.fullmatch(mail_re, email):
    sys.exit("the email address is not valid")
print(f"{domain}\t{email}")
PY
}

port_users() {   # port_users PORT IGNORE_REGEX: print listeners on PORT other than IGNORE
  ss -Hltnp "sport = :$1" | grep -vE "$2" || true
}

restart_fleetctl() {
  systemctl restart fleetctl
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    ss -Hltn "sport = :$(env_get FLEETCTL_PORT)" | grep -q . && return 0
  done
  echo "!! fleetctl did not start listening on port $(env_get FLEETCTL_PORT). Recent log:"
  journalctl -u fleetctl -n 15 --no-pager || true
  return 1
}

write_nginx() {   # write_nginx with-https|http-only
  local domain="$1" mode="$2" cert="/etc/letsencrypt/live/$1" v6=""
  [ -f /proc/net/if_inet6 ] && v6=1
  [ -f /etc/nginx/nginx.conf.rpm-orig ] || cp -a /etc/nginx/nginx.conf /etc/nginx/nginx.conf.rpm-orig

  # Our own nginx.conf: the stock one has a default server on port 80 that would clash with ours.
  cat > /etc/nginx/nginx.conf <<'EOF'
# Managed by fleetctl-webaccess (the original is in nginx.conf.rpm-orig).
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
# Managed by fleetctl-webaccess.
proxy_pass http://127.0.0.1:$INTERNAL_PORT;
proxy_http_version 1.1;
proxy_set_header Connection "";
proxy_set_header Host \$host;
# Overwrite (never append to) what the client sent, so the sign-in limits see the real address.
proxy_set_header X-Forwarded-For \$remote_addr;
proxy_set_header X-Forwarded-Proto \$scheme;
proxy_read_timeout 120s;
EOF

  {
    echo "# Managed by fleetctl-webaccess. Change it from fleetctl (Settings > Let's Encrypt), not by hand."
    echo "limit_req_zone \$binary_remote_addr zone=fleetctl_login:10m rate=10r/m;"
    echo "# Tailscale addresses. WireGuard already encrypts that traffic, so plain HTTP is fine there."
    echo "geo \$fleetctl_tailnet { default 0; 100.64.0.0/10 1; fd7a:115c:a1e0::/48 1; }"
    cat <<EOF

server {
    listen 80 default_server;
    ${v6:+listen [::]:80 default_server;}
    server_name _;
    location ^~ /.well-known/acme-challenge/ { root $ACME_ROOT; default_type text/plain; }
    # No nested locations here on purpose: nginx doesn't apply this "if" inside nested ones, and every
    # non-Tailscale request (sign-in included) must be sent to HTTPS rather than served over plain HTTP.
    location / {
        if (\$fleetctl_tailnet = 0) { $( [ "$mode" = with-https ] && echo "return 301 https://$domain\$request_uri;" || echo "return 503;" ) }
        include /etc/nginx/fleetctl-proxy.conf;
    }
}
EOF
    if [ "$mode" = with-https ]; then
      cat <<EOF

# Refuse TLS for any other name (scanners hitting the bare IP get nothing).
server {
    listen 443 ssl default_server;
    ${v6:+listen [::]:443 ssl default_server;}
    ssl_reject_handshake on;
}

server {
    listen 443 ssl;
    ${v6:+listen [::]:443 ssl;}
    http2 on;
    server_name $domain;
    ssl_certificate     $cert/fullchain.pem;
    ssl_certificate_key $cert/privkey.pem;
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

firewall() {   # firewall public|tailscale
  systemctl is-active --quiet firewalld || return 0
  local pub; pub="$(firewall-cmd --get-default-zone)"
  if [ "$1" = public ]; then
    firewall-cmd --permanent --zone=tailscale --add-service=https >/dev/null
    firewall-cmd --permanent --zone="$pub" --add-service=http --add-service=https >/dev/null
  else
    firewall-cmd --permanent --zone=tailscale --remove-service=https >/dev/null 2>&1 || true
    firewall-cmd --permanent --zone="$pub" --remove-service=http --remove-service=https >/dev/null 2>&1 || true
  fi
  firewall-cmd --reload >/dev/null
}

# apply: make the system match FLEETCTL_DOMAIN / FLEETCTL_LE_EMAIL. Sets the status as it goes.
apply() {
  local domain email ts_ip
  domain="$(env_get FLEETCTL_DOMAIN)"; email="$(env_get FLEETCTL_LE_EMAIL)"
  ts_ip="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
  [ -n "$ts_ip" ] || { echo "!! Tailscale is not up (no 100.x address)."; write_status error "Tailscale is not up on the control server."; return 1; }

  if [ -z "$domain" ]; then
    echo "==> Tailscale only: fleetctl listens on $ts_ip port 80"
    if [ -f "$NGINX_SITE" ]; then
      rm -f "$NGINX_SITE"
      systemctl disable --now nginx 2>/dev/null || true
    fi
    firewall tailscale
    if [ -n "$(port_users 80 '"python"')" ]; then
      echo "!! Port 80 is in use:"; port_users 80 '"python"'
      write_status error "Port 80 is in use by another program on the control server."; return 1
    fi
    env_set FLEETCTL_BIND "$ts_ip"; env_set FLEETCTL_PORT 80
    restart_fleetctl || { write_status error "fleetctl didn't start on port 80. See the log below."; return 1; }
    write_status ok "Tailscale only."
    return 0
  fi

  echo "==> Public HTTPS for $domain"
  write_status running "Installing nginx and certbot…"
  rpm -q epel-release >/dev/null 2>&1 || dnf install -y epel-release   # certbot lives in EPEL
  rpm -q nginx certbot >/dev/null 2>&1 || dnf install -y nginx certbot

  if [ "$(env_get FLEETCTL_BIND)" != 127.0.0.1 ] || [ "$(env_get FLEETCTL_PORT)" != "$INTERNAL_PORT" ]; then
    echo "==> Moving fleetctl behind nginx (127.0.0.1:$INTERNAL_PORT)"
    env_set FLEETCTL_BIND 127.0.0.1; env_set FLEETCTL_PORT "$INTERNAL_PORT"
    restart_fleetctl || { write_status error "fleetctl didn't start on port $INTERNAL_PORT. See the log below."; return 1; }
  fi
  for p in 80 443; do
    if [ -n "$(port_users "$p" '"nginx"')" ]; then
      echo "!! Port $p is in use:"; port_users "$p" '"nginx"'
      write_status error "Port $p is in use by another program on the control server."; return 1
    fi
  done
  firewall public

  mkdir -p "$ACME_ROOT"
  command -v restorecon >/dev/null && restorecon -R "$ACME_ROOT"
  local cert="/etc/letsencrypt/live/$domain"
  if [ -f "$cert/fullchain.pem" ]; then write_nginx "$domain" with-https; else write_nginx "$domain" http-only; fi
  systemctl enable --now nginx
  systemctl reload nginx

  if [ ! -f "$cert/fullchain.pem" ]; then
    local resolved
    resolved="$(getent ahostsv4 "$domain" | awk 'NR==1{print $1}')"
    if [ -z "$resolved" ]; then
      echo "!! $domain doesn't resolve yet, so no certificate was requested."
      write_status waiting "$domain doesn't resolve yet. Create a DNS A record pointing at your public IP, then click Apply again."
      return 0
    fi
    echo "==> Requesting a Let's Encrypt certificate for $domain (resolves to $resolved)"
    write_status running "Requesting a certificate from Let's Encrypt…"
    local mail_opt=(--register-unsafely-without-email); [ -n "$email" ] && mail_opt=(--email "$email")
    if ! certbot certonly --webroot -w "$ACME_ROOT" -d "$domain" --non-interactive --agree-tos "${mail_opt[@]}" \
         --deploy-hook "systemctl reload nginx; $SELF refresh-status"; then
      echo "!! Let's Encrypt couldn't issue the certificate."
      write_status waiting "Let's Encrypt couldn't reach this server for $domain (it resolves to $resolved). Check the router forwards ports 80 and 443 to it, then click Apply again."
      return 0
    fi
    write_nginx "$domain" with-https
    systemctl reload nginx
  fi
  systemctl enable --now certbot-renew.timer   # renews ~30 days before expiry, then reloads nginx
  write_status ok "Public at https://$domain"
}

# The real work runs as a separate process ("__apply"): bash ignores set -e inside anything that is
# followed by || or piped, so this keeps "stop at the first error" working while the output is logged.
case "${1:-}" in
  __apply)
    trap 'write_status error "Something went wrong. See the log below."' ERR
    apply
    ;;
  apply)
    rc=0; "$0" __apply 2>&1 | tee "$LOG" || rc=$?
    chmod 644 "$LOG"; exit "$rc"
    ;;
  request)
    write_status running "Starting…"   # before the request file goes away, so the UI never sees a gap
    {
      if ! r="$(read_request 2>&1)"; then
        echo "!! Request refused: $r"; write_status error "Request refused: $r"; exit 0
      fi
      env_set FLEETCTL_DOMAIN "${r%%$'\t'*}"; env_set FLEETCTL_LE_EMAIL "${r#*$'\t'}"
      echo "Requested from the web UI at $(date): domain='${r%%$'\t'*}' email='${r#*$'\t'}'"
    } > "$LOG" 2>&1
    write_status running "Applying…"
    "$0" __apply >> "$LOG" 2>&1 || true
    chmod 644 "$LOG"
    ;;
  refresh-status)
    if [ -z "$(env_get FLEETCTL_DOMAIN)" ]; then write_status ok "Tailscale only."
    else write_status ok "Public at https://$(env_get FLEETCTL_DOMAIN)"; fi
    ;;
  *) echo "Usage: $0 apply|request|refresh-status"; exit 1 ;;
esac
