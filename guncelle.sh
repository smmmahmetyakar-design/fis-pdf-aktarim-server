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
# Yalnızca KABUKTA AÇIKÇA verilmiş değişkenler container'a geçirilir.
# Burada varsayılan yazmak, main.py'deki varsayılanı sessizce ezer: num_ctx
# bir süre bu yüzden 16384'te kaldı, kodda 32768 yazdığı hâlde. Tek doğru
# kaynak main.py olsun diye artık burada varsayılan tutulmuyor.
TUNABLES="OLLAMA_URL VISION_MODEL DEFAULT_ENGINE VISION_TIMEOUT \
VISION_NUM_CTX VISION_NUM_PREDICT MAX_IMAGE_EDGE PDF_DPI VISION_KEEP_ALIVE"

ENV_FLAGS=()
OVERRIDES=""
for var in $TUNABLES; do
    if [ -n "${!var+x}" ]; then
        ENV_FLAGS+=( -e "$var=${!var}" )
        OVERRIDES="$OVERRIDES $var=${!var}"
    fi
done

echo "🔄 Fiş PDF Aktarım Aracı Güncelleniyor..."
echo "---"
if [ -n "$OVERRIDES" ]; then
    echo "⚙️  Kabuktan geçirilen ayarlar:$OVERRIDES"
else
    echo "⚙️  Ayarlar main.py varsayılanlarından alınacak"
fi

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
    "${ENV_FLAGS[@]}" \
    $IMAGE_NAME:latest

echo "---"
echo "✅ Güncelleme tamamlandı!"
echo "📍 URL: http://192.168.0.10:$PORT"
echo "🏥 Health check: http://192.168.0.10:$PORT/health"
echo ""
echo "Model bağlantısını doğrulamak için:"
echo "  curl -s http://192.168.0.10:$PORT/health | python3 -m json.tool"
