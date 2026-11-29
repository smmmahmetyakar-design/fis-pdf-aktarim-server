#!/usr/bin/env python3
"""
Hız testi: vision modelinin fiş başına ne kadar sürdüğünü ve düşünmenin
kapatılıp kapatılamadığını ölçer.

Kullanım (sunucuda):
    docker exec fis-pdf-aktarim python3 /app/hiz_testi.py
    docker exec fis-pdf-aktarim python3 /app/hiz_testi.py qwen2.5vl:7b

İkinci biçim, aracı yeniden kurmadan başka bir modeli denemek içindir.

Üç istek biçimini aynı görüntüyle dener ve süreleriyle karşılaştırır:
    1. düz          - model serbest; thinking-capable bir model burada
                      binlerce token düşünür
    2. /no_think    - Qwen3 ailesinin istem içi anahtarı
    3. think=false  - Ollama API parametresi (eski sürümlerde yok sayılır)

Asıl soru: 2 veya 3 numara süreyi kabul edilebilir bir yere indiriyor mu.
"""
import json
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, "/app")
import main  # noqa: E402

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    print("Pillow kurulu değil")
    raise SystemExit(1)


def test_image():
    """Temiz, yüksek kontrastlı bir fiş üretir - OCR kalitesi değişken olmasın."""
    try:
        font = ImageFont.load_default(size=34)
    except TypeError:
        font = ImageFont.load_default()
    img = Image.new("RGB", (760, 860), "white")
    draw = ImageDraw.Draw(img)
    y = 40
    for line in ["AYLIN ECZANESI", "SAN. VE TIC. LTD. STI.", "VKN: 3973535717",
                 "TARIH: 29/10/2026", "FIS NO: 0094", "",
                 "TUTAR     5000,00", "KDV %20   1000,00", "TOPLAM    6000,00"]:
        draw.text((40, y), line, fill="black", font=font)
        y += 60
    return img


def post(path, payload, timeout=600):
    request = urllib.request.Request(
        main.OLLAMA_URL + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


MODEL = sys.argv[1] if len(sys.argv) > 1 else main.VISION_MODEL
# /api/show "thinking" alaninda string seviye bildiriliyorsa doldurulur.
THINK_LEVELS: list = []


def run(name, b64, prompt, think=None):
    payload = {
        "model": MODEL,
        "stream": False,
        "format": main.VISION_SCHEMA,
        "keep_alive": "30m",
        "messages": [{"role": "user", "content": prompt, "images": [b64]}],
        "options": {"temperature": 0,
                    "num_ctx": main.VISION_NUM_CTX,
                    "num_predict": main.VISION_NUM_PREDICT},
    }
    if think is not None:
        payload["think"] = think

    started = time.time()
    try:
        data = post("/api/chat", payload)
    except urllib.error.HTTPError as e:
        print(f"{name:14s} HTTP {e.code}: {e.read().decode(errors='replace')[:160]}")
        return None
    except Exception as e:
        print(f"{name:14s} HATA {type(e).__name__}: {str(e)[:160]}")
        return None

    elapsed = time.time() - started
    message = data.get("message") or {}
    content = message.get("content") or ""
    thinking = message.get("thinking") or ""

    filled = "-"
    try:
        parsed = json.loads(content)
        receipts = main.VisionExtractor._receipt_dicts(parsed)
        if receipts:
            filled = f"{sum(1 for k in main.MODEL_FIELD_MAP if str(receipts[0].get(k, '')).strip())}/9"
        else:
            filled = "0 fiş"
    except Exception:
        filled = "JSON değil"

    print(f"{name:14s} {elapsed:6.1f} sn | çıktı {str(data.get('eval_count')):>5} tk "
          f"| düşünme {len(thinking):>5} kr | bitiş {str(data.get('done_reason')):<7} "
          f"| alan {filled}")
    return elapsed


def main_():
    print("=" * 78)
    try:
        version = json.loads(urllib.request.urlopen(
            main.OLLAMA_URL + "/api/version", timeout=10).read()).get("version")
    except Exception as e:
        version = f"alınamadı ({type(e).__name__})"
    print(f"Ollama sürümü : {version}")
    print(f"Model         : {MODEL} @ {main.OLLAMA_URL}")
    try:
        details = post("/api/show", {"model": MODEL}, timeout=30)
        caps = details.get("capabilities") or []
        print(f"Yetenekler    : {', '.join(caps) if caps else 'bildirilmedi'}"
              + ("   <-- DÜŞÜNEN MODEL, her fişte binlerce token harcar"
                 if "thinking" in caps else "   <-- düşünme yok, hızlı"))
        if "vision" not in caps and caps:
            print("UYARI         : bu model görüntü okuyamıyor!")
        thinking_meta = details.get("thinking")
        if thinking_meta:
            print(f"Düşünme ayarı : {thinking_meta}")
            for value in (thinking_meta.get("values") or []):
                if isinstance(value, str):
                    THINK_LEVELS.append(value)
            if THINK_LEVELS:
                print(f"                seviyeler denenecek: {', '.join(THINK_LEVELS)}")
    except Exception as e:
        print(f"Yetenekler    : alınamadı ({type(e).__name__})")
    print(f"num_ctx       : {main.VISION_NUM_CTX}")
    print(f"num_predict   : {main.VISION_NUM_PREDICT}")
    print(f"/no_think     : {'istemde var' if '/no_think' in main.NO_THINK_PROMPT else 'YOK - eski sürüm!'}")
    print("=" * 78)

    b64 = main.VisionExtractor.encode_image(test_image())

    # İlk çağrı modeli GPU'ya yükler; ölçüme karışmasın diye ısıtma yapılır.
    print("model ısıtılıyor...")
    try:
        post("/api/chat", {"model": MODEL, "stream": False,
                           "keep_alive": "30m",
                           "messages": [{"role": "user", "content": "merhaba"}],
                           "options": {"num_predict": 1}}, timeout=600)
    except Exception as e:
        print("ısıtma başarısız:", type(e).__name__, str(e)[:120])
    print()

    results = {}
    results["düz"] = run("1 düz", b64, main.VISION_PROMPT)
    results["/no_think"] = run("2 /no_think", b64, main.NO_THINK_PROMPT)
    results["think=false"] = run("3 think=false", b64, main.VISION_PROMPT, think=False)
    # Bazi modeller dusunmeyi acip kapamak yerine SEVIYE kabul eder; kisa
    # dusunme hem dogrulugu korur hem sureyi dusurebilir.
    for index, level in enumerate(THINK_LEVELS, start=4):
        if level in ("false", "true"):
            continue
        results[f"think={level}"] = run(f"{index} think={level}", b64,
                                        main.VISION_PROMPT, think=level)

    print("=" * 78)
    usable = {k: v for k, v in results.items() if v is not None}
    if not usable:
        print("SONUÇ: Hiçbir istek tamamlanmadı - Ollama'ya ulaşılamıyor olabilir.")
        return
    best_name = min(usable, key=usable.get)
    best = usable[best_name]
    print(f"En hızlı biçim: {best_name} ({best:.1f} sn)")
    if best <= 10:
        print("SONUÇ: Fiş başına süre kabul edilebilir.")
        if MODEL != main.VISION_MODEL:
            print(f"       Kalıcı yapmak için: VISION_MODEL={MODEL} bash guncelle.sh")
    elif best <= 25:
        print("SONUÇ: Sınırda. Görüntüyü küçültmek (MAX_IMAGE_EDGE=1200) hızlandırır.")
    else:
        print("SONUÇ: Bu model bu donanımda fiş başına çok yavaş.")
        print("       Süreyi yiyen şey düşünme ise, çözüm düşünmeyi kapatmak değil")
        print("       (bu modelde kapanmıyor) HİÇ DÜŞÜNMEYEN bir model seçmek:")
        print("         ollama pull qwen2.5vl:7b")
        print("         docker exec fis-pdf-aktarim python3 /app/hiz_testi.py qwen2.5vl:7b")
    print("=" * 78)


if __name__ == "__main__":
    main_()
