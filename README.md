# Fiş PDF Aktarım Aracı

Fiş/fatura fotoğraflarını 9 alanlı muhasebe CSV'sine çeviren web aracı.

**URL:** `http://umhserver:8093` (LAN: `http://192.168.0.10:8093`)
**Port:** `8093`
**Container:** `fis-pdf-aktarim`
**Sunucu yolu:** `/srv/apps/fis-pdf-aktarim-server`

## İki çıkarım motoru

| Motor | Nasıl çalışır | Güçlü yanı |
|---|---|---|
| **vision** (varsayılan) | Fiş görüntüsü doğrudan yerel Ollama vision modeline gider, model 9 alanı JSON olarak döndürür | Fişin düzenini görür; kırışık/eğri termal fişlerde ve OCR'ın satırları karıştırdığı yerlerde çalışır |
| **regex** | Tesseract OCR metni okur, elle yazılmış regex kuralları alanları ayıklar | Hızlı, GPU gerektirmez, internet/model gerektirmez |

İki motor da aynı tutar normalizasyonunu, aynı KDV mutabakatını ve aynı
geçerlilik kuralını kullanır — bu yüzden çıktıları doğrudan karşılaştırılabilir.

Motor web arayüzünden seçilir, `/api/process` çağrısında `engine` alanıyla
verilir veya `DEFAULT_ENGINE` ortam değişkeniyle ayarlanır. Vision motoru
istenip Ollama'ya ulaşılamazsa istek hata vermez: regex motoruna düşer ve
arayüzde bunu belirten bir uyarı gösterir.

## Ön koşul: Ollama

```bash
# Modeli çek (16 GB VRAM'e rahat sığar, ~6.2 GB indirme)
ollama pull qwen3-vl:8b

# Ollama'nın container'dan erişilebilmesi için 0.0.0.0'a bind olması gerekir
sudo systemctl edit ollama
#   [Service]
#   Environment="OLLAMA_HOST=0.0.0.0"
sudo systemctl restart ollama

# Doğrula
curl -s http://192.168.0.10:11434/api/tags | python3 -m json.tool
```

Başka bir model denemek için `VISION_MODEL` değiştirilir; kod belirli bir
modele bağlı değil, görüntü kabul eden herhangi bir Ollama modeli çalışır.

## Ortam değişkenleri

| Değişken | Varsayılan | Açıklama |
|---|---|---|
| `OLLAMA_URL` | `http://192.168.0.10:11434` | Ollama adresi |
| `VISION_MODEL` | `qwen3-vl:8b` | Kullanılacak görüntü modeli |
| `DEFAULT_ENGINE` | `vision` | `vision` veya `regex` |
| `VISION_TIMEOUT` | `300` | Fiş başına saniye cinsinden zaman aşımı |
| `VISION_NUM_CTX` | `32768` | Model bağlam penceresi (küçük değer görüntüyü sessizce keser) |
| `VISION_NUM_PREDICT` | `6000` | Üretilecek azami token (düşünen modelde JSON kesilmesin) |

`guncelle.sh` bu değişkenlerden **yalnızca kabukta açıkça verilmiş olanları**
container'a geçirir; verilmeyenler `main.py`'deki varsayılandan gelir. Betiğe
varsayılan yazmak koddaki varsayılanı sessizce ezer — `num_ctx` bir süre bu
yüzden 16384'te kaldı, kodda 32768 yazdığı hâlde.
| `MAX_IMAGE_EDGE` | `1600` | Görüntü uzun kenarı bu boyuta küçültülür |
| `PDF_DPI` | `200` | PDF sayfalarının rasterize çözünürlüğü |
| `VISION_KEEP_ALIVE` | `30m` | Modelin GPU'da kalma süresi |
| `AMOUNT_THOUSANDS_SEP` | (boş) | CSV'de binlik ayracı; `.` yaparsanız `5.000,00` yazar |

## Çıktı biçimi

9 alanlı CSV (noktalı virgül ayraçlı, UTF-8 BOM):

```
EVRAK TARİHİ;EVRAK NO;TCKN/VKN;SOYADI ÜNVAN;ADI DEVAMI;TUTAR;KDV ORANI;KDV TUTARI;TOPLAM TUTAR
15/08/2026;0055;1111111111;AKYOL OTOMOTİV;SAN. VE TİC. A.Ş.;2350,00;%18;423,00;2773,00
```

Tutarlar Türk biçiminde (ondalık virgül), tarih GG/AA/YYYY.

Tutarlar **binlik ayracı olmadan** yazılır (`5000,00`), çünkü binlik noktasını
ondalık nokta sanan bir içe aktarım bir büyüklük mertebesi hata demektir.
Muhasebe programınız `5.000,00` biçimini istiyorsa `AMOUNT_THOUSANDS_SEP=.`
ile açabilirsiniz. Önemli olan tutarlılık: bir satırda daha önce `5000,00` ile
`5.000,00` yan yana çıkabiliyordu, artık hepsi tek biçimde.

## Doğruluk karşılaştırması

Aynı fişleri iki motordan geçirip, doğru değerleri bildiğiniz bir referans
CSV'ye karşı alan alan puanlar.

1. Web arayüzünde fişleri seç.
2. "Referans CSV" alanına doğru değerleri içeren CSV'yi yükle (opsiyonel).
3. **İki Motoru Karşılaştır** düğmesine bas.

Sonuçta şunlar gösterilir: her motorun alan doğruluk yüzdesi, tamamen doğru
fiş sayısı, süre, alan bazında doğruluk tablosu ve yalnızca hatalı alanları
listeleyen bir tablo. Ayrıca her motorun CSV'si ve yan yana karşılaştırma
CSV'si indirilebilir.

Karşılaştırma CSV'sinde bir fiş atlanmışsa, o fiş için `__ATLAMA SEBEBİ__`
satırı sebebi (ve modelin ham yanıtını) taşır — böylece boş bir kolonun neden
boş olduğu dosyadan anlaşılır, arayüze dönmek gerekmez.

### Referans CSV biçimi

Aynı 9 kolon başlığı, artı opsiyonel bir `DOSYA` kolonu:

```
DOSYA;EVRAK TARİHİ;EVRAK NO;TCKN/VKN;SOYADI ÜNVAN;ADI DEVAMI;TUTAR;KDV ORANI;KDV TUTARI;TOPLAM TUTAR
fis001.jpg;15/08/2026;0055;1111111111;AKYOL OTOMOTİV;SAN. VE TİC. A.Ş.;2350,00;%18;423,00;2773,00
```

- `DOSYA` kolonu varsa satırlar dosya adıyla eşleştirilir (uzantısız da olur).
  **Önerilen yöntem budur.**
- `DOSYA` kolonu yoksa satırlar yükleme sırasına göre eşleştirilir; bu durumda
  her dosyada tek fiş olmalıdır ve çok sayfalı PDF'ler hizayı bozar.
- Ayraç `;` veya `,` olabilir; kodlama UTF-8, UTF-8 BOM veya cp1254 okunur.
- Başlıklarda Türkçe karakter şart değil: `EVRAK TARIHI` da `EVRAK TARİHİ` ile eşleşir.
- Bir hücre boş bırakılırsa o alan puanlamaya katılmaz.

### Karşılaştırma sonuçları

| Sonuç | Anlamı |
|---|---|
| `dogru` | Referansla eşleşiyor (tutarlarda 0,01 tolerans; tarih/VKN/evrak no biçim farkları yok sayılır) |
| `yakin` | Ünvan alanlarında %85+ benzerlik — gözle kontrol gerekir |
| `yanlis` | Değer bulundu ama referanstan farklı |
| `bos` | Alan hiç çıkarılamadı |
| `referans_yok` | Referans hücresi boş, puanlanmadı |

Atlanan (hiç satır üretilmeyen) fişler 9 boş alan olarak sayılır, puanlamanın
dışında bırakılmaz.

## Dağıtım

### İlk kurulum

```bash
cd /srv/apps
git clone https://github.com/smmmahmetyakar-design/fis-pdf-aktarim-server.git
cd fis-pdf-aktarim-server
bash guncelle.sh
```

### Güncelleme

PowerShell'den:

```powershell
ssh ahmet@umhserver
```

Sonra sunucuda:

```bash
cd /srv/apps/fis-pdf-aktarim-server && bash guncelle.sh
```

Model veya ayar değiştirmek için tek seferlik:

```bash
VISION_MODEL=qwen3-vl:32b bash guncelle.sh
```

## API

### Fiş işleme

**POST** `/api/process` — `multipart/form-data`

| Alan | Açıklama |
|---|---|
| `files` | Bir veya daha fazla JPEG/PNG/PDF |
| `engine` | `vision` veya `regex` (opsiyonel) |

```bash
curl -F "files=@fis1.jpg" -F "files=@fis2.jpg" -F "engine=vision" \
     http://192.168.0.10:8093/api/process
```

Yanıt: çıkarılan/atlanan sayısı, her fiş için alan değerleri ve modelin ham
yanıtı, indirilebilir CSV adresi.

### Motor karşılaştırma

**POST** `/api/karsilastir` — `multipart/form-data`

| Alan | Açıklama |
|---|---|
| `files` | Fiş dosyaları |
| `referans` | Doğru değerleri içeren CSV (opsiyonel) |
| `motorlar` | Virgülle ayrılmış motor listesi, varsayılan `regex,vision` |

```bash
curl -F "files=@fis1.jpg" -F "referans=@dogru.csv" \
     http://192.168.0.10:8093/api/karsilastir
```

### CSV indirme

**GET** `/download/{filename}`

### Sağlık kontrolü

**GET** `/health`

```json
{
  "status": "ok",
  "version": "2.0.0",
  "ocr_available": true,
  "pdf_support": true,
  "default_engine": "vision",
  "vision": {
    "available": true,
    "url": "http://192.168.0.10:11434",
    "model": "qwen3-vl:8b",
    "message": "hazır",
    "capabilities": ["completion", "vision"],
    "installed_models": ["qwen3-vl:8b", "qwen2.5:14b"]
  }
}
```

`capabilities` listesinde `vision` yoksa araç vision motorunu hiç çalıştırmaz.
Modelin kurulu olması yetmez: metin modeli (ör. `qwen2.5:14b`) kurulu olduğu
için eski sürümde sağlık kontrolünden geçiyor, görüntüyü sessizce yok sayıp
tüm alanları boş döndürüyordu — bir dakika GPU zamanı harcayıp sıfır sonuç.
Artık Ollama'ya modelin ne yapabildiği `/api/show` ile sorulur ve metin modeli
daha çıkarım başlamadan açık bir mesajla reddedilir.

## Sorun giderme

### Vision motoru kullanılamıyor

`/health` çıktısındaki `vision.message` sebebi söyler:

- **"Ollama'ya ulaşılamadı"** — Ollama kapalı veya sadece `127.0.0.1`'e bind
  edilmiş. Container'dan host'un LAN IP'sine erişebilmek için
  `OLLAMA_HOST=0.0.0.0` gerekir.
- **"Model ... sunucuda yok"** — `ollama pull qwen3-vl:8b`. `installed_models`
  alanı sunucudaki modelleri listeler.
- **"... görüntü okuyamıyor"** — `VISION_MODEL` bir metin modeline ayarlı.
  `qwen2.5:14b`, `qwen3:14b` gibi modeller fiş fotoğrafını göremez; görüntü
  modeli gerekir (`qwen3-vl:8b`, `qwen2.5vl:7b`, `minicpm-v` …).
- **Zaman aşımı** — ilk çağrı modeli GPU'ya yüklediği için uzun sürer;
  `VISION_KEEP_ALIVE` sayesinde sonraki fişler hızlıdır. Gerekirse
  `VISION_TIMEOUT` artırılır.

### Model tutarları yanlış okuyor veya alanları boş döndürüyor

Önce **Teşhis (ilk fiş)** düğmesini çalıştırın ve `stats.prompt_tokens`
değerine bakın (yukarıdaki tablo). `VISION_NUM_CTX` çok küçükse görüntü
sessizce kesilir ve model fişin yarısını görür. `MAX_IMAGE_EDGE` değerini
büyütmek (ör. 2000) küçük puntoyu okunabilir yapar ama gecikmeyi artırır.

### OCR çalışmıyor (regex motoru)

- `tesseract-ocr` ve `tesseract-ocr-tur` Docker image'ında kurulu olmalı
- Container günlükleri: `docker logs fis-pdf-aktarim`

### Dosya kodlaması

Çıktı her zaman UTF-8 BOM (`utf-8-sig`) ve `;` ayraçlı — Türkçe muhasebe
yazılımlarıyla uyumlu.

## Bir fotoğrafta birden fazla fiş

Fişler pratikte yan yana dizilip tek karede fotoğraflanıyor. Vision motoru
görüntüdeki **her fişi ayrı ayrı** çıkarır ve her biri CSV'de kendi satırı
olur. Satırlar `foto.jpg (fiş 1/3)`, `(fiş 2/3)` … diye etiketlenir; tek fiş
varsa etiket sade dosya adı olarak kalır.

Referans CSV'de bu satırları eşleştirmek için `DOSYA` kolonuna aynı etiketi
yazın (`foto.jpg (fiş 1/3)`).

## Boş yanıta karşı otomatik kurtarma

`qwen3-vl:8b` bir fişi doğru okuyor ama aynı zamanda ~900 token "düşünme"
üretiyor. JSON şeması kısıtı altında üretim bütçesi tükenirse model şemaya
uygun **en kısa** nesneyi döndürür: dokuz alan da boş, hiçbir yerde hata yok.
Dışarıdan bu, modelin fişi hiç okuyamamasıyla aynı görünür.

`think: false` API parametresi bu modelde **dinlenmiyor** (ölçüldü:
`think_sent=true` iken yanıt yine ~2500 token düşünme taşıyordu). Qwen3
ailesinin istem içi anahtarı `/no_think` bu yüzden ilk denemede kullanılıyor;
desteklenmeyen bir modelde yok sayılan bir kelimeden ibaret kalır.

Bir fiş hiç alan üretmezse sırayla şunlar denenir:

1. **`/no_think` + JSON şeması** — hızlı yol; düşünme kapanırsa model yalnızca
   JSON yazar (yüzlerce token), binlerce token düşünmez
2. JSON şeması + normal bütçe
3. JSON şeması + iki kat bütçe
4. **Şemasız** — modelin JSON'u kendisi yazar, istem yönlendirir, yanıt
   ayrıştırılarak kurtarılır (bu kurulumda tam ve doğru cevap verdiği ölçülen
   biçim budur)

Model bir şey okuduysa (en az bir alan dolu) tekrar denenmez — farklı bütçe
eksik alanları yoktan var etmez. İşe yarayan biçim hatırlanır, böylece 50
dosyalık bir partide bu arama bedeli bir kez ödenir, her fişte değil. Hangi
biçimin çalıştığı çıkarım notlarında yazar.

## Teşhis: vision motoru boş dönüyorsa

Arayüzdeki **Teşhis (ilk fiş)** düğmesi (veya `POST /api/vision-test`) seçili
ilk fişi modele gönderir ve her şeyi ham hâliyle gösterir: gönderilen ayarlar,
modelin ham yanıtı, düşünme çıktısı, token sayaçları ve temizleyicilerin hangi
değeri neden attığı.

Boş sonucun üç farklı sebebi dışarıdan aynı görünür — görüntü modele hiç
ulaşmadı, model gördü ama okuyamadı, ya da JSON temizleyicilerin reddettiği
biçimde geldi. Ayıran şey **`stats.prompt_tokens`**:

| Girdi tokeni | Anlamı |
|---|---|
| ~500 veya altı | Görüntü modele **hiç ulaşmamış** — sadece metin istemi okunmuş |
| birkaç bin | Görüntü ulaşmış; sorun okumada veya biçimde |
| `num_ctx`'e yakın | Bağlam dolmuş, görüntü kırpılmış — `VISION_NUM_CTX` artırın veya `MAX_IMAGE_EDGE` düşürün |

Aynı sayaçlar normal çalıştırmada da atlama sebebine yazılır, yani bir fiş
atlandığında sebebi tahmin etmek gerekmez.

## Veri doğrulama kuralları

Her iki motorun çıktısı CSV'ye yazılmadan önce şu kontrollerden geçer:

- **Vergi numarası:** Fişteki tüm 10/11 haneli sayı dizileri toplanır ve resmî
  TCKN/VKN kontrol hanesi algoritmasından geçen tercih edilir. Fişte telefon,
  Z no, EKÜ no gibi başka uzun sayılar da bulunduğu için ilk eşleşmeyi almak
  yanlış numara seçiyordu. Hiçbiri checksum'dan geçmezse yine bir değer
  döndürülür (eski davranış), ama 0 ile başlayan 11 haneli bir sayı — ki hiçbir
  TCKN öyle başlayamaz — atlanır.
- **Tutarlar:** Sıfır veya negatif TUTAR/TOPLAM TUTAR gerçek bir fiş değeri
  değildir; böyle bir değer hesaplamaya girdi olarak kullanılmaz ve CSV'ye
  yazılmaz. KDV tutarı 0,00 olabilir (KDV'den muaf fiş), o kabul edilir.
- **Tutarlılık:** KDV tutarı, KDV dahil toplamdan büyükse ikisinden biri yanlış
  okunmuştur; bu ikiliden matrah hesaplanmaz.
- Hesaplama sonucu yine de imkânsız çıkarsa (negatif matrah gibi) hücre boş
  bırakılır. Boş hücreyi muhasebeci elle doldurur; yanlış bir matrah ise
  sessizce deftere girer.

Bu kontroller gerçek bir çalıştırmadaki iki hatadan sonra eklendi: TOPLAM'ı
`000,00` okunan bir fişten `-1083,33` matrah üretilmiş, bir diğerinde vergi
numarası olarak `00312864964` seçilmişti.

## Bilinen sınırlar

- **regex motoru:** etiket ile tutar arasında 8'den fazla boşluk varsa
  (`TUTAR          2350,00`) tutar alanları okunamaz. Vision motoru bundan
  etkilenmez.
- **Çoklu KDV:** 9 alanlı CSV tek KDV oranı taşır. Fişte birden fazla oran
  varsa vision motoru en büyük paylı oranı yazar, KDV tutarlarını toplar ve
  fişi "çoklu KDV — elle kontrol" olarak işaretler.
- **regex motoru** her görüntüyü tek fiş sayar. Tek fotoğrafta yan yana birkaç
  fiş varsa bu motor yalnızca birini (çoğu zaman karışık bir harmanını)
  okur. **Vision motoru** fotoğraftaki her fişi ayrı satır yapar.

## Dizin yapısı

```
fis-pdf-aktarim-server/
├── main.py             # FastAPI uygulaması (iki motor + karşılaştırma)
├── Dockerfile
├── requirements.txt
├── guncelle.sh         # Güncelleme betiği
└── README.md
```

## Lisans

Internal use only.

## Satır içi tutarlılık denetimi

Bir satırda TUTAR + KDV TUTARI, TOPLAM TUTAR'a eşit değilse üçü birden doğru
olamaz. Böyle bir satırda KDV oranıyla **hangi ikilinin uyuştuğuna** bakılır:

- KDV ≈ TUTAR × oran → matrah doğru, TOPLAM düzeltilir
- KDV ≈ TOPLAM − TOPLAM/(1+oran) → KDV dahil toplam doğru, matrah yeniden hesaplanır
- İkisi de uymuyorsa hiçbir şey değiştirilmez, satır "elle kontrol edin" diye
  işaretlenir

Gerçek bir çıkarımda TUTAR 5437 + KDV 833 = 6270 iken TOPLAM 5000 yazıyordu.
%20 oranla 5000'in matrahı 4166,67 ve KDV'si 833,33; modelin okuduğu 833 bunu
doğruluyordu, yani yanlış okunan TUTAR'dı. Yapılan düzeltme arayüzde satırın
altında gösterilir.

Ünvan 50 karakteri aşarsa kesilmez: kelime sınırından bölünüp devamı ADI
DEVAMI kolonuna taşınır. ("MEHMETÇIK VAKFI TURİZM PETROL İNŞAAT SAGLIK GIDA V"
diye kesilen ünvanın devamı artık kayıp değil.)

## Deftere yanlış satır girmesini engelleyen kurallar

İki durumda satır CSV'ye **hiç yazılmaz**, "atlanmış" listesine sebebiyle
birlikte düşer:

- **Kendi içinde çelişen satır.** TUTAR + KDV ≠ TOPLAM ve KDV oranı hangi
  ikilinin doğru olduğunu söylemiyorsa, hangi sayının yanlış okunduğu
  bilinemez. Tahmin edip deftere yanlış matrah yazmaktansa satır atlanır.
  (Onarılabiliyorsa onarılır ve yapılan düzeltme arayüzde gösterilir.)
- **Modelin kopyaladığı fiş.** Aynı fotoğrafta aynı evrak no + aynı toplam +
  aynı ünvan ikinci kez dönerse bu iki fiş değil, bir fişin kopyasıdır.
  Zayıf modeller çoklu fiş istendiğinde sıradaki fişi okumak yerine öncekini
  tekrarlayabiliyor. Farklı fotoğraflardaki aynı evrak no etkilenmez.
