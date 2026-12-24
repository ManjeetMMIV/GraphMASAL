#!/usr/bin/env bash
# Set up COMPASS on an Oracle Cloud Always Free Ubuntu VM. Safe to run again.
#
#   bash deploy/oracle/setup.sh compass-yourname.duckdns.org
#   bash deploy/oracle/setup.sh            # no domain: uses <public-ip>.sslip.io
#
# Run it from inside the cloned repo, after copying your .env to the repo root.
# See deploy/oracle/README.md for the whole walk-through.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/deploy/oracle/docker-compose.yml"
DOMAIN_ENV="$REPO_ROOT/deploy/oracle/.env"
RULES_V4="/etc/iptables/rules.v4"

say() { printf '\n==> %s\n' "$*"; }

# --- 1. Secrets -------------------------------------------------------------------------------
say "Checking $REPO_ROOT/.env"
if [[ ! -f "$REPO_ROOT/.env" ]]; then
  echo "Missing $REPO_ROOT/.env. Copy it from your computer first (README step 6)." >&2
  exit 1
fi
for key in NEO4J_URI NEO4J_USERNAME NEO4J_PASSWORD MONGO_URI OPENAI_API_KEY; do
  if ! grep -Eq "^${key}=.+" "$REPO_ROOT/.env"; then
    echo "$key is missing or empty in .env" >&2
    exit 1
  fi
done
echo "ok"

# --- 2. Domain ----------------------------------------------------------------------------------
DOMAIN="${1:-}"
if [[ -z "$DOMAIN" && -f "$DOMAIN_ENV" ]]; then
  DOMAIN="$(sed -n 's/^COMPASS_DOMAIN=//p' "$DOMAIN_ENV")"
fi
if [[ -z "$DOMAIN" ]]; then
  PUBLIC_IP="$(curl -fsS https://api.ipify.org)"
  DOMAIN="${PUBLIC_IP//./-}.sslip.io"
fi
echo "COMPASS_DOMAIN=$DOMAIN" > "$DOMAIN_ENV"
say "Domain: $DOMAIN"

# --- 3. Firewall inside the VM ----------------------------------------------------------------
# Oracle's Ubuntu images REJECT everything but SSH in iptables, on top of the VCN security list.
# Open 80 and 443 now, and write the same rules into rules.v4 so they survive a reboot. The file
# is edited as text (not `netfilter-persistent save`) so Docker's own rules are not saved into it.
say "Opening ports 80 and 443 in iptables"
for port in 80 443; do
  if ! sudo iptables -C INPUT -p tcp -m state --state NEW --dport "$port" -j ACCEPT 2>/dev/null; then
    reject_line="$(sudo iptables -L INPUT --line-numbers -n | awk '/REJECT/ {print $1; exit}')"
    if [[ -n "$reject_line" ]]; then
      sudo iptables -I INPUT "$reject_line" -p tcp -m state --state NEW --dport "$port" -j ACCEPT
    else
      sudo iptables -A INPUT -p tcp -m state --state NEW --dport "$port" -j ACCEPT
    fi
  fi
  rule="-A INPUT -p tcp -m state --state NEW -m tcp --dport $port -j ACCEPT"
  if [[ -f "$RULES_V4" ]] && ! sudo grep -qF -- "$rule" "$RULES_V4"; then
    if sudo grep -q -- '^-A INPUT -j REJECT' "$RULES_V4"; then
      sudo sed -i "0,/^-A INPUT -j REJECT/s//${rule//\//\\/}\n&/" "$RULES_V4"
    else
      echo "Note: no INPUT REJECT line in $RULES_V4; left it unchanged."
    fi
  fi
done
echo "ok"

# --- 4. Swap (safety margin for the image build) ------------------------------------------------
if ! swapon --show | grep -q '/swapfile'; then
  say "Adding 2 GB swap"
  if [[ ! -f /swapfile ]]; then
    sudo fallocate -l 2G /swapfile
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile
  fi
  sudo swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# --- 5. Docker Engine + compose plugin (official apt repository) -------------------------------
if ! command -v docker >/dev/null 2>&1; then
  say "Installing Docker"
  sudo apt-get update
  sudo apt-get install -y ca-certificates curl
  sudo install -m 0755 -d /etc/apt/keyrings
  sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  sudo chmod a+r /etc/apt/keyrings/docker.asc
  # shellcheck disable=SC1091
  codename="$(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")"
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $codename stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update
  sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  sudo systemctl enable --now docker
fi
sudo docker --version
sudo docker compose version

# --- 6. Build and start ---------------------------------------------------------------------------
say "Building and starting COMPASS (the first build takes several minutes)"
cd "$REPO_ROOT"
sudo docker compose -f "$COMPOSE_FILE" up -d --build

say "Done. Open https://$DOMAIN in a minute or two (the first certificate takes a moment)."
echo "Logs:   sudo docker compose -f deploy/oracle/docker-compose.yml logs -f app"
echo "Status: sudo docker compose -f deploy/oracle/docker-compose.yml ps"
