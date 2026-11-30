#!/usr/bin/env bash
set -euo pipefail
exec /usr/bin/python3 /opt/autodeploy/deploy.py \
    --config /etc/autodeploy/pisobot.conf migrate \
    --source /opt/pisobot/app --venv /opt/pisobot/venv \
    --approved-sha b8b3b38116353ddf2163140782afa3775f006094
