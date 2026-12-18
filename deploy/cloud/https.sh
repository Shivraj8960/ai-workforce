#!/bin/bash
# First certificate only. DNS must already point here. Public HTTPS opens last.
set -euo pipefail
umask 022
[[ $EUID == 0 && $# == 3 && $1 == --confirm-public-https ]] || exit 2
domain=$2
email=$3
[[ -n $email && $email == *@* ]]
site=/etc/nginx/conf.d/nex-ai.conf
render=/opt/nex-ai/current/deploy/cloud/render.py
[[ ! -e $site && ! -e /etc/nginx/conf.d/default.conf ]]
systemctl is-active --quiet nex-ai
systemctl start nex-ai-healthcheck
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
python3 -I -B "$render" acme "$domain" > "$tmp/acme"
python3 -I -B "$render" site "$domain" > "$tmp/site"
install -d -m 0755 /var/lib/nex-acme
install -m 0644 "$tmp/acme" "$site"
nginx -t
systemctl enable --now nginx
ufw allow 80/tcp
certbot certonly --non-interactive --agree-tos --email "$email" --webroot \
    --webroot-path /var/lib/nex-acme --cert-name "$domain" -d "$domain"
install -m 0644 "$tmp/site" "$site"
nginx -t
systemctl reload nginx
install -d /etc/letsencrypt/renewal-hooks/deploy
hook=/etc/letsencrypt/renewal-hooks/deploy/nex-ai
cat > "$hook" <<'EOF'
#!/bin/sh
set -eu
/usr/sbin/nginx -t
/usr/bin/systemctl reload nginx
EOF
chmod 0755 "$hook"
systemctl enable --now certbot.timer
curl -qfsS --noproxy '*' --resolve "$domain:443:127.0.0.1" --max-time 10 \
    "https://$domain/health" | grep -F '"healthy"'
ufw allow 443/tcp
ufw status verbose
