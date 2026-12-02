#!/usr/bin/env bash
# ==============================================================================
# deploy.sh - 1-Click deployment script from laptop to production server
# ==============================================================================
set -euo pipefail

DEFAULT_LAN_SERVER="georgefahmy@192.168.68.89"
DEFAULT_TUNNEL_SERVER="pi"
SERVER="${SERVER:-}"

if [ -z "$SERVER" ]; then
  if ssh -o ConnectTimeout=2 -o BatchMode=yes "$DEFAULT_LAN_SERVER" true 2>/dev/null; then
    SERVER="$DEFAULT_LAN_SERVER"
    SERVER_DESC="Local Home LAN ($SERVER)"
  else
    SERVER="$DEFAULT_TUNNEL_SERVER"
    SERVER_DESC="Cloudflare Tunnel SSH ($SERVER)"
  fi
else
  SERVER_DESC="Custom Server ($SERVER)"
fi

REMOTE_STACK_DIR="/media/georgefahmy/SSD1/apps/sky_art"
REMOTE_DIR="${REMOTE_STACK_DIR}/repo"
CONTAINER_NAME="sky-art"

echo "🧪 [1/4] Running local verification tests..."
node tests/test_zoom_pan_sync.js
node tests/test_waypoint_manipulation.js
node tests/test_theme_map_layer.js
node tests/test_auth_ui.js
node tests/test_text_max_waypoints.js
node tests/test_script_vs_block.js
./venv/bin/python3 -m unittest discover tests

echo "🚀 [2/4] Pushing latest local commits to GitHub..."
CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
git push origin "$CURRENT_BRANCH"

echo "📥 [3/4] Pulling updates on production server ($SERVER_DESC)..."
ssh "$SERVER" "bash -s" <<EOF
set -euo pipefail
cd "$REMOTE_DIR"
git pull --rebase --autostash origin "$CURRENT_BRANCH"

echo "🐳 [4/4] Rebuilding and restarting $CONTAINER_NAME via Docker Compose..."
cd "$REMOTE_STACK_DIR"
docker compose up -d --build

echo "🩺 Waiting for container health check..."
HEALTHY=0
LAST_STATUS="unknown"
for i in \$(seq 1 30); do
    LAST_STATUS="\$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CONTAINER_NAME" 2>/dev/null || echo "missing")"
    if [ "\$LAST_STATUS" = "healthy" ] || [ "\$LAST_STATUS" = "running" ]; then
        HEALTHY=1
        break
    fi
    if [ "\$LAST_STATUS" = "unhealthy" ] || [ "\$LAST_STATUS" = "exited" ] || [ "\$LAST_STATUS" = "dead" ]; then
        break
    fi
    sleep 1
done

if [ "\$HEALTHY" -eq 1 ]; then
    echo "✅ SkyArt ($CONTAINER_NAME) is \$LAST_STATUS!"
else
    echo "❌ Error: Container $CONTAINER_NAME failed health check (status: \$LAST_STATUS). Last logs:"
    docker logs --tail 30 "$CONTAINER_NAME" || true
    exit 1
fi
EOF

echo ""
echo "✨ Deployment Complete!"
echo "   Live Domain: https://skyart.n890gf.com"
echo ""
