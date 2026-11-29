#!/usr/bin/env python3
"""
Fiş PDF Aktarım Aracı (Receipt PDF Transfer Tool)
FastAPI web application for converting receipt images/PDFs to accounting CSV

Port: 8093
URL: http://umhserver:8093 or http://192.168.0.10:8093

Two extraction engines:
  - "regex":  Tesseract OCR -> hand-written regex rules (the original engine)
  - "vision": the receipt IMAGE is sent straight to a local Ollama vision
              model, which returns the 9 fields as JSON. No OCR step, so
              crumpled/skewed thermal receipts that defeat Tesseract's line
              reading can still be read from the layout.
Both engines share the same amount normalization, KDV reconciliation and
validity rules, so their output is directly comparable (see /api/karsilastir).
"""

from fastapi import FastAPI, UploadFile, File, HTTPException, Form
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.concurrency import run_in_threadpool
import os
import csv
import io
import re
import json
import base64
import difflib
import tempfile
import time
from pathlib import Path
from typing import List, Dict, Tuple, Optional
from datetime import datetime

# Pillow is needed by BOTH engines (the vision engine still has to open and
# downscale the image), so it is imported separately from pytesseract -
# otherwise a missing pytesseract would also disable the vision path.
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# Try to import OCR
try:
    import pytesseract
    HAS_OCR = HAS_PIL
except ImportError:
    HAS_OCR = False

# Try to import PDF support
try:
    from pdf2image import convert_from_path
    HAS_PDF = True
except ImportError:
    HAS_PDF = False

# HTTP client for talking to Ollama
try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

app = FastAPI(title="Fiş PDF Aktarım Aracı", version="2.0.0")

# Configuration
UPLOAD_DIR = Path("/tmp/fis-uploads")
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR = Path("/tmp/fis-outputs")
OUTPUT_DIR.mkdir(exist_ok=True)

# --- Local AI (Ollama) configuration -------------------------------------
# All overridable with `docker run -e ...` so the model can be swapped
# without rebuilding the image.
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://192.168.0.10:11434").rstrip('/')
VISION_MODEL = os.getenv("VISION_MODEL", "qwen3-vl:8b")
# A single receipt can take 10-60s on a 16GB GPU; a multi-page PDF is one
# call per page, so the per-call timeout has to be generous.
VISION_TIMEOUT = int(os.getenv("VISION_TIMEOUT", "300"))
# Images consume a lot of context. Too small a window silently truncates the
# image tokens and the model "reads" a receipt it can only half see - and a
# model that was handed a truncated image answers with empty fields rather
# than complaining, so this is raised well above what a receipt should need.
VISION_NUM_CTX = int(os.getenv("VISION_NUM_CTX", "32768"))
# The answer is a short JSON object, but a thinking-capable model can spend
# its budget reasoning first; too small a cap truncates the JSON away.
VISION_NUM_PREDICT = int(os.getenv("VISION_NUM_PREDICT", "6000"))
# Phone photos are often 4000px+. Downscaling cuts latency a lot while
# keeping thermal-receipt print legible; 1600px long edge is a good balance.
MAX_IMAGE_EDGE = int(os.getenv("MAX_IMAGE_EDGE", "1600"))
# DPI used when rasterizing PDF pages for the vision model.
PDF_DPI = int(os.getenv("PDF_DPI", "200"))
# Which engine the web UI and /api/process use when none is requested.
DEFAULT_ENGINE = os.getenv("DEFAULT_ENGINE", "vision")
# Keep the model resident between receipts so a 50-file batch doesn't pay
# the model load cost on every single call.
VISION_KEEP_ALIVE = os.getenv("VISION_KEEP_ALIVE", "30m")
# Thousands separator in the exported CSV. Empty (the default) writes
# "5000,00"; set it to "." for "5.000,00" if the accounting software wants it.
AMOUNT_THOUSANDS_SEP = os.getenv("AMOUNT_THOUSANDS_SEP", "")

ENGINES = ("regex", "vision")

# Allowed file types
ALLOWED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.pdf', '.JPG', '.JPEG', '.PNG', '.PDF'}

# CSV field headers
CSV_HEADERS = [
    'EVRAK TARİHİ',
    'EVRAK NO',
    'TCKN/VKN',
    'SOYADI ÜNVAN',
    'ADI DEVAMI',
    'TUTAR',
    'KDV ORANI',
    'KDV TUTARI',
    'TOPLAM TUTAR'
]


# ---------------------------------------------------------------------------
# Shared field logic
#
# These were originally methods inside ReceiptProcessor's regex parser. They
# are module-level now because the vision engine needs exactly the same
# post-processing: the same Turkish amount formatting, the same
# TUTAR/KDV/TOPLAM arithmetic reconciliation and the same validity rule.
# Sharing them is what makes the two engines' output comparable rather than
# "two tools that happen to emit 9 columns".
# ---------------------------------------------------------------------------

def parse_turkish_amount(amount_str: str) -> float:
    """Parse a Turkish-format amount string ("1.234,56" or "650,00") into a float."""
    return float(amount_str.replace('.', '').replace(',', '.'))


def normalize_amount(amount_str: str) -> Optional[str]:
    """
    Clean up an OCR-extracted Turkish-format amount and return it in
    Turkish format (comma decimal, dot thousands) for the output CSV,
    e.g. "650,00" or "1.234,56". Returns None if it isn't a valid number.
    """
    amount_str = amount_str.strip().replace(' ', '')

    comma_count = amount_str.count(',')
    dot_count = amount_str.count('.')

    if comma_count >= 1 and dot_count >= 1:
        # Mixed separators - whichever one appears LAST is the real
        # decimal separator; anything before it is a thousands group.
        if amount_str.rindex(',') > amount_str.rindex('.'):
            # Comma is last -> already Turkish format, keep as-is.
            pass
        else:
            # Dot is last -> English format (comma=thousands,
            # dot=decimal); convert to Turkish.
            amount_str = amount_str.replace(',', '').replace('.', ',')
    elif comma_count >= 2:
        # Multiple commas, no dots at all - OCR misread every "."
        # thousands separator as "," too (e.g. "5,650,00" meaning
        # 5.650,00). Every comma except the LAST one is a thousands
        # group; only the last is the real decimal separator.
        parts = amount_str.split(',')
        amount_str = '.'.join(parts[:-1]) + ',' + parts[-1]
    elif dot_count >= 2:
        # Symmetric case: multiple dots, no commas - last dot is decimal.
        parts = amount_str.split('.')
        amount_str = '.'.join(parts[:-1]) + ',' + parts[-1]
    elif dot_count == 1 and comma_count == 0:
        # Only a single dot - ambiguous, but for a receipt amount this
        # is far more likely a decimal point (English-style OCR read)
        # than a thousands separator, so treat it as the decimal.
        amount_str = amount_str.replace('.', ',')
    # else: exactly one comma and no dot - already correct Turkish format

    # Validate it's a real number by parsing it as a float
    try:
        parse_turkish_amount(amount_str)
        return amount_str
    except ValueError:
        return None


def normalize_model_amount(value) -> Optional[str]:
    """
    Normalize an amount that came back from the VISION MODEL (not OCR).

    The prompt asks the model for a plain dot-decimal number with no
    thousands separator ("2350.00"), which is unambiguous - unlike OCR text,
    where "2.350" could be either 2350 or 2.35. So the strict reading is
    tried first and only a malformed answer falls back to the tolerant OCR
    normalizer. Getting this order wrong is a silent order-of-magnitude bug:
    the tolerant path would read a correct "2.350" from the model as 2,35.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return f"{float(value):.2f}".replace('.', ',')

    text = str(value).strip()
    if not text:
        return None

    # Strip currency noise the model sometimes adds despite the prompt.
    text = re.sub(r'(?i)\b(tl|try|₺|\$|usd|eur|€)\b', '', text)
    text = text.replace('₺', '').replace(' ', '').strip()
    if not text:
        return None

    # Strict form: digits with an optional single dot decimal part.
    if re.fullmatch(r'-?\d+(?:\.\d{1,2})?', text):
        try:
            return f"{float(text):.2f}".replace('.', ',')
        except ValueError:
            return None

    # Anything else (the model ignored the format instruction) goes through
    # the same tolerant logic used for OCR text.
    return normalize_amount(text)


def tckn_valid(value: str) -> bool:
    """
    Validate an 11-digit TCKN with its official checksum.
    (Verified against the standard test value 10000000146.)
    """
    if not re.fullmatch(r'\d{11}', value or '') or value[0] == '0':
        return False
    d = [int(c) for c in value]
    odd = d[0] + d[2] + d[4] + d[6] + d[8]
    even = d[1] + d[3] + d[5] + d[7]
    if (odd * 7 - even) % 10 != d[9]:
        return False
    return sum(d[:10]) % 10 == d[10]


def vkn_valid(value: str) -> bool:
    """Validate a 10-digit VKN with its official checksum."""
    if not re.fullmatch(r'\d{10}', value or ''):
        return False
    d = [int(c) for c in value]
    total = 0
    for i in range(9):
        tmp = (d[i] + 9 - i) % 10
        if tmp == 0:
            continue
        p = (tmp * pow(2, 9 - i)) % 9
        total += 9 if p == 0 else p
    return (10 - total % 10) % 10 == d[9]


def tax_id_valid(value: str) -> bool:
    """True if the number passes the TCKN (11-digit) or VKN (10-digit) checksum."""
    digits = re.sub(r'\D', '', value or '')
    if len(digits) == 11:
        return tckn_valid(digits)
    if len(digits) == 10:
        return vkn_valid(digits)
    return False


def pick_tax_id(candidates: List[str]) -> Optional[str]:
    """
    Choose the most believable tax number from the 10/11-digit runs found on
    a receipt.

    A receipt carries several long digit runs - phone number, Z number, EKÜ
    number, the customer's own card number - and taking the FIRST one (the
    old behaviour) picked up things like "00312864964", an 11-digit number
    starting with 0, which no TCKN can be. The checksum is used as a
    PREFERENCE, not a hard filter: if nothing passes it we still return the
    first candidate, so this can only improve on the old pick, never reject
    a number the old code would have accepted.
    """
    cleaned = [re.sub(r'\D', '', c) for c in candidates]
    cleaned = [c for c in cleaned if len(c) in (10, 11)]
    if not cleaned:
        return None
    for candidate in cleaned:
        if tax_id_valid(candidate):
            return candidate
    # Nothing checksums. Still drop an 11-digit number starting with 0,
    # which is structurally impossible for a TCKN.
    for candidate in cleaned:
        if not (len(candidate) == 11 and candidate[0] == '0'):
            return candidate
    return cleaned[0]


def sanitize_amounts(receipt: Dict[str, str], found_fields: List[str]) -> List[str]:
    """
    Drop amounts that cannot be real, BEFORE anything is derived from them.

    This is the guard that was missing: on a real receipt whose TOPLAM was
    OCR'd as "000,00", the reconciliation subtracted a KDV of 1083,33 from a
    zero total and wrote a matrah of -1083,33 into the ledger CSV. A total of
    zero or a negative amount is never a real receipt value, so such a value
    is cleared instead of being used as arithmetic input. KDV may legitimately
    be 0,00 (KDV-exempt), so only KDV is allowed to be zero.
    """
    dropped = []
    for field in ('TUTAR', 'TOPLAM TUTAR', 'KDV TUTARI'):
        raw = receipt.get(field)
        if not raw:
            continue
        try:
            value = parse_turkish_amount(raw)
        except (ValueError, AttributeError):
            value = None
        allow_zero = (field == 'KDV TUTARI')
        if value is None or value < 0 or (value == 0 and not allow_zero):
            receipt[field] = ''
            if field in found_fields:
                found_fields.remove(field)
            dropped.append(field)
    return dropped


def reconcile_amounts(receipt: Dict[str, str], found_fields: List[str],
                      direct_kdv_amount: Optional[str] = None) -> int:
    """
    Fill in whichever of TUTAR / TOPLAM TUTAR / KDV ORANI / KDV TUTARI are
    missing, by calculating them from the ones that were found.

    Returns the number of fields newly filled in, so the caller can keep its
    field count accurate. Mutates `receipt` and appends to `found_fields`.
    """
    added = 0
    try:
        tutar_val = parse_turkish_amount(receipt['TUTAR']) if receipt.get('TUTAR') else None
        toplam_val = parse_turkish_amount(receipt['TOPLAM TUTAR']) if receipt.get('TOPLAM TUTAR') else None
        rate_val = None
        if receipt.get('KDV ORANI'):
            rate_val = float(str(receipt['KDV ORANI']).replace('%', '').replace(',', '.'))
        kdv_val = None
        if receipt.get('KDV TUTARI'):
            kdv_val = parse_turkish_amount(receipt['KDV TUTARI'])
        elif direct_kdv_amount:
            kdv_val = parse_turkish_amount(direct_kdv_amount)

        # Refuse to calculate from values that cannot be real. Without this,
        # a TOPLAM that OCR'd as "000,00" becomes a zero total and the KDV is
        # subtracted from it into a negative matrah.
        if tutar_val is not None and tutar_val <= 0:
            tutar_val = None
        if toplam_val is not None and toplam_val <= 0:
            toplam_val = None
        if kdv_val is not None and kdv_val < 0:
            kdv_val = None
        if rate_val is not None and not (0 <= rate_val <= 100):
            rate_val = None
        # Inconsistent pair: the tax cannot exceed the VAT-inclusive total,
        # so one of the two was misread - don't derive the base from them.
        if kdv_val is not None and toplam_val is not None and kdv_val > toplam_val:
            kdv_val = None

        if kdv_val is None and tutar_val is not None and rate_val is not None:
            # Have base amount + rate -> derive KDV amount and total
            kdv_val = round(tutar_val * rate_val / 100, 2)
            if toplam_val is None:
                toplam_val = round(tutar_val + kdv_val, 2)
        elif kdv_val is not None and toplam_val is not None and tutar_val is None:
            # Have total + KDV amount -> derive base amount and rate
            tutar_val = round(toplam_val - kdv_val, 2)
            if rate_val is None and tutar_val > 0:
                rate_val = round(kdv_val / tutar_val * 100, 2)
        elif kdv_val is not None and tutar_val is not None and toplam_val is None:
            # Have base amount + KDV amount -> derive total and rate
            toplam_val = round(tutar_val + kdv_val, 2)
            if rate_val is None and tutar_val > 0:
                rate_val = round(kdv_val / tutar_val * 100, 2)
        elif toplam_val is not None and tutar_val is None and rate_val is not None:
            # Have the VAT-inclusive total + the rate -> back out the base.
            # (The regex engine rarely hits this, but the vision model often
            # reads the rate and the total off a receipt that never prints
            # the pre-tax figure at all.)
            tutar_val = round(toplam_val / (1 + rate_val / 100), 2)
            kdv_val = round(toplam_val - tutar_val, 2)
        elif toplam_val is not None and tutar_val is None:
            # No VAT info at all - assume TUTAR equals TOPLAM (no split available)
            tutar_val = toplam_val
        elif tutar_val is not None and toplam_val is None:
            toplam_val = tutar_val

        def fmt(v):
            return f"{v:.2f}".replace('.', ',') if v is not None else ''

        # A derived value can still come out implausible (a subtraction that
        # went negative). Never write one into the ledger CSV - leaving the
        # cell empty for the accountant to fill is correct; a negative matrah
        # is not.
        if tutar_val is not None and tutar_val <= 0:
            tutar_val = None
        if toplam_val is not None and toplam_val <= 0:
            toplam_val = None
        if kdv_val is not None and kdv_val < 0:
            kdv_val = None

        if tutar_val is not None and 'TUTAR' not in found_fields:
            receipt['TUTAR'] = fmt(tutar_val)
            found_fields.append('TUTAR')
            added += 1
        if toplam_val is not None and 'TOPLAM TUTAR' not in found_fields:
            receipt['TOPLAM TUTAR'] = fmt(toplam_val)
            found_fields.append('TOPLAM TUTAR')
            added += 1
        if rate_val is not None and 'KDV ORANI' not in found_fields:
            receipt['KDV ORANI'] = f"%{rate_val:g}"
            found_fields.append('KDV ORANI')
            added += 1
        if kdv_val is not None and 'KDV TUTARI' not in found_fields:
            receipt['KDV TUTARI'] = fmt(kdv_val)
            found_fields.append('KDV TUTARI')
            added += 1
    except (ValueError, ZeroDivisionError, TypeError):
        pass

    return added


def enforce_consistency(receipt: Dict[str, str]) -> Optional[str]:
    """
    Catch a row whose own numbers contradict each other and rebuild it.

    A real extraction came back as TUTAR 5437 + KDV 833 = 6270 against a
    TOPLAM of 5000. Nothing in the reconciliation noticed, because all four
    fields were present, so a wrong matrah would have gone straight into the
    ledger. When the three amounts don't add up, whichever PAIR agrees with
    the KDV rate is believed and the odd one out is recomputed:

      - KDV ~= TUTAR * oran        -> the base is right, fix TOPLAM
      - KDV ~= TOPLAM - TOPLAM/(1+oran) -> the inclusive total is right, fix TUTAR
        (this is the 5437 case: 5000 inclusive at 20% gives exactly 833,33)

    Returns a note describing the correction, or None if nothing was changed.
    """
    try:
        tutar = parse_turkish_amount(receipt['TUTAR']) if receipt.get('TUTAR') else None
        toplam = parse_turkish_amount(receipt['TOPLAM TUTAR']) if receipt.get('TOPLAM TUTAR') else None
        kdv = parse_turkish_amount(receipt['KDV TUTARI']) if receipt.get('KDV TUTARI') else None
        rate = None
        if receipt.get('KDV ORANI'):
            rate = float(str(receipt['KDV ORANI']).replace('%', '').replace(',', '.'))
    except (ValueError, AttributeError, TypeError):
        return None

    if None in (tutar, toplam, kdv) or not toplam:
        return None

    # Already adds up - nothing to do.
    if abs(tutar + kdv - toplam) <= 0.02:
        return None

    if rate is None or rate <= 0:
        return None

    tolerance = max(0.05, toplam * 0.01)

    kdv_from_base = round(tutar * rate / 100, 2)
    base_from_total = round(toplam / (1 + rate / 100), 2)
    kdv_from_total = round(toplam - base_from_total, 2)

    base_agrees = abs(kdv - kdv_from_base) <= tolerance
    total_agrees = abs(kdv - kdv_from_total) <= tolerance

    def fmt(value):
        return f"{value:.2f}".replace('.', ',')

    if total_agrees and not base_agrees:
        old = receipt['TUTAR']
        receipt['TUTAR'] = fmt(base_from_total)
        receipt['KDV TUTARI'] = fmt(kdv_from_total)
        return (f"TUTAR {old} ile TOPLAM {receipt['TOPLAM TUTAR']} ve %{rate:g} KDV "
                f"birbirini tutmuyordu; KDV dahil toplamdan matrah yeniden "
                f"hesaplandı ({receipt['TUTAR']}).")

    if base_agrees and not total_agrees:
        old = receipt['TOPLAM TUTAR']
        receipt['TOPLAM TUTAR'] = fmt(round(tutar + kdv, 2))
        return (f"TOPLAM {old} matrah ve KDV ile tutmuyordu; "
                f"TUTAR + KDV olarak düzeltildi ({receipt['TOPLAM TUTAR']}).")

    return (f"DİKKAT: TUTAR {receipt['TUTAR']} + KDV {receipt['KDV TUTARI']} "
            f"= {fmt(tutar + kdv)}, ama TOPLAM {receipt['TOPLAM TUTAR']}. "
            f"Hangisinin yanlış okunduğu belirlenemedi - elle kontrol edin.")


def split_long_title(receipt: Dict[str, str], found_fields: List[str]) -> bool:
    """
    A company name longer than the column allows overflows into ADI DEVAMI
    instead of being cut off.

    "MEHMETÇIK VAKFI TURİZM PETROL İNŞAAT SAGLIK GIDA V" was truncated at
    exactly 50 characters mid-word while ADI DEVAMI sat empty - that second
    column exists precisely for the rest of the name.
    """
    title = receipt.get('SOYADI ÜNVAN') or ''
    if len(title) <= 50 or receipt.get('ADI DEVAMI'):
        return False

    cut = title.rfind(' ', 0, 51)
    if cut <= 0:
        cut = 50
    receipt['SOYADI ÜNVAN'] = title[:cut].strip()
    receipt['ADI DEVAMI'] = title[cut:].strip()[:50]
    if receipt['ADI DEVAMI'] and 'ADI DEVAMI' not in found_fields:
        found_fields.append('ADI DEVAMI')
    return True


def canonicalize_amounts(receipt: Dict[str, str]) -> None:
    """
    Write every amount in ONE format, so a row never mixes styles.

    A real row came out as TUTAR "5000,00" next to TOPLAM TUTAR "5.000,00" -
    the same number written two ways, because a regex-matched value keeps the
    receipt's own punctuation while a calculated one is formatted from a
    float. Accounting software reading a thousands dot as a decimal point is
    an order-of-magnitude error, so the separator is dropped by default and
    only added back if AMOUNT_THOUSANDS_SEP asks for it.
    """
    for field in ('TUTAR', 'KDV TUTARI', 'TOPLAM TUTAR'):
        raw = receipt.get(field)
        if not raw:
            continue
        try:
            value = parse_turkish_amount(raw)
        except (ValueError, AttributeError):
            continue
        if AMOUNT_THOUSANDS_SEP:
            whole, _, decimals = f"{value:,.2f}".partition('.')
            whole = whole.replace(',', AMOUNT_THOUSANDS_SEP)
            receipt[field] = f"{whole},{decimals}"
        else:
            receipt[field] = f"{value:.2f}".replace('.', ',')


def is_unrepairable(note: Optional[str]) -> bool:
    """
    True when enforce_consistency() could not decide which number was misread.

    Such a row is NOT exported. A row that contradicts itself is a wrong
    matrah waiting to enter the ledger, and a missing row the accountant
    types in by hand is the cheaper mistake. The reason travels with the
    skipped file so it is visible without opening the web interface.
    """
    return bool(note) and note.startswith('DİKKAT')


def is_valid_receipt(found_fields: List[str]) -> bool:
    """
    Consider a receipt valid if the core identifying fields are present:
    date, receipt no, tax ID, vendor name, and at least one amount.
    KDV rate/amount are bonus - OCR on crumpled/blurry thermal receipts
    often can't recover them, but the accountant can fill those by hand
    if the rest of the row is correct.
    """
    core_fields = ['EVRAK TARİHİ', 'EVRAK NO', 'TCKN/VKN', 'SOYADI ÜNVAN']
    has_core = sum(1 for f in core_fields if f in found_fields) >= 3
    has_amount = 'TUTAR' in found_fields or 'TOPLAM TUTAR' in found_fields
    return has_core and has_amount


# ---------------------------------------------------------------------------
# Vision engine: the receipt image goes straight to a local Ollama model
# ---------------------------------------------------------------------------

# The model answers with these ASCII keys; Turkish column names with spaces
# and dotted İ in a JSON schema are a needless source of mismatch.
MODEL_FIELD_MAP = {
    'evrak_tarihi': 'EVRAK TARİHİ',
    'evrak_no': 'EVRAK NO',
    'tckn_vkn': 'TCKN/VKN',
    'unvan': 'SOYADI ÜNVAN',
    'unvan_devami': 'ADI DEVAMI',
    'tutar': 'TUTAR',
    'kdv_orani': 'KDV ORANI',
    'kdv_tutari': 'KDV TUTARI',
    'toplam_tutar': 'TOPLAM TUTAR',
}

# Passed to Ollama as `format`, which constrains decoding to this schema -
# so we get parseable JSON instead of a chatty "Here is the data you asked
# for:" preamble that has to be salvaged with a regex.
RECEIPT_PROPERTIES = {
    "evrak_tarihi": {"type": "string"},
    "evrak_no": {"type": "string"},
    "tckn_vkn": {"type": "string"},
    "unvan": {"type": "string"},
    "unvan_devami": {"type": "string"},
    "tutar": {"type": "string"},
    "kdv_orani": {"type": "string"},
    "kdv_tutari": {"type": "string"},
    "toplam_tutar": {"type": "string"},
    "coklu_kdv": {"type": "boolean"},
}

# A photo usually holds SEVERAL receipts side by side - that is how they are
# photographed in practice. Asking for one object per image made the model
# agonise over which receipt was meant (visible in its thinking output) and,
# even when it answered, lost the other receipts in the frame.
VISION_SCHEMA = {
    "type": "object",
    "properties": {
        "fisler": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": RECEIPT_PROPERTIES,
                "required": list(MODEL_FIELD_MAP.keys()),
            },
        },
    },
    "required": ["fisler"],
}

VISION_PROMPT = """Bu görüntüde bir veya birden fazla Türk fişi/faturası var.
Görüntüdeki HER fişi ayrı ayrı oku ve her biri için aşağıdaki alanları doldur.

Yanıtı şu biçimde ver: {"fisler": [ {...birinci fiş...}, {...ikinci fiş...} ]}
Görüntüde tek fiş varsa listede tek nesne olsun. Fişleri soldan sağa,
yukarıdan aşağıya sırayla yaz. Aynı fişi iki kez yazma.

ALANLAR (her fiş için):
- evrak_tarihi: Belgenin tarihi. GG/AA/YYYY biçiminde yaz (örnek: 15/08/2026).
- evrak_no: Fiş/belge/fatura numarası ("FİŞ NO", "BELGE NO", "FATURA NO" etiketinin değeri).
  Saat (16:28), adres kapı numarası, Z numarası, EKÜ numarası veya kasa numarası DEĞİL.
- tckn_vkn: SATICININ vergi numarası. 10 haneli VKN veya 11 haneli TCKN. Sadece rakam yaz.
  BU ALANI BOŞ BIRAKMA - fişte neredeyse her zaman vardır, dikkatle ara.
  Genelde vergi dairesi adının yanında yazar ve şu kalıplarda görünür:
    "MALTEPE VD 5760485674"   -> 5760485674
    "V.D.: KADIKÖY VN: 1234567890" -> 1234567890
    "VERGİ NO: 1234567890", "VKN 1234567890", "TCKN 12345678901"
  Vergi dairesi adını değil, yanındaki SAYIYI yaz.
  Şunlar vergi numarası DEĞİLDİR, bunları yazma: telefon numarası,
  MERSİS NO, EKÜ NO, Z NO, fiş numarası, yazarkasa/ÖKC cihaz seri numarası
  (fişin en altında yıldızla yazar), banka kartı numarası, barkod.
- unvan: Satıcının ticari ünvanı, fişte yazdığı gibi (ilk satır).
- unvan_devami: Ünvan ikinci satıra taşıyorsa devamı (örnek: "SAN. VE TİC. A.Ş."). Yoksa boş bırak.
- tutar: KDV HARİÇ matrah tutarı.
- kdv_orani: KDV oranı, sadece tam sayı (örnek: "20", "10", "1"). % işareti koyma.
- kdv_tutari: KDV tutarı.
- toplam_tutar: KDV DAHİL ödenen genel toplam.
- coklu_kdv: Fişte birden fazla KDV oranı varsa true, tek oran varsa false.

KURALLAR:
1. Tutarları düz sayı olarak yaz: ondalık ayırıcı NOKTA, iki ondalık basamak, binlik ayırıcı YOK,
   para birimi YOK. Doğru: "2350.00", "48900.00". Yanlış: "2.350,00", "2350,00 TL", "₺2350".
2. Bir alanı fişte göremiyorsan o alanı boş string ("") olarak döndür. ASLA tahmin etme, uydurma.
3. Fişte birden fazla KDV oranı varsa: kdv_orani alanına toplamda en büyük payı olan oranı yaz,
   kdv_tutari alanına fişteki TÜM KDV tutarlarının toplamını yaz ve coklu_kdv'yi true yap.
4. Yazarkasa fişlerinde TOPLAM satırı KDV DAHİLDİR. Matrahı oradan hesaplayıp yazma,
   fişte ayrıca matrah yazıyorsa onu kullan; yazmıyorsa tutar alanını boş bırak.
5. Görüntüdeki her fiş için listeye bir nesne ekle. Bir fişin alanlarını
   okuyamıyorsan bile o fişi listeye ekle, okuyamadığın alanları boş bırak.
6. Uzun uzun düşünme, doğrudan JSON'u yaz. Sadece JSON döndür, başka açıklama yazma."""

# Qwen3-family soft switch. The `think: false` API parameter is NOT honoured
# by this model (measured: think_sent=true yet the answer still carried ~2500
# tokens of reasoning, which exhausted the budget before any JSON was written).
# This prompt token is the supported way to turn reasoning off for a turn; on
# a model that doesn't know it, it is just an ignored word.
NO_THINK_PROMPT = VISION_PROMPT + "\n\n/no_think"


class VisionExtractor:
    """
    Sends a receipt image to a local Ollama vision model and turns its JSON
    answer into the same 9-field row the regex engine produces.
    """

    def __init__(self, model: Optional[str] = None, url: Optional[str] = None):
        self.model = model or VISION_MODEL
        self.url = (url or OLLAMA_URL).rstrip('/')
        # Thinking-capable models waste time (and tokens) reasoning out loud
        # about a data-entry task, so it is switched off. Models that don't
        # support the flag at all reject the request, so the first rejection
        # disables it for the rest of the batch instead of failing 50 files.
        self._send_think = True
        # Request variant that last produced a usable row (see _attempt_plan).
        self._preferred: Optional[Dict] = None
        self._last_dropped: List[str] = []

    # -- availability ----------------------------------------------------

    def model_details(self) -> Dict:
        """
        /api/show for the configured model. Returns {} on older Ollama builds
        that don't serve it, so callers must treat an empty dict as "unknown",
        not as "unsupported".
        """
        if not HAS_REQUESTS:
            return {}
        try:
            resp = requests.post(f"{self.url}/api/show",
                                 json={'model': self.model}, timeout=15)
            if resp.status_code != 200:
                return {}
            return resp.json() or {}
        except Exception:
            return {}

    def check(self) -> Dict:
        """Probe Ollama and report whether the configured model is usable."""
        info = {'ok': False, 'url': self.url, 'model': self.model,
                'message': '', 'models': [], 'capabilities': []}

        if not HAS_REQUESTS:
            info['message'] = "Python 'requests' paketi kurulu değil"
            return info
        if not HAS_PIL:
            info['message'] = "Pillow kurulu değil - görüntü hazırlanamaz"
            return info

        try:
            resp = requests.get(f"{self.url}/api/tags", timeout=10)
            resp.raise_for_status()
            names = [m.get('name', '') for m in resp.json().get('models', [])]
        except Exception as e:
            info['message'] = (f"Ollama'ya ulaşılamadı ({self.url}): "
                               f"{type(e).__name__}: {str(e)[:120]}")
            return info

        info['models'] = names

        installed = self.model in names
        near: List[str] = []
        if not installed:
            # Tolerate "qwen3-vl" vs "qwen3-vl:latest" style tag differences.
            base = self.model.split(':')[0]
            near = [n for n in names if n.split(':')[0] == base]

        if not installed and not near:
            info['message'] = (f"Model '{self.model}' sunucuda yok. "
                               f"Çekmek için: ollama pull {self.model}")
            return info

        # Being installed is NOT enough: a TEXT model passes that test and
        # then silently ignores the image, answering with empty fields after
        # burning a minute of GPU time. Ask Ollama what the model can do.
        details = self.model_details()
        capabilities = details.get('capabilities')
        if isinstance(capabilities, list):
            info['capabilities'] = capabilities
            if 'vision' not in capabilities:
                info['message'] = (
                    f"'{self.model}' görüntü okuyamıyor "
                    f"(yetenekleri: {', '.join(capabilities) or '-'}). "
                    f"Bu bir metin modeli, fiş fotoğrafını göremez - alanlar boş döner. "
                    f"Görüntü modeli gerekiyor: ollama pull qwen3-vl:8b")
                return info

        # Only send think=false to a model that actually has the setting.
        thinking = details.get('thinking')
        if isinstance(thinking, dict):
            values = thinking.get('values') or []
            self._send_think = bool(values) and values != [False]
        elif isinstance(capabilities, list):
            self._send_think = 'thinking' in capabilities

        info['ok'] = True
        if near:
            info['message'] = (f"'{self.model}' tam eşleşmedi, sunucuda {near} var; "
                               f"çağrı yine de denenecek")
        else:
            info['message'] = 'hazır'
        return info

    # -- image preparation ------------------------------------------------

    @staticmethod
    def encode_image(image) -> str:
        """Downscale and JPEG-encode a page image to base64 for the API."""
        img = image
        if img.mode not in ('RGB', 'L'):
            img = img.convert('RGB')

        w, h = img.size
        longest = max(w, h)
        if longest > MAX_IMAGE_EDGE:
            scale = MAX_IMAGE_EDGE / float(longest)
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                             Image.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=88, optimize=True)
        # The REST API wants a single-line base64 string, no newlines.
        return base64.b64encode(buf.getvalue()).decode('ascii')

    # -- the call ---------------------------------------------------------

    def _call_ollama(self, b64_image: str, use_format: bool = True,
                     num_predict: Optional[int] = None,
                     no_think: bool = False) -> Tuple[Optional[Dict], Optional[str]]:
        """
        POST one image to /api/chat. Returns (full response dict, error).

        The WHOLE response is returned, not just the text, because the token
        counters in it are the only way to tell whether the model actually
        received the image: a prompt of a few hundred tokens means the image
        never reached it, while an image costs thousands. Diagnosing an
        all-empty answer without that number is guesswork.
        """
        payload = {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": NO_THINK_PROMPT if no_think else VISION_PROMPT,
                "images": [b64_image],
            }],
            "stream": False,
            "options": {
                "temperature": 0,
                "num_ctx": VISION_NUM_CTX,
                "num_predict": num_predict or VISION_NUM_PREDICT,
            },
            "keep_alive": VISION_KEEP_ALIVE,
        }
        if use_format:
            payload["format"] = VISION_SCHEMA
        if self._send_think:
            payload["think"] = False

        for attempt in (1, 2):
            try:
                resp = requests.post(f"{self.url}/api/chat", json=payload,
                                     timeout=VISION_TIMEOUT)
            except Exception as e:
                return None, f"Ollama bağlantı hatası: {type(e).__name__}: {str(e)[:120]}"

            if resp.status_code == 400 and attempt == 1 and 'think' in payload:
                # Most likely "model does not support thinking" - drop the
                # flag and retry once, for the whole batch.
                body = (resp.text or '')[:200]
                if 'think' in body.lower():
                    self._send_think = False
                    payload.pop('think', None)
                    continue
                return None, f"Ollama 400: {body}"

            if resp.status_code != 200:
                return None, f"Ollama HTTP {resp.status_code}: {(resp.text or '')[:160]}"

            try:
                data = resp.json()
            except ValueError:
                return None, "Ollama yanıtı JSON değil"

            return data, None

        return None, "Ollama çağrısı başarısız"

    @staticmethod
    def response_stats(data: Dict) -> Dict:
        """
        Pull the diagnostic counters out of an Ollama response.

        prompt_eval_count is the important one: it counts the tokens the model
        read, image included. A receipt image costs thousands of tokens, so a
        few hundred here proves the image was dropped rather than misread.
        """
        message = data.get('message') or {}
        return {
            'prompt_tokens': data.get('prompt_eval_count'),
            'output_tokens': data.get('eval_count'),
            'done_reason': data.get('done_reason'),
            'has_thinking': bool(message.get('thinking')),
            'context_limit': VISION_NUM_CTX,
        }

    @staticmethod
    def _parse_json(content: str) -> Tuple[Optional[Dict], Optional[str]]:
        """Parse the model's answer, salvaging a JSON object if it added prose."""
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                return parsed, None
        except ValueError:
            pass

        match = re.search(r'\{.*\}', content, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    return parsed, None
            except ValueError:
                pass

        return None, f"Model yanıtı JSON olarak okunamadı: {content[:200]}"

    # -- field cleanup ----------------------------------------------------

    @staticmethod
    def _clean_date(value) -> Optional[str]:
        """Accept 15/08/2026, 15.08.2026, 15-08-2026 or 2026-08-15 -> DD/MM/YYYY."""
        if not value:
            return None
        text = str(value).strip()

        m = re.search(r'\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b', text)
        if m:
            year, month, day = m.groups()
        else:
            m = re.search(r'\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b', text)
            if not m:
                return None
            day, month, year = m.groups()
            if len(year) == 2:
                year = f"20{year}"

        try:
            d, mo, y = int(day), int(month), int(year)
        except ValueError:
            return None
        if not (1 <= d <= 31 and 1 <= mo <= 12 and 2000 <= y <= 2099):
            return None
        return f"{d:02d}/{mo:02d}/{y}"

    @staticmethod
    def _clean_vkn(value) -> Optional[str]:
        if not value:
            return None
        digits = re.sub(r'\D', '', str(value))
        if len(digits) not in (10, 11):
            return None
        # An 11-digit TCKN can never start with 0, so such a number is a
        # misread rather than a tax id.
        if len(digits) == 11 and digits[0] == '0':
            return None
        return digits

    @staticmethod
    def _clean_evrak_no(value) -> Optional[str]:
        if not value:
            return None
        text = str(value).strip()
        # A time slipped in instead of the document number.
        if re.fullmatch(r'\d{1,2}:\d{2}(:\d{2})?', text):
            return None
        text = re.sub(r'\s+', '', text)
        if not re.search(r'\d', text):
            return None
        return text[:20]

    @staticmethod
    def _clean_text(value) -> Optional[str]:
        if not value:
            return None
        text = re.sub(r'\s+', ' ', str(value)).strip()
        # Kept longer than the 50-character column on purpose: a name that
        # overflows is split across SOYADI ÜNVAN and ADI DEVAMI by
        # split_long_title() rather than being cut off mid-word here.
        return text[:100] if text else None

    @staticmethod
    def _clean_rate(value) -> Optional[str]:
        if value in (None, ''):
            return None
        text = str(value).replace('%', '').replace(',', '.').strip()
        try:
            rate = float(text)
        except ValueError:
            return None
        if not (0 <= rate <= 100):
            return None
        return f"%{rate:g}"

    def _to_receipt(self, parsed: Dict) -> Tuple[Dict, List[str], int]:
        """Map the model's JSON onto the 9 CSV fields, cleaning each one."""
        receipt = {field: '' for field in CSV_HEADERS}
        found: List[str] = []

        cleaners = {
            'evrak_tarihi': self._clean_date,
            'evrak_no': self._clean_evrak_no,
            'tckn_vkn': self._clean_vkn,
            'unvan': self._clean_text,
            'unvan_devami': self._clean_text,
            'tutar': normalize_model_amount,
            'kdv_orani': self._clean_rate,
            'kdv_tutari': normalize_model_amount,
            'toplam_tutar': normalize_model_amount,
        }

        for model_key, column in MODEL_FIELD_MAP.items():
            cleaned = cleaners[model_key](parsed.get(model_key))
            if cleaned:
                receipt[column] = cleaned
                found.append(column)

        # Clear impossible amounts before anything is calculated from them.
        dropped = sanitize_amounts(receipt, found)
        self._last_dropped = dropped
        field_count = len(found) - len(dropped)
        # Same arithmetic reconciliation the regex engine gets, so a model
        # that read only the total and the rate still yields a full row.
        field_count += reconcile_amounts(receipt, found)
        if split_long_title(receipt, found):
            field_count += 1
        self._last_note = enforce_consistency(receipt)
        canonicalize_amounts(receipt)
        return receipt, found, field_count

    # -- public API -------------------------------------------------------

    def extract_all(self, image, label: str) -> Tuple[List[Dict], Dict]:
        """
        Extract EVERY receipt visible in one page image.

        Returns (list of receipt rows, meta dict with timing/raw/reason). The
        list is empty when nothing usable came back; `meta['reason']` then
        says why.
        """
        meta: Dict = {'engine': 'vision', 'model': self.model, 'duration': None,
                      'raw_preview': '', 'coklu_kdv': False, 'field_count': 0,
                      'count': 0}

        if not HAS_REQUESTS:
            meta['reason'] = "Python 'requests' paketi kurulu değil"
            return [], meta

        started = time.time()
        try:
            b64 = self.encode_image(image)
        except Exception as e:
            meta['reason'] = f"Görüntü hazırlanamadı: {type(e).__name__}: {str(e)[:80]}"
            return [], meta

        meta['image_bytes'] = int(len(b64) * 3 / 4)

        # Measured on this hardware with qwen3-vl:8b: the model reads a receipt
        # correctly, but it also produces ~900 tokens of thinking, and a
        # schema-constrained answer that runs out of budget comes back as the
        # shortest object the schema allows - all nine fields empty, with no
        # error anywhere. So a barren answer is retried with a bigger budget
        # and then without the schema at all, which is the shape that
        # demonstrably produced a complete answer on this setup.
        attempts = self._attempt_plan()
        last_reason = None

        for step in attempts:
            data, error = self._call_ollama(b64, use_format=step['use_format'],
                                            num_predict=step['num_predict'],
                                            no_think=step.get('no_think', False))
            if error:
                # A transport or HTTP failure won't be fixed by changing the
                # generation settings - stop rather than burn GPU time.
                meta['duration'] = round(time.time() - started, 1)
                meta['reason'] = error
                return [], meta

            stats = self.response_stats(data)
            meta['stats'] = stats
            meta['attempt'] = step['tag']
            content = self._strip_thinking((data.get('message') or {}).get('content', '') or '')
            meta['raw_preview'] = re.sub(r'\s+', ' ', content)[:400]

            parsed = None
            if content:
                parsed, parse_error = self._parse_json(content)
                if parse_error:
                    last_reason = f"{parse_error} {self._stats_note(stats)}"
            else:
                last_reason = f"Model boş yanıt verdi. {self._stats_note(stats)}"

            if parsed is not None:
                answers = self._receipt_dicts(parsed)
                rows: List[Dict] = []
                total_fields = 0
                any_coklu = False

                notes: List[str] = []
                rejected: List[str] = []
                seen: set = set()
                for answer in answers:
                    receipt, found, field_count = self._to_receipt(answer)
                    note = getattr(self, '_last_note', None)
                    if is_unrepairable(note):
                        rejected.append(f"{receipt.get('SOYADI ÜNVAN', '?')}: {note}")
                        continue
                    if is_valid_receipt(found):
                        # A weaker model asked for several receipts sometimes
                        # repeats one of them instead of reading the next:
                        # the same EVRAK NO and the same total appearing twice
                        # in ONE photo is a copy, not two receipts.
                        fingerprint = (receipt.get('EVRAK NO', ''),
                                       receipt.get('TOPLAM TUTAR', ''),
                                       receipt.get('SOYADI ÜNVAN', ''))
                        if fingerprint in seen:
                            rejected.append(
                                f"{receipt.get('SOYADI ÜNVAN', '?')}: aynı fiş "
                                f"(evrak no {fingerprint[0]}, toplam {fingerprint[1]}) "
                                f"bu fotoğrafta ikinci kez döndürüldü - "
                                f"model fişi kopyalamış, satır atlandı.")
                            continue
                        seen.add(fingerprint)
                        rows.append(receipt)
                        total_fields += field_count
                        any_coklu = any_coklu or bool(answer.get('coklu_kdv'))
                        if note:
                            notes.append(f"{receipt.get('SOYADI ÜNVAN', '')}: {note}")

                if rows:
                    # Remember what worked so the rest of the batch starts here
                    # instead of paying for the failed attempts on every file.
                    self._preferred = step
                    meta['notes'] = notes
                    meta['rejected'] = rejected
                    meta['count'] = len(rows)
                    meta['field_count'] = total_fields
                    meta['coklu_kdv'] = any_coklu
                    meta['duration'] = round(time.time() - started, 1)
                    return rows, meta

                if answers and any(
                        any(str(a.get(k, '')).strip() for k in MODEL_FIELD_MAP)
                        for a in answers):
                    # The model read SOMETHING - a different budget or a
                    # dropped schema won't conjure the missing fields.
                    last_reason = (f"{len(answers)} fiş okundu ama hiçbiri geçerli satır "
                                   f"üretmedi. {self._stats_note(stats)}")
                    break

                last_reason = (f"Model {len(answers)} fiş döndürdü, alanları boş. "
                               f"{self._stats_note(stats)}")

        meta['duration'] = round(time.time() - started, 1)

        reason = last_reason or "Model kullanılabilir bir yanıt vermedi."
        if getattr(self, '_last_dropped', None):
            reason += (f" Okunan ama imkânsız olduğu için elenen alanlar: "
                       f"{', '.join(self._last_dropped)}.")
        meta['reason'] = f"{reason} Model yanıtı: \"{meta['raw_preview']}\""
        return [], meta

    @staticmethod
    def _strip_thinking(content: str) -> str:
        """
        Remove an inline <think>...</think> block.

        Ollama normally keeps reasoning in its own `thinking` field, but some
        builds and templates leave the tag inside the answer instead, where it
        would defeat JSON parsing. An unterminated opening tag means the model
        ran out of budget mid-thought and never wrote an answer at all.
        """
        if '<think>' not in content:
            return content
        content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL)
        if '<think>' in content:
            return ''
        return content.strip()

    @staticmethod
    def _receipt_dicts(parsed: Dict) -> List[Dict]:
        """
        Pull the per-receipt objects out of the model's answer.

        The schema asks for {"fisler": [...]}, but a model that ignores the
        wrapper and answers with a bare receipt object is still understood, so
        the stricter schema can't make things worse than before.
        """
        listed = parsed.get('fisler')
        if isinstance(listed, list):
            return [item for item in listed if isinstance(item, dict)]
        if any(key in parsed for key in MODEL_FIELD_MAP):
            return [parsed]
        # Some models wrap the list under another single key.
        for value in parsed.values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                if any(key in value[0] for key in MODEL_FIELD_MAP):
                    return [item for item in value if isinstance(item, dict)]
        return []

    def _attempt_plan(self) -> List[Dict]:
        """
        The request variants to try, in order, until one yields a usable row.

        Whichever variant last succeeded is tried first, so a batch pays the
        exploration cost once rather than per receipt.
        """
        # Fast path first: with reasoning switched off the model writes only
        # the JSON (a few hundred tokens) instead of thinking for thousands,
        # which is the difference between seconds and a minute per receipt.
        # The budget is the same either way - num_predict is a cap, not a
        # target, so a short answer costs nothing extra.
        quick = {'use_format': True, 'num_predict': VISION_NUM_PREDICT,
                 'no_think': True, 'tag': '/no_think + şema'}
        schema_normal = {'use_format': True, 'num_predict': VISION_NUM_PREDICT,
                         'no_think': False, 'tag': 'şema'}
        schema_wide = {'use_format': True, 'num_predict': VISION_NUM_PREDICT * 2,
                       'no_think': False, 'tag': 'şema + geniş bütçe'}
        # No schema: the model writes the JSON itself, guided by the prompt,
        # and _parse_json() salvages it. Measured to work on this setup.
        no_schema = {'use_format': False, 'num_predict': VISION_NUM_PREDICT * 2,
                     'no_think': False, 'tag': 'şemasız'}

        plan = [quick, schema_normal, schema_wide, no_schema]
        preferred = getattr(self, '_preferred', None)
        if preferred in plan:
            plan = [preferred] + [s for s in plan if s is not preferred]
        return plan

    @staticmethod
    def _stats_note(stats: Dict) -> str:
        """One-line human-readable verdict on whether the image got through."""
        prompt_tokens = stats.get('prompt_tokens')
        parts = [f"Girdi {prompt_tokens if prompt_tokens is not None else '?'} token",
                 f"çıktı {stats.get('output_tokens') if stats.get('output_tokens') is not None else '?'} token",
                 f"bitiş={stats.get('done_reason')}"]
        if stats.get('has_thinking'):
            parts.append("model düşünme üretti")
        note = ', '.join(parts) + '.'

        if isinstance(prompt_tokens, int):
            if prompt_tokens < 800:
                note += (" DİKKAT: bu kadar az girdi tokeni görüntünün modele hiç "
                         "ulaşmadığını gösterir (sadece metin istemi okunmuş).")
            limit = stats.get('context_limit')
            if isinstance(limit, int) and prompt_tokens >= limit * 0.95:
                note += (f" DİKKAT: girdi bağlam sınırını ({limit}) doldurmuş, "
                         f"görüntü kırpılmış olabilir - VISION_NUM_CTX artırın "
                         f"veya MAX_IMAGE_EDGE düşürün.")
        return note


class ReceiptProcessor:
    """Process receipt images and extract data."""

    def __init__(self, engine: str = "regex", extractor: Optional[VisionExtractor] = None):
        self.engine = engine if engine in ENGINES else "regex"
        self.extractor = extractor
        self.receipts: List[Dict] = []
        self.skipped: List[Tuple[str, str]] = []
        self.extraction_notes: List[Dict] = []
        # Which page label produced which row - needed to line rows up
        # against the reference CSV in /api/karsilastir.
        self.rows_by_label: Dict[str, Dict] = {}
        # Every page label submitted, in order - including the ones that were
        # skipped, so scoring can count a skipped receipt as a miss instead
        # of dropping it out of the denominator.
        self.page_labels: List[str] = []
        self.total_duration: float = 0.0

    def process_file(self, file_path: str, filename: str) -> None:
        """
        Process a single uploaded file. A PDF may contain MULTIPLE separate
        receipts/invoices (one per page) - each page is parsed as its OWN
        receipt row. Combining all pages into one blob of text before
        parsing was the earlier bug: it mixed numbers from different receipts
        together into garbage values.

        The page list is built once and then handed to whichever engine is
        selected, so both engines see exactly the same page images.
        """
        try:
            if not HAS_PIL:
                self._skip_whole_file(filename, "Pillow kurulu değil - görüntü açılamıyor")
                return

            pages: List[Tuple[object, str]] = []

            if filename.lower().endswith('.pdf'):
                if not HAS_PDF:
                    self._skip_whole_file(filename, "PDF support not available - install pdf2image")
                    return

                try:
                    images = convert_from_path(file_path, dpi=PDF_DPI)
                except Exception as e:
                    self._skip_whole_file(filename, f"Failed to convert PDF: {str(e)[:50]}")
                    return

                if not images:
                    self._skip_whole_file(filename, "PDF has no pages")
                    return

                total_pages = len(images)
                for page_num, image in enumerate(images, start=1):
                    if total_pages > 1:
                        page_label = f"{filename} (sayfa {page_num}/{total_pages})"
                    else:
                        page_label = filename
                    pages.append((image, page_label))
            else:
                pages.append((Image.open(file_path), filename))

            for image, page_label in pages:
                self.page_labels.append(page_label)
                if self.engine == 'vision':
                    self._process_page_vision(image, page_label)
                else:
                    if not HAS_OCR:
                        self.skipped.append((page_label, "OCR not available - install pytesseract"))
                        continue
                    started = time.time()
                    page_text = pytesseract.image_to_string(image, lang='tur+eng')
                    self.total_duration += time.time() - started
                    self._process_page_text(page_text, page_label)

        except Exception as e:
            self._skip_whole_file(filename, f"Error: {str(e)[:50]}")

    def _skip_whole_file(self, filename: str, reason: str) -> None:
        """
        Record a file that failed before any page could be read. The label is
        still registered so the comparison scoring counts it as a miss.
        """
        if filename not in self.page_labels:
            self.page_labels.append(filename)
        self.skipped.append((filename, reason))

    def _process_page_vision(self, image, label: str) -> None:
        """Send ONE page image to the local vision model and record the result."""
        if self.extractor is None:
            self.skipped.append((label, "Vision motoru hazır değil"))
            return

        receipts, meta = self.extractor.extract_all(image, label)
        if meta.get('duration'):
            self.total_duration += meta['duration']

        for rejected in (meta.get('rejected') or []):
            self.skipped.append((label, rejected))

        if not receipts:
            if not meta.get('rejected'):
                self.skipped.append((label, meta.get('reason', 'Vision modeli alanları çıkaramadı')))
            return

        # One photo often holds several receipts; each becomes its own CSV row
        # under its own label, the same way a multi-page PDF already did.
        total = len(receipts)
        if total > 1 and label in self.page_labels:
            self.page_labels.remove(label)

        for index, receipt in enumerate(receipts, start=1):
            row_label = label if total == 1 else f"{label} (fiş {index}/{total})"
            if total > 1:
                self.page_labels.append(row_label)
            self.receipts.append(receipt)
            self.rows_by_label[row_label] = receipt
            self.extraction_notes.append({
                'file': row_label,
                'engine': 'vision',
                'field_count': meta.get('field_count', 0) if total == 1 else None,
                'values': {k: v for k, v in receipt.items() if v},
                'ocr_preview': meta.get('raw_preview', '') if index == 1 else '',
                'duration': meta.get('duration') if index == 1 else None,
                'coklu_kdv': meta.get('coklu_kdv', False),
                'stats': meta.get('stats') if index == 1 else None,
                'notes': meta.get('notes') if index == 1 else None,
            })

    def _process_page_text(self, text: str, label: str) -> None:
        """Parse the OCR text of ONE page/image as ONE receipt and record the result."""
        if not text.strip():
            self.skipped.append((label, "Text extraction failed - too blurry or unreadable"))
            return

        receipt, field_count, found_fields = self._parse_text(text, label)

        clean_text = text.strip()
        if len(clean_text) > 700:
            text_preview = clean_text[:400].replace('\n', ' | ') + " [...] " + clean_text[-300:].replace('\n', ' | ')
        else:
            text_preview = clean_text.replace('\n', ' | ')

        if receipt:
            self.receipts.append(receipt)
            self.rows_by_label[label] = receipt
            # Debug note for successful extractions too, so we can verify
            # parsed values against the raw OCR text without needing a
            # failure to see what OCR actually read.
            self.extraction_notes.append({
                'file': label,
                'engine': 'regex',
                'notes': [self._last_note] if getattr(self, '_last_note', None) else None,
                'field_count': field_count,
                'values': {k: v for k, v in receipt.items() if v},
                'ocr_preview': text_preview
            })
        else:
            if is_unrepairable(getattr(self, '_last_note', None)):
                self.skipped.append((label, self._last_note))
                return

            missing = [f for f in CSV_HEADERS if f not in found_fields]
            reason = f"{field_count}/9 alan bulundu. Eksik: {', '.join(missing)}."
            if getattr(self, '_last_dropped', None):
                reason += (f" Okunan ama imkânsız olduğu için elenen alanlar: "
                           f"{', '.join(self._last_dropped)} (sıfır veya negatif tutar).")
            reason += f" OCR metni: \"{text_preview}\""
            self.skipped.append((label, reason))

    def _parse_text(self, text: str, source: str) -> Dict | None:
        """
        Parse OCR text into receipt fields using regex patterns.

        Extracts 9 required fields from Turkish receipts:
        - EVRAK TARİHİ (receipt date DD/MM/YYYY)
        - EVRAK NO (receipt number)
        - TCKN/VKN (tax ID)
        - SOYADI ÜNVAN (vendor name/company)
        - ADI DEVAMI (vendor name continuation)
        - TUTAR (amount before tax)
        - KDV ORANI (VAT rate %)
        - KDV TUTARI (VAT amount)
        - TOPLAM TUTAR (total amount)
        """

        receipt = {field: '' for field in CSV_HEADERS}
        field_count = 0
        found_fields = []

        # Pattern 1: Date in DD/MM/YYYY format (handles both dashes and slashes)
        date_match = re.search(r'\b(\d{1,2})[-/](\d{1,2})[-/](\d{4})\b', text)
        if date_match:
            day, month, year = date_match.groups()
            # Validate date range
            if 1 <= int(day) <= 31 and 1 <= int(month) <= 12 and 2000 <= int(year) <= 2099:
                receipt['EVRAK TARİHİ'] = f"{day:>02s}/{month:>02s}/{year}"
                field_count += 1
                found_fields.append('EVRAK TARİHİ')

        # Pattern 2: Tax ID (TCKN/VKN) - 10 or 11 digit number.
        # A receipt holds several long digit runs (phone, Z no, EKÜ no), so
        # ALL candidates are collected and pick_tax_id() prefers whichever
        # passes the official TCKN/VKN checksum. Taking the first match
        # outright is what produced "00312864964" - an 11-digit number
        # starting with 0, which no TCKN can be.
        vkn_candidates = re.findall(r'\b(\d{10,11})\b', text)
        chosen_tax_id = pick_tax_id(vkn_candidates)
        if chosen_tax_id:
            receipt['TCKN/VKN'] = chosen_tax_id
            field_count += 1
            found_fields.append('TCKN/VKN')

        # Pattern 3: Receipt number. Try SPECIFIC, reliable labels first
        # ("Fiş No", "Fis No" - OCR often drops the cedilla, "Evrak No",
        # "Belge No"). A bare "No" is tried only as a last resort, because
        # it also matches an address street number like "NO:52/206" - and
        # since that appears EARLIER in the text (in the header/address
        # block) than the real "FİŞ NO" line, a naive re.search() for a
        # bare "No" alternative would grab the address number instead.
        # Require digits only for the captured value here: on some receipts
        # OCR reading order puts an unrelated label ("SAAT 16:28") right
        # after "Fiş No:" instead of the actual number (which prints
        # further down/right on the physical receipt), and a permissive
        # [A-Za-z0-9]+ capture would grab that unrelated word instead of
        # failing cleanly and falling through to the digit-only fallbacks
        # below.
        no_match = re.search(
            r'(?:Belge\s*No|Evrak\s*No|Fi[şs]\s*No)[:\s]*(\d{2,10})',
            text, re.IGNORECASE
        )
        if no_match:
            receipt['EVRAK NO'] = no_match.group(1).strip()
            field_count += 1
            found_fields.append('EVRAK NO')
        else:
            # Fallback 1: the "Fiş/Evrak/Belge No" keyword was found, but not
            # immediately followed by digits - OCR reading order sometimes
            # puts an unrelated label ("SAAT 16:28") right after it instead,
            # with the real number printed a bit further down/right. Search
            # a nearby window after the keyword instead of the whole
            # document (which risks grabbing a phone number or address
            # number that happens to appear earlier in the text). Require
            # 3+ digits and reject anything glued to a ":" so a time like
            # "16:28" (2-digit components) is never mistaken for it.
            found_no = False
            kw_match = re.search(r'(?:Belge|Evrak|Fi[şs])\s*No', text, re.IGNORECASE)
            if kw_match:
                window = text[kw_match.end():kw_match.end() + 80]
                for cand in re.finditer(r'(?<![:\d])(\d{3,8})(?![:\d])', window):
                    receipt['EVRAK NO'] = cand.group(1)
                    field_count += 1
                    found_fields.append('EVRAK NO')
                    found_no = True
                    break

            if not found_no:
                # Fallback 2: a bare "No" keyword, but skip it if what
                # follows looks like part of an address (contains "/", as
                # in "52/206")
                no_bare = re.search(r'\bNo[:\s]*([A-Za-z0-9\-/]{2,20})', text, re.IGNORECASE)
                if no_bare and '/' not in no_bare.group(1):
                    receipt['EVRAK NO'] = no_bare.group(1).strip()
                    field_count += 1
                    found_fields.append('EVRAK NO')
                    found_no = True

            if not found_no:
                # Fallback 3 (last resort): a standalone 3-8 digit number
                # anywhere in the document
                no_fallback = re.search(r'(?:^|\s)(\d{3,8})(?:\s|$)', text, re.MULTILINE)
                if no_fallback:
                    receipt['EVRAK NO'] = no_fallback.group(1)
                    field_count += 1
                    found_fields.append('EVRAK NO')

        # Pattern 4: Vendor name - typically appears early in receipt
        # Look for lines with company/shop names (usually after header/date)
        lines = text.split('\n')
        vendor_found = False
        for i, line in enumerate(lines):
            line_clean = line.strip()
            # Skip very short lines and common noise
            if 3 < len(line_clean) < 100 and not re.match(r'^\d+[.,]?\d*$', line_clean):
                # Check if line looks like vendor name (not just numbers or common receipt headers)
                if not any(header in line_clean.upper() for header in ['TOPLAM', 'TUTAR', 'KDV', 'EVRAK', 'TARİH']):
                    receipt['SOYADI ÜNVAN'] = line_clean[:50]  # First 50 chars
                    found_fields.append('SOYADI ÜNVAN')
                    # Try to get continuation from next line if it exists
                    if i + 1 < len(lines) and 3 < len(lines[i + 1].strip()) < 50:
                        next_line = lines[i + 1].strip()
                        if not any(c.isdigit() for c in next_line[:5]):  # Doesn't start with numbers
                            receipt['ADI DEVAMI'] = next_line[:50]
                            found_fields.append('ADI DEVAMI')
                    vendor_found = True
                    field_count += 1
                    break

        # Pattern 5: Amounts - look for currency values
        # Turkish format: number with comma as decimal (1.234,56) or just
        # (1234,56 - no thousands separator at all, common on smaller
        # receipts). Allows a stray OCR space before the decimals, e.g.
        # "650, 00".
        # The trailing (?!\d) is critical: without it, a number like
        # "48,900" (which is really 48.900 with the thousands DOT misread
        # as a comma by OCR) gets wrongly truncated to a "valid-looking"
        # match "48,90" by grabbing only the first 2 of the 3 digits after
        # the comma. Rejecting any match immediately followed by another
        # digit forces us to correctly recognize this as NOT a clean
        # decimal amount, rather than silently extracting the wrong value.
        # Allow an optional stray OCR space after the thousands-separator
        # dot too (e.g. "4. 720,00"), not just before the final decimal
        # digits - otherwise the leading "4." thousands group gets dropped
        # entirely and "4.720,00" (4720) is silently misread as "720,00"
        # (720), a full order-of-magnitude error.
        # The thousands-group separator is accepted as EITHER "." (correct
        # Turkish notation) OR "," (a very common OCR misread of the dot on
        # thermal receipts) - but the final decimal separator right before
        # the last 2 digits must always be a literal ",". This is still
        # strict about digit counts (exactly 3 per thousands group, exactly
        # 2 decimals) and the trailing (?!\d) guard, so it doesn't swallow
        # an unrelated run of digits - it only widens which punctuation
        # character is tolerated as the grouping separator.
        AMOUNT_TOKEN = r'(?:\d{1,3}(?:[.,]\s?\d{3})+,\s?\d{2}|\d{1,6},\s?\d{2})(?!\d)'
        # KDV is frequently OCR'd as "KDY", "KOV", or with a stray space
        # inserted inside it ("K DY") on blurry/crumpled thermal receipts.
        KDV_KW = r'K\s*D\s*[VY]|VAT|Vergi'
        # TOPLAM is frequently truncated/garbled down to just "TOP".
        TOPLAM_KW = r'Genel\s*Toplam|TOPLAM\s*TUTAR|Toplam|Total|TOP\b'

        # NOTE: deliberately NOT matching "Ara Toplam" here. On some
        # receipts "ARATOPLAM" is the VAT-INCLUSIVE subtotal (same value as
        # TOP/TOPLAM), not the pre-tax base - treating it as TUTAR caused
        # TUTAR to wrongly equal TOPLAM, blocking the KDV reconciliation
        # below from ever subtracting the tax out. Only an explicit
        # "Tutar" label is trusted for the pre-tax amount; otherwise it's
        # derived from TOPLAM - KDV further down.
        amount_pattern = rf'(?:Tutar)[^\d]{{0,8}}({AMOUNT_TOKEN})'
        amount_matches = re.findall(amount_pattern, text, re.IGNORECASE)

        total_pattern = rf'(?:{TOPLAM_KW})[^\d]{{0,8}}({AMOUNT_TOKEN})'
        total_matches = re.findall(total_pattern, text, re.IGNORECASE)

        # Cross-check: OCR frequently inserts stray digit+comma noise right
        # next to a keyword (e.g. "TOP ¥5, 650,00" gets misread as "5, 65"
        # instead of "650,00"), so a keyword-adjacent match is NOT trusted
        # blindly. The actual total amount tends to print 2-3 times on the
        # receipt (item line, totals line, payment line) and a properly
        # repeated value is stronger evidence than a keyword-adjacent one -
        # it takes priority whenever it exists.
        bare_amounts = re.findall(rf'\b({AMOUNT_TOKEN})\b', text)
        if bare_amounts:
            normalized_bare = [a.replace(' ', '') for a in bare_amounts]
            from collections import Counter
            most_common, count = Counter(normalized_bare).most_common(1)[0]
            if count >= 2:
                total_matches = [most_common]

        # VAT rate - only counted when a literal % sign is actually present
        # next to the number, so we don't mistake a chunk of an amount for
        # a rate (e.g. "833,33" must never be read as a "%83" rate).
        vat_rate_pattern = (
            rf'(?:{KDV_KW})[^\d%]{{0,6}}%\s*(\d{{1,2}}(?:[.,]\d+)?)'
            rf'|(?:{KDV_KW})[^\d%]{{0,6}}(\d{{1,2}})\s*%'
        )
        vat_rate_matches = re.findall(vat_rate_pattern, text, re.IGNORECASE)

        # VAT amount - some receipts print the KDV amount directly instead
        # of (or in addition to) the rate, e.g. "KDV: 833,33".
        vat_amount_pattern = rf'(?:{KDV_KW})[^\d%]{{0,8}}({AMOUNT_TOKEN})'
        vat_amount_matches = re.findall(vat_amount_pattern, text, re.IGNORECASE)

        # Extract amount (before tax), if explicitly labeled
        if amount_matches:
            amt = self._normalize_amount(amount_matches[-1])
            if amt:
                receipt['TUTAR'] = amt
                field_count += 1
                found_fields.append('TUTAR')

        # Extract total amount
        if total_matches:
            total = self._normalize_amount(total_matches[-1])
            if total:
                receipt['TOPLAM TUTAR'] = total
                field_count += 1
                found_fields.append('TOPLAM TUTAR')

        # Extract VAT rate (only if a real % sign was found)
        if vat_rate_matches:
            # findall with multiple groups returns tuples; take whichever
            # side of the alternation matched (the non-empty one)
            last = vat_rate_matches[-1]
            vat_str = (last[0] or last[1]) if isinstance(last, tuple) else last
            vat_rate = re.sub(r'[^\d.,]', '', vat_str.strip())
            if vat_rate:
                receipt['KDV ORANI'] = f"%{vat_rate}"
                field_count += 1
                found_fields.append('KDV ORANI')

        # Extract VAT amount directly, if labeled (independent of rate)
        direct_kdv_amount = None
        if vat_amount_matches:
            direct_kdv_amount = self._normalize_amount(vat_amount_matches[-1])

        # --- Reconcile whichever combination of TUTAR / TOPLAM / KDV ORANI /
        # KDV TUTARI we actually found, filling in the rest by calculation.
        # Shared with the vision engine - see reconcile_amounts().
        dropped = sanitize_amounts(receipt, found_fields)
        self._last_dropped = dropped
        field_count -= len(dropped)
        field_count += reconcile_amounts(receipt, found_fields, direct_kdv_amount)
        if split_long_title(receipt, found_fields):
            field_count += 1
        self._last_note = enforce_consistency(receipt)
        canonicalize_amounts(receipt)

        if is_unrepairable(self._last_note):
            return None, field_count, found_fields

        if is_valid_receipt(found_fields):
            return receipt, field_count, found_fields

        return None, field_count, found_fields

    def _normalize_amount(self, amount_str: str) -> Optional[str]:
        """Thin wrapper - the logic lives in module-level normalize_amount()."""
        return normalize_amount(amount_str)

    def _parse_turkish_amount(self, amount_str: str) -> float:
        """Thin wrapper - see module-level parse_turkish_amount()."""
        return parse_turkish_amount(amount_str)

    def _to_float(self, amount_str: str) -> float:
        """Public helper: parse a Turkish-format amount string into a float."""
        return parse_turkish_amount(amount_str)

    def add_manual_receipt(self, data: Dict[str, str]) -> bool:
        """Add manually-entered receipt."""
        receipt = {field: data.get(field, '') for field in CSV_HEADERS}

        if not receipt.get('EVRAK TARİHİ'):
            return False

        self.receipts.append(receipt)
        return True

    def export_csv(self, output_path: str) -> None:
        """Export receipts to CSV with UTF-8 BOM and semicolon delimiter."""
        with open(output_path, 'w', newline='', encoding='utf-8-sig') as f:
            writer = csv.DictWriter(
                f,
                fieldnames=CSV_HEADERS,
                delimiter=';',
                quoting=csv.QUOTE_MINIMAL
            )
            writer.writeheader()
            writer.writerows(self.receipts)

    def reason_by_label(self) -> Dict[str, str]:
        """Skip reason for each page label that produced no row."""
        return {label: reason for label, reason in self.skipped}

    def get_summary(self) -> Dict:
        """Get processing summary."""
        return {
            'engine': self.engine,
            'model': self.extractor.model if (self.engine == 'vision' and self.extractor) else None,
            'duration': round(self.total_duration, 1),
            'extracted': len(self.receipts),
            'skipped': len(self.skipped),
            'skipped_details': [{'file': f, 'reason': r} for f, r in self.skipped],
            'extracted_details': self.extraction_notes
        }


# ---------------------------------------------------------------------------
# Accuracy comparison against a reference ("ground truth") CSV
# ---------------------------------------------------------------------------

AMOUNT_FIELDS = ('TUTAR', 'KDV TUTARI', 'TOPLAM TUTAR')
TEXT_FIELDS = ('SOYADI ÜNVAN', 'ADI DEVAMI')
# Header names that may carry the source filename in the reference CSV.
FILENAME_HEADERS = ('DOSYA', 'DOSYAADI', 'DOSYAISMI', 'FILE', 'FILENAME', 'RESIM')


def label_variants(label: str) -> List[str]:
    """
    The keys a page label may be found under in the reference CSV.

    Path() must NOT be used for this. Page labels carry suffixes like
    "(fiş 1/3)" and "(sayfa 2/4)", and Path treats the slash as a directory
    separator: Path("foto.jpg (fiş 1/3)").stem is "3)", so every receipt in a
    photo collapses onto the same key and gets scored against the wrong
    reference row.
    """
    variants = [label]
    # Strip the extension only when the label is a bare filename.
    if re.fullmatch(r'[^/\\]+\.[A-Za-z0-9]{1,5}', label):
        variants.append(label.rsplit('.', 1)[0])
    return variants


def lookup_reference(reference_by_name: Dict[str, Dict], label: str) -> Optional[Dict]:
    """Find the reference row for a page label, trying its safe variants."""
    for key in label_variants(label):
        row = reference_by_name.get(key)
        if row is not None:
            return row
    return None


def fold_key(text: str) -> str:
    """
    Normalize a header name or a vendor name for comparison: strip accents
    and punctuation, fold case. Turkish dotted/dotless i is the reason this
    can't just be str.upper() - "TARİHİ".upper() and a CSV written with a
    plain "TARIHI" would otherwise never match.
    """
    if text is None:
        return ''
    table = str.maketrans({
        'İ': 'I', 'ı': 'I', 'i': 'I', 'I': 'I',
        'Ş': 'S', 'ş': 'S', 'Ğ': 'G', 'ğ': 'G',
        'Ü': 'U', 'ü': 'U', 'Ö': 'O', 'ö': 'O',
        'Ç': 'C', 'ç': 'C',
    })
    folded = str(text).translate(table).upper()
    return re.sub(r'[^A-Z0-9]', '', folded)


def fold_name(text: str) -> str:
    """Like fold_key but keeps word boundaries, for vendor-name similarity."""
    if text is None:
        return ''
    table = str.maketrans({
        'İ': 'I', 'ı': 'I', 'i': 'I',
        'Ş': 'S', 'ş': 'S', 'Ğ': 'G', 'ğ': 'G',
        'Ü': 'U', 'ü': 'U', 'Ö': 'O', 'ö': 'O',
        'Ç': 'C', 'ç': 'C',
    })
    folded = str(text).translate(table).upper()
    folded = re.sub(r'[^A-Z0-9 ]', ' ', folded)
    return re.sub(r'\s+', ' ', folded).strip()


def parse_reference_csv(raw: bytes) -> Tuple[Dict[str, Dict], List[Dict], List[str]]:
    """
    Read the accountant's reference CSV (the known-correct rows).

    Returns (rows_by_filename, rows_in_order, warnings). The filename map is
    populated only when the CSV carries a DOSYA column; without it the caller
    has to fall back to matching by upload order.
    """
    warnings: List[str] = []

    text = None
    for encoding in ('utf-8-sig', 'cp1254', 'utf-8'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode('utf-8', errors='replace')
        warnings.append('Referans CSV karakter kodlaması okunamadı, bozuk karakterler olabilir')

    first_line = text.split('\n', 1)[0]
    delimiter = ';' if first_line.count(';') >= first_line.count(',') else ','

    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        warnings.append('Referans CSV başlık satırı okunamadı')
        return {}, [], warnings

    # Map folded header -> the real column name in the file.
    header_lookup = {fold_key(h): h for h in reader.fieldnames if h}
    column_for_field = {}
    for field in CSV_HEADERS:
        real = header_lookup.get(fold_key(field))
        if real:
            column_for_field[field] = real

    missing_headers = [f for f in CSV_HEADERS if f not in column_for_field]
    if missing_headers:
        warnings.append('Referans CSV\'de bulunamayan kolonlar: ' + ', '.join(missing_headers))

    filename_column = None
    for candidate in FILENAME_HEADERS:
        if candidate in header_lookup:
            filename_column = header_lookup[candidate]
            break

    by_filename: Dict[str, Dict] = {}
    in_order: List[Dict] = []

    for row in reader:
        if not row or all((v or '').strip() == '' for v in row.values()):
            continue
        parsed_row = {f: (row.get(column_for_field[f]) or '').strip()
                      for f in column_for_field}
        for field in CSV_HEADERS:
            parsed_row.setdefault(field, '')
        in_order.append(parsed_row)
        if filename_column:
            name = (row.get(filename_column) or '').strip()
            if name:
                by_filename[name] = parsed_row
                # Also index without the extension, so "fis001" in the CSV
                # still matches an uploaded "fis001.jpg".
                for variant in label_variants(name)[1:]:
                    by_filename.setdefault(variant, parsed_row)

    if not filename_column:
        warnings.append(
            'Referans CSV\'de DOSYA kolonu yok - satırlar yükleme sırasına göre eşleştirildi. '
            'Daha güvenilir eşleşme için CSV\'ye dosya adını içeren bir DOSYA kolonu ekleyin.'
        )

    return by_filename, in_order, warnings


def compare_field(field: str, produced: str, expected: str) -> str:
    """
    Compare one extracted field against the reference value.

    Returns 'dogru' (match), 'yakin' (text match above the similarity
    threshold), 'yanlis' (mismatch), 'bos' (nothing extracted) or
    'referans_yok' (the reference itself is blank, so it isn't scored).
    """
    expected = (expected or '').strip()
    produced = (produced or '').strip()

    if not expected:
        return 'referans_yok'
    if not produced:
        return 'bos'

    if field in AMOUNT_FIELDS:
        try:
            got = parse_turkish_amount(normalize_amount(produced) or produced)
            exp = parse_turkish_amount(normalize_amount(expected) or expected)
        except (ValueError, AttributeError):
            return 'yanlis'
        return 'dogru' if abs(got - exp) <= 0.01 else 'yanlis'

    if field == 'KDV ORANI':
        def rate(value):
            cleaned = str(value).replace('%', '').replace(',', '.').strip()
            try:
                return float(cleaned)
            except ValueError:
                return None
        got, exp = rate(produced), rate(expected)
        if got is None or exp is None:
            return 'yanlis'
        return 'dogru' if abs(got - exp) < 0.01 else 'yanlis'

    if field == 'TCKN/VKN':
        return 'dogru' if re.sub(r'\D', '', produced) == re.sub(r'\D', '', expected) else 'yanlis'

    if field == 'EVRAK TARİHİ':
        got = VisionExtractor._clean_date(produced)
        exp = VisionExtractor._clean_date(expected)
        if got and exp:
            return 'dogru' if got == exp else 'yanlis'
        return 'dogru' if produced == expected else 'yanlis'

    if field == 'EVRAK NO':
        got = re.sub(r'[^A-Za-z0-9]', '', produced).lstrip('0').upper()
        exp = re.sub(r'[^A-Za-z0-9]', '', expected).lstrip('0').upper()
        return 'dogru' if got == exp and got != '' else 'yanlis'

    if field in TEXT_FIELDS:
        got, exp = fold_name(produced), fold_name(expected)
        if got == exp:
            return 'dogru'
        ratio = difflib.SequenceMatcher(None, got, exp).ratio()
        return 'yakin' if ratio >= 0.85 else 'yanlis'

    return 'dogru' if produced == expected else 'yanlis'


def score_engine(rows_by_label: Dict[str, Dict], labels_in_order: List[str],
                 reference_by_name: Dict[str, Dict],
                 reference_in_order: List[Dict]) -> Dict:
    """
    Score one engine's output against the reference rows, field by field.

    `labels_in_order` is every page label that was submitted (including the
    ones the engine skipped), so a skipped receipt counts as 9 empty fields
    rather than silently vanishing from the denominator.
    """
    per_field = {f: {'dogru': 0, 'yakin': 0, 'yanlis': 0, 'bos': 0, 'referans_yok': 0}
                 for f in CSV_HEADERS}
    rows_detail = []
    fully_correct = 0
    scored_rows = 0

    for index, label in enumerate(labels_in_order):
        expected = lookup_reference(reference_by_name, label)
        if expected is None and not reference_by_name and index < len(reference_in_order):
            expected = reference_in_order[index]
        if expected is None:
            continue

        scored_rows += 1
        produced = rows_by_label.get(label, {f: '' for f in CSV_HEADERS})
        row_results = {}
        row_ok = True
        for field in CSV_HEADERS:
            verdict = compare_field(field, produced.get(field, ''), expected.get(field, ''))
            per_field[field][verdict] += 1
            row_results[field] = {
                'bulunan': produced.get(field, ''),
                'beklenen': expected.get(field, ''),
                'sonuc': verdict,
            }
            if verdict in ('yanlis', 'bos'):
                row_ok = False
        if row_ok:
            fully_correct += 1
        rows_detail.append({
            'file': label,
            'extracted': label in rows_by_label,
            'fields': row_results,
        })

    scored = sum(v['dogru'] + v['yakin'] + v['yanlis'] + v['bos']
                 for v in per_field.values())
    correct = sum(v['dogru'] for v in per_field.values())
    close = sum(v['yakin'] for v in per_field.values())

    return {
        'per_field': per_field,
        'rows': rows_detail,
        'scored_rows': scored_rows,
        'fully_correct_rows': fully_correct,
        'scored_fields': scored,
        'correct_fields': correct,
        'close_fields': close,
        'accuracy': round(correct / scored * 100, 1) if scored else None,
        'accuracy_with_close': round((correct + close) / scored * 100, 1) if scored else None,
    }


# Routes

@app.get("/", response_class=HTMLResponse)
async def home():
    """Serve the main web interface."""
    return HTML_TEMPLATE


def _validate_uploads(files: List[UploadFile]) -> None:
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded")
    for file in files:
        if not file.filename:
            raise HTTPException(status_code=400, detail="Dosya adı yok")
        if Path(file.filename).suffix.lower() not in ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"File type not allowed: {file.filename}. Allowed: JPEG, PNG, PDF"
            )


def _resolve_engine(requested: Optional[str]) -> Tuple[str, Optional[VisionExtractor], List[str]]:
    """
    Decide which engine to run. A vision request falls back to regex (with a
    note the caller shows the user) rather than failing the whole upload when
    Ollama is unreachable or the model isn't pulled.
    """
    notes: List[str] = []
    engine = (requested or DEFAULT_ENGINE or 'regex').strip().lower()
    if engine not in ENGINES:
        engine = DEFAULT_ENGINE if DEFAULT_ENGINE in ENGINES else 'regex'

    if engine != 'vision':
        return engine, None, notes

    extractor = VisionExtractor()
    status = extractor.check()
    if not status['ok']:
        notes.append(f"Vision motoru kullanılamadı ({status['message']}) - regex motoruna düşüldü.")
        return 'regex', None, notes
    if status['message'] != 'hazır':
        notes.append(status['message'])
    return 'vision', extractor, notes


def _save_uploads(files_data: List[Tuple[str, bytes]], tmpdir: str) -> List[Tuple[str, str]]:
    """Write uploads to disk, returning (path, original_name) pairs."""
    saved = []
    for name, content in files_data:
        safe_name = Path(name).name or 'dosya'
        path = Path(tmpdir) / safe_name
        with open(path, 'wb') as f:
            f.write(content)
        saved.append((str(path), name))
    return saved


def _run_engine(engine: str, extractor: Optional[VisionExtractor],
                saved: List[Tuple[str, str]]) -> ReceiptProcessor:
    """Blocking: runs OCR / vision calls. Always called via run_in_threadpool."""
    processor = ReceiptProcessor(engine=engine, extractor=extractor)
    for path, name in saved:
        processor.process_file(path, name)
    return processor


@app.post("/api/process")
async def process_receipts(files: List[UploadFile] = File(...),
                           engine: Optional[str] = Form(None)):
    """
    Process uploaded receipt files and return CSV.

    `engine` is "vision" (local Ollama model reads the image) or "regex"
    (Tesseract + the original rule set). Defaults to DEFAULT_ENGINE.
    """
    _validate_uploads(files)

    resolved_engine, extractor, notes = _resolve_engine(engine)

    files_data = [(f.filename, await f.read()) for f in files]

    with tempfile.TemporaryDirectory() as tmpdir:
        saved = _save_uploads(files_data, tmpdir)
        # Tesseract, pdf2image and the Ollama call all block; running them
        # directly in the async endpoint would stall every other request
        # (a 50-receipt vision batch can take minutes).
        processor = await run_in_threadpool(_run_engine, resolved_engine, extractor, saved)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_filename = f"fis_aktarim_{resolved_engine}_{timestamp}.csv"
    output_path = OUTPUT_DIR / output_filename
    processor.export_csv(str(output_path))

    summary = processor.get_summary()
    summary['notes'] = notes

    return JSONResponse({
        'success': True,
        'engine': resolved_engine,
        'summary': summary,
        'csv_filename': output_filename,
        'csv_url': f"/download/{output_filename}"
    })


@app.post("/api/karsilastir")
async def compare_engines(files: List[UploadFile] = File(...),
                          referans: Optional[UploadFile] = File(None),
                          motorlar: Optional[str] = Form(None)):
    """
    Run the same receipts through BOTH engines and, if a reference CSV with
    the known-correct values is supplied, score each engine field by field.

    The reference CSV should carry the same 9 column headers plus an optional
    DOSYA column holding the source filename. Without DOSYA, rows are matched
    by upload order (one receipt per file).
    """
    _validate_uploads(files)

    requested = [e.strip().lower() for e in (motorlar or 'regex,vision').split(',') if e.strip()]
    engines = [e for e in requested if e in ENGINES] or list(ENGINES)

    reference_by_name: Dict[str, Dict] = {}
    reference_in_order: List[Dict] = []
    warnings: List[str] = []
    if referans is not None and referans.filename:
        raw = await referans.read()
        if raw:
            reference_by_name, reference_in_order, warnings = parse_reference_csv(raw)
            if not reference_in_order:
                warnings.append('Referans CSV\'de veri satırı bulunamadı - puanlama yapılamadı')

    files_data = [(f.filename, await f.read()) for f in files]

    results: Dict[str, Dict] = {}
    labels_in_order: List[str] = []
    processors: Dict[str, ReceiptProcessor] = {}

    with tempfile.TemporaryDirectory() as tmpdir:
        saved = _save_uploads(files_data, tmpdir)

        for engine in engines:
            resolved, extractor, notes = _resolve_engine(engine)
            if resolved != engine:
                # Asked for vision but it isn't usable - report instead of
                # silently scoring regex twice under two different names.
                results[engine] = {'available': False, 'notes': notes}
                continue

            processor = await run_in_threadpool(_run_engine, resolved, extractor, saved)
            processors[engine] = processor

            if len(processor.page_labels) > len(labels_in_order):
                labels_in_order = list(processor.page_labels)

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            csv_name = f"fis_aktarim_{engine}_{timestamp}.csv"
            processor.export_csv(str(OUTPUT_DIR / csv_name))

            summary = processor.get_summary()
            summary['notes'] = notes
            results[engine] = {
                'available': True,
                'summary': summary,
                'csv_filename': csv_name,
                'csv_url': f"/download/{csv_name}",
            }

    # Score each engine against the reference
    if reference_in_order:
        for engine, processor in processors.items():
            results[engine]['score'] = score_engine(
                processor.rows_by_label, labels_in_order,
                reference_by_name, reference_in_order
            )

    comparison_csv = None
    if processors:
        comparison_csv = _write_comparison_csv(
            processors, labels_in_order, reference_by_name, reference_in_order
        )

    return JSONResponse({
        'success': True,
        'engines': engines,
        'reference_rows': len(reference_in_order),
        'warnings': warnings,
        'results': results,
        'comparison_csv_url': f"/download/{comparison_csv}" if comparison_csv else None,
        'comparison_csv_filename': comparison_csv,
    })


def _write_comparison_csv(processors: Dict[str, ReceiptProcessor],
                          labels_in_order: List[str],
                          reference_by_name: Dict[str, Dict],
                          reference_in_order: List[Dict]) -> str:
    """
    Write a side-by-side CSV: one row per (receipt, field), with each engine's
    value, the reference value and each engine's verdict. Easier to review in
    Excel than the web table when there are dozens of receipts.
    """
    engine_names = list(processors.keys())
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"karsilastirma_{timestamp}.csv"

    headers = ['DOSYA', 'ALAN'] + [e.upper() for e in engine_names]
    if reference_in_order:
        headers.append('REFERANS')
        headers += [f"{e.upper()} SONUÇ" for e in engine_names]

    reasons = {engine: processor.reason_by_label()
               for engine, processor in processors.items()}

    with open(OUTPUT_DIR / filename, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f, delimiter=';', quoting=csv.QUOTE_MINIMAL)
        writer.writerow(headers)

        for index, label in enumerate(labels_in_order):
            expected = lookup_reference(reference_by_name, label)
            if expected is None and not reference_by_name and index < len(reference_in_order):
                expected = reference_in_order[index]

            # Why an engine produced nothing belongs in the downloadable file,
            # not only in the web UI - otherwise an all-empty column looks
            # like a silent failure with no explanation anywhere.
            if any(label in reasons[e] for e in engine_names):
                reason_row = [label, '__ATLAMA SEBEBİ__']
                reason_row += [reasons[e].get(label, '') for e in engine_names]
                if reference_in_order:
                    reason_row.append('')
                    reason_row += [''] * len(engine_names)
                writer.writerow(reason_row)

            for field in CSV_HEADERS:
                row = [label, field]
                values = {}
                for engine in engine_names:
                    value = processors[engine].rows_by_label.get(label, {}).get(field, '')
                    values[engine] = value
                    row.append(value)
                if reference_in_order:
                    row.append((expected or {}).get(field, ''))
                    for engine in engine_names:
                        if expected is None:
                            row.append('referans_yok')
                        else:
                            row.append(compare_field(field, values[engine],
                                                     expected.get(field, '')))
                writer.writerow(row)

    return filename


@app.post("/api/vision-test")
async def vision_test(files: List[UploadFile] = File(...)):
    """
    Diagnostic: send ONE image to the vision model and return everything -
    the exact request settings, Ollama's raw answer, the token counters and
    what each field cleaner made of the answer.

    This exists because an all-empty extraction looks identical whether the
    image never reached the model, the model saw it and read nothing, or the
    JSON came back in a shape the cleaners rejected. The counters tell those
    three apart.
    """
    _validate_uploads(files)

    extractor = VisionExtractor()
    status = await run_in_threadpool(extractor.check)
    if not status['ok']:
        return JSONResponse({'success': False, 'vision': status}, status_code=503)

    upload = files[0]
    content = await upload.read()

    def run() -> Dict:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / (Path(upload.filename).name or 'test.jpg')
            with open(path, 'wb') as f:
                f.write(content)

            if upload.filename.lower().endswith('.pdf'):
                if not HAS_PDF:
                    return {'error': 'PDF desteği yok'}
                images = convert_from_path(str(path), dpi=PDF_DPI)
                if not images:
                    return {'error': 'PDF sayfası yok'}
                image = images[0]
            else:
                image = Image.open(str(path))

            original_size = image.size
            b64 = extractor.encode_image(image)
            started = time.time()
            data, error = extractor._call_ollama(b64)
            elapsed = round(time.time() - started, 1)

            result: Dict = {
                'file': upload.filename,
                'duration': elapsed,
                'request': {
                    'model': extractor.model,
                    'url': extractor.url,
                    'num_ctx': VISION_NUM_CTX,
                    'num_predict': VISION_NUM_PREDICT,
                    'think_sent': extractor._send_think,
                    'original_image_size': list(original_size),
                    'sent_image_max_edge': MAX_IMAGE_EDGE,
                    'sent_image_bytes': int(len(b64) * 3 / 4),
                },
            }

            if error:
                result['error'] = error
                return result

            raw_content = (data.get('message') or {}).get('content', '') or ''
            thinking = (data.get('message') or {}).get('thinking') or ''
            result['stats'] = extractor.response_stats(data)
            result['verdict'] = extractor._stats_note(result['stats'])
            result['raw_content'] = raw_content[:4000]
            result['raw_thinking'] = thinking[:2000]

            parsed, parse_error = extractor._parse_json(
                extractor._strip_thinking(raw_content))
            if parse_error:
                result['parse_error'] = parse_error
                return result

            result['model_json'] = parsed
            answers = extractor._receipt_dicts(parsed)
            result['receipt_count'] = len(answers)
            rows = []
            for answer in answers:
                receipt, found, field_count = extractor._to_receipt(answer)
                rows.append({'cleaned_row': receipt, 'found_fields': found,
                             'field_count': field_count,
                             'valid': is_valid_receipt(found),
                             'dropped_as_impossible': list(
                                 getattr(extractor, '_last_dropped', []) or [])})
            result['receipts'] = rows
            # Kept for the single-receipt case so the UI stays simple.
            first = rows[0] if rows else {}
            receipt = first.get('cleaned_row', {f: '' for f in CSV_HEADERS})
            found = first.get('found_fields', [])
            result['cleaned_row'] = receipt
            result['found_fields'] = found
            result['field_count'] = first.get('field_count', 0)
            result['valid'] = any(r['valid'] for r in rows)
            # Amounts the model answered that were impossible (zero/negative)
            # and therefore not used. Reported separately because the
            # reconciliation may afterwards put a CALCULATED value in the same
            # cell, which would otherwise hide that the model's own answer was
            # thrown away.
            result['dropped_as_impossible'] = list(
                getattr(extractor, '_last_dropped', []) or [])
            # Which keys the model answered but the cleaners threw away, and
            # why that happened - the step that is otherwise invisible.
            rejected = {}
            if answers:
                for model_key, column in MODEL_FIELD_MAP.items():
                    answered = answers[0].get(model_key)
                    if answered not in (None, '') and column not in found:
                        rejected[model_key] = answered
            result['rejected_by_cleaners'] = rejected
            return result

    return JSONResponse({'success': True, 'result': await run_in_threadpool(run)})


@app.get("/download/{filename}")
async def download_csv(filename: str):
    """Download generated CSV file."""
    # Only ever serve a plain filename from OUTPUT_DIR - a path like
    # "../../etc/passwd" must not resolve outside it.
    safe_name = Path(filename).name
    output_root = OUTPUT_DIR.resolve()
    file_path = (output_root / safe_name).resolve()

    if file_path.parent != output_root or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(
        path=file_path,
        filename=safe_name,
        media_type="text/csv; charset=utf-8"
    )


@app.get("/health")
async def health():
    """Health check endpoint."""
    vision = await run_in_threadpool(VisionExtractor().check)
    return {
        'status': 'ok',
        'service': 'Fiş PDF Aktarım Aracı',
        'version': '2.0.0',
        'ocr_available': HAS_OCR,
        'pdf_support': HAS_PDF,
        'default_engine': DEFAULT_ENGINE,
        'vision': {
            'available': vision['ok'],
            'url': vision['url'],
            'model': vision['model'],
            'message': vision['message'],
            'capabilities': vision.get('capabilities', []),
            'installed_models': vision['models'],
        },
    }


# HTML Template

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="tr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Fiş PDF Aktarım Aracı</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }

        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", sans-serif;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
        }

        .container {
            background: white;
            border-radius: 12px;
            box-shadow: 0 20px 60px rgba(0,0,0,0.3);
            max-width: 600px;
            width: 100%;
            padding: 40px;
        }

        header {
            text-align: center;
            margin-bottom: 30px;
        }

        h1 {
            color: #333;
            font-size: 28px;
            margin-bottom: 8px;
        }

        .subtitle {
            color: #666;
            font-size: 14px;
        }

        .upload-area {
            border: 2px dashed #667eea;
            border-radius: 8px;
            padding: 40px 20px;
            text-align: center;
            cursor: pointer;
            transition: all 0.3s;
            background: #f8f9ff;
            margin-bottom: 20px;
        }

        .upload-area:hover {
            border-color: #764ba2;
            background: #f0f1ff;
        }

        .upload-area.dragover {
            border-color: #764ba2;
            background: #f0f1ff;
            transform: scale(1.02);
        }

        .upload-icon {
            font-size: 48px;
            margin-bottom: 16px;
        }

        .upload-text {
            color: #333;
            font-weight: 500;
            margin-bottom: 4px;
        }

        .upload-hint {
            color: #999;
            font-size: 13px;
        }

        #fileInput {
            display: none;
        }

        .file-list {
            margin-bottom: 20px;
        }

        .file-item {
            background: #f5f5f5;
            padding: 12px;
            border-radius: 6px;
            margin-bottom: 8px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-size: 14px;
        }

        .file-item .filename {
            color: #333;
            flex: 1;
        }

        .file-item .size {
            color: #999;
            font-size: 12px;
        }

        .file-item .remove {
            background: #ff4444;
            color: white;
            border: none;
            border-radius: 4px;
            padding: 4px 12px;
            cursor: pointer;
            font-size: 12px;
        }

        .button-group {
            display: flex;
            gap: 12px;
            margin-bottom: 20px;
        }

        button {
            flex: 1;
            padding: 12px 24px;
            border: none;
            border-radius: 6px;
            font-size: 16px;
            font-weight: 500;
            cursor: pointer;
            transition: all 0.3s;
        }

        .btn-process {
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
        }

        .btn-process:hover:not(:disabled) {
            transform: translateY(-2px);
            box-shadow: 0 10px 20px rgba(102, 126, 234, 0.3);
        }

        .btn-process:disabled {
            opacity: 0.5;
            cursor: not-allowed;
        }

        .btn-clear {
            background: #f0f0f0;
            color: #333;
        }

        .btn-clear:hover {
            background: #e0e0e0;
        }

        .results {
            display: none;
            background: #f9f9f9;
            border-radius: 8px;
            padding: 24px;
            border-left: 4px solid #667eea;
        }

        .results.show {
            display: block;
        }

        .results h3 {
            color: #333;
            margin-bottom: 16px;
            font-size: 18px;
        }

        .stats {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 12px;
            margin-bottom: 16px;
        }

        .stat {
            background: white;
            padding: 16px;
            border-radius: 6px;
            border: 1px solid #eee;
        }

        .stat-number {
            font-size: 24px;
            font-weight: bold;
            color: #667eea;
        }

        .stat-label {
            font-size: 13px;
            color: #666;
            margin-top: 4px;
        }

        .skipped-list {
            max-height: 200px;
            overflow-y: auto;
            margin-top: 12px;
        }

        .skipped-item {
            font-size: 13px;
            color: #666;
            padding: 8px;
            background: white;
            border-radius: 4px;
            margin-bottom: 4px;
            border-left: 3px solid #ff9800;
        }

        .download-btn {
            background: #4CAF50;
            color: white;
            width: 100%;
            padding: 14px;
            text-decoration: none;
            text-align: center;
            border-radius: 6px;
            display: block;
            margin-top: 16px;
            font-weight: 500;
        }

        .download-btn:hover {
            background: #45a049;
        }

        .error {
            background: #ffebee;
            color: #c62828;
            padding: 16px;
            border-radius: 6px;
            margin-bottom: 20px;
            border-left: 4px solid #c62828;
        }

        .loading {
            display: none;
            text-align: center;
            padding: 20px;
        }

        .loading.show {
            display: block;
        }

        .spinner {
            border: 4px solid #f3f3f3;
            border-top: 4px solid #667eea;
            border-radius: 50%;
            width: 40px;
            height: 40px;
            animation: spin 1s linear infinite;
            margin: 0 auto 16px;
        }

        @keyframes spin {
            0% { transform: rotate(0deg); }
            100% { transform: rotate(360deg); }
        }

        .info-box {
            background: #e3f2fd;
            border-left: 4px solid #2196F3;
            padding: 12px;
            border-radius: 4px;
            font-size: 13px;
            color: #1565c0;
            margin-bottom: 20px;
        }

        /* --- engine selector --- */
        .engine-box {
            border: 1px solid #e0e0e0;
            border-radius: 8px;
            padding: 14px;
            margin-bottom: 16px;
        }

        .engine-box h4 {
            font-size: 13px;
            text-transform: uppercase;
            letter-spacing: .04em;
            color: #666;
            margin-bottom: 10px;
        }

        .engine-options {
            display: flex;
            gap: 10px;
            flex-wrap: wrap;
        }

        .engine-option {
            flex: 1 1 200px;
            border: 2px solid #e0e0e0;
            border-radius: 6px;
            padding: 10px 12px;
            cursor: pointer;
            font-size: 13px;
            transition: all .15s;
        }

        .engine-option:hover { border-color: #b0bce8; }

        .engine-option.selected {
            border-color: #667eea;
            background: #f3f4fd;
        }

        .engine-option strong { display: block; margin-bottom: 2px; }
        .engine-option span { color: #888; font-size: 12px; }

        .engine-status {
            margin-top: 10px;
            font-size: 12px;
            color: #666;
        }

        .engine-status .dot {
            display: inline-block;
            width: 8px; height: 8px;
            border-radius: 50%;
            margin-right: 6px;
            background: #bbb;
        }

        .engine-status .dot.up { background: #4CAF50; }
        .engine-status .dot.down { background: #f44336; }

        .ref-row {
            margin-top: 12px;
            font-size: 13px;
            color: #555;
        }

        .ref-row input[type=file] {
            display: block;
            margin-top: 6px;
            font-size: 12px;
        }

        .note {
            background: #fff8e1;
            border-left: 4px solid #ffb300;
            padding: 10px 12px;
            border-radius: 4px;
            font-size: 12px;
            color: #8d6e00;
            margin-bottom: 10px;
        }

        /* --- comparison table --- */
        .cmp-wrap { overflow-x: auto; margin-top: 16px; }

        table.cmp {
            width: 100%;
            border-collapse: collapse;
            font-size: 12px;
        }

        table.cmp th, table.cmp td {
            border: 1px solid #e8e8e8;
            padding: 6px 8px;
            text-align: left;
            vertical-align: top;
        }

        table.cmp th {
            background: #fafafa;
            font-weight: 600;
            white-space: nowrap;
        }

        table.cmp td.num { text-align: right; font-variant-numeric: tabular-nums; }

        .v-dogru  { background: #e8f5e9; }
        .v-yakin  { background: #fff8e1; }
        .v-yanlis { background: #ffebee; }
        .v-bos    { background: #f5f5f5; color: #999; }

        .scoreboard {
            display: flex;
            gap: 12px;
            flex-wrap: wrap;
            margin-bottom: 14px;
        }

        .scorecard {
            flex: 1 1 200px;
            border: 1px solid #e0e0e0;
            border-radius: 8px;
            padding: 12px;
        }

        .scorecard h5 { font-size: 13px; margin-bottom: 8px; }
        .scorecard .big { font-size: 26px; font-weight: 700; color: #667eea; }
        .scorecard .sub { font-size: 12px; color: #777; margin-top: 4px; }
        .scorecard.win { border-color: #4CAF50; background: #f4fbf4; }
        .scorecard.win .big { color: #2e7d32; }
    </style>
</head>
<body>
    <div class="container">
        <header>
            <h1>📄 Fiş PDF Aktarım Aracı</h1>
            <p class="subtitle">Fatura/Fiş fotoğraflarını muhasebe CSV'sine dönüştür</p>
        </header>

        <div class="info-box">
            💡 JPEG, PNG veya PDF dosyalarını yükle. 9 alandan muhasebe CSV'si oluşturulur.
        </div>

        <div id="errorMessage" class="error" style="display: none;"></div>

        <div class="engine-box">
            <h4>Çıkarım motoru</h4>
            <div class="engine-options">
                <div class="engine-option" id="opt-vision" onclick="selectEngine('vision')">
                    <strong>🧠 Yerel yapay zekâ</strong>
                    <span>Fiş görüntüsü doğrudan Ollama vision modeline gider</span>
                </div>
                <div class="engine-option" id="opt-regex" onclick="selectEngine('regex')">
                    <strong>🔍 OCR + kural</strong>
                    <span>Tesseract OCR ve regex kuralları (eski motor)</span>
                </div>
            </div>
            <div class="engine-status" id="engineStatus">
                <span class="dot"></span>Model durumu kontrol ediliyor...
            </div>
            <div class="ref-row">
                <label for="refInput">Doğruluk karşılaştırması için referans CSV (doğru değerler) — opsiyonel:</label>
                <input type="file" id="refInput" accept=".csv">
            </div>
        </div>

        <div class="upload-area" id="uploadArea">
            <div class="upload-icon">📤</div>
            <div class="upload-text">Fiş fotoğraflarını buraya sürükle veya tıkla</div>
            <div class="upload-hint">JPEG, PNG, PDF — max 50 dosya</div>
            <input type="file" id="fileInput" multiple accept=".jpg,.jpeg,.png,.pdf">
        </div>

        <div class="file-list" id="fileList"></div>

        <div class="button-group">
            <button class="btn-process" id="processBtn" onclick="processFiles()">CSV'ye Çevir</button>
            <button class="btn-process" id="compareBtn" onclick="compareEngines()"
                    style="background:#5c6bc0">İki Motoru Karşılaştır</button>
            <button class="btn-process" id="diagBtn" onclick="runDiagnostic()"
                    style="background:#78909c">Teşhis (ilk fiş)</button>
            <button class="btn-clear" onclick="clearFiles()">Temizle</button>
        </div>

        <div class="loading" id="loading">
            <div class="spinner"></div>
            <p id="loadingText">Fişler işleniyor...</p>
        </div>

        <div class="results" id="results">
            <h3 id="resultsTitle">✓ İşlem Tamamlandı</h3>
            <div class="stats">
                <div class="stat">
                    <div class="stat-number" id="extractedCount">0</div>
                    <div class="stat-label">Çıkarılan Fiş</div>
                </div>
                <div class="stat">
                    <div class="stat-number" id="skippedCount">0</div>
                    <div class="stat-label">Atlanmış Fiş</div>
                </div>
                <div class="stat">
                    <div class="stat-number" id="durationValue">-</div>
                    <div class="stat-label">Süre (sn)</div>
                </div>
            </div>
            <div id="engineNotes"></div>
            <div id="skippedDetails"></div>
            <a id="downloadLink" class="download-btn" href="#">CSV'yi İndir</a>
        </div>

        <div class="results" id="diagResults">
            <h3>🔬 Vision Modeli Teşhisi</h3>
            <div id="diagVerdict"></div>
            <pre id="diagJson" style="background:#263238;color:#b2ccd6;padding:14px;
                 border-radius:6px;font-size:11px;overflow-x:auto;max-height:520px;
                 white-space:pre-wrap;word-break:break-word"></pre>
        </div>

        <div class="results" id="cmpResults">
            <h3>⚖️ Motor Karşılaştırması</h3>
            <div id="cmpWarnings"></div>
            <div class="scoreboard" id="cmpScoreboard"></div>
            <div id="cmpLinks"></div>
            <div class="cmp-wrap" id="cmpFieldTable"></div>
            <div class="cmp-wrap" id="cmpRowTable"></div>
        </div>
    </div>

    <script>
        const uploadArea = document.getElementById('uploadArea');
        const fileInput = document.getElementById('fileInput');
        const refInput = document.getElementById('refInput');
        const fileList = document.getElementById('fileList');
        const processBtn = document.getElementById('processBtn');
        const compareBtn = document.getElementById('compareBtn');
        const loading = document.getElementById('loading');
        const loadingText = document.getElementById('loadingText');
        const results = document.getElementById('results');
        const cmpResults = document.getElementById('cmpResults');
        const diagResults = document.getElementById('diagResults');
        const errorMessage = document.getElementById('errorMessage');

        let selectedFiles = [];
        let engine = 'vision';

        const VERDICT_LABEL = {
            dogru: 'doğru', yakin: 'yakın', yanlis: 'yanlış',
            bos: 'boş', referans_yok: 'referans yok'
        };

        function escapeHtml(value) {
            return String(value === null || value === undefined ? '' : value)
                .replace(/&/g, '&amp;').replace(/</g, '&lt;')
                .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        }

        function selectEngine(name) {
            engine = name;
            document.getElementById('opt-vision').classList.toggle('selected', name === 'vision');
            document.getElementById('opt-regex').classList.toggle('selected', name === 'regex');
        }

        async function loadHealth() {
            const status = document.getElementById('engineStatus');
            try {
                const response = await fetch('/health');
                const data = await response.json();
                selectEngine(data.default_engine === 'regex' ? 'regex' : 'vision');
                const vision = data.vision || {};
                const cls = vision.available ? 'up' : 'down';
                let text = vision.available
                    ? 'Yerel model hazır: ' + escapeHtml(vision.model) + ' @ ' + escapeHtml(vision.url)
                    : 'Yerel model kullanılamıyor: ' + escapeHtml(vision.message || '-');
                if (!vision.available && (vision.installed_models || []).length) {
                    text += '<br><span style="color:#999">Sunucudaki modeller: '
                         + escapeHtml(vision.installed_models.join(', ')) + '</span>';
                }
                status.innerHTML = '<span class="dot ' + cls + '"></span>' + text;
                if (!vision.available) { selectEngine('regex'); }
            } catch (e) {
                status.innerHTML = '<span class="dot down"></span>Durum alınamadı';
            }
        }

        loadHealth();

        // Drag and drop
        uploadArea.addEventListener('click', () => fileInput.click());
        uploadArea.addEventListener('dragover', (e) => {
            e.preventDefault();
            uploadArea.classList.add('dragover');
        });
        uploadArea.addEventListener('dragleave', () => {
            uploadArea.classList.remove('dragover');
        });
        uploadArea.addEventListener('drop', (e) => {
            e.preventDefault();
            uploadArea.classList.remove('dragover');
            handleFiles(e.dataTransfer.files);
        });

        fileInput.addEventListener('change', (e) => {
            handleFiles(e.target.files);
        });

        function handleFiles(files) {
            selectedFiles = Array.from(files);
            updateFileList();
            errorMessage.style.display = 'none';
            results.classList.remove('show');
            cmpResults.classList.remove('show');
            diagResults.classList.remove('show');
        }

        function updateFileList() {
            fileList.innerHTML = '';
            selectedFiles.forEach((file, index) => {
                const item = document.createElement('div');
                item.className = 'file-item';
                item.innerHTML = `
                    <span class="filename">${file.name}</span>
                    <span class="size">${(file.size / 1024).toFixed(1)} KB</span>
                    <button class="file-item remove" onclick="removeFile(${index})">Sil</button>
                `;
                fileList.appendChild(item);
            });

            processBtn.disabled = selectedFiles.length === 0;
            compareBtn.disabled = selectedFiles.length === 0;
            document.getElementById('diagBtn').disabled = selectedFiles.length === 0;
        }

        function removeFile(index) {
            selectedFiles.splice(index, 1);
            updateFileList();
        }

        function clearFiles() {
            selectedFiles = [];
            fileInput.value = '';
            refInput.value = '';
            updateFileList();
            results.classList.remove('show');
            cmpResults.classList.remove('show');
            diagResults.classList.remove('show');
            errorMessage.style.display = 'none';
        }

        function buildFormData(includeReference) {
            const formData = new FormData();
            selectedFiles.forEach(file => formData.append('files', file));
            if (includeReference && refInput.files.length > 0) {
                formData.append('referans', refInput.files[0]);
            }
            return formData;
        }

        async function processFiles() {
            if (selectedFiles.length === 0) {
                showError('Lütfen dosya seçin');
                return;
            }

            loadingText.textContent = engine === 'vision'
                ? 'Fişler yerel modele gönderiliyor (fiş başına 10-60 sn sürebilir)...'
                : 'Fişler OCR ile işleniyor...';
            loading.classList.add('show');
            errorMessage.style.display = 'none';
            cmpResults.classList.remove('show');

            try {
                const formData = buildFormData(false);
                formData.append('engine', engine);

                const response = await fetch('/api/process', {
                    method: 'POST',
                    body: formData
                });

                if (!response.ok) {
                    const error = await response.json();
                    throw new Error(error.detail || 'İşlem başarısız');
                }

                const data = await response.json();
                showResults(data);

            } catch (error) {
                showError(error.message);
            } finally {
                loading.classList.remove('show');
            }
        }

        async function compareEngines() {
            if (selectedFiles.length === 0) {
                showError('Lütfen dosya seçin');
                return;
            }

            loadingText.textContent = 'Fişler iki motordan geçiriliyor, bu biraz sürebilir...';
            loading.classList.add('show');
            errorMessage.style.display = 'none';
            results.classList.remove('show');

            try {
                const formData = buildFormData(true);
                formData.append('motorlar', 'regex,vision');

                const response = await fetch('/api/karsilastir', {
                    method: 'POST',
                    body: formData
                });

                if (!response.ok) {
                    const error = await response.json();
                    throw new Error(error.detail || 'Karşılaştırma başarısız');
                }

                showComparison(await response.json());

            } catch (error) {
                showError(error.message);
            } finally {
                loading.classList.remove('show');
            }
        }

        async function runDiagnostic() {
            if (selectedFiles.length === 0) {
                showError('Lütfen dosya seçin');
                return;
            }

            loadingText.textContent = 'İlk fiş teşhis için modele gönderiliyor...';
            loading.classList.add('show');
            errorMessage.style.display = 'none';
            results.classList.remove('show');
            cmpResults.classList.remove('show');

            try {
                const formData = new FormData();
                formData.append('files', selectedFiles[0]);

                const response = await fetch('/api/vision-test', {
                    method: 'POST',
                    body: formData
                });

                const data = await response.json();
                if (!response.ok && !data.result) {
                    const detail = data.detail
                        || (data.vision && data.vision.message)
                        || 'Teşhis başarısız';
                    throw new Error(detail);
                }

                const result = data.result || {};
                const verdict = document.getElementById('diagVerdict');
                let html = '';
                if (result.error) {
                    html += '<div class="note">❌ ' + escapeHtml(result.error) + '</div>';
                }
                if (result.verdict) {
                    const alarm = result.verdict.indexOf('DİKKAT') !== -1;
                    html += '<div class="note"' + (alarm ? '' :
                        ' style="background:#e8f5e9;border-left-color:#4CAF50;color:#2e7d32"')
                        + '>' + escapeHtml(result.verdict) + '</div>';
                }
                if (result.valid === true) {
                    html += '<div class="note" style="background:#e8f5e9;'
                         + 'border-left-color:#4CAF50;color:#2e7d32">✓ Bu fiş geçerli bir '
                         + 'satır üretiyor (' + result.field_count + '/9 alan).</div>';
                } else if (result.field_count !== undefined) {
                    html += '<div class="note">⚠️ Bu fiş geçerli satır üretmiyor ('
                         + result.field_count + '/9 alan).</div>';
                }
                if ((result.dropped_as_impossible || []).length) {
                    html += '<div class="note">Elenen imkânsız tutarlar: '
                         + escapeHtml(result.dropped_as_impossible.join(', ')) + '</div>';
                }
                if (Object.keys(result.rejected_by_cleaners || {}).length) {
                    html += '<div class="note">Modelin verdiği ama reddedilen değerler: '
                         + escapeHtml(JSON.stringify(result.rejected_by_cleaners)) + '</div>';
                }
                verdict.innerHTML = html;
                document.getElementById('diagJson').textContent =
                    JSON.stringify(data.result || data, null, 2);
                diagResults.classList.add('show');

            } catch (error) {
                showError(error.message);
            } finally {
                loading.classList.remove('show');
            }
        }

        function showResults(data) {
            const summary = data.summary;
            document.getElementById('resultsTitle').textContent =
                '✓ İşlem Tamamlandı — ' + (data.engine === 'vision' ? 'yerel model' : 'OCR + kural');
            document.getElementById('extractedCount').textContent = summary.extracted;
            document.getElementById('skippedCount').textContent = summary.skipped;
            document.getElementById('durationValue').textContent =
                summary.duration !== null && summary.duration !== undefined ? summary.duration : '-';

            const notesBox = document.getElementById('engineNotes');
            notesBox.innerHTML = (summary.notes || [])
                .map(note => '<div class="note">⚠️ ' + escapeHtml(note) + '</div>').join('');

            const skippedDetails = document.getElementById('skippedDetails');
            let detailsHtml = '';

            if (summary.extracted_details && summary.extracted_details.length > 0) {
                detailsHtml += '<div class="skipped-list"><strong>Çıkarılan fişler:</strong>';
                summary.extracted_details.forEach(item => {
                    const vals = Object.entries(item.values)
                        .map(([k, v]) => escapeHtml(k) + ': ' + escapeHtml(v)).join(', ');
                    const raw = item.engine === 'vision' ? 'Model' : 'OCR';
                    const flag = item.coklu_kdv
                        ? ' <span style="color:#e65100">[çoklu KDV — elle kontrol]</span>' : '';
                    const fixes = (item.notes || []).map(n =>
                        '<br><span style="color:#e65100;font-size:11px">⚠️ ' + escapeHtml(n)
                        + '</span>').join('');
                    const took = item.duration ? ' · ' + item.duration + ' sn' : '';
                    detailsHtml += '<div class="skipped-item" style="border-left-color:#4CAF50">'
                        + '<strong>' + escapeHtml(item.file) + '</strong> ('
                        + item.field_count + '/9' + took + ')' + flag + ': ' + vals + fixes
                        + '<br><span style="color:#999;font-size:11px">' + raw + ': "'
                        + escapeHtml(item.ocr_preview) + '"</span></div>';
                });
                detailsHtml += '</div>';
            }

            if (summary.skipped_details.length > 0) {
                detailsHtml += '<div class="skipped-list"><strong>Atlanmış dosyalar:</strong>';
                summary.skipped_details.forEach(item => {
                    detailsHtml += '<div class="skipped-item"><strong>' + escapeHtml(item.file)
                        + '</strong>: ' + escapeHtml(item.reason) + '</div>';
                });
                detailsHtml += '</div>';
            }

            skippedDetails.innerHTML = detailsHtml;

            const downloadLink = document.getElementById('downloadLink');
            downloadLink.href = data.csv_url;
            downloadLink.download = data.csv_filename;

            results.classList.add('show');
        }

        function engineLabel(name) {
            return name === 'vision' ? 'Yerel model' : 'OCR + kural';
        }

        function showComparison(data) {
            const warnings = document.getElementById('cmpWarnings');
            let warnHtml = (data.warnings || [])
                .map(w => '<div class="note">⚠️ ' + escapeHtml(w) + '</div>').join('');
            Object.keys(data.results || {}).forEach(name => {
                const result = data.results[name];
                (result.notes || (result.summary && result.summary.notes) || []).forEach(note => {
                    warnHtml += '<div class="note">⚠️ ' + escapeHtml(engineLabel(name)) + ': '
                             + escapeHtml(note) + '</div>';
                });
            });
            if (!data.reference_rows) {
                warnHtml += '<div class="note">ℹ️ Referans CSV verilmedi — puanlama yapılmadı, '
                         + 'sadece iki motorun çıktısı yan yana karşılaştırıldı.</div>';
            }
            warnings.innerHTML = warnHtml;

            // Scoreboard: one card per engine
            const available = Object.keys(data.results).filter(n => data.results[n].available);
            let best = null;
            available.forEach(name => {
                const score = data.results[name].score;
                if (score && score.accuracy !== null &&
                    (best === null || score.accuracy > data.results[best].score.accuracy)) {
                    best = name;
                }
            });

            document.getElementById('cmpScoreboard').innerHTML = available.map(name => {
                const result = data.results[name];
                const summary = result.summary || {};
                const score = result.score;
                const isBest = best === name && available.length > 1;
                let body;
                if (score && score.accuracy !== null) {
                    body = '<div class="big">' + score.accuracy + '%</div>'
                         + '<div class="sub">' + score.correct_fields + '/' + score.scored_fields
                         + ' alan doğru'
                         + (score.close_fields ? ' · ' + score.close_fields + ' yakın' : '')
                         + '</div>'
                         + '<div class="sub">' + score.fully_correct_rows + '/' + score.scored_rows
                         + ' fiş tamamen doğru</div>';
                } else {
                    body = '<div class="big">' + (summary.extracted || 0) + '</div>'
                         + '<div class="sub">fiş çıkarıldı · ' + (summary.skipped || 0) + ' atlandı</div>';
                }
                return '<div class="scorecard' + (isBest ? ' win' : '') + '">'
                    + '<h5>' + escapeHtml(engineLabel(name))
                    + (summary.model ? ' <span style="color:#999;font-weight:400">('
                        + escapeHtml(summary.model) + ')</span>' : '')
                    + '</h5>' + body
                    + '<div class="sub">süre: ' + (summary.duration !== undefined ? summary.duration : '-')
                    + ' sn</div></div>';
            }).join('');

            // Download links
            let linksHtml = available.map(name =>
                '<a class="download-btn" style="margin-right:8px" href="'
                + escapeHtml(data.results[name].csv_url) + '">'
                + escapeHtml(engineLabel(name)) + ' CSV</a>').join('');
            if (data.comparison_csv_url) {
                linksHtml += '<a class="download-btn" style="background:#5c6bc0" href="'
                    + escapeHtml(data.comparison_csv_url) + '">Karşılaştırma CSV</a>';
            }
            document.getElementById('cmpLinks').innerHTML = linksHtml;

            // Per-field accuracy table
            const fieldTable = document.getElementById('cmpFieldTable');
            const scored = available.filter(n => data.results[n].score);
            if (scored.length) {
                const fields = Object.keys(data.results[scored[0]].score.per_field);
                let html = '<table class="cmp"><thead><tr><th>Alan</th>'
                    + scored.map(n => '<th>' + escapeHtml(engineLabel(n)) + '</th>').join('')
                    + '</tr></thead><tbody>';
                fields.forEach(field => {
                    html += '<tr><td><strong>' + escapeHtml(field) + '</strong></td>';
                    scored.forEach(name => {
                        const stats = data.results[name].score.per_field[field];
                        const total = stats.dogru + stats.yakin + stats.yanlis + stats.bos;
                        const pct = total ? Math.round(stats.dogru / total * 100) : null;
                        html += '<td class="num">' + (pct === null ? '-' : pct + '%')
                             + ' <span style="color:#999">(' + stats.dogru + '/' + total + ')</span>'
                             + (stats.yakin ? ' <span style="color:#f57c00">~' + stats.yakin + '</span>' : '')
                             + (stats.bos ? ' <span style="color:#999">boş:' + stats.bos + '</span>' : '')
                             + '</td>';
                    });
                    html += '</tr>';
                });
                html += '</tbody></table>';
                fieldTable.innerHTML = '<h4 style="margin:14px 0 8px">Alan bazında doğruluk</h4>' + html;
            } else {
                fieldTable.innerHTML = '';
            }

            // Problem rows: only where an engine got something wrong or missed it
            const rowTable = document.getElementById('cmpRowTable');
            if (scored.length) {
                const byLabel = {};
                scored.forEach(name => {
                    data.results[name].score.rows.forEach(row => {
                        byLabel[row.file] = byLabel[row.file] || {};
                        byLabel[row.file][name] = row.fields;
                    });
                });

                let html = '';
                let problemCount = 0;
                Object.keys(byLabel).forEach(label => {
                    const perEngine = byLabel[label];
                    const fields = Object.keys(perEngine[scored[0]] || {});
                    const bad = fields.filter(field => scored.some(name => {
                        const cell = (perEngine[name] || {})[field];
                        return cell && (cell.sonuc === 'yanlis' || cell.sonuc === 'bos');
                    }));
                    if (!bad.length) { return; }
                    problemCount += 1;
                    html += '<tr><td colspan="' + (scored.length + 2)
                         + '" style="background:#fafafa"><strong>' + escapeHtml(label)
                         + '</strong></td></tr>';
                    bad.forEach(field => {
                        const reference = ((perEngine[scored[0]] || {})[field] || {}).beklenen || '';
                        html += '<tr><td>' + escapeHtml(field) + '</td>';
                        scored.forEach(name => {
                            const cell = (perEngine[name] || {})[field] || {};
                            html += '<td class="v-' + escapeHtml(cell.sonuc || 'bos') + '">'
                                 + escapeHtml(cell.bulunan || '—')
                                 + '<br><span style="font-size:10px;color:#777">'
                                 + escapeHtml(VERDICT_LABEL[cell.sonuc] || cell.sonuc || '')
                                 + '</span></td>';
                        });
                        html += '<td><strong>' + escapeHtml(reference) + '</strong></td></tr>';
                    });
                });

                if (problemCount) {
                    rowTable.innerHTML = '<h4 style="margin:18px 0 8px">Hatalı alanlar ('
                        + problemCount + ' fiş)</h4>'
                        + '<table class="cmp"><thead><tr><th>Alan</th>'
                        + scored.map(n => '<th>' + escapeHtml(engineLabel(n)) + '</th>').join('')
                        + '<th>Referans</th></tr></thead><tbody>' + html + '</tbody></table>';
                } else {
                    rowTable.innerHTML = '<div class="note" style="background:#e8f5e9;'
                        + 'border-left-color:#4CAF50;color:#2e7d32">✓ Puanlanan tüm alanlar doğru.</div>';
                }
            } else {
                rowTable.innerHTML = '';
            }

            cmpResults.classList.add('show');
        }

        function showError(message) {
            errorMessage.textContent = '❌ Hata: ' + message;
            errorMessage.style.display = 'block';
        }
    </script>
</body>
</html>
"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8093)
