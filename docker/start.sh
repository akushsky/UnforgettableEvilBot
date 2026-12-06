#!/bin/bash
set -e

echo "🚀 Starting WhatsApp Digest System..."

# Function for logging
log() {
    echo "[$(date +'%Y-%m-%d %H:%M:%S')] $1"
}

# Bridge API calls need the shared secret (all routes except /health).
bridge_curl() {
    if [ -n "${BRIDGE_WEBHOOK_SECRET:-}" ]; then
        curl -H "X-Bridge-Secret: ${BRIDGE_WEBHOOK_SECRET}" "$@"
    else
        curl "$@"
    fi
}

# Function for graceful shutdown
cleanup() {
    log "📛 Shutting down services..."
    kill -TERM "$BRIDGE_PID" 2>/dev/null || true
    kill -TERM "$API_PID" 2>/dev/null || true
    wait "$BRIDGE_PID" 2>/dev/null || true
    wait "$API_PID" 2>/dev/null || true
    log "✅ Services stopped"
    exit 0
}

# Signal handler
trap cleanup SIGTERM SIGINT

# Test imports only in debug mode
export PYTHONPATH=/app:$PYTHONPATH
if [ "${DEBUG}" = "true" ]; then
    log "🔍 Testing imports..."
    python debug_imports.py
fi

# Wait for database readiness
log "🔍 Checking database connection..."
export PYTHONPATH=/app:$PYTHONPATH
python -c "
import time
import sys
from app.database.connection import get_engine
from sqlalchemy import text

for i in range(30):
    try:
        with get_engine().connect() as conn:
            conn.execute(text('SELECT 1'))
        print('Database is ready!')
        break
    except Exception as e:
        print(f'Waiting for database... ({i+1}/30)')
        time.sleep(2)
else:
    print('Database connection failed!')
    sys.exit(1)
"

# Run migrations
log "🔄 Running database migrations..."
export PYTHONPATH=/app:$PYTHONPATH
alembic upgrade head

# Sessions and bridge state belong on the persistent volume, not in the bridge working dir.
export WHATSAPP_SESSION_PATH="${WHATSAPP_SESSION_PATH:-/app/whatsapp_sessions}"
# Restore is triggered explicitly below, once the API can answer /active-users.
export RESTORE_ON_START="${RESTORE_ON_START:-0}"
log "📁 Session path: ${WHATSAPP_SESSION_PATH} (RESTORE_ON_START=${RESTORE_ON_START})"

# Create directories if they don't exist
mkdir -p "${WHATSAPP_SESSION_PATH}"
mkdir -p /app/logs

# Start WhatsApp Bridge in background (file + container stdout for Coolify logs)
log "🌉 Starting WhatsApp Bridge..."
cd /app/whatsapp_bridge
# Process substitution keeps $! as the node PID (unlike `node | tee`).
node bridge.js > >(tee -a /app/logs/bridge.log) 2>&1 &
BRIDGE_PID=$!
cd /app

# Wait for Bridge readiness
log "⏳ Waiting for WhatsApp Bridge to be ready..."
for i in {1..30}; do
    if curl -sf http://localhost:3000/health > /dev/null 2>&1; then
        log "✅ WhatsApp Bridge is ready!"
        break
    fi
    sleep 2
    if [ $i -eq 30 ]; then
        log "❌ WhatsApp Bridge failed to start"
        exit 1
    fi
done

# Start FastAPI application
log "🐍 Starting FastAPI application..."
export PYTHONPATH=/app:$PYTHONPATH
# Enable reload only when DEBUG=true (default: false in Coolify)
if [ "${DEBUG}" = "true" ]; then
    uvicorn main:app --host 0.0.0.0 --port ${PORT:-9876} --reload --log-config /app/logging.conf > /app/logs/api.log 2>&1 &
else
    uvicorn main:app --host 0.0.0.0 --port ${PORT:-9876} --log-config /app/logging.conf > /app/logs/api.log 2>&1 &
fi
API_PID=$!

# Wait for API readiness
log "⏳ Waiting for FastAPI to be ready..."
for i in {1..30}; do
    if curl -sf http://localhost:${PORT:-9876}/health > /dev/null 2>&1; then
        log "✅ FastAPI is ready!"
        break
    fi
    sleep 2
    if [ $i -eq 30 ]; then
        log "❌ FastAPI failed to start"
        exit 1
    fi
done

log "🎉 All services are running!"
log "📊 FastAPI: http://localhost:${PORT:-9876}"
log "🌉 Bridge: http://localhost:3000"
log "📋 Admin Panel: http://localhost:${PORT:-9876}/admin"

# Start auto-reconnection recovery after both services are ready
log "🔄 Waiting for services to fully initialize..."
sleep 5
log "🔄 Initiating auto-reconnection..."
bridge_curl -X POST http://localhost:3000/restore-all > /dev/null 2>&1 || true

# Monitor processes
while true; do
    # Check if processes are alive
    if ! kill -0 "$BRIDGE_PID" 2>/dev/null; then
        log "❌ WhatsApp Bridge died, restarting..."
        cd /app/whatsapp_bridge
        node bridge.js > >(tee -a /app/logs/bridge.log) 2>&1 &
        BRIDGE_PID=$!
        cd /app
        sleep 10
        bridge_curl -X POST http://localhost:3000/restore-all > /dev/null 2>&1 || true
    fi

    if ! kill -0 "$API_PID" 2>/dev/null; then
        log "❌ FastAPI died, restarting..."
        export PYTHONPATH=/app:$PYTHONPATH
        if [ "${DEBUG}" = "true" ]; then
            uvicorn main:app --host 0.0.0.0 --port ${PORT:-9876} --reload --log-config /app/logging.conf > /app/logs/api.log 2>&1 &
        else
            uvicorn main:app --host 0.0.0.0 --port ${PORT:-9876} --log-config /app/logging.conf > /app/logs/api.log 2>&1 &
        fi
        API_PID=$!
    fi

    sleep 30
done
