#!/bin/bash

# Fiş PDF Aktarım Aracı - Update Script
# Usage: bash guncelle.sh
# Pulls latest from GitHub, rebuilds Docker image, and restarts container

set -e

REPO_NAME="fis-pdf-aktarim-server"
CONTAINER_NAME="fis-pdf-aktarim"
IMAGE_NAME="fis-pdf-aktarim-server"
PORT="8093"

# --- Yerel yapay zekâ (Ollama) ayarları ---------------------------------
# Container içinden Ollama'ya LAN IP'si ile erişilir; bu yüzden Ollama'nın
# 0.0.0.0'a bind edilmiş olması gerekir (OLLAMA_HOST=0.0.0.0).
# Kabuktan geçici olarak değiştirmek için:
#   VISION_MODEL=qwen3-vl:32b bash guncelle.sh
OLLAMA_URL="${OLLAMA_URL:-http://192.168.0.10:11434}"
VISION_MODEL="${VISION_MODEL:-qwen3-vl:8b}"
DEFAULT_ENGINE="${DEFAULT_ENGINE:-vision}"
VISION_TIMEOUT="${VISION_TIMEOUT:-300}"
VISION_NUM_CTX="${VISION_NUM_CTX:-16384}"
MAX_IMAGE_EDGE="${MAX_IMAGE_EDGE:-1600}"

echo "🔄 Fiş PDF Aktarım Aracı Güncelleniyor..."
echo "---"
echo "🧠 Model: $VISION_MODEL @ $OLLAMA_URL (varsayılan motor: $DEFAULT_ENGINE)"

# Pull latest from GitHub
echo "📦 GitHub'dan çekiliyor..."
git pull origin main

# Build Docker image
echo "🏗️  Docker image oluşturuluyor..."
docker build -t $IMAGE_NAME:latest .

# Stop and remove old container
if docker ps -a --format '{{.Names}}' | grep -q "^${CONTAINER_NAME}$"; then
    echo "🛑 Eski container kapatılıyor..."
    docker stop $CONTAINER_NAME 2>/dev/null || true
    docker rm $CONTAINER_NAME 2>/dev/null || true
fi

# Run new container
echo "🚀 Yeni container başlatılıyor..."
docker run -d \
    --name $CONTAINER_NAME \
    --restart unless-stopped \
    -p $PORT:8093 \
    -v /tmp/fis-uploads:/tmp/fis-uploads \
    -v /tmp/fis-outputs:/tmp/fis-outputs \
    -e OLLAMA_URL="$OLLAMA_URL" \
    -e VISION_MODEL="$VISION_MODEL" \
    -e DEFAULT_ENGINE="$DEFAULT_ENGINE" \
    -e VISION_TIMEOUT="$VISION_TIMEOUT" \
    -e VISION_NUM_CTX="$VISION_NUM_CTX" \
    -e MAX_IMAGE_EDGE="$MAX_IMAGE_EDGE" \
    $IMAGE_NAME:latest

echo "---"
echo "✅ Güncelleme tamamlandı!"
echo "📍 URL: http://192.168.0.10:$PORT"
echo "🏥 Health check: http://192.168.0.10:$PORT/health"
echo ""
echo "Model bağlantısını doğrulamak için:"
echo "  curl -s http://192.168.0.10:$PORT/health | python3 -m json.tool"
