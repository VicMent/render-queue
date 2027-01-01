#!/usr/bin/env bash
# Copies the render queue to the server, tests it there and restarts it. Use: ./deploy.sh user@server
set -euo pipefail
server=${1:?Use: ./deploy.sh user@server}
cd "$(dirname "$0")"
tar -cf - render.py job_setup.py client.py test_render.py render.service setup.sh |
  ssh -o ConnectTimeout=10 "$server" 'mkdir -p render-queue && tar -xf - -C render-queue && cd render-queue && python3 -m unittest test_render && bash setup.sh'
