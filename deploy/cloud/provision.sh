#!/bin/bash
# First boot only, on a new, isolated Noble VM with a working key-based sudo login.
set -euo pipefail
umask 022
[[ $EUID == 0 && $# == 3 && $1 == --confirm-fresh-host ]] || {
    echo "Usage: sudo bash provision.sh --confirm-fresh-host ADMIN_USER ADMIN_CIDR" >&2
    exit 2
}
grep -qx 'VERSION_CODENAME=noble' /etc/os-release
grep -qx 'ID=ubuntu' /etc/os-release
[[ $(dpkg --print-architecture) == amd64 ]]
admin=$2
[[ $admin =~ ^[a-z_][a-z0-9_-]*$ && $admin != root && $admin != nex-ai ]]
[[ $(id -u "$admin") != 0 && -s $(getent passwd "$admin" | cut -d: -f6)/.ssh/authorized_keys ]]
network=$(python3 -I -B "$(dirname "$0")/render.py" network "$3")
if [[ -e /opt/nex-ai || -e /etc/nex-ai || -e /etc/nginx || -e /var/lib/nex-ai ]] ||
    id nex-ai >/dev/null 2>&1; then
    echo "Use a fresh host; refusing to replace existing service or state" >&2
    exit 1
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl gnupg ufw openssh-server apparmor apparmor-utils \
    python3-venv restic certbot sqlite3 logrotate
aa-enabled
# The outer security group must already restrict ingress to this admin network.
if ufw status | grep -q '^Status: active' || ufw show added | grep -q '^ufw '; then
    echo "Existing firewall policy requires manual review" >&2
    exit 1
fi
ufw default deny incoming
ufw default allow outgoing
ufw allow from "$network" to any port 22 proto tcp
ufw --force enable
ufw status verbose

sshfile=/etc/ssh/sshd_config.d/00-nex-ai.conf
[[ ! -e $sshfile ]]
cat > "$sshfile" <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AuthenticationMethods publickey
X11Forwarding no
AllowAgentForwarding no
MaxAuthTries 3
EOF
if ! sshd -t || ! sshd -T | grep -Fx 'authenticationmethods publickey' ||
    ! sshd -T | grep -Fx 'permitrootlogin no'; then
    rm "$sshfile"
    exit 1
fi
systemctl reload ssh

# Ubuntu 24.04's default Nginx predates "http2 on". Pin trust to nginx.org keys.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsS --proto '=https' https://nginx.org/keys/nginx_signing.key -o "$tmp/nginx.asc"
gpg --batch --homedir "$tmp" --import "$tmp/nginx.asc"
gpg --batch --homedir "$tmp" --export \
    8540A6F18833A80E9C1653A42FD21310B49F6B46 \
    573BFD6B3D8FBC641079A6ABABF5BD827BD9BF62 \
    9E9BE90EACBCDE69FE9B204CBCDCD8A38D88A2B3 > /usr/share/keyrings/nex-nginx.gpg
test -s /usr/share/keyrings/nex-nginx.gpg
echo 'deb [signed-by=/usr/share/keyrings/nex-nginx.gpg] https://nginx.org/packages/ubuntu noble nginx' \
    > /etc/apt/sources.list.d/nex-nginx.list
apt-get update
apt-get install -y nginx
dpkg --compare-versions "$(nginx -v 2>&1 | cut -d/ -f2)" ge 1.25.1
systemctl disable --now nginx
mv /etc/nginx/conf.d/default.conf /etc/nginx/default.conf.dist

useradd --system --user-group --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin nex-ai
install -d -m 0755 /opt/nex-ai
install -d -m 0700 /etc/nex-ai
install -d -o nex-ai -g nex-ai -m 0700 /var/lib/nex-ai /var/lib/nex-ai-backups
bash "$(dirname "$0")/python.sh"
echo "Test a second SSH login now. HTTP and HTTPS remain closed."
