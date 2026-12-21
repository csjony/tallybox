#!/bin/bash
# Boot script for an import worker (Amazon Linux 2023, arm64).
set -euo pipefail

dnf install -y python3.12 python3.12-pip
python3.12 -m venv /opt/tallybox
aws s3 cp "${wheel_s3}" "/tmp/${wheel_name}" --region "${region}"
/opt/tallybox/bin/pip install --quiet "/tmp/${wheel_name}"

useradd --system --no-create-home tallybox || true

cat > /etc/systemd/system/tallybox-worker.service <<UNIT
[Unit]
Description=Tallybox bulk import worker
After=network-online.target
Wants=network-online.target

[Service]
User=tallybox
Environment=AWS_REGION=${region}
Environment=TALLYBOX_TABLE=${table}
Environment=TALLYBOX_IMPORT_QUEUE_URL=${queue_url}
Environment=TMPDIR=/var/tmp
ExecStart=/opt/tallybox/bin/tallybox-worker
Restart=always
RestartSec=5
# SIGTERM lets the current zip finish its message handling cleanly before shutdown.
KillSignal=SIGTERM
TimeoutStopSec=120
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/tmp

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now tallybox-worker
