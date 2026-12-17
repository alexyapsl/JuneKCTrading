#!/usr/bin/env bash
# JuneKCTrading VPS setup -- Ubuntu 24.04 (x86_64 or aarch64/Oracle Ampere).
# Idempotent: safe to run again after `git pull` to reinstall units + deps.
#
# Usage (as root on the VPS):
#   bash /opt/junekctrading/deploy/setup_vps.sh
# or first-time bootstrap:
#   curl -fsSL <raw-url-of-this-script> | bash -s -- git@github.com:alexyapsl/JuneKCTrading.git
#
# Env toggles:
#   WITH_CHART=0   skip the live chart server (port 8787)

set -euo pipefail

REPO_URL="${1:-git@github.com:alexyapsl/JuneKCTrading.git}"
APP_DIR=/opt/junekctrading
APP_USER=kc
WITH_CHART="${WITH_CHART:-1}"

echo "==> Installing OS packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv git logrotate curl ca-certificates

# Small-RAM VMs (e.g. CPX02 1GB): guarantee a 1G swap file so the two Python
# runners + chart server can't OOM during a memory spike.
echo "==> Ensuring 1G swap"
if ! swapon --show | grep -q .; then
    if [ ! -f /swapfile ]; then
        fallocate -l 1G /swapfile
        chmod 600 /swapfile
        mkswap /swapfile >/dev/null
    fi
    swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "==> Creating service user '${APP_USER}'"
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
    useradd --system --home-dir "${APP_DIR}" --shell /usr/sbin/nologin "${APP_USER}"
fi

echo "==> Cloning / updating repo at ${APP_DIR}"
if [ ! -d "${APP_DIR}/.git" ]; then
    git clone "${REPO_URL}" "${APP_DIR}"
else
    git -C "${APP_DIR}" fetch --all --prune
    git -C "${APP_DIR}" pull --ff-only
fi

echo "==> Creating venv + installing Python deps"
if [ ! -x "${APP_DIR}/.venv/bin/python" ]; then
    python3 -m venv "${APP_DIR}/.venv"
fi
"${APP_DIR}/.venv/bin/pip" install --quiet --upgrade pip
"${APP_DIR}/.venv/bin/pip" install --quiet -r "${APP_DIR}/requirements.txt"

echo "==> Checking IG credential files"
MISSING=0
for f in account1.env.demo account2.env.demo; do
    if [ ! -f "${APP_DIR}/${f}" ]; then
        echo "    MISSING: ${APP_DIR}/${f}"
        MISSING=1
    else
        chmod 600 "${APP_DIR}/${f}" || true
    fi
done
[ "${MISSING}" = "1" ] && echo "    -> copy them with:  scp ${f} ... root@<vps>:${APP_DIR}/  (see docs/VPS_MIGRATION.md)"

mkdir -p "${APP_DIR}/logs"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"

echo "==> Installing systemd units"
install -m 644 "${APP_DIR}/deploy/systemd/kc-primary.service" /etc/systemd/system/kc-primary.service
install -m 644 "${APP_DIR}/deploy/systemd/kc-control.service" /etc/systemd/system/kc-control.service
if [ "${WITH_CHART}" = "1" ]; then
    install -m 644 "${APP_DIR}/deploy/systemd/kc-chart.service" /etc/systemd/system/kc-chart.service
fi
install -m 644 "${APP_DIR}/deploy/logrotate.d/junekctrading" /etc/logrotate.d/junekctrading

systemctl daemon-reload
systemctl enable kc-primary kc-control
[ "${WITH_CHART}" = "1" ] && systemctl enable kc-chart

cat <<EOF

Setup complete. Services are ENABLED (start on boot) but NOT started yet.

Next steps:
  1. Copy IG credentials (if missing above):
       scp account1.env.demo account2.env.demo root@<vps>:${APP_DIR}/
       ssh root@<vps> 'chown kc:kc ${APP_DIR}/*.env.demo && chmod 600 ${APP_DIR}/*.env.demo'
  2. CUTOVER -- never run laptop + VPS runners at the same time
     (both would place orders on the same IG demo accounts -> duplicate fills).
     Weekday cutover:
       - on laptop: stop the python runners
       - on VPS:    systemctl start kc-primary kc-control$( [ "${WITH_CHART}" = "1" ] && echo " kc-chart" )
     Weekend cutover (safest, market closed):
       - start VPS runners, verify, then stop laptop runners
  3. Verify:
       journalctl -u kc-primary -f
       # expect: POST '/session', resp 200 + [LS] Subscription successful
  4. Full guide: ${APP_DIR}/docs/VPS_MIGRATION.md
EOF
