#!/bin/bash
# Start the Nex AI backend server
cd /home/shiva/nex-ai
export PYTHONPATH=/home/shiva/nex-ai/backend
echo "Starting Nex AI Backend Server..."
echo "Backend will be available at http://127.0.0.1:8000"
nohup python3 -m uvicorn main:app --host 127.0.0.1 --port 8000 > /tmp/nex-ai-backend.log 2>&1 &
BACKEND_PID=$!
echo "Backend PID: $BACKEND_PID"
echo "Waiting for startup..."
sleep 3
# Verify it's running
if curl -s http://127.0.0.1:8000/ > /dev/null 2>&1; then
    echo "✅ Nex AI Backend is running successfully!"
    echo "📡 API Base: http://127.0.0.1:8000"
    echo "📡 Frontend API: http://127.0.0.1:8000"
else
    echo "❌ Backend failed to start. Check /tmp/nex-ai-backend.log"
    cat /tmp/nex-ai-backend.log
fi
