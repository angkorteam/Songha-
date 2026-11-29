#!/usr/bin/env python3
"""
tg_seller_bot.py — Angkor Eternal shop bot.

Model copied from @OneKeyStore_bot: a wallet, not a per-order checkout.

    /start   Buy Now · Top Up · My Order · Balance · Contact Admin
    Top Up   pick amount -> unique KHR figure -> pay -> balance credited
    Buy      pick plan  -> balance debited   -> key minted and sent

Automatic payment matching comes from the webhook: a bank SMS forwarder,
MacroDroid/Tasker, a PayWay callback, or an admin pasting the SMS into the bot.

Single file, stdlib only.

    python -u tg_seller_bot.py            # run shop + webhook
    python tg_seller_bot.py --selftest    # check token, panel, db
"""

import argparse
import html
import json
import os
import re
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ============================== CONFIG ==============================

def load_env(path=None):
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


load_env()

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN",
                           "9058121419:AAEZnYi-fLxiaERsw_NmUxDK9QRprH4nEmU")
_TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "BOT_TOKEN.txt")
try:
    with open(_TOKEN_FILE, encoding="utf-8") as _f:
        _tok = _f.read().strip()
        if ":" in _tok:
            BOT_TOKEN = _tok
except OSError:
    pass
BOT_NAME = "ANGKOR ETERNAL"
SUPPORT = "@AngkorExternal"
PAY_LINK = ""                        # no link line under the QR
PAY_QR_FILE = ""                                          # optional static KHQR png
STATIC_KHQR = ("00020101021130510016abaakhppxxx@abaa01151260212013635580208ABA Bank52047832"
               "53031165802KH5925X4 GAMING FF by S.CHEI kh6010PHNOM PENH624268380010PAYWAY@ABA"
               "0107160744202090321340306304E630")
QR_CURRENCY = "USD"         # hard USD. No riel QR is ever built.
MERCHANT = "X4 GAMING FF by S.CHEI kh"
BANNER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "banner.jpg")
if not os.path.exists(BANNER_FILE):
    BANNER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "banner.png")
KHR_RATE = 4100

PANEL_BASE = "https://140.245.202.76"
PANEL_TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "API_TOKEN.txt")

PLANS = [
    {"days": 1,  "credits": 1, "cents": 50,  "label": "1 Day"},
    {"days": 7,  "credits": 3, "cents": 150, "label": "7 Days"},
    {"days": 15, "credits": 5, "cents": 250, "label": "15 Days"},
    {"days": 30, "credits": 7, "cents": 350, "label": "30 Days"},
]

# first screen of Buy Now — the products you sell
MODE_ICONS = {"angkor": "🎮", "angkor_txr": "👑"}
MODE_PREM = {"angkor": "hi", "angkor_txr": "crown"}

MODES = [
    {"key": "angkor",     "label": "ANGKOR",     "note": "",
     "emoji_slot": "mode_angkor",     "emoji_id": "",
     "supplier": "sc",
     "cents": [200, 400, 800, 1200]},
    {"key": "angkor_txr", "label": "ANGKOR TXR", "note": "",
     "emoji_slot": "mode_angkor_txr", "emoji_id": "",
     "cents": [200, 400, 800, 1200]},
]

TOPUPS = [100, 300, 500, 1000]      # cents: $1, $3, $5, $10
TOPUP_TTL = 300                     # seconds a QR stays payable
PAY_CHAT_IDS = []
AUTO_CREDIT = False                # master switch (kept for compatibility)
AUTO_DEFAULT = {"ABA": False, "USDT": False, "BINANCE": False}


def auto_map():
    try:
        m = json.loads(kv_get("cfg:auto") or "")
        if isinstance(m, dict):
            return m
    except Exception:
        pass
    return dict(AUTO_DEFAULT)


def auto_ok(source):
    """Auto only where the server can prove the money itself.

    USDT  -> the blockchain is the proof; a tx to your address cannot be faked.
    ABA   -> needs a signed PayWay callback before it can be trusted.
    BINANCE -> needs a working Pay API key.
    Everything else waits for a human Approve.
    """
    src = (source or "").upper()
    if src == "USDT":
        return bool(usdt_addr())      # on-chain proof
    if src == "ABA":
        return True                    # webhook is secret-protected
    return False                       # Binance needs a working Pay API key
BINANCE_ID = ""                    # your Binance Pay ID (numbers)
BINANCE_QR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "binance_qr.png")
BINANCE_QR_LINK = "https://app.binance.com/uni-qr/JY1GdShu"
USDT_ADDRESS = ""                  # your BEP20 (Binance Smart Chain) address
USDT_CONTRACT = "0x55d398326f99059ff775485246999027b3197955"   # USDT BEP20
BSC_RPC = "https://bsc-dataseed.binance.org"                   # e.g. [-1001234567890] — only these feed payments

WEBHOOK_PORT = int(os.environ.get("PORT", "8777"))
SECRET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "WEBHOOK_SECRET.txt")


def load_secret():
    """A real secret, generated once and kept out of the repo."""
    env = os.environ.get("WEBHOOK_SECRET", "").strip()
    if len(env) >= 16:
        return env
    try:
        with open(SECRET_FILE, encoding="utf-8") as f:
            v = f.read().strip()
            if len(v) >= 24:
                return v
    except OSError:
        pass
    # Render throws the file away on redeploy, the DB is restore-able, so the
    # secret lives there too and the callback URL stays the same.
    try:
        v = (kv_get("cfg:secret", "") or "").strip()
        if len(v) >= 24:
            return v
    except Exception:
        pass
    import secrets as _secrets
    v = _secrets.token_urlsafe(24)
    try:
        with open(SECRET_FILE, "w", encoding="utf-8") as f:
            f.write(v)
    except OSError:
        pass
    try:
        kv_set("cfg:secret", v)
    except Exception:
        pass
    print("[hook] new secret generated")
    return v


WEBHOOK_SECRET = load_secret()
START_TS = time.time()
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shop.db")
ADMIN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ADMIN_ID.txt")
ADMIN_IDS = []



# ============================== I18N ==============================

LANGS = [
    ("en", "🇬🇧 English"),
    ("km", "🇰🇭 ខ្មែរ"),
    ("id", "🇮🇩 Indonesia"),
    ("hi", "🇮🇳 हिन्दी"),
    ("vi", "🇻🇳 Tiếng Việt"),
    ("ms", "🇲🇾 Melayu"),
    ("fil", "🇵🇭 Filipino"),
    ("my", "🇲🇲 မြန်မာ"),
]

T_DEFAULT = {
    "en": {
        "buy": "🛒 Buy Now", "topup": "💳 Top Up", "orders": "📦 My Order",
        "balance": "💰 Balance", "contact": "☎️ Contact", "menu": "🏠 Menu",
        "back": "⬅ Back", "lang": "🌐 Language",
        "tagline": "⚡ Instant delivery · 24/7\n👇 Pick an option below",
        "choose_product": "🛒 <b>Buy Now</b>\n\nChoose your product.",
        "choose_amount": "💳 <b>Top Up</b>\n\nChoose an amount — the QR appears instantly.",
        "choose_duration": "Choose duration.",
        "wallet": "💼 <b>Wallet</b>\n\nBalance  <b>%s</b>\nSpent    %s",
        "key_ready": "✅ <b>Key ready</b>",
        "copy_hint": "Copy the key and activate it in the app.",
        "no_orders": "📦 <b>My Order</b>\n\nNothing yet. Tap 🛒 Buy Now to start.",
        "my_orders": "📦 <b>My Order</b>",
        "contact_title": "☎️ <b>Contact</b>\n\n<code>%s</code>\n\nTap below to open the chat.",
        "scan_pay": "Scan and pay",
        "valid": "⏳ Valid for %d minutes after sending",
        "auto": "Credited automatically once the transfer lands.",
        "not_enough": "Not enough balance. Top up first.",
        "lang_title": "🌐 <b>Choose language</b>",
        "use_buttons": "👇 Use the buttons below.",
        "expired": "⌛ <b>QR expired</b>\n\nPick an amount again.",
    },
    "km": {
        "buy": "🛒 ទិញ", "topup": "💳 បញ្ចូលលុយ", "orders": "📦 ការបញ្ជាទិញ",
        "balance": "💰 សមតុល្យ", "contact": "☎️ ទំនាក់ទំនង", "menu": "🏠 មីនុយ",
        "back": "⬅ ថយក្រោយ", "lang": "🌐 ភាសា",
        "tagline": "⚡ ដឹកជញ្ជូនភ្លាម · ២៤/៧\n👇 ជ្រើសរើសខាងក្រោម",
        "choose_product": "🛒 <b>ទិញ</b>\n\nជ្រើសរើសផលិតផល។",
        "choose_amount": "💳 <b>បញ្ចូលលុយ</b>\n\nជ្រើសចំនួន — QR ចេញភ្លាម។",
        "choose_duration": "ជ្រើសរើសរយៈពេល។",
        "wallet": "💼 <b>កាបូប</b>\n\nសមតុល្យ  <b>%s</b>\nចំណាយ    %s",
        "key_ready": "✅ <b>Key រួចរាល់</b>",
        "copy_hint": "ចម្លង key ហើយបើកវាក្នុង app ។",
        "no_orders": "📦 <b>ការបញ្ជាទិញ</b>\n\nមិនទាន់មាន។ ចុច 🛒 ទិញ ដើម្បីចាប់ផ្តើម។",
        "my_orders": "📦 <b>ការបញ្ជាទិញ</b>",
        "contact_title": "☎️ <b>ទំនាក់ទំនង</b>\n\n<code>%s</code>\n\nចុចខាងក្រោមដើម្បីបើក chat ។",
        "scan_pay": "ស្កេន ហើយបង់",
        "valid": "⏳ មានសុពលភាព %d នាទី ក្រោយផ្ញើ",
        "auto": "លុយចូលកាបូបស្វ័យប្រវត្តិពេលផ្ទេរបាន។",
        "not_enough": "សមតុល្យមិនគ្រប់។ បញ្ចូលលុយមុន។",
        "lang_title": "🌐 <b>ជ្រើសរើសភាសា</b>",
        "use_buttons": "👇 ប្រើប៊ូតុងខាងក្រោម។",
        "expired": "⌛ <b>QR ផុតម៉ោង</b>\n\nជ្រើសចំនួនម្តងទៀត។",
    },
    "id": {
        "buy": "🛒 Beli", "topup": "💳 Isi Saldo", "orders": "📦 Pesanan",
        "balance": "💰 Saldo", "contact": "☎️ Kontak", "menu": "🏠 Menu",
        "back": "⬅ Kembali", "lang": "🌐 Bahasa",
        "tagline": "⚡ Pengiriman instan · 24/7\n👇 Pilih di bawah",
        "choose_product": "🛒 <b>Beli</b>\n\nPilih produk Anda.",
        "choose_amount": "💳 <b>Isi Saldo</b>\n\nPilih nominal — QR muncul seketika.",
        "choose_duration": "Pilih durasi.",
        "wallet": "💼 <b>Dompet</b>\n\nSaldo   <b>%s</b>\nTerpakai %s",
        "key_ready": "✅ <b>Key siap</b>",
        "copy_hint": "Salin key dan aktifkan di aplikasi.",
        "no_orders": "📦 <b>Pesanan</b>\n\nBelum ada. Tekan 🛒 Beli untuk mulai.",
        "my_orders": "📦 <b>Pesanan</b>",
        "contact_title": "☎️ <b>Kontak</b>\n\n<code>%s</code>\n\nTekan di bawah untuk membuka chat.",
        "scan_pay": "Scan dan bayar",
        "valid": "⏳ Berlaku %d menit setelah dikirim",
        "auto": "Saldo masuk otomatis setelah transfer.",
        "not_enough": "Saldo tidak cukup. Isi saldo dulu.",
        "lang_title": "🌐 <b>Pilih bahasa</b>",
        "use_buttons": "👇 Gunakan tombol di bawah.",
        "expired": "⌛ <b>QR kedaluwarsa</b>\n\nPilih nominal lagi.",
    },
    "hi": {
        "buy": "🛒 खरीदें", "topup": "💳 टॉप अप", "orders": "📦 ऑर्डर",
        "balance": "💰 बैलेंस", "contact": "☎️ संपर्क", "menu": "🏠 मेनू",
        "back": "⬅ वापस", "lang": "🌐 भाषा",
        "tagline": "⚡ तुरंत डिलीवरी · 24/7\n👇 नीचे चुनें",
        "choose_product": "🛒 <b>खरीदें</b>\n\nअपना प्रोडक्ट चुनें।",
        "choose_amount": "💳 <b>टॉप अप</b>\n\nराशि चुनें — QR तुरंत आएगा।",
        "choose_duration": "अवधि चुनें।",
        "wallet": "💼 <b>वॉलेट</b>\n\nबैलेंस  <b>%s</b>\nखर्च     %s",
        "key_ready": "✅ <b>Key तैयार</b>",
        "copy_hint": "Key कॉपी करें और ऐप में सक्रिय करें।",
        "no_orders": "📦 <b>ऑर्डर</b>\n\nअभी कुछ नहीं। शुरू करने के लिए 🛒 खरीदें दबाएँ।",
        "my_orders": "📦 <b>ऑर्डर</b>",
        "contact_title": "☎️ <b>संपर्क</b>\n\n<code>%s</code>\n\nचैट खोलने के लिए नीचे दबाएँ।",
        "scan_pay": "स्कैन करें और भुगतान करें",
        "valid": "⏳ भेजने के %d मिनट तक मान्य",
        "auto": "ट्रांसफर के बाद बैलेंस अपने आप जुड़ जाएगा।",
        "not_enough": "बैलेंस कम है। पहले टॉप अप करें।",
        "lang_title": "🌐 <b>भाषा चुनें</b>",
        "use_buttons": "👇 नीचे दिए बटन इस्तेमाल करें।",
        "expired": "⌛ <b>QR समाप्त</b>\n\nफिर से राशि चुनें।",
    },
    "th": {
        "buy": "🛒 ซื้อ", "topup": "💳 เติมเงิน", "orders": "📦 คำสั่งซื้อ",
        "balance": "💰 ยอดเงิน", "contact": "☎️ ติดต่อ", "menu": "🏠 เมนู",
        "back": "⬅ กลับ", "lang": "🌐 ภาษา",
        "tagline": "⚡ ส่งทันที · 24/7\n👇 เลือกด้านล่าง",
        "choose_product": "🛒 <b>ซื้อ</b>\n\nเลือกสินค้าของคุณ",
        "choose_amount": "💳 <b>เติมเงิน</b>\n\nเลือกจำนวน — QR ขึ้นทันที",
        "choose_duration": "เลือกระยะเวลา",
        "wallet": "💼 <b>กระเป๋า</b>\n\nยอดเงิน  <b>%s</b>\nใช้ไป    %s",
        "key_ready": "✅ <b>Key พร้อมแล้ว</b>",
        "copy_hint": "คัดลอก key แล้วเปิดใช้งานในแอป",
        "no_orders": "📦 <b>คำสั่งซื้อ</b>\n\nยังไม่มี กด 🛒 ซื้อ เพื่อเริ่ม",
        "my_orders": "📦 <b>คำสั่งซื้อ</b>",
        "contact_title": "☎️ <b>ติดต่อ</b>\n\n<code>%s</code>\n\nกดด้านล่างเพื่อเปิดแชท",
        "scan_pay": "สแกนและชำระเงิน",
        "valid": "⏳ ใช้ได้ %d นาทีหลังส่ง",
        "auto": "ยอดเงินเข้าอัตโนมัติเมื่อโอนสำเร็จ",
        "not_enough": "ยอดเงินไม่พอ กรุณาเติมเงิน",
        "lang_title": "🌐 <b>เลือกภาษา</b>",
        "use_buttons": "👇 ใช้ปุ่มด้านล่าง",
        "expired": "⌛ <b>QR หมดอายุ</b>\n\nเลือกจำนวนอีกครั้ง",
    },
    "vi": {
        "buy": "🛒 Mua", "topup": "💳 Nạp tiền", "orders": "📦 Đơn hàng",
        "balance": "💰 Số dư", "contact": "☎️ Liên hệ", "menu": "🏠 Menu",
        "back": "⬅ Quay lại", "lang": "🌐 Ngôn ngữ",
        "tagline": "⚡ Giao ngay · 24/7\n👇 Chọn bên dưới",
        "choose_product": "🛒 <b>Mua</b>\n\nChọn sản phẩm của bạn.",
        "choose_amount": "💳 <b>Nạp tiền</b>\n\nChọn số tiền — QR hiện ngay.",
        "choose_duration": "Chọn thời hạn.",
        "wallet": "💼 <b>Ví</b>\n\nSố dư   <b>%s</b>\nĐã dùng %s",
        "key_ready": "✅ <b>Key đã sẵn sàng</b>",
        "copy_hint": "Sao chép key và kích hoạt trong ứng dụng.",
        "no_orders": "📦 <b>Đơn hàng</b>\n\nChưa có. Nhấn 🛒 Mua để bắt đầu.",
        "my_orders": "📦 <b>Đơn hàng</b>",
        "contact_title": "☎️ <b>Liên hệ</b>\n\n<code>%s</code>\n\nNhấn bên dưới để mở chat.",
        "scan_pay": "Quét và thanh toán",
        "valid": "⏳ Có hiệu lực %d phút sau khi gửi",
        "auto": "Số dư tự động cộng khi chuyển khoản.",
        "not_enough": "Số dư không đủ. Nạp tiền trước.",
        "lang_title": "🌐 <b>Chọn ngôn ngữ</b>",
        "use_buttons": "👇 Dùng các nút bên dưới.",
        "expired": "⌛ <b>QR hết hạn</b>\n\nChọn số tiền lại.",
    },
    "ms": {"buy": "🛒 Beli", "topup": "💳 Tambah Nilai", "orders": "📦 Pesanan", "balance": "💰 Baki", "contact": "☎️ Hubungi", "menu": "🏠 Menu", "back": "⬅ Kembali", "lang": "🌐 Bahasa", "tagline": "⚡ Penghantaran segera · 24/7\n👇 Pilih di bawah", "choose_product": "🛒 <b>Beli</b>\n\nPilih produk anda.", "choose_amount": "💳 <b>Tambah Nilai</b>\n\nPilih jumlah — QR muncul serta-merta.", "choose_duration": "Pilih tempoh.", "wallet": "💼 <b>Dompet</b>\n\nBaki     <b>%s</b>\nDibelanja %s", "key_ready": "✅ <b>Key sedia</b>", "copy_hint": "Salin key dan aktifkan dalam aplikasi.", "no_orders": "📦 <b>Pesanan</b>\n\nBelum ada. Tekan 🛒 Beli untuk mula.", "my_orders": "📦 <b>Pesanan</b>", "contact_title": "☎️ <b>Hubungi</b>\n\n<code>%s</code>\n\nTekan di bawah untuk buka chat.", "scan_pay": "Imbas dan bayar", "valid": "⏳ Sah %d minit selepas dihantar", "auto": "Baki ditambah automatik selepas pemindahan.", "not_enough": "Baki tidak cukup. Tambah nilai dahulu.", "lang_title": "🌐 <b>Pilih bahasa</b>", "use_buttons": "👇 Guna butang di bawah.", "expired": "⌛ <b>QR tamat tempoh</b>\n\nPilih jumlah semula."},
    "fil": {"buy": "🛒 Bumili", "topup": "💳 Mag-load", "orders": "📦 Order", "balance": "💰 Balanse", "contact": "☎️ Makipag-ugnayan", "menu": "🏠 Menu", "back": "⬅ Bumalik", "lang": "🌐 Wika", "tagline": "⚡ Agarang delivery · 24/7\n👇 Pumili sa ibaba", "choose_product": "🛒 <b>Bumili</b>\n\nPiliin ang produkto.", "choose_amount": "💳 <b>Mag-load</b>\n\nPumili ng halaga — lalabas agad ang QR.", "choose_duration": "Pumili ng tagal.", "wallet": "💼 <b>Pitaka</b>\n\nBalanse  <b>%s</b>\nNagastos %s", "key_ready": "✅ <b>Handa na ang key</b>", "copy_hint": "Kopyahin ang key at i-activate sa app.", "no_orders": "📦 <b>Order</b>\n\nWala pa. Pindutin 🛒 Bumili.", "my_orders": "📦 <b>Order</b>", "contact_title": "☎️ <b>Makipag-ugnayan</b>\n\n<code>%s</code>\n\nPindutin sa ibaba.", "scan_pay": "I-scan at magbayad", "valid": "⏳ Valid ng %d minuto pagkatapos ipadala", "auto": "Awtomatikong nadadagdag ang balanse kapag pumasok ang bayad.", "not_enough": "Kulang ang balanse. Mag-load muna.", "lang_title": "🌐 <b>Pumili ng wika</b>", "use_buttons": "👇 Gamitin ang mga button sa ibaba.", "expired": "⌛ <b>Nag-expire ang QR</b>\n\nPumili muli ng halaga."},
    "my": {"buy": "🛒 ဝယ်ရန်", "topup": "💳 ငွေဖြည့်", "orders": "📦 အော်ဒါ", "balance": "💰 လက်ကျန်", "contact": "☎️ ဆက်သွယ်", "menu": "🏠 မီနူး", "back": "⬅ နောက်သို့", "lang": "🌐 ဘာသာ", "tagline": "⚡ ချက်ချင်း ပို့ဆောင် · 24/7\n👇 အောက်တွင် ရွေးပါ", "choose_product": "🛒 <b>ဝယ်ရန်</b>\n\nထုတ်ကုန် ရွေးပါ။", "choose_amount": "💳 <b>ငွေဖြည့်</b>\n\nပမာဏ ရွေးပါ — QR ချက်ချင်း ပေါ်လာမည်။", "choose_duration": "ကာလ ရွေးပါ။", "wallet": "💼 <b>ပိုက်ဆံအိတ်</b>\n\nလက်ကျန် <b>%s</b>\nသုံးပြီး %s", "key_ready": "✅ <b>Key အသင့်</b>", "copy_hint": "Key ကို ကူးယူပြီး အက်ပ်တွင် ဖွင့်ပါ။", "no_orders": "📦 <b>အော်ဒါ</b>\n\nမရှိသေးပါ။ 🛒 ဝယ်ရန် နှိပ်ပါ။", "my_orders": "📦 <b>အော်ဒါ</b>", "contact_title": "☎️ <b>ဆက်သွယ်</b>\n\n<code>%s</code>\n\nအောက်တွင် နှိပ်ပါ။", "scan_pay": "စကင်ဖတ်ပြီး ပေးချေပါ", "valid": "⏳ ပို့ပြီး %d မိနစ် အထိ အသုံးပြုနိုင်", "auto": "ငွေလွှဲပြီးပါက လက်ကျန် အလိုအလျောက် တိုးလာမည်။", "not_enough": "လက်ကျန် မလုံလောက်ပါ။ အရင် ငွေဖြည့်ပါ။", "lang_title": "🌐 <b>ဘာသာစကား ရွေးပါ</b>", "use_buttons": "👇 အောက်က ခလုတ်များ သုံးပါ။", "expired": "⌛ <b>QR သက်တမ်းကုန်</b>\n\nပမာဏ ပြန်ရွေးပါ။"},
}



# ---- editable strings: strings.json next to the bot, hot-reloaded ----

STRINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "strings.json")
T = T_DEFAULT
_T_STATE = {"mtime": 0.0}
_OVR_CACHE = {}


def table():
    """File strings, with the admin's overrides from the database on top."""
    global T
    try:
        m = os.path.getmtime(STRINGS_FILE)
    except OSError:
        m = 0.0
    if m and m != _T_STATE["mtime"]:
        try:
            with open(STRINGS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            merged = {lang: dict(vals) for lang, vals in T_DEFAULT.items()}
            for lang, vals in (data or {}).items():
                if isinstance(vals, dict):
                    merged.setdefault(lang, {}).update(vals)
            T = merged
            _T_STATE["mtime"] = m
            print("[i18n] strings reloaded")
        except Exception as e:
            print("[i18n] %s" % e)

    out = {lang: dict(vals) for lang, vals in T.items()}
    ovr = kv_get("ovr:strings")
    if ovr:
        cached = _OVR_CACHE.get("json")
        if cached != ovr:
            try:
                _OVR_CACHE["json"] = ovr
                _OVR_CACHE["data"] = json.loads(ovr)
            except Exception as e:
                print("[i18n] overrides: %s" % e)
                _OVR_CACHE["data"] = {}
        for lang, vals in (_OVR_CACHE.get("data") or {}).items():
            if isinstance(vals, dict):
                out.setdefault(lang, {}).update(vals)
    return out


def write_default_strings():
    if os.path.exists(STRINGS_FILE):
        return
    with open(STRINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(T_DEFAULT, f, ensure_ascii=False, indent=2)
    print("[i18n] wrote", STRINGS_FILE)



def lang_of(uid):
    return kv_get("lang:%d" % uid, "en") or "en"


def set_lang(uid, code):
    if code in T:
        kv_set("lang:%d" % uid, code)


PREM_SLOTS = {
    "hi": "\U0001F3AE", "wallet": "\U0001F4B3", "online": "\U0001F7E2",
    "key": "\U0001F5DD", "buy": "\U0001F6D2", "topup": "\U0001F4B0",
    "check": "\u2705", "fire": "\U0001F525", "crown": "\U0001F451",
    "gift": "\U0001F381", "clock": "\u23F3", "box": "\U0001F4E6",
    "lightning": "\u26A1", "star": "\u2B50", "globe": "\U0001F310",
    "link": "\U0001F517", "chat": "\U0001F4AC", "megaphone": "\U0001F4E3",
    "warn": "\u26A0", "phone": "\U0001F4F1", "signal": "\U0001F4F6",
    "stop": "\u26D4", "cross": "\u274C", "new": "\U0001F195",
    "money": "\U0001F4B0", "diamond": "\U0001F48E",
    "mode_angkor": "\U0001F3AE", "mode_angkor_txr": "\U0001F451",
}


PREM_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prem.json")
_PREM_FILE = {"mtime": 0, "data": {}}


def prem_file():
    try:
        mt = os.path.getmtime(PREM_FILE)
    except OSError:
        return {}
    if mt != _PREM_FILE["mtime"]:
        try:
            with open(PREM_FILE, encoding="utf-8") as f:
                _PREM_FILE["data"] = json.load(f)
            _PREM_FILE["mtime"] = mt
        except Exception:
            pass
    return _PREM_FILE["data"]


# Telegram answers 400 DOCUMENT_INVALID for custom_emoji entities sent by a
# bot, so every <tg-emoji> tag is refused. Flip to True only if a future Bot API
# release allows it.
PREM_ON = True
PREM_LIMIT = 3
_prem_state = {"n": 0, "t": 0.0}


def prem(slot):
    """Pack emoji from prem.json, overridden by /prem in the DB.

    Inline keyboard labels cannot carry custom emoji -- only message text can.
    """
    ch = PREM_SLOTS.get(slot, "\u2728")
    # prem.json only: an id the admin pasted by hand was rejected by Telegram
    # with 400 DOCUMENT_INVALID and silently killed the whole message.
    eid = (prem_file().get(slot) or "").strip()
    if not PREM_ON or not eid.isdigit():
        return ch
    now = time.time()
    if now - _prem_state["t"] > 1.5:
        _prem_state["n"] = 0
    _prem_state["t"] = now
    if _prem_state["n"] >= PREM_LIMIT:
        return ch
    _prem_state["n"] += 1
    return '<tg-emoji emoji-id="%s">%s</tg-emoji>' % (eid, ch)


def prem_status():
    rows = []
    for slot, ch in PREM_SLOTS.items():
        eid = (kv_get("prem:%s" % slot, "") or "").strip()
        src = eid or ((prem_file().get(slot) or "").strip())
        rows.append("%s <code>%s</code> %s"
                    % (ch, slot, ("✅ " + src) if src else "—"))
    return "\n".join(rows)


def tr(uid, key, *args):
    tbl = table().get(lang_of(uid), T["en"])
    s = tbl.get(key) or T["en"].get(key) or key
    return s % args if args else s


EMOJI_KEYS = ["buy", "topup", "orders", "balance", "contact", "menu", "back", "lang"]


def split_emoji(s):
    parts = s.split(" ", 1)
    if len(parts) == 2 and parts[0] and not parts[0][0].isalnum():
        return parts[0], parts[1]
    return "", s


def emoji_map():
    try:
        return json.loads(kv_get("cfg:emoji") or "{}")
    except Exception:
        return {}


def default_emoji(key):
    e, _ = split_emoji(T_DEFAULT["en"].get(key, ""))
    return e


def emoji_of(key):
    return emoji_map().get(key) or default_emoji(key)


def set_emoji(key, value):
    m = emoji_map()
    if value in ("-", ""):
        m.pop(key, None)
    else:
        m[key] = value
    kv_set("cfg:emoji", json.dumps(m, ensure_ascii=False))


def core_text(uid, key):
    """The label without its emoji, in the user's language."""
    tbl = table().get(lang_of(uid), T["en"])
    raw = tbl.get(key) or T["en"].get(key) or key
    return split_emoji(raw)[1]


def cemoji_map():
    try:
        return json.loads(kv_get("cfg:cemoji") or "{}")
    except Exception:
        return {}


def set_cemoji(key, cid, alt):
    m = cemoji_map()
    if not cid:
        m.pop(key, None)
    else:
        m[key] = {"id": cid, "alt": alt}
    kv_set("cfg:cemoji", json.dumps(m, ensure_ascii=False))


def mb(uid, key, style=None, data=None):
    """A reply-keyboard button with the plain label."""
    d = {"text": btn(uid, key)}
    if data:
        d["callback_data"] = data
    if style:
        d["style"] = style
    return d


def btn(uid, key):
    """The label exactly as written in strings.json — emoji included, static."""
    tbl = table().get(lang_of(uid), T["en"])
    return tbl.get(key) or T["en"].get(key) or key


def lang_kb():
    rows, row = [], []
    for code, label in LANGS:
        row.append({"text": label, "callback_data": "lang:%s" % code, "style": "primary"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


# ============================== PLUMBING ==============================

TG = "https://api.telegram.org/bot%s/" % BOT_TOKEN
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def admins():
    env = os.environ.get("ADMIN_IDS", "").strip()
    if env:
        try:
            ids = [int(x) for x in re.split(r"[,\s]+", env) if x]
            if ids:
                return ids
        except Exception:
            pass
    try:
        with open(ADMIN_FILE, encoding="utf-8") as f:
            ids = [int(x) for x in re.split(r"[,\s]+", f.read().strip()) if x]
            if ids:
                return ids
    except Exception:
        pass
    raw = kv_get("cfg:admins", "") or ""
    if raw:
        try:
            ids = [int(x) for x in re.split(r"[,\s]+", raw) if x]
            if ids:
                return ids
        except Exception:
            pass
    return ADMIN_IDS


def tg(method, params=None, timeout=35):
    data = None
    headers = {"User-Agent": "angkor-shop/1.0"}
    if params is not None:
        data = json.dumps(params).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(TG + method, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
            if not body.get("ok"):
                print("[tg] %s -> %s" % (method, body.get("description")))
            return body
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8", "replace")).get("description")
        except Exception:
            detail = str(e)
        print("[tg] %s -> %s" % (method, detail))
        return {"ok": False, "description": detail}
    except Exception as e:
        print("[tg] %s failed: %s" % (method, e))
        return {"ok": False}


def send(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    return tg("sendMessage", p)


def edit(chat_id, message_id, text, kb=None):
    p = {"chat_id": chat_id, "message_id": message_id, "text": text,
         "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    r = tg("editMessageText", p)
    if not r.get("ok"):
        # editing a photo message as text fails — send a fresh one instead
        return send(chat_id, text, kb)
    return r


def answer(cb_id, text=""):
    tg("answerCallbackQuery", {"callback_query_id": cb_id, "text": text[:200]})


def tg_media(chat_id, path, caption, kb=None, method="sendPhoto", field_name="photo"):
    """Multipart upload for sendPhoto / sendAnimation."""
    boundary = "----angkor%08x" % int(time.time() * 1000)
    parts = []

    def field(n, v):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, n, v)).encode("utf-8"))

    field("chat_id", str(chat_id))
    field("caption", caption)
    field("parse_mode", "HTML")
    if kb:
        markup = kb if isinstance(kb, dict) and "keyboard" in kb else {"inline_keyboard": kb}
        field("reply_markup", json.dumps(markup))

    ext = os.path.splitext(path)[1].lower()
    ctype = "image/png" if ext == ".png" else ("image/gif" if ext == ".gif" else "video/mp4")
    with open(path, "rb") as f:
        blob = f.read()
    head = ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"media%s\"\r\n"
            "Content-Type: %s\r\n\r\n" % (boundary, field_name, ext, ctype)).encode()
    body = b"".join(parts) + head + blob + ("\r\n--%s--\r\n" % boundary).encode()

    req = urllib.request.Request(TG + method, data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=90, context=CTX) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        print("[tg] %s: %s" % (method, e))
        return {"ok": False}


def tg_photo(chat_id, path, caption, kb=None):
    return tg_media(chat_id, path, caption, kb, "sendPhoto", "photo")


def tg_anim(chat_id, path, caption, kb=None):
    return tg_media(chat_id, path, caption, kb, "sendAnimation", "animation")


# ============================== PANEL ==============================

BOOTSTRAP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "bootstrap.json")


def ensure_secret():
    """Keep one callback secret across redeploys via the DB."""
    global WEBHOOK_SECRET
    try:
        v = (kv_get("cfg:secret", "") or "").strip()
    except Exception:
        return
    if len(v) >= 24:
        WEBHOOK_SECRET = v
        return
    kv_set("cfg:secret", WEBHOOK_SECRET)


def seed_bootstrap():
    """Seed admin/binance ids from a committed file.

    Render free keeps no disk, so every redeploy starts a fresh DB. The file
    carries only non-secret ids; the panel token is set once with /panel.
    """
    try:
        with open(BOOTSTRAP_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        return
    ids = cfg.get("admins") or []
    if ids and not (kv_get("cfg:admins", "") or "").strip():
        kv_set("cfg:admins", ",".join(str(int(x)) for x in ids))
    bid = str(cfg.get("binance_id") or "").strip()
    if bid and not (kv_get("cfg:binance") or "").strip():
        kv_set("cfg:binance", bid)
    usdt = str(cfg.get("usdt") or "").strip()
    if usdt and not (kv_get("cfg:usdt") or "").strip():
        kv_set("cfg:usdt", usdt)


def panel_token():
    env = os.environ.get("PANEL_TOKEN", "").strip()
    if env:
        return env
    try:
        with open(PANEL_TOKEN_FILE, encoding="utf-8") as f:
            tok = f.read().strip()
            if tok:
                return tok
    except OSError:
        pass
    return (kv_get("cfg:panel_token", "") or "").strip()


def panel(path, method="GET", body=None, extra=None):
    tok = panel_token()
    if not tok:
        return 0, {"success": False,
                   "error": "no panel token -- send it in Telegram (one line, starts txr_)"}
    h = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
    if extra:
        h.update(extra)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(PANEL_BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"success": False, "error": raw[:200]}
    except Exception as e:
        return 0, {"success": False, "error": str(e)}


def panel_me():
    return panel("/api/seller/me")[1]


def panel_mint(days, note, idem):
    return panel("/api/seller/create-key", "POST", {"days": days, "note": note},
                 {"Idempotency-Key": idem})


# ============================== ON-CHAIN (USDT) ==============================

def binance_id():
    return (kv_get("cfg:binance") or os.environ.get("BINANCE_ID")
            or BINANCE_ID or "").strip()


def usdt_addr():
    return (kv_get("cfg:usdt") or os.environ.get("USDT_ADDRESS")
            or USDT_ADDRESS or "").strip()


def rpc(method, params, timeout=20):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(BSC_RPC, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return json.loads(r.read().decode()).get("result")


def usdt_poll():
    """Credit top-ups that arrived as USDT. Cheap: one eth_getLogs per pass."""
    addr = usdt_addr()
    if not addr:
        return
    try:
        latest = int(rpc("eth_blockNumber", []), 16)
    except Exception as e:
        print("[usdt] rpc: %s" % e)
        return

    last = int(kv_get("usdt_block", "0") or 0)
    if not last:
        kv_set("usdt_block", str(latest))
        return
    if latest <= last:
        return

    topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    to_topic = "0x" + "0" * 24 + addr.lower().replace("0x", "")
    try:
        logs = rpc("eth_getLogs", [{
            "fromBlock": hex(last + 1),
            "toBlock": hex(latest),
            "address": USDT_CONTRACT,
            "topics": [topic, None, to_topic],
        }]) or []
    except Exception as e:
        print("[usdt] logs: %s" % e)
        return

    con = db()
    rows = con.execute("SELECT * FROM topups WHERE status='wait' AND pay_currency='USDT'").fetchall()
    con.close()

    for lg in logs:
        try:
            value = int(lg["data"][:66], 16) / 1e18
            txid = lg["transactionHash"]
        except Exception:
            continue
        for r in rows:
            if abs(value - float(r["pay_amount"])) < 0.0001:
                con = db()
                cur = con.execute("UPDATE topups SET status='crediting' WHERE id=? AND status='wait'",
                                  (r["id"],))
                con.commit()
                claimed = cur.rowcount == 1
                con.close()
                if not claimed:
                    continue
                con = db()
                con.execute("UPDATE topups SET tx_ref=?, updated=? WHERE id=?",
                            (txid, int(time.time()), r["id"]))
                con.commit()
                con.close()
                if auto_ok("USDT"):
                    con = db()
                    cur2 = con.execute("UPDATE topups SET status='credited' WHERE id=? AND status='wait'",
                                       (r["id"],))
                    con.commit()
                    done = cur2.rowcount == 1
                    con.close()
                    if done:
                        credit_balance(r["uid"], r["cents"], "usdt %s" % txid, r["qr_mid"], r["code"])
                        print("[usdt] auto-credited %s for %s" % (value, r["code"]))
                        break
                    continue
                for a in admins():
                    send(a, "🪙 <b>USDT payment to approve</b>\n\n"
                            "User   <code>%d</code>\nAmount <b>%s USDT</b>\n"
                            "Ref    <code>%s</code>\nTx     <code>%s</code>"
                            % (r["uid"], r["pay_amount"], html.escape(r["code"]), txid),
                         [[{"text": "✅ Approve", "callback_data": "tua:%d" % r["id"],
                            "style": "success"},
                           {"text": "✖ Reject", "callback_data": "tur:%d" % r["id"],
                            "style": "danger"}]])
                print("[usdt] held %s for %s" % (value, r["code"]))
                break

    kv_set("usdt_block", str(latest))


# ============================== STORE ==============================

_IDX_TRIED = False


def db():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=8000")
    con.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        uid INTEGER PRIMARY KEY,
        username TEXT,
        balance INTEGER NOT NULL DEFAULT 0,
        first_seen INTEGER,
        last_seen INTEGER
    );
    CREATE TABLE IF NOT EXISTS keys(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid INTEGER NOT NULL,
        days INTEGER NOT NULL,
        key TEXT NOT NULL,
        cents INTEGER,
        at INTEGER
    );
    CREATE TABLE IF NOT EXISTS topups(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid INTEGER NOT NULL,
        cents INTEGER NOT NULL,
        pay_khr INTEGER NOT NULL,
        code TEXT NOT NULL,
        status TEXT NOT NULL,          -- wait | credited | expired
        created INTEGER,
        updated INTEGER
    );
    CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);

    CREATE TABLE IF NOT EXISTS buys(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid INTEGER NOT NULL,
        mi INTEGER NOT NULL,
        pi INTEGER NOT NULL,
        cents INTEGER NOT NULL,
        pay_amount TEXT,
        pay_currency TEXT,
        code TEXT,
        status TEXT,              -- wait | paid | expired
        qr_mid INTEGER,
        deadline INTEGER,
        created INTEGER
    );
    CREATE TABLE IF NOT EXISTS stock(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        days INTEGER NOT NULL,
        mode TEXT NOT NULL,
        key TEXT NOT NULL UNIQUE,
        added INTEGER,
        used INTEGER DEFAULT 0,
        used_at INTEGER,
        uid INTEGER
    );
    CREATE TABLE IF NOT EXISTS txids(
        tx_id TEXT PRIMARY KEY,
        source TEXT,
        amount TEXT,
        at INTEGER
    );
    CREATE TABLE IF NOT EXISTS payments(
        chat_id INTEGER NOT NULL,
        msg_id INTEGER NOT NULL,
        at INTEGER,
        PRIMARY KEY(chat_id, msg_id)
    );
    """)
    global _IDX_TRIED
    if not _IDX_TRIED:
        _IDX_TRIED = True
        for _idx_sql in (
                "CREATE UNIQUE INDEX IF NOT EXISTS topups_code_uq ON topups(code)",
                "CREATE UNIQUE INDEX IF NOT EXISTS buys_code_uq ON buys(code)"):
            try:
                con.execute(_idx_sql)
                con.commit()
            except Exception as e:
                print("[db] index: %s" % e)
    cols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
    if "balance" not in cols:
        con.execute("ALTER TABLE users ADD COLUMN balance INTEGER NOT NULL DEFAULT 0")
    if "first_name" not in cols:
        con.execute("ALTER TABLE users ADD COLUMN first_name TEXT")
    tcols = [r[1] for r in con.execute("PRAGMA table_info(topups)")]
    if "pay_amount" not in tcols:
        con.execute("ALTER TABLE topups ADD COLUMN pay_amount TEXT")
    if "pay_currency" not in tcols:
        con.execute("ALTER TABLE topups ADD COLUMN pay_currency TEXT")
    if "tx_ref" not in tcols:
        con.execute("ALTER TABLE topups ADD COLUMN tx_ref TEXT")
    kcols = [r[1] for r in con.execute("PRAGMA table_info(keys)")]
    if "mode" not in kcols:
        con.execute("ALTER TABLE keys ADD COLUMN mode TEXT")
        con.commit()
    tcols = [r[1] for r in con.execute("PRAGMA table_info(topups)")]
    for name, decl in (("qr_mid", "INTEGER"), ("qr_fid", "TEXT"),
                       ("deadline", "INTEGER"), ("next_tick", "INTEGER")):
        if name not in tcols:
            con.execute("ALTER TABLE topups ADD COLUMN %s %s" % (name, decl))
    con.commit()
    return con


_KV_CACHE = {}


def kv_get(k, default=None):
    if k in _KV_CACHE:
        v = _KV_CACHE[k]
        return default if v is None else v
    con = db()
    r = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    con.close()
    v = r["v"] if r else None
    _KV_CACHE[k] = v
    return default if v is None else v


def kv_set(k, v):
    con = db()
    con.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=?", (k, v, v))
    con.commit()
    con.close()
    _KV_CACHE[k] = v


def user(con, uid, username=None, first_name=None):
    con.execute("INSERT INTO users(uid,username,balance,first_seen,last_seen,first_name) "
                "VALUES(?,?,0,?,?,?) ON CONFLICT(uid) DO UPDATE SET "
                "last_seen=?, username=COALESCE(?,username), "
                "first_name=COALESCE(?,first_name)",
                (uid, username, int(time.time()), int(time.time()), first_name,
                 int(time.time()), username, first_name))
    con.commit()
    return con.execute("SELECT * FROM users WHERE uid=?", (uid,)).fetchone()


def balance(uid):
    con = db()
    r = con.execute("SELECT balance FROM users WHERE uid=?", (uid,)).fetchone()
    con.close()
    return r["balance"] if r else 0


def money(cents):
    return "$%d.%02d" % (cents // 100, cents % 100)


# ============================== PAYMENT MATCHING ==============================

def norm_amount(text):
    if text is None:
        return None, None
    s = str(text)
    m = re.search(r"(?i)\b(usd|khr)\b\s*[:]?\s*([0-9][0-9,]*\.?[0-9]*)", s)
    if m:
        return m.group(1).upper(), m.group(2).replace(",", "")
    m = re.search(r"(?i)([0-9][0-9,]*\.?[0-9]*)\s*(usd|khr|riel|៛)", s)
    if m:
        return ("USD" if m.group(2).upper() == "USD" else "KHR"), m.group(1).replace(",", "")
    m = re.search(r"\$\s*([0-9][0-9,]*\.?[0-9]*)", s)
    if m:
        return "USD", m.group(1).replace(",", "")
    m = re.search(r"([0-9][0-9,]{2,})", s)
    if m:
        return "KHR", m.group(1).replace(",", "")
    return None, None


def topup_amount(cents, code):
    base = int(round(cents / 100.0 * KHR_RATE))
    n = int(code[1:])
    return base + (n % 9) + 1


def pay_currency():
    """Always USD. A riel QR gets quoted as thousands of dollars on scan."""
    return "USD"


def topup_payable(cents, code, bump=0):
    """(amount string, currency) the buyer must send for this top-up.

    The first buyer pays the price exactly ($1.00). Each clash on an open
    top-up adds a cent ($1.01, $1.02 ...) so two payments never look alike.
    """
    tail = bump % 100
    return "%.2f" % (cents / 100.0 + tail / 100.0), "USD"


def free_amount(cents, code):
    """Pick a figure that no other open top-up is already waiting on."""
    con = db()
    taken = {r["pay_amount"] for r in
             con.execute("SELECT pay_amount FROM topups WHERE status='wait'")}
    con.close()
    for bump in range(0, 99):
        amount, cur = topup_payable(cents, code, bump)
        if amount not in taken:
            return amount, cur
    return topup_payable(cents, code)


def expire_topups():
    cutoff = int(time.time()) - TOPUP_TTL
    con = db()
    con.execute("UPDATE topups SET status='expired', updated=? WHERE status='wait' AND created<?",
                (int(time.time()), cutoff))
    con.commit()
    con.close()


def credit_balance(uid, cents, note, qr_mid=None, code=None):
    """Add the money, clear the QR screen, show the new balance."""
    con = db()
    con.execute("UPDATE users SET balance=balance+?, last_seen=? WHERE uid=?",
                (cents, int(time.time()), uid))
    con.commit()
    con.close()

    if qr_mid:
        tg("deleteMessage", {"chat_id": uid, "message_id": int(qr_mid)})

    text = ("✅ <b>Top up confirmed</b>\n\n"
            "Added     <b>+%s</b>\nBalance   <b>%s</b>"
            % (money(cents), money(balance(uid))))
    if code:
        text += "\nRef       <code>%s</code>" % code

    r = tg("sendMessage", {"chat_id": uid, "text": text, "parse_mode": "HTML",
                           "reply_markup": kb_menu(uid)})
    if r.get("ok"):
        try:
            ui_save(uid, r["result"]["message_id"])
        except Exception:
            pass

    for a in admins():
        send(a, "💰 %s credited to <code>%d</code> (%s)"
             % (money(cents), uid, html.escape(str(note)[:60])))


ALERT_COOLDOWN = 60
_ALERT_LAST = {}


def send_security_alert(reason, ip_addr="?", extra_info=""):
    """One alert per IP per minute, sent off-thread so the server never waits."""
    ip = (ip_addr or "?").strip()[:60]
    now = time.time()
    if now - _ALERT_LAST.get(ip, 0) < ALERT_COOLDOWN:
        return False
    _ALERT_LAST[ip] = now
    for k in [k for k, v in _ALERT_LAST.items() if now - v > 600]:
        _ALERT_LAST.pop(k, None)

    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    body = ("🚨 <b>Security alert</b>\n\n"
            "<blockquote>• <b>%s</b>\n"
            "• IP  <code>%s</code>\n"
            "• Time <code>%s</code>\n"
            "• Data <code>%s</code></blockquote>"
            % (esc(str(reason)[:120]), esc(ip), when,
               esc(str(extra_info)[:200] or "-")))

    def _send():
        for a in admins():
            try:
                tg("sendMessage", {"chat_id": a, "text": body,
                                   "parse_mode": "HTML",
                                   "disable_web_page_preview": True})
            except Exception as e:
                print("[alert] %s" % e)

    threading.Thread(target=_send, daemon=True).start()
    print("[alert] %s from %s" % (reason, ip))
    return True


def handle_payment(payload, ref=None):
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    amount = currency = None
    if isinstance(payload, dict):
        amount = payload.get("amount")
        currency = (payload.get("currency") or "").upper() or None
        ref = ref or payload.get("ref")
    if amount is None:
        currency, amount = norm_amount(raw)
    if amount is None:
        return {"ok": False, "error": "no_amount"}

    # The merchant account settles in riel, so ABA reports KHR no matter what
    # the QR asked for. Convert back to dollars before matching, with a small
    # tolerance because the bank rate drifts a few riel from ours.
    conv = False
    if (currency or "").upper() == "KHR":
        try:
            amount = "%.2f" % (float(amount) / float(KHR_RATE))
            currency = "USD"
            conv = True
        except (TypeError, ValueError):
            pass

    expire_topups()
    con = db()
    rows = con.execute("SELECT * FROM topups WHERE status='wait' ORDER BY id ASC").fetchall()
    tol = 0.021 if conv else 0.005
    hit = None
    best_d = None
    for r in rows:
        got = r["pay_amount"] or (str(r["pay_khr"]) if r["pay_khr"] else None)
        cur = (r["pay_currency"] or "KHR").upper()
        if got is None:
            continue
        if currency and currency != cur:
            continue
        try:
            d = abs(float(got) - float(amount))
        except ValueError:
            if str(got) == str(amount):
                hit = r
                break
            continue
        if d < tol and (best_d is None or d < best_d):
            hit, best_d = r, d
    if not hit:
        con.close()
        # is it a QR purchase?
        con = db()
        brows = con.execute("SELECT * FROM buys WHERE status='wait' ORDER BY id ASC").fetchall()
        bhit = None
        best_b = None
        for r in brows:
            try:
                if (currency or r["pay_currency"]) != r["pay_currency"]:
                    continue
                d = abs(float(r["pay_amount"]) - float(amount))
            except Exception:
                continue
            if d < tol and (best_b is None or d < best_b):
                bhit, best_b = r, d
        if bhit:
            cur2 = con.execute("UPDATE buys SET status='paid' WHERE id=? AND status='wait'",
                               (bhit["id"],))
            con.commit()
            claimed = cur2.rowcount == 1
            con.close()
            if not claimed:
                return {"ok": False, "error": "already_paid", "code": bhit["code"]}
            ok, key = deliver_buy(bhit)
            return {"ok": bool(ok), "buy": bhit["code"], "delivered": bool(ok),
                    "key": key if ok else None}

        con.close()
        for a in admins():
            send(a, "Payment with no top-up: <b>%s %s</b>\n%s"
                 % (html.escape(str(amount)), html.escape(str(currency)), html.escape(raw[:250])))
        return {"ok": False, "error": "no_order"}

    if not auto_ok("ABA"):
        con = db()
        cur = con.execute("UPDATE topups SET status='review', updated=? "
                          "WHERE id=? AND status='wait'", (int(time.time()), hit["id"]))
        con.commit()
        held = cur.rowcount == 1
        con.close()
        if not held:
            return {"ok": False, "error": "already_handled", "code": hit["code"]}
        for a in admins():
            send(a, "🔔 <b>Payment to approve</b>\n\n"
                    "User   <code>%d</code>\nAmount <b>%s</b>\nRef    <code>%s</code>\n%s"
                    % (hit["uid"], html.escape(hit["pay_amount"]), html.escape(hit["code"]),
                       html.escape(str(ref or "")[:60])),
                 [[{"text": "✅ Approve", "callback_data": "tua:%d" % hit["id"], "style": "success"},
                   {"text": "✖ Reject", "callback_data": "tur:%d" % hit["id"], "style": "danger"}]])
        return {"ok": True, "held": hit["code"], "uid": hit["uid"]}

    con = db()
    cur = con.execute("UPDATE topups SET status='credited', updated=? "
                      "WHERE id=? AND status='wait'", (int(time.time()), hit["id"]))
    con.commit()
    claimed = cur.rowcount == 1
    con.close()
    if not claimed:
        for a in admins():
            send(a, "⚠️ Duplicate payment for <code>%s</code> — ignored." % html.escape(hit["code"]))
        return {"ok": False, "error": "already_credited", "code": hit["code"]}
    credit_balance(hit["uid"], hit["cents"], "topup %s ref %s" % (hit["code"], ref),
                   hit["qr_mid"], hit["code"])
    return {"ok": True, "credited": hit["cents"], "uid": hit["uid"], "code": hit["code"]}


# ============================== WEBHOOK ==============================

HOOK_HITS = {}


def hook_allowed(ip):
    """30 calls a minute per address — enough for a bank SMS feed, not for a flood."""
    now = time.time()
    bucket = HOOK_HITS.setdefault(ip, [])
    bucket[:] = [t for t in bucket if now - t < 60]
    if len(bucket) >= 30:
        return False
    bucket.append(now)
    return True


class Hook(BaseHTTPRequestHandler):
    def log_message(self, *a):
        return

    def _r(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.split("?")[0] in ("/hook", "/webhook", "/pay"):
            self._alert("GET on a POST-only webhook", self.path[:200])
            self._r({"ok": False, "error": "use POST"})
            return
        if self.path == "/status":
            try:
                con = db()
                users = con.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
                keys = con.execute("SELECT COUNT(*) c FROM keys").fetchone()["c"]
                con.close()
            except Exception:
                users = keys = -1
            info = {
                "bot": True,
                "admins": len(admins()),
                "panel_token": bool(panel_token()),
                "webhook_secret": len(WEBHOOK_SECRET),
                "binance_id": binance_id() or "",
                "usdt": bool(usdt_addr()),
                "maintenance": maint_on(),
                "currency": pay_currency(),
                "last_err": (kv_get("last_err", "") or "")[:200],
                "pk_user": bool((os.environ.get("PK_USER")
                                 or kv_get("cfg:pkuser", "") or "").strip()),
                "pk_pass": bool((os.environ.get("PK_PASS")
                                 or kv_get("cfg:pkpass", "") or "").strip()),
                "users": users,
                "keys": keys,
            }
            body = json.dumps(info).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path in ("/", "/healthz", "/ping"):
            body = b"Bot is alive!" if self.path == "/ping" else b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        import hmac as _hmac
        given = (q.get("key") or [""])[0]
        if not WEBHOOK_SECRET or not _hmac.compare_digest(given, WEBHOOK_SECRET):
            self._alert("bad or missing webhook secret",
                        "path=%s key=%s" % (self.path[:120], given[:40]))
            self._r({"ok": False, "error": "bad_key"})
            return
        self._r({"ok": True, "waiting": waiting(), "uptime": int(time.time() - START_TS)})

    def _client_ip(self):
        xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return xff or (self.client_address[0] if self.client_address else "?")

    def _alert(self, reason, extra=""):
        try:
            send_security_alert(reason, self._client_ip(), extra)
        except Exception as e:
            print("[alert] %s" % e)

    def do_PUT(self):
        self._alert("unexpected HTTP method", "%s %s" % (self.command, self.path[:160]))
        self._r({"ok": False, "error": "method"})

    do_DELETE = do_PUT
    do_PATCH = do_PUT

    def do_POST(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if WEBHOOK_SECRET and (q.get("key") or [""])[0] != WEBHOOK_SECRET:
            self._r({"ok": False, "error": "bad_key"})
            return
        ip = self.client_address[0]
        if not hook_allowed(ip):
            self._r({"ok": False, "error": "rate_limited"})
            return
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4096:
            self._r({"ok": False, "error": "too_big"})
            return
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        payload = raw
        if raw and raw.lstrip()[:1] in ("{", "["):
            try:
                payload = json.loads(raw)
            except Exception:
                self._alert("malformed JSON on the webhook", raw[:200])
                self._r({"ok": False, "error": "bad_json"})
                return
        elif raw:
            payload = raw
        try:
            res = handle_payment(payload, (q.get("ref") or [None])[0])
        except Exception as e:
            res = {"ok": False, "error": str(e)}
        self._r(res)


def waiting():
    con = db()
    n = con.execute("SELECT COUNT(*) c FROM topups WHERE status='wait'").fetchone()["c"]
    con.close()
    return n


def tg_document(chat_id, path, caption=""):
    boundary = "----angkor%08x" % int(time.time() * 1000)
    parts = []

    def field(n, v):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, n, v)).encode("utf-8"))

    field("chat_id", str(chat_id))
    field("caption", caption)
    with open(path, "rb") as f:
        blob = f.read()
    head = ("--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n"
            % (boundary, os.path.basename(path))).encode()
    body = b"".join(parts) + head + blob + ("\r\n--%s--\r\n" % boundary).encode()
    req = urllib.request.Request(TG + "sendDocument", data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=120, context=CTX) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        print("[tg] sendDocument: %s" % e)
        return {"ok": False}


def db_snapshot(path):
    """A consistent copy, safe while the bot is writing."""
    con = db()
    dst = sqlite3.connect(path)
    with dst:
        con.backup(dst)
    dst.close()
    con.close()
    return path


def restore_db(msg):
    """Admin sends shop.db with caption /restore — replace and restart."""
    uid = msg["from"]["id"]
    doc = msg["document"]
    r = tg("getFile", {"file_id": doc["file_id"]})
    if not r.get("ok"):
        send(uid, "restore: cannot fetch file")
        return True
    path = r["result"]["file_path"]
    url = "https://api.telegram.org/file/bot%s/%s" % (BOT_TOKEN, path)
    tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shop_restore.db")
    try:
        with urllib.request.urlopen(url, timeout=120, context=CTX) as x:
            data = x.read()
        if not data.startswith(b"SQLite format 3"):
            send(uid, "restore: that file is not a database")
            return True
        with open(tmp, "wb") as f:
            f.write(data)
        # sanity: must open and have our tables
        chk = sqlite3.connect(tmp)
        chk.execute("SELECT COUNT(*) FROM users").fetchone()
        chk.close()
    except Exception as e:
        send(uid, "restore failed: %s" % e)
        return True

    target = DB_PATH
    try:
        os.replace(tmp, target)
    except Exception as e:
        send(uid, "restore write failed: %s" % e)
        return True
    send(uid, "✅ database restored — restarting")
    time.sleep(1)
    os._exit(0)


def backup_loop():
    """Render/Koyeb disks are wiped on redeploy — keep a copy in Telegram."""
    while True:
        try:
            time.sleep(1800)
            tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shop_backup.db")
            db_snapshot(tmp)
            size = os.path.getsize(tmp)
            for a in admins():
                tg_document(a, tmp, "💾 shop.db backup · %s · %.0f KB"
                            % (time.strftime("%Y-%m-%d %H:%M"), size / 1024))
            os.remove(tmp)
        except Exception as e:
            print("[backup] %s" % e)


KEEPALIVE_SECS = 240          # Render sleeps at 15 min idle; 4 min is safe


def public_base():
    return (os.environ.get("RENDER_EXTERNAL_URL")
            or os.environ.get("PUBLIC_URL")
            or "https://angkor.onrender.com").rstrip("/")


def keep_alive_loop():
    """Ping our own /ping so the free instance never idles out."""
    import urllib.request
    import ssl
    url = public_base() + "/ping"
    ctx = ssl.create_default_context()
    while True:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "angkor-keepalive/1.0"})
            with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
                r.read(64)
            print("[keep] %s ok" % url)
        except Exception as e:
            print("[keep] %s -> %s" % (url, e))
        time.sleep(KEEPALIVE_SECS)


def start_webhook():
    srv = ThreadingHTTPServer(("0.0.0.0", WEBHOOK_PORT), Hook)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("[*] webhook on :%d  (secret in WEBHOOK_SECRET.txt)" % WEBHOOK_PORT)


# ============================== UI ==============================

def esc(s):
    return html.escape(str(s), quote=False)


def ui_save(uid, mid):
    try:
        kv_set("ui:%d" % uid, str(mid))
    except Exception:
        pass


def ui_clear(uid, keep=None):
    """Delete the last screen this bot put in front of the user."""
    try:
        old = kv_get("ui:%d" % uid)
        if old and str(old) != str(keep or ""):
            r = tg("deleteMessage", {"chat_id": uid, "message_id": int(old)})
            if not r.get("ok"):
                print("[ui] delete %s failed: %s" % (old, r.get("description")))
    except Exception as e:
        print("[ui] clear: %s" % e)


def show(uid, mid, text, kb):
    """One screen at a time: edit in place, and if that is impossible
    (the old message was a photo) delete it and post the new one."""
    p = {"chat_id": uid, "message_id": mid, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    r = tg("editMessageText", p)
    if r.get("ok"):
        ui_save(uid, mid)
        return r
    ui_clear(uid, keep=None)
    r = send(uid, text, kb)
    if r.get("ok"):
        try:
            ui_save(uid, r["result"]["message_id"])
        except Exception:
            pass
    return r


def show_photo(uid, mid, path, text, kb):
    ui_clear(uid, keep=None)
    r = tg_photo(uid, path, text, kb)
    if r.get("ok"):
        try:
            ui_save(uid, r["result"]["message_id"])
        except Exception:
            pass
        return r
    return show(uid, mid, text, kb)


def show_banner(uid, mid, text, kb):
    """Menu screen: banner photo/gif + caption + buttons, one message only."""
    anim = BANNER_FILE.lower().endswith((".gif", ".mp4"))
    key = "banner_anim_id" if anim else "banner_file_id"
    method = "sendAnimation" if anim else "sendPhoto"
    field_name = "animation" if anim else "photo"

    fid = kv_get(key)
    ui_clear(uid, keep=None)

    if fid:
        r = tg(method, {"chat_id": uid, field_name: fid, "caption": text,
                        "parse_mode": "HTML",
                        "reply_markup": {"inline_keyboard": kb}})
    elif os.path.exists(BANNER_FILE):
        r = tg_media(uid, BANNER_FILE, text, kb, method, field_name)
        if r.get("ok"):
            try:
                res = r["result"]
                got = res.get("animation", {}).get("file_id") or res["photo"][-1]["file_id"]
                kv_set(key, got)
            except Exception:
                pass
    else:
        r = {"ok": False}

    if r.get("ok"):
        try:
            ui_save(uid, r["result"]["message_id"])
        except Exception:
            pass
        return r
    return show(uid, mid, text, kb)


def _lang(uid):
    table()
    return lang_of(uid) if uid else "en"


def kb_menu(uid=None):
    return {
        "keyboard": [
            [mb(uid, "buy", "success"),   mb(uid, "topup", "primary")],
            [mb(uid, "orders", "primary"), mb(uid, "balance", "primary")],
            [mb(uid, "contact", "danger"), mb(uid, "lang", "primary")],
        ],
        "resize_keyboard": True, "is_persistent": True,
        "input_field_placeholder": "👇",
    }

def kb_topup(uid=None):
    L = _lang(uid)
    tbl = T.get(L, T["en"])
    rows = [{"text": "💵 %s" % money(c), "style": "success"} for c in TOPUPS]
    extra = []
    if binance_id():
        extra.append([{"text": "🟡 Binance Pay", "style": "primary"}])
    if usdt_addr():
        extra.append([{"text": "🪙 USDT (BEP20)", "style": "success"}])
    return {
        "keyboard": [rows[:2], rows[2:]] + extra + [[mb(uid, "back", "danger")]],
        "resize_keyboard": True, "is_persistent": True,
        "input_field_placeholder": tbl["topup"],
    }


def kb_modes(uid=None):
    L = _lang(uid)
    tbl = T.get(L, T["en"])
    return {
        "keyboard": [[{"text": m["label"], "style": "success"} for m in MODES],
                     [mb(uid, "back", "danger")]],
        "resize_keyboard": True, "is_persistent": True,
        "input_field_placeholder": tbl["buy"],
    }


def buy_text(uid):
    return ("%s\n\n"
            "<blockquote>%s Wallet  <code>%s</code></blockquote>"
            % (tr(uid, "choose_product"), prem("wallet"), money(balance(uid))))

PACK_NAME = "ANGKORSTORE"


def pack_ids():
    """Every custom emoji id in the ANGKORSTORE pack, cached for an hour."""
    blob = kv_get("pack:ids")
    if blob:
        try:
            d = json.loads(blob)
            if d.get("at", 0) > time.time() - 3600:
                return set(d["ids"])
        except Exception:
            pass
    ids = []
    try:
        r = tg("getStickerSet", {"name": PACK_NAME})
        if r.get("ok"):
            ids = [st["custom_emoji_id"] for st in r["result"].get("stickers", [])
                   if st.get("custom_emoji_id")]
    except Exception as e:
        print("[pack] %s" % e)
    if ids:
        kv_set("pack:ids", json.dumps({"at": time.time(), "ids": ids}))
    return set(ids)


GAME_ICON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "game_icons.json")
_GAME_ICONS = {"mtime": 0, "data": {}}


def game_icons():
    try:
        mt = os.path.getmtime(GAME_ICON_FILE)
    except OSError:
        return {}
    if mt != _GAME_ICONS["mtime"]:
        try:
            with open(GAME_ICON_FILE, encoding="utf-8") as f:
                _GAME_ICONS["data"] = json.load(f)
            _GAME_ICONS["mtime"] = mt
        except Exception:
            pass
    return _GAME_ICONS["data"]


def icon_of(slot):
    """A real custom emoji id for an inline button icon, or ''.

    The DB value wins (it is validated against the pack when captured), then
    prem.json.
    """
    for src in (lambda: kv_get("prem:%s" % slot, ""),
                lambda: game_icons().get(slot, ""),
                lambda: prem_file().get(slot)):
        try:
            eid = (src() or "").strip()
        except Exception:
            eid = ""
        if eid.isdigit():
            return eid
    return ""


def gicon(g):
    plat = (g.get("platform") or "").upper()
    if "IOS" in plat and "ANDROID" in plat:
        return "\U0001F4F1"
    if "IOS" in plat or "IPA" in plat:
        return "\U0001F34E"
    if "ANDROID" in plat or "APK" in plat:
        return "\U0001F916"
    if "PC" in plat or "WINDOWS" in plat:
        return "\U0001F4BB"
    return "\U0001F4F1"


def buy_kb(uid):
    """One product per row, custom emoji icon on the name, red Back last."""
    rows = []
    for i, m in enumerate(MODES):
        b = {"text": m["label"], "callback_data": "mode:%d" % i,
             "style": "primary"}
        eid = (m.get("emoji_id") or "").strip() or icon_of(m.get("emoji_slot", "hi"))
        if eid:
            b["icon_custom_emoji_id"] = eid
        rows.append([b])

    games = []
    if pk_ready():
        try:
            games = pk_games()
        except Exception:
            games = []

    for g in games:
        if not (g.get("packages") or []):
            continue
        plat = (g.get("platform") or "").upper()
        slot = ("phone" if ("IOS" in plat and "ANDROID" in plat)
                else "star" if ("IOS" in plat or "IPA" in plat)
                else "fire" if ("ANDROID" in plat or "APK" in plat)
                else "globe")
        b = {"text": g["name"][:32], "callback_data": "cat:g:%d" % g["id"],
             "style": "primary"}
        eid = icon_of("game_%d" % g["id"]) or icon_of(slot)
        if eid:
            b["icon_custom_emoji_id"] = eid
        rows.append([b])

    if not pk_ready():
        rows.append([{"text": "Catalog not set", "callback_data": "cat:home",
                      "style": "danger"}])
    rows.append([{"text": "Back", "callback_data": "home", "style": "danger"}])
    return rows


def plans_for(mi):
    """PLANS with the price that belongs to this product."""
    cents = MODES[mi].get("cents") if 0 <= mi < len(MODES) else None
    out = []
    for i, p in enumerate(PLANS):
        q = dict(p)
        if cents and i < len(cents) and cents[i]:
            q["cents"] = cents[i]
        out.append(q)
    return out


def kb_plans(uid=None, mi=0):
    L = _lang(uid)
    tbl = T.get(L, T["en"])
    marks = ["⏱️", "⚡", "🔥", "👑", "💎", "🏆"]
    rows = [{"text": "%s %s — %s" % (marks[i % len(marks)], p["label"], money(p["cents"])),
             "style": "primary"} for i, p in enumerate(plans_for(mi))]
    return {
        "keyboard": [rows[:2], rows[2:], [mb(uid, "back", "danger")]],
        "resize_keyboard": True, "is_persistent": True,
        "input_field_placeholder": tbl["choose_duration"],
    }


def state_of(uid):
    return kv_get("state:%d" % uid, "menu") or "menu"


def set_state(uid, s):
    kv_set("state:%d" % uid, s)


def push(uid, text, kb):
    """Change the caption/text of the single bot message in place."""
    mid = kv_get("ui:%d" % uid)
    try:
        mid = int(mid) if mid else None
    except Exception:
        mid = None
    ut = kv_get("utype:%d" % uid, "text")

    if mid and ut == "photo":
        r = tg("editMessageCaption", {"chat_id": uid, "message_id": mid, "caption": text,
                                      "parse_mode": "HTML",
                                      "reply_markup": {"inline_keyboard": kb}})
        if r.get("ok"):
            return r
    if mid:
        r = tg("editMessageText", {"chat_id": uid, "message_id": mid, "text": text,
                                   "parse_mode": "HTML",
                                   "disable_web_page_preview": True,
                                   "reply_markup": {"inline_keyboard": kb}})
        if r.get("ok"):
            kv_set("utype:%d" % uid, "text")
            return r

    ui_clear(uid, keep=None)
    ui_clear(uid, keep=None)
    r = send(uid, text, kb)
    if r.get("ok"):
        kv_set("utype:%d" % uid, "text")
        try:
            ui_save(uid, r["result"]["message_id"])
        except Exception:
            pass
    return r


def pay_choice_kb(mi, pi):
    return [
        [{"text": "💳 Pay with balance", "callback_data": "pb:%d:%d" % (mi, pi), "style": "primary"}],
        [{"text": "📷 Pay by QR", "callback_data": "pq:%d:%d" % (mi, pi), "style": "success"}],
        [{"text": "⬅ Back", "callback_data": "back:0", "style": "danger"}],
    ]


def pay_choice_text(uid, mi, pi):
    m = MODES[mi]
    p = plans_for(mi)[pi]
    return ("🎮 <b>%s</b> · %s\n\n"
            "Price     <b>%s</b>\n"
            "💼 Balance <b>%s</b>\n\n"
            "How do you want to pay?"
            % (m["label"], p["label"], money(p["cents"]), money(balance(uid))))


def start_buy_qr(uid, mi, pi):
    """Charge by QR: a pending purchase that mints itself when the money lands."""
    p = plans_for(mi)[pi]
    con = db()
    con.execute("UPDATE buys SET status='expired' WHERE uid=? AND status='wait'", (uid,))
    n = con.execute("SELECT COUNT(*) c FROM buys").fetchone()["c"] + 1
    code = "B%04d" % n
    # a purchase is charged at the exact price — the tail belongs to top-ups only
    amount, cur = "%.2f" % (p["cents"] / 100.0), "USD"
    con.execute("INSERT INTO buys(uid,mi,pi,cents,pay_amount,pay_currency,code,status,deadline,created) "
                "VALUES(?,?,?,?,?,?,?,'wait',?,?)",
                (uid, mi, pi, p["cents"], amount, cur, code,
                 int(time.time()) + TOPUP_TTL, int(time.time())))
    con.commit()
    con.close()

    png = None
    if PAYWAY_ON:
        try:
            pw = payway_create(amount, code)
            png = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "qr_%s.png" % code)
            import khqr as _k
            _k.render(pw["qr"], png, box=9, border=3)
            print("[pw] buy qr %s %s" % (code, amount))
        except Exception as e:
            print("[pw] buy create failed: %s" % e)
            png = None
    if not png and STATIC_KHQR and qr_on():
        png = make_qr(code, amount, cur)
    text = ("🎮 <b>%s</b> · %s\n\n"
            "Pay        <b>%s</b>%s\n"
            "Price      <b>%s</b>\n"
            "Ref        <code>%s</code>\n\n"
            "The key arrives here automatically.%s"
            % (MODES[mi]["label"], p["label"], pay_label(amount, cur),
               "  riel" if cur == "KHR" else "",
               money(p["cents"]), code, pay_link_line()))
    if png:
        ui_clear(uid, keep=None)
        r = tg_photo(uid, png, text)
        try:
            os.remove(png)
        except Exception:
            pass
        if r.get("ok"):
            try:
                ui_save(uid, r["result"]["message_id"])
                con = db()
                con.execute("UPDATE buys SET qr_mid=? WHERE code=?",
                            (r["result"]["message_id"], code))
                con.commit()
                con.close()
            except Exception:
                pass
            return
    replace(uid, text, kb_menu(uid))


def deliver_buy(buy):
    """The money for a QR purchase landed — mint it."""
    ok, msg, key = do_purchase(buy["uid"], buy["mi"], buy["pi"],
                                charge=False, verified=True)
    if not ok:
        for a in admins():
            send(a, "⚠️ Paid but mint failed: <code>%s</code> — %s"
                 % (html.escape(buy["code"]), html.escape(str(msg)[:120])))
        return False, msg

    con = db()
    con.execute("UPDATE buys SET status='paid' WHERE id=?", (buy["id"],))
    con.commit()
    con.close()

    if buy["qr_mid"]:
        tg("deleteMessage", {"chat_id": buy["uid"], "message_id": int(buy["qr_mid"])})

    replace_inline(buy["uid"], msg, [
        [{"text": "📋 Copy key", "copy_text": {"text": key}, "style": "success"}],
        [{"text": "🛒 Buy another", "callback_data": "buy", "style": "primary"}],
    ])
    return True, key


def key_screen(uid, key, mode_label, days, wallet_cents, order_no=None, price_cents=None):
    """The delivery card. One place, so the preview matches the real thing."""
    plan = "%s <b>%s</b> · %d days" % (prem("buy"), esc(mode_label), days)
    if price_cents:
        plan += " · <code>%s</code>" % money(price_cents)
    lines = ["%s <b>Key ready</b>" % prem("check"), "",
             plan, "",
             "<blockquote>%s <code>%s</code></blockquote>" % (prem("key"), esc(key)),
             ""]
    if order_no:
        lines.append("Ref <code>%s</code>" % esc(order_no))
    lines.append("%s Balance <code>%s</code>" % (prem("wallet"), money(wallet_cents)))
    lines += ["", "⏳ The timer starts when you activate it.", tr(uid, "copy_hint")]
    return "\n".join(lines)

def stock_add(days, mode, key):
    con = db()
    try:
        con.execute("INSERT OR IGNORE INTO stock(days,mode,key,added) VALUES(?,?,?,?)",
                    (days, mode, key.strip(), int(time.time())))
        con.commit()
        ok = True
    except Exception as e:
        print("[stock] %s" % e)
        ok = False
    con.close()
    return ok


def take_stock(days, mode):
    """A pre-made key of this plan, or None. Read-only peek."""
    con = db()
    r = con.execute("SELECT * FROM stock WHERE days=? AND mode=? AND used=0 "
                    "ORDER BY id ASC LIMIT 1", (days, mode)).fetchone()
    con.close()
    return r


SC_DAYS = {1: 24, 3: 72, 7: 168, 15: 360, 30: 720}


def sc_seed_prefix():
    """Default the custom key prefix to ANGKOR unless the admin changed it."""
    if kv_get("cfg:sccustom") is None:
        kv_set("cfg:sccustom", "ANGKOR")


def claim_stock(days, mode, uid):
    """Take a key and mark it used in one IMMEDIATE transaction.

    Two buyers pressing at the same millisecond can never walk away with the
    same key: the UPDATE ... AND used=0 must affect exactly one row.
    """
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        for _ in range(5):
            r = con.execute("SELECT id, key FROM stock "
                            "WHERE days=? AND mode=? AND used=0 "
                            "ORDER BY id ASC LIMIT 1", (days, mode)).fetchone()
            if not r:
                con.rollback()
                return None
            cur = con.execute("UPDATE stock SET used=1, used_at=?, uid=? "
                              "WHERE id=? AND used=0",
                              (int(time.time()), uid, r["id"]))
            if cur.rowcount == 1:
                con.commit()
                return {"id": r["id"], "key": r["key"]}
            con.rollback()
            con.execute("BEGIN IMMEDIATE")
        con.rollback()
        return None
    except Exception as e:
        con.rollback()
        print("[stock] %s" % e)
        return None
    finally:
        con.close()


def mark_stock_used(sid, uid):
    """Kept for callers that already hold a row; idempotent and safe."""
    con = db()
    con.execute("UPDATE stock SET used=1, used_at=?, uid=? WHERE id=? AND used=0",
                (int(time.time()), uid, sid))
    con.commit()
    con.close()


def stock_count(days=None, mode=None):
    con = db()
    if days is None:
        n = con.execute("SELECT COUNT(*) c FROM stock WHERE used=0").fetchone()["c"]
    else:
        n = con.execute("SELECT COUNT(*) c FROM stock WHERE used=0 AND days=? AND mode=?",
                        (days, mode)).fetchone()["c"]
    con.close()
    return n


def do_purchase(uid, mi, pi, charge=True, verified=False):
    """Mint for this plan.

    charge=True  -> paid from the wallet (the wallet only holds approved money)
    charge=False -> the caller must pass verified=True, which only
                    deliver_buy() does after the payment matched and was
                    approved. Nothing else may mint.
    """
    if not charge and not verified:
        return False, "Refused: payment not verified.", None

    mode = MODES[mi]
    p = plans_for(mi)[pi]

    if charge:
        if balance(uid) < p["cents"]:
            return False, "Not enough balance. Top up first.", None
        con = db()
        try:
            cur = con.execute("UPDATE users SET balance=balance-? WHERE uid=? AND balance>=?",
                              (p["cents"], uid, p["cents"]))
            con.commit()
            ok = cur.rowcount == 1
        except Exception as e:
            con.rollback()
            ok = False
            print("[buy] %s" % e)
        finally:
            con.close()
        if not ok:
            return False, "Not enough balance. Top up first.", None

    ready = claim_stock(p["days"], mode["label"], uid)
    if ready:
        key = ready["key"]
        con = db()
        con.execute("INSERT INTO keys(uid,days,key,cents,at,mode) VALUES(?,?,?,?,?,?)",
                    (uid, p["days"], key, p["cents"], int(time.time()), mode["label"]))
        con.commit()
        con.close()
        for a in admins():
            send(a, "📦 From stock: %s to <code>%d</code> (0 credits)"
                 % (money(p["cents"]), uid))
        return True, key_screen(uid, key, mode["label"], p["days"], balance(uid),
                                "K%04d" % (int(time.time()) % 10000), p["cents"]), key

    if mode.get("supplier") == "sc":
        hours = SC_DAYS.get(int(p["days"]))
        if hours:
            try:
                sc_seed_prefix()
                key3, _row3 = sc_generate(hours, 1, "FREEFIRE")
            except Exception as e:
                print("[sc] mint %s" % e)
                key3 = None
            if key3:
                con = db()
                con.execute("INSERT INTO keys(uid,days,key,cents,at,mode) "
                            "VALUES(?,?,?,?,?,?)",
                            (uid, p["days"], key3, p["cents"],
                             int(time.time()), mode["label"]))
                con.commit()
                con.close()
                for a in admins():
                    send(a, "🕵️ panel3 mint: %s · <code>%d</code>"
                         % (esc(key3), uid))
                return True, key_screen(uid, key3, mode["label"], p["days"],
                                        balance(uid),
                                        "K%04d" % (int(time.time()) % 10000),
                                        p["cents"]), key3
            if charge:
                con = db()
                con.execute("UPDATE users SET balance=balance+? WHERE uid=?",
                            (p["cents"], uid))
                con.commit()
                con.close()
            return False, "Mint failed, balance refunded.\npanel3 unreachable", None

    st, body = panel_mint(p["days"], "tg:%d:%s" % (uid, mode["key"]),
                          "tg-%d-%d" % (uid, int(time.time() * 1000)))
    if not (body.get("success") and body.get("key")):
        if charge:
            con = db()
            con.execute("UPDATE users SET balance=balance+? WHERE uid=?", (p["cents"], uid))
            con.commit()
            con.close()
        err = body.get("error") or body.get("message") or "unknown"
        for a in admins():
            send(a, "Mint failed for <code>%d</code>: %s" % (uid, esc(str(err))))
        return False, "Mint failed, balance refunded.\n%s" % esc(err), None

    key = body["key"].get("license_key") or body["key"].get("key")
    con = db()
    con.execute("INSERT INTO keys(uid,days,key,cents,at,mode) VALUES(?,?,?,?,?,?)",
                (uid, p["days"], key, p["cents"], int(time.time()), mode["label"]))
    con.commit()
    con.close()

    for a in admins():
        send(a, "Sold %s %s to <code>%d</code>" % (money(p["cents"]), mode["label"], uid))
    return True, key_screen(uid, key, mode["label"], p["days"], balance(uid),
                            "K%04d" % (int(time.time()) % 10000), p["cents"]), key


def action_of(uid, t):
    """Match the pressed label on its text, ignoring whichever emoji is set."""
    core = split_emoji(t.strip())[1].strip().lower()
    for key in EMOJI_KEYS + ["menu", "back"]:
        if core == core_text(uid, key).strip().lower():
            return key
    if "⬅" in t or "🏠" in t:
        return "menu"
    return None


def handle_reply(uid, text):
    """Every press on the bottom keyboard lands here. One message, one screen."""
    st = state_of(uid)
    t = text.strip()
    act = action_of(uid, t)

    if act in ("menu", "back"):
        set_state(uid, "menu")
        replace(uid, home_text(uid), kb_menu(uid))
        return True

    if act == "buy":
        set_state(uid, "modes")
        replace_inline(uid, buy_text(uid), buy_kb(uid))
        return True

    if act == "topup":
        set_state(uid, "topup")
        replace(uid, tr(uid, "choose_amount"), kb_topup(uid))
        return True

    if act == "lang":
        set_state(uid, "menu")
        replace_inline(uid, tr(uid, "lang_title"), lang_kb())
        return True

    if act == "orders" or (st == "menu" and "📦" in t):
        con = db()
        rows = con.execute("SELECT days,key,mode FROM keys WHERE uid=? ORDER BY id DESC LIMIT 10",
                           (uid,)).fetchall()
        con.close()
        if not rows:
            replace(uid, tr(uid, "no_orders"), kb_menu(uid))
        else:
            out = [tr(uid, "my_orders"), ""]
            for r in rows:
                out.append("<code>%s</code>\n   %dd · %s"
                           % (esc(r["key"]), r["days"], esc(r["mode"] or "-")))
            replace(uid, "\n".join(out), kb_menu(uid))
        return True

    if act == "balance":
        con = db()
        r = user(con, uid)
        spent = con.execute("SELECT COALESCE(SUM(cents),0) s FROM keys WHERE uid=?",
                            (uid,)).fetchone()["s"]
        con.close()
        replace(uid, "%s " % prem("wallet")
                + tr(uid, "wallet", money(r["balance"]), money(spent)),
                kb_menu(uid))
        return True

    if act == "contact":
        replace(uid, tr(uid, "contact_title", SUPPORT), kb_menu(uid))
        return True

    if st == "modes":
        for i, m in enumerate(MODES):
            if t == m["label"]:
                set_state(uid, "plans:%d" % i)
                replace(uid, "🎮 <b>%s</b>\n\n💳 <b>%s</b>\n\n%s"
                        % (m["label"], money(balance(uid)), tr(uid, "choose_duration")),
                        kb_plans(uid, i))
                return True

    if st.startswith("plans:"):
        mi = int(st.split(":")[1])
        for pi, pl in enumerate(plans_for(mi)):
            if money(pl["cents"]) in t:
                set_state(uid, "plans:%d" % mi)
                replace_inline(uid, pay_choice_text(uid, mi, pi), pay_choice_kb(mi, pi))
                return True

    if st == "topup":
        for c in TOPUPS:
            if money(c) in t:
                start_topup(uid, c)
                return True
        raw = t.replace("$", "").replace(",", "").strip()
        try:
            val = float(raw)
        except ValueError:
            val = None
        if val is not None:
            cents = int(round(val * 100))
            if 50 <= cents <= 100000:
                start_topup(uid, cents)
                return True
            replace(uid, "\U0001F4B0 Amount must be between <b>$0.50</b> and "
                         "<b>$1000</b>.\n\nType the amount, or pick a button.",
                    kb_topup(uid))
            return True
        replace(uid, "\U0001F4B0 Type an amount, for example <code>13</code>, "
                     "or pick one below.", kb_topup(uid))
        return True

    # unknown press — show the menu again, no clutter
    set_state(uid, "menu")
    replace(uid, home_text(uid), kb_menu(uid))
    return False

def send_reply_menu(uid, text):
    p = {"chat_id": uid, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True, "reply_markup": kb_menu(uid)}
    return tg("sendMessage", p)


def replace(uid, text, kb, media=None):
    """One message, always. Delete the previous screen, send the new one with
    the keyboard it belongs to. Nothing stacks up above."""
    ui_clear(uid, keep=None)

    if media and os.path.exists(media):
        r = tg_photo(uid, media, text, kb)
        if r.get("ok"):
            try:
                ui_save(uid, r["result"]["message_id"])
            except Exception:
                pass
            return r

    fid = kv_get("banner_file_id")
    if fid:
        r = tg("sendPhoto", {"chat_id": uid, "photo": fid, "caption": text,
                             "parse_mode": "HTML", "reply_markup": kb})
        if r.get("ok"):
            try:
                ui_save(uid, r["result"]["message_id"])
            except Exception:
                pass
            return r
        kv_set("banner_file_id", "")      # stale id (old bot / bad file)

    if os.path.exists(BANNER_FILE):
        r = tg_photo(uid, BANNER_FILE, text, kb)
        if r.get("ok"):
            try:
                ui_save(uid, r["result"]["message_id"])
                kv_set("banner_file_id", r["result"]["photo"][-1]["file_id"])
            except Exception:
                pass
            return r

    r = tg("sendMessage", {"chat_id": uid, "text": text, "parse_mode": "HTML",
                           "disable_web_page_preview": True, "reply_markup": kb})
    if r.get("ok"):
        try:
            ui_save(uid, r["result"]["message_id"])
        except Exception:
            pass
    return r


def replace_inline(uid, text, inline_kb):
    """Screen with inline buttons under the banner (language picker)."""
    ui_clear(uid, keep=None)
    fid = kv_get("banner_file_id")
    if fid:
        r = tg("sendPhoto", {"chat_id": uid, "photo": fid, "caption": text,
                             "parse_mode": "HTML",
                             "reply_markup": {"inline_keyboard": inline_kb}})
        if r.get("ok"):
            try:
                ui_save(uid, r["result"]["message_id"])
            except Exception:
                pass
            return r
    r = send(uid, text, inline_kb)
    if r.get("ok"):
        try:
            ui_save(uid, r["result"]["message_id"])
        except Exception:
            pass
    return r


def ensure_keyboard(uid, kb, marker="menu"):
    return


def show_banner_reply(uid, text, kb_reply):
    return replace(uid, text, kb_reply)


def open_screen(uid, mid, text, kb):
    """A screen opened from the reply keyboard: clear the old one, send fresh."""
    ui_clear(uid, keep=None)
    r = send(uid, text, kb)
    if r.get("ok"):
        try:
            ui_save(uid, r["result"]["message_id"])
        except Exception:
            pass
    return r


ANIM_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "anim_key.mp4")


def send_anim(uid):
    """Telegram refuses custom emoji from bots; a short looping clip is the
    only animation it actually renders."""
    if not os.path.exists(ANIM_FILE):
        return
    try:
        tg_anim(uid, ANIM_FILE, "")
    except Exception as e:
        print("[anim] %s" % e)


def set_commands():
    tg("setMyCommands", {"commands": [
        {"command": "start", "description": "Shop menu"},
        {"command": "mykeys", "description": "My keys"},
        {"command": "help", "description": "How it works"},
        {"command": "admin", "description": "Admin panel"},
    ]})


def mode_kb():
    rows = [[{"text": m["label"], "callback_data": "mode:%d" % i, "style": "success"}]
            for i, m in enumerate(MODES)]
    rows.append([{"text": "⬅  Menu", "callback_data": "home", "style": "danger"}])
    return rows


def plans_kb(mode_idx):
    rows = []
    row = []
    for i, p in enumerate(plans_for(mode_idx)):
        row.append({"text": "%s · %s" % (p["label"], money(p["cents"])),
                    "callback_data": "pl:%d:%d" % (mode_idx, i),
                    "style": "primary"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Back", "callback_data": "buy", "style": "danger"}])
    return rows

def topup_kb():
    rows = []
    for i, c in enumerate(TOPUPS):
        rows.append([{"text": "Top up %s" % money(c), "callback_data": "tu:%d" % i,
                      "style": "success"}])
    rows.append([{"text": "⬅  Menu", "callback_data": "home", "style": "danger"}])
    return rows


def home_text(uid):
    con = db()
    row = con.execute("SELECT first_name, username FROM users WHERE uid=?", (uid,)).fetchone()
    sold = con.execute("SELECT COUNT(*) c FROM keys").fetchone()["c"]
    con.close()
    name = (row["first_name"] or row["username"] or "") if row else ""

    # no custom emoji on the title line: a wrong id there reads as the wrong game
    title = esc(name) if name else BOT_NAME
    head = "👋 <b>WELCOME TO ANGKOR STORE</b>\n<b>%s</b>" % title
    return ("%s\n\n"
            "<blockquote>%s Balance  <code>%s</code>\n"
            "%s Online  ·  <b>%d</b> keys delivered</blockquote>\n\n"
            "<i>%s</i>"
            % (head, prem("wallet"), money(balance(uid)),
               prem("online"), sold, tr(uid, "tagline")))

def cb_home(uid, chat_id, mid, cb):
    answer(cb)
    show_banner_reply(uid, home_text(uid), kb_menu(uid))


def cb_buy(uid, chat_id, mid, cb):
    answer(cb)
    show(uid, mid, "<b>Choose mode</b>\n\nPick the one you are installing on.",
         mode_kb())


def cb_mode(uid, chat_id, mid, mi, cb):
    if not (0 <= mi < len(MODES)):
        answer(cb, "bad mode")
        return
    m = MODES[mi]
    answer(cb)
    head = "%s <b>%s</b>%s\n\n<blockquote>%s Wallet  <code>%s</code></blockquote>" % (
        prem("buy"), esc(m["label"]),
        ("  ·  " + esc(m["note"])) if m["note"] else "",
        prem("wallet"), money(balance(uid)))
    img = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "mode_%s.png" % m["key"])
    kb = plans_kb(mi)
    if os.path.exists(img):
        replace(uid, head, kb, media=img)
    else:
        show(uid, mid, head, kb)

def cb_plan(uid, chat_id, mid, mi, idx, cb):
    if not (0 <= mi < len(MODES)) or not (0 <= idx < len(PLANS)):
        answer(cb, "bad plan")
        return
    mode = MODES[mi]
    p = PLANS[idx]
    bal = balance(uid)
    if bal < p["cents"]:
        answer(cb, "Not enough balance")
        show(uid, mid,
             "<b>%s</b> · %s\n\n💳 Wallet <b>%s</b>\nShort <b>%s</b>\n\nTop up first."
             % (mode["label"], p["label"], money(bal), money(p["cents"] - bal)),
             [[{"text": "🔝 Top Up", "callback_data": "topup"}],
              [{"text": "⬅ Menu", "callback_data": "home"}]])
        return

    con = db()
    try:
        cur = con.execute("UPDATE users SET balance=balance-? WHERE uid=? AND balance>=?",
                          (p["cents"], uid, p["cents"]))
        con.commit()
        ok = cur.rowcount == 1
    except Exception as e:
        con.rollback()
        ok = False
        print("[buy] %s" % e)
    finally:
        con.close()
    if not ok:
        answer(cb, "Not enough balance")
        return

    answer(cb, "Minting…")
    ready = take_stock(p["days"], mode["label"])
    if ready:
        key = ready["key"]
        mark_stock_used(ready["id"], uid)
        con = db()
        con.execute("INSERT INTO keys(uid,days,key,cents,at,mode) VALUES(?,?,?,?,?,?)",
                    (uid, p["days"], key, p["cents"], int(time.time()), mode["label"]))
        con.commit()
        con.close()
        for a in admins():
            send(a, "📦 From stock: %s to <code>%d</code> (0 credits)"
                 % (money(p["cents"]), uid))
        return True, key_screen(uid, key, mode["label"], p["days"], balance(uid),
                                "K%04d" % (int(time.time()) % 10000), p["cents"]), key

    st, body = panel_mint(p["days"], "tg:%d:%s" % (uid, mode["key"]),
                          "tg-%d-%d" % (uid, int(time.time() * 1000)))
    if not (body.get("success") and body.get("key")):
        if charge:
            con = db()
            con.execute("UPDATE users SET balance=balance+? WHERE uid=?", (p["cents"], uid))
            con.commit()
            con.close()
        err = body.get("error") or body.get("message") or "unknown"
        show(uid, mid, "Mint failed, refunded.\n%s" % esc(err),
             [[{"text": "⬅ Menu", "callback_data": "home"}]])
        for a in admins():
            send(a, "Mint failed for <code>%d</code>: %s" % (uid, esc(str(err))))
        return

    key = body["key"].get("license_key") or body["key"].get("key")
    con = db()
    con.execute("INSERT INTO keys(uid,days,key,cents,at,mode) VALUES(?,?,?,?,?,?)",
                (uid, p["days"], key, p["cents"], int(time.time()), mode["label"]))
    con.commit()
    con.close()

    show(uid, mid,
         "<b>Key ready</b>\n\n<code>%s</code>\n\n%s · %d day(s)\n💳 Wallet <b>%s</b>"
         % (esc(key), mode["label"], p["days"], money(balance(uid))),
         [[{"text": "🔎 My Order", "callback_data": "orders"}],
          [{"text": "🏠 Menu", "callback_data": "home"}]])
    for a in admins():
        send(a, "Sold %s %s to <code>%d</code>"
             % (money(p["cents"]), mode["label"], uid))


def cb_topup(uid, chat_id, mid, cb):
    answer(cb)
    show(uid, mid, "<b>Top up</b>\n\nPick an amount or type any number (e.g. 13).", topup_kb())


def tick_once():
    """Silently retire QR screens whose window passed. No messages, no churn."""
    now = int(time.time())
    con = db()
    con.execute("UPDATE topups SET status='expired', updated=? "
                "WHERE status='wait' AND (deadline IS NOT NULL AND deadline<? "
                "OR deadline IS NULL AND created<?)",
                (now, now, now - TOPUP_TTL))
    con.execute("UPDATE buys SET status='expired' WHERE status='wait' "
                "AND deadline IS NOT NULL AND deadline<?", (now,))
    con.commit()
    con.close()


def ticker():
    n = 0
    while True:
        time.sleep(10)
        n += 1
        try:
            tick_once()
            if PAYWAY_ON:
                payway_poll()
                payway_poll_buys()
            binance_poll()
            if n % 3 == 0:
                usdt_poll()
        except Exception as e:
            print("[tick] %s" % e)


def qr_on():
    """QR on by default; /qr off hides it. The QR carries an exact dollar
    amount, which is the only way a payment matches without a human."""
    return (kv_get("cfg:qr") or "1").strip() != "0"


def pay_link_line():
    if not PAY_LINK:
        return ""
    return '\n\n💳 <a href="%s">Pay with ABA</a>' % PAY_LINK


def pay_label(amount, cur):
    """Riel gets a sign and thousands separators so 4102 can never read as $4102."""
    if (cur or "").upper() == "KHR":
        try:
            return "៛%s" % format(int(float(amount)), ",")
        except Exception:
            return "៛%s" % amount
    return "$%s" % amount


def qr_caption(uid, cents, amount, cur, code):
    """Pay this, get exactly that. Kept well under the 1024-char caption cap."""
    pay = pay_label(amount, cur)
    extra = ""
    try:
        diff = round(float(amount) - cents / 100.0, 2)
        if diff > 0:
            extra = "  <i>(+%s matching code)</i>" % money(int(round(diff * 100)))
    except Exception:
        pass

    return ("%s <b>Top up %s</b>\n\n"
            "<blockquote>• Pay     <code>%s</code>%s\n"
            "• Credit  <code>%s</code>\n"
            "• Ref     <code>%s</code></blockquote>\n\n"
            "%s\n%s"
            % (prem("topup"), money(cents), pay, extra, money(cents), code,
               tr(uid, "valid", TOPUP_TTL // 60), tr(uid, "auto")))

def binance_keys():
    k = kv_get("cfg:binance_key") or ""
    sec = kv_get("cfg:binance_secret") or ""
    return k, sec


def _sign(secret, qs):
    import hmac
    import hashlib
    return hmac.new(secret.encode(), qs.encode(), hashlib.sha256).hexdigest()


def binance_pay_find(order_id, amount):
    """Look the order up on Binance Pay. Returns (ok, why)."""
    key, sec = binance_keys()
    if not key or not sec:
        return False, "no_api_keys"
    try:
        ts = int(time.time() * 1000)
        qs = "timestamp=%d&limit=100" % ts
        sig = _sign(sec, qs)
        url = ("https://api.binance.com/sapi/v1/pay/transactions?%s&signature=%s" % (qs, sig))
        req = urllib.request.Request(url, headers={"X-MBX-APIKEY": key})
        with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
            data = json.loads(r.read().decode())
    except Exception as e:
        return False, "api_error: %s" % e

    rows = data.get("data") if isinstance(data, dict) else None
    if not rows:
        return False, "order_not_found"
    want = "%.2f" % float(amount)
    for t in rows:
        oid = str(t.get("orderId") or t.get("transactionId") or "")
        amt = t.get("amount") or t.get("transactionAmount") or 0
        if oid == str(order_id):
            try:
                paid = "%.2f" % float(amt)
            except Exception:
                paid = str(amt)
            if paid == want:
                return True, "verified"
            return False, "amount_mismatch: paid %s, expected %s" % (paid, want)
    return False, "order_not_found"


def bx_sign(secret, qs):
    import hmac
    import hashlib
    return hmac.new(secret.encode(), qs.encode(), hashlib.sha256).hexdigest()


def bx_call(method, path, params=None):
    """Signed Binance call. Keys come from .env or the admin command."""
    key = os.environ.get("BINANCE_API_KEY") or kv_get("cfg:binance_key") or ""
    sec = os.environ.get("BINANCE_SECRET_KEY") or kv_get("cfg:binance_secret") or ""
    if not key or not sec:
        return None, "no_keys"
    params = dict(params or {})
    params["timestamp"] = int(time.time() * 1000)
    params.setdefault("recvWindow", "10000")
    qs = urllib.parse.urlencode(params)
    qs += "&signature=" + bx_sign(sec, qs)
    url = "https://api.binance.com" + path + "?" + qs
    data = b"" if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"X-MBX-APIKEY": key})
    try:
        with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
            return json.loads(r.read().decode()), None
    except urllib.error.HTTPError as e:
        try:
            return None, e.read().decode()[:200]
        except Exception:
            return None, str(e)
    except Exception as e:
        return None, str(e)


def tx_seen(tx_id):
    con = db()
    r = con.execute("SELECT 1 FROM txids WHERE tx_id=?", (tx_id,)).fetchone()
    con.close()
    return bool(r)


def tx_mark(tx_id, source, amount):
    con = db()
    try:
        con.execute("INSERT INTO txids(tx_id,source,amount,at) VALUES(?,?,?,?)",
                    (tx_id, source, amount, int(time.time())))
        con.commit()
        ok = True
    except Exception:
        ok = False
    con.close()
    return ok


def match_pending(amount, currency, source):
    """Find the order this payment belongs to."""
    con = db()
    rows = con.execute("SELECT * FROM topups WHERE status IN ('wait','review') "
                       "AND pay_currency=? ORDER BY id ASC", (currency,)).fetchall()
    con.close()
    for r in rows:
        try:
            if abs(float(r["pay_amount"]) - float(amount)) < 0.0001:
                return r
        except Exception:
            continue
    return None


def settle(r, amount, tx_id, source, auto):
    ok = tx_mark(tx_id, source, str(amount))
    if not ok:
        print("[bx] duplicate tx %s" % tx_id)
        return
    con = db()
    cur = con.execute("UPDATE topups SET status=?, tx_ref=?, updated=? "
                      "WHERE id=? AND status IN ('wait','review')",
                      ("credited" if auto else "review", tx_id, int(time.time()), r["id"]))
    con.commit()
    done = cur.rowcount == 1
    con.close()
    if not done:
        return
    if auto:
        credit_balance(r["uid"], r["cents"], "%s %s" % (source, tx_id), r["qr_mid"], r["code"])
    else:
        for a in admins():
            send(a, "🔔 <b>%s payment</b>\n\nUser <code>%d</code>\nAmount <b>%s</b>\n"
                    "Ref <code>%s</code>\nTx <code>%s</code>"
                 % (source, r["uid"], amount, html.escape(r["code"]), html.escape(tx_id)),
                 [[{"text": "✅ Approve", "callback_data": "tua:%d" % r["id"], "style": "success"},
                   {"text": "✖ Reject", "callback_data": "tur:%d" % r["id"], "style": "danger"}]])
    print("[bx] %s %s -> %s" % (source, amount, r["code"]))


def binance_poll():
    """Every 10s: Binance Pay orders and USDT deposits."""
    # 1) Binance Pay
    data, err = bx_call("POST", "/sapi/v1/pay/transactions",
                        {"limit": 50, "startTime": int((time.time() - 86400) * 1000)})
    if data is not None:
        rows = data.get("data") if isinstance(data, dict) else data
        for t in (rows or []):
            try:
                if str(t.get("orderType", "")).lower() not in ("", "pay"):
                    continue
                tx = str(t.get("orderId") or t.get("transactionId") or "")
                amt = float(t.get("amount") or t.get("transactionAmount") or 0)
                st = str(t.get("status") or t.get("transactionStatus") or "")
                if not tx or amt <= 0:
                    continue
                if st and st.upper() not in ("SUCCESS", "COMPLETED", "PAID", "2"):
                    continue
                if tx_seen(tx):
                    continue
                r = match_pending(amt, "BINANCE", "BINANCE")
                if not r:
                    r = match_pending(amt, "USDT", "BINANCE")
                if r:
                    settle(r, amt, tx, "BINANCE", auto_ok("BINANCE"))
            except Exception as e:
                print("[bx] pay row: %s" % e)

    # 2) USDT deposits (BEP20 / TRC20 / whatever arrives)
    data, err = bx_call("GET", "/sapi/v1/capital/deposit/hisrec",
                        {"coin": "USDT", "limit": 50,
                         "startTime": int((time.time() - 86400) * 1000)})
    if data is not None:
        for d in (data if isinstance(data, list) else []):
            try:
                if str(d.get("status")) not in ("1", "6", "SUCCESS"):
                    continue
                tx = str(d.get("txId") or d.get("id") or "")
                amt = float(d.get("amount") or 0)
                if not tx or amt <= 0 or tx_seen(tx):
                    continue
                r = match_pending(amt, "USDT", "USDT")
                if r:
                    settle(r, amt, tx, "USDT", auto_ok("USDT"))
            except Exception as e:
                print("[bx] deposit row: %s" % e)


def start_topup_binance(uid, cents):
    bid = binance_id()
    if not bid:
        replace(uid, "🟡 Binance Pay is not configured yet.", kb_menu(uid))
        return
    amount = "%.2f" % (cents / 100.0)
    con = db()
    con.execute("UPDATE topups SET status='expired' WHERE uid=? AND status='wait'", (uid,))
    n = con.execute("SELECT COUNT(*) c FROM topups").fetchone()["c"] + 1
    code = "P%04d" % n
    con.execute("INSERT INTO topups(uid,cents,pay_khr,pay_amount,pay_currency,code,status,created,updated) "
                "VALUES(?,?,?,?,?,?,'review',?,?)",
                (uid, cents, 0, amount, "BINANCE", code, int(time.time()), int(time.time())))
    con.commit()
    tid = con.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    con.close()

    text = ("🛒 <b>Purchase Instructions</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "📅 Duration: <b>%s</b>\n"
            "💰 Amount: <b>%s USDT</b>\n"
            "💳 Method: <b>Binance Pay</b>\n\n"
            "1️⃣ Binance App → Pay → Send\n"
            "2️⃣ Binance ID: <code>%s</code>\n"
            "3️⃣ Amount: <b>%s USDT</b>\n\n"
            "✅ After paying, send the <b>Order ID</b> here.\n"
            "📱 Find it: Binance App → Pay → History → tap the payment → Order ID\n\n"
            "⚠️ Payment must be within the last 5 hours.\n"
            "Ref <code>%s</code>")
    plan_label = tr(uid, "choose_duration") if False else "%s" % money(cents)

    # find the plan label the buyer actually picked
    for mi in range(len(MODES)):
        for pi, pl in enumerate(plans_for(mi)):
            if pl["cents"] == cents:
                plan_label = pl["label"]
                break

    kb = [[{"text": "✅ I paid — send Order ID", "callback_data": "tup:%d" % tid,
            "style": "success"}],
          [{"text": "⬅ Back", "callback_data": "topup", "style": "danger"}]]
    body = text % (plan_label, amount, bid, amount, code)
    chat_id = uid
    if os.path.exists(BINANCE_QR):
        ui_clear(uid, keep=None)
        r = tg_photo(chat_id, BINANCE_QR, body, kb)
        if r.get("ok"):
            try:
                ui_save(uid, r["result"]["message_id"])
                con = db()
                con.execute("UPDATE topups SET qr_mid=? WHERE id=?",
                            (r["result"]["message_id"], tid))
                con.commit()
                con.close()
            except Exception:
                pass
            return
    replace_inline(uid, body, kb)


def await_binance_ref(uid, tid):
    con = db()
    r = con.execute("SELECT * FROM topups WHERE id=? AND uid=?", (tid, uid)).fetchone()
    con.close()
    if not r or r["status"] != "review":
        return False
    kv_set("refwait:%d" % uid, str(tid))
    send(uid, "📱 <b>Send the Order ID</b>\n\n"
              "Binance App → Pay → History → tap the payment → Order ID\n"
              "Paste it here.")
    return True


def valid_order_id(ref):
    """Binance Pay order ids are long digit strings. Anything else is a guess."""
    ref = (ref or "").strip()
    if not ref.isdigit():
        return False, "Digits only — copy it from Binance, no letters or spaces."
    if not (15 <= len(ref) <= 24):
        return False, "That length is not a Binance order id (15–24 digits)."
    con = db()
    dup = con.execute("SELECT code FROM topups WHERE tx_ref=? AND status!='expired'",
                      (ref,)).fetchone()
    con.close()
    if dup:
        return False, "That order id was already used."
    return True, ""


def take_binance_ref(uid, text):
    tid = kv_get("refwait:%d" % uid)
    if not tid:
        return False
    ok, why = valid_order_id(text)
    if not ok:
        bad = int(kv_get("refbad:%d" % uid, "0") or 0) + 1
        kv_set("refbad:%d" % uid, str(bad))
        if bad >= 3:
            kv_set("refwait:%d" % uid, "")
            kv_set("refbad:%d" % uid, "0")
            con = db()
            con.execute("UPDATE topups SET status='expired' WHERE id=?", (int(tid),))
            con.commit()
            con.close()
            send(uid, "❌ Too many invalid ids. Start the top-up again.")
            return True
        send(uid, "❌ <b>Not a valid Order ID</b> (%d/3)\n\n%s\n\n"
                  "Binance App → Pay → History → tap the payment → Order ID\n"
                  "It is a long number, e.g. <code>265312345678901234</code>"
             % (bad, html.escape(why)))
        return True
    ref = text.strip()
    kv_set("refbad:%d" % uid, "0")
    kv_set("refwait:%d" % uid, "")
    con = db()
    con.execute("UPDATE topups SET tx_ref=? WHERE id=?", (ref, int(tid)))
    con.commit()
    r = con.execute("SELECT * FROM topups WHERE id=?", (int(tid),)).fetchone()
    con.close()
    auto = False
    why = ""
    if binance_keys()[0]:
        auto, why = binance_pay_find(ref, r["pay_amount"])
        if auto:
            con = db()
            con.execute("UPDATE topups SET status='review' WHERE id=?", (int(tid),))
            con.commit()
            con.close()

    send(uid, "✅ Received. The admin verifies it now — the key arrives here.")
    head = "🟡 <b>Binance claim</b>"
    if auto:
        head += " · ✅ auto-verified"
    body = ("%s\n\n"
            "User     <code>%d</code>\n"
            "Amount   <b>%s USDT</b>\n"
            "Ref      <code>%s</code>\n"
            "Order ID <code>%s</code>\n\n"
            % (head, uid, r["pay_amount"], html.escape(r["code"]), html.escape(ref)))
    if auto:
        body += "API says this payment is valid."
    elif why and why != "no_api_keys":
        body += "Check it manually.\n<i>%s</i>" % html.escape(why)
    else:
        body += "Check it in Binance → Pay → History before approving."
    for a in admins():
        send(a, body,
             [[{"text": "✅ Approve", "callback_data": "tua:%d" % r["id"], "style": "success"},
               {"text": "✖ Reject", "callback_data": "tur:%d" % r["id"], "style": "danger"}]])
    return True


def start_topup_binance(uid, cents):
    bid = binance_id()
    if not bid:
        replace(uid, "🟡 Binance Pay is not configured yet.", kb_menu(uid))
        return
    amount = "%.2f" % (cents / 100.0)
    con = db()
    con.execute("UPDATE topups SET status='expired' WHERE uid=? AND status='wait'", (uid,))
    n = con.execute("SELECT COUNT(*) c FROM topups").fetchone()["c"] + 1
    code = "P%04d" % n
    con.execute("INSERT INTO topups(uid,cents,pay_khr,pay_amount,pay_currency,code,status,created,updated) "
                "VALUES(?,?,?,?,?,?,'review',?,?)",
                (uid, cents, 0, amount, "BINANCE", code, int(time.time()), int(time.time())))
    con.commit()
    tid = con.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    con.close()

    text = ("🛒 <b>Purchase Instructions</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "📅 Duration: <b>%s</b>\n"
            "💰 Amount: <b>%s USDT</b>\n"
            "💳 Method: <b>Binance Pay</b>\n\n"
            "1️⃣ Binance App → Pay → Send\n"
            "2️⃣ Binance ID: <code>%s</code>\n"
            "3️⃣ Amount: <b>%s USDT</b>\n\n"
            "✅ After paying, send the <b>Order ID</b> here.\n"
            "📱 Find it: Binance App → Pay → History → tap the payment → Order ID\n\n"
            "⚠️ Payment must be within the last 5 hours.\n"
            "Ref <code>%s</code>")
    plan_label = tr(uid, "choose_duration") if False else "%s" % money(cents)

    # find the plan label the buyer actually picked
    for mi in range(len(MODES)):
        for pi, pl in enumerate(plans_for(mi)):
            if pl["cents"] == cents:
                plan_label = pl["label"]
                break

    kb = [[{"text": "✅ I paid — send Order ID", "callback_data": "tup:%d" % tid,
            "style": "success"}],
          [{"text": "⬅ Back", "callback_data": "topup", "style": "danger"}]]
    body = text % (plan_label, amount, bid, amount, code)
    chat_id = uid
    if os.path.exists(BINANCE_QR):
        ui_clear(uid, keep=None)
        r = tg_photo(chat_id, BINANCE_QR, body, kb)
        if r.get("ok"):
            try:
                ui_save(uid, r["result"]["message_id"])
                con = db()
                con.execute("UPDATE topups SET qr_mid=? WHERE id=?",
                            (r["result"]["message_id"], tid))
                con.commit()
                con.close()
            except Exception:
                pass
            return
    replace_inline(uid, body, kb)


def await_binance_ref(uid, tid):
    con = db()
    r = con.execute("SELECT * FROM topups WHERE id=? AND uid=?", (tid, uid)).fetchone()
    con.close()
    if not r or r["status"] != "review":
        return False
    kv_set("refwait:%d" % uid, str(tid))
    send(uid, "📱 <b>Send the Order ID</b>\n\n"
              "Binance App → Pay → History → tap the payment → Order ID\n"
              "Paste it here.")
    return True




def claim_binance(uid, tid):
    """Buyer says paid — hand it to the admins with buttons."""
    con = db()
    r = con.execute("SELECT * FROM topups WHERE id=? AND uid=?", (tid, uid)).fetchone()
    con.close()
    if not r or r["status"] != "review":
        return False, "not pending"
    for a in admins():
        send(a, "🟡 <b>Binance claim</b>\n\n"
                "User   <code>%d</code>\nAmount <b>%s</b>\nRef    <code>%s</code>"
                % (uid, r["pay_amount"], r["code"]),
             [[{"text": "✅ Approve", "callback_data": "tua:%d" % r["id"], "style": "success"},
               {"text": "✖ Reject", "callback_data": "tur:%d" % r["id"], "style": "danger"}]])
    return True, "sent"


def decide_binance(tid, approve):
    con = db()
    r = con.execute("SELECT * FROM topups WHERE id=?", (tid,)).fetchone()
    con.close()
    if not r or r["status"] != "review":
        return None
    if not approve:
        con = db()
        con.execute("UPDATE topups SET status='expired' WHERE id=?", (tid,))
        con.commit()
        con.close()
        send(r["uid"], "❌ Payment for <code>%s</code> was not confirmed." % html.escape(r["code"]))
        return r
    con = db()
    cur = con.execute("UPDATE topups SET status='credited' WHERE id=? AND status='review'", (tid,))
    con.commit()
    ok = cur.rowcount == 1
    con.close()
    if ok:
        credit_balance(r["uid"], r["cents"], "binance %s" % r["code"], r["qr_mid"], r["code"])
    return r


def start_topup_usdt(uid, cents):
    addr = usdt_addr()
    if not addr:
        replace(uid, "🪙 USDT is not configured yet.", kb_menu(uid))
        return
    amount = "%.2f" % (cents / 100.0)
    con = db()
    con.execute("UPDATE topups SET status='expired' WHERE uid=? AND status='wait'", (uid,))
    n = con.execute("SELECT COUNT(*) c FROM topups").fetchone()["c"] + 1
    code = "U%04d" % n
    con.execute("INSERT INTO topups(uid,cents,pay_khr,pay_amount,pay_currency,code,status,created,updated) "
                "VALUES(?,?,?,?,?,?,'wait',?,?)",
                (uid, cents, 0, amount, "USDT", code, int(time.time()), int(time.time())))
    con.commit()
    con.close()

    text = ("🪙 <b>Top up %s</b>\n\n"
            "Send <b>%s USDT</b> (BEP20 / BSC)\n"
            "To  <code>%s</code>\n"
            "Ref <code>%s</code>\n\n"
            "Network must be <b>BEP20 (BSC)</b> — other networks are lost.\n"
            "Credited automatically in ~30 seconds."
            % (money(cents), amount, addr, code))
    replace(uid, text, kb_topup(uid))


PAYWAY_BASE = "https://link.payway.com.kh"
PAYWAY_LINK = "ABAPAYMO591350G"
PAYWAY_ON = True


def pw_device():
    """Stable device id PayWay sees; random once, kept in the DB."""
    dev = (kv_get("cfg:pw_device", "") or "").strip()
    if len(dev) == 10:
        return dev
    import secrets as _s
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    dev = "".join(_s.choice(alphabet) for _ in range(10))
    kv_set("cfg:pw_device", dev)
    return dev


def _pw_hash(*parts):
    import hashlib
    return hashlib.sha512("".join(str(x) for x in parts).encode()).hexdigest()


def _pw_json(path, body):
    import urllib.request
    import ssl
    req = urllib.request.Request(
        PAYWAY_BASE + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "language": "en", "Origin": PAYWAY_BASE,
                 "Referer": PAYWAY_BASE + "/" + PAYWAY_LINK,
                 "User-Agent": "Mozilla/5.0"},
        method="POST")
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=25, context=ctx) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def payway_create(amount, code):
    """Real PayWay QR for this amount: same merchant, same Telegram feed."""
    import re as _re
    import urllib.request
    import ssl
    req = urllib.request.Request(PAYWAY_BASE + "/" + PAYWAY_LINK,
                                 headers={"User-Agent": "Mozilla/5.0"})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=25, context=ctx) as r:
        html = r.read().decode("utf-8", "replace")
    m1 = _re.search(r'aba_data\s*=\s*"([^"]+)"', html)
    m2 = _re.search(r'request_time\s*:\s*"([0-9]{14})"', html) or \
        _re.search(r'request_time\s*=\s*"([0-9]{14})"', html)
    if not (m1 and m2):
        raise RuntimeError("payway page: unable to read session")
    aba_data = m1.group(1)
    for esc, ch in (("\\u002F", "/"), ("\\u002B", "+"), ("\\u003D", "=")):
        aba_data = aba_data.replace(esc, ch)
    req_time = m2.group(1)

    add = json.dumps({"amount": amount}, separators=(",", ":"))
    body = {"additional_fields": add, "request_time": req_time,
            "aba_data": aba_data, "hash": _pw_hash(req_time, aba_data, add)}
    res = _pw_json("/api/pw-app/v1/payment/gateway/list-payment-options", body)
    qr = res.get("qr_string")
    if not qr:
        raise RuntimeError("payway: no qr_string (%s)" % str(res.get("status"))[:80])
    payload = {"code": code, "client_id": res.get("client_id"),
               "qr": qr, "amount": amount,
               "expire": int(res.get("expire_in") or 0),
               "at": int(time.time())}
    kv_set("pw:%s" % code, json.dumps(payload))
    return payload


def payway_paid(client_id):
    """True once the link stops asking for a QR."""
    now = time.strftime("%Y%m%d%H%M%S")
    dev = pw_device()
    body = {"device_id": dev, "request_time": now, "client_id": client_id,
            "hash": _pw_hash(client_id, dev, now)}
    try:
        res = _pw_json("/api/pw-app/v1/payment-link/check-payment-status", body)
    except Exception as e:
        print("[pw] poll %s" % e)
        return None
    data = res.get("data") or {}
    action = (data.get("action") or "").lower()
    return {"action": action, "code": (res.get("status") or {}).get("code"),
            "raw": json.dumps(res)[:200]}


def payway_poll():
    con = db()
    rows = con.execute("SELECT code FROM topups WHERE status='wait'").fetchall()
    con.close()
    for r in rows:
        code = r["code"]
        blob = kv_get("pw:%s" % code)
        if not blob:
            continue
        try:
            info = json.loads(blob)
        except Exception:
            continue
        cid = info.get("client_id")
        if not cid:
            continue
        st = payway_paid(cid)
        if st is None:
            continue
        act = st["action"]
        # normal intermediate states -- stay quiet, the customer is mid-flow
        if act in ("request_qr", "", "wait_for_pay", "wait_for_payment",
                   "scanned", "scan", "pending", "processing", "in_progress"):
            continue
        if act in ("success", "paid", "completed", "payment_success",
                   "transaction_completed", "approved", "settled"):
            con = db()
            cur = con.execute("UPDATE topups SET status='paid' WHERE code=? AND status='wait'",
                              (code,))
            con.commit()
            ok = cur.rowcount == 1
            con.close()
            if ok:
                row = con if False else None
                con = db()
                t = con.execute("SELECT * FROM topups WHERE code=?", (code,)).fetchone()
                con.close()
                credit_balance(t["uid"], t["cents"], "payway %s" % code,
                               t["qr_mid"], code)
                print("[pw] credited %s (%s)" % (code, act))
        else:
            # one line per (code, action), never once per tick
            print("[pw] %s action=%s" % (code, act))
            seen = "pw_seen:%s:%s" % (code, act)
            if kv_get(seen):
                continue
            kv_set(seen, "1")
            for a in admins():
                send(a, "💳 PayWay <code>%s</code>: %s" % (code, esc(act)))


def payway_poll_buys():
    """A paid purchase mints its key; a scan alone never does."""
    con = db()
    rows = con.execute("SELECT * FROM buys WHERE status='wait'").fetchall()
    con.close()
    for r in rows:
        code = r["code"]
        blob = kv_get("pw:%s" % code)
        if not blob:
            continue
        try:
            cid = json.loads(blob).get("client_id")
        except Exception:
            continue
        if not cid:
            continue
        st = payway_paid(cid)
        if st is None:
            continue
        act = st["action"]
        if act in ("request_qr", "", "wait_for_pay", "wait_for_payment",
                   "scanned", "scan", "pending", "processing", "in_progress"):
            continue
        if act not in ("success", "paid", "completed", "payment_success",
                       "transaction_completed", "approved", "settled"):
            seen = "pw_seen:%s:%s" % (code, act)
            if not kv_get(seen):
                kv_set(seen, "1")
                for a in admins():
                    send(a, "💳 PayWay buy <code>%s</code>: %s" % (code, esc(act)))
            continue
        con = db()
        cur = con.execute("UPDATE buys SET status='paid' WHERE id=? AND status='wait'",
                          (r["id"],))
        con.commit()
        claimed = cur.rowcount == 1
        con.close()
        if not claimed:
            continue
        ok, msg = deliver_buy(r)
        print("[pw] buy %s delivered=%s %s" % (code, ok, msg))


# ========================= PANEL 2 (panelkey.shop) =========================
PK_BASE = "https://reseller.panelkey.shop"
# credentials are NOT in this file -- the repo is public. Set them once from
# Telegram with /pklogin <user> <pass>; they land in the DB.
PK_USER = ""
PK_PASS = ""
PK_MARKUP = 2.0              # sell at twice the panel cost


def pk_call(method, path, body=None, token=None):
    import urllib.request
    import urllib.error
    import ssl
    data = json.dumps(body).encode() if body is not None else None
    h = {"Accept": "application/json", "User-Agent": "angkor-shop/1.0",
         "Origin": PK_BASE, "Referer": PK_BASE + "/"}
    if data:
        h["Content-Type"] = "application/json"
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(PK_BASE + path, data=data, headers=h, method=method)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=12, context=ctx) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace") or "{}")
        except Exception:
            return e.code, {}


def pk_token(force=False):
    """JWT lives ~15 minutes; cache it and refresh on 401."""
    if not force:
        blob = kv_get("pk:tok")
        if blob:
            try:
                t = json.loads(blob)
                if t.get("exp", 0) > time.time() + 60:
                    return t["token"]
            except Exception:
                pass
    user = (os.environ.get("PK_USER") or kv_get("cfg:pkuser", "")
            or PK_USER).strip()
    pwd = (os.environ.get("PK_PASS") or kv_get("cfg:pkpass", "")
           or PK_PASS).strip()
    if not (user and pwd):
        raise RuntimeError("panel2 login not configured -- send /pklogin user pass")
    st, res = pk_call("POST", "/api/v1/auth/login",
                      {"username": user, "password": pwd})
    tok = res.get("access_token")
    if not tok:
        raise RuntimeError("panel2 login failed: %s" % str(res)[:120])
    kv_set("pk:tok", json.dumps({"token": tok, "exp": time.time() + 600}))
    return tok


def pk_games(force=False):
    if not force:
        blob = kv_get("pk:games")
        if blob:
            try:
                g = json.loads(blob)
                if g.get("at", 0) > time.time() - 300:
                    return g["items"]
            except Exception:
                pass
    st, res = pk_call("GET", "/api/v1/games", token=pk_token())
    items = [g for g in (res.get("items") or []) if g.get("status") == "active"]
    kv_set("pk:games", json.dumps({"at": time.time(), "items": items}))
    return items


def pk_buy(game_id, days, unit, qty=1):
    body = {"game_id": game_id, "duration_days": days,
            "duration_unit": unit, "quantity": qty}
    st, res = pk_call("POST", "/api/v1/keys/purchase", body, token=pk_token())
    if st == 401:
        st, res = pk_call("POST", "/api/v1/keys/purchase", body, token=pk_token(True))
    return st, res


def pk_balance():
    st, res = pk_call("GET", "/api/v1/wallet", token=pk_token())
    return res.get("balance") if st == 200 else None


PRICE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prices.json")
_PRICES = {"mtime": 0, "data": {}}


def price_table():
    try:
        mt = os.path.getmtime(PRICE_FILE)
    except OSError:
        return {}
    if mt != _PRICES["mtime"]:
        try:
            with open(PRICE_FILE, encoding="utf-8") as f:
                _PRICES["data"] = json.load(f)
            _PRICES["mtime"] = mt
        except Exception as e:
            print("[price] %s" % e)
    return _PRICES["data"]


def pk_dkey(pkg):
    days = int(pkg.get("duration_days") or 0)
    unit = (pkg.get("duration_unit") or "day").lower()
    if unit.startswith("hour"):
        return "%dh" % days
    if unit.startswith("year"):
        return "%dy" % days
    if unit.startswith("month"):
        return "%dmo" % days
    return "%dd" % days


def pk_price(cost):
    """Panel cost -> what the shop charges."""
    try:
        cents = int(round(float(cost) * PK_MARKUP * 100))
    except Exception:
        return 100
    return max(cents, 100)


def pk_sell_price(pkg, game_id=None):
    if game_id is not None:
        row = (price_table().get(str(game_id)) or {}).get("price") or {}
        hit = row.get(pk_dkey(pkg))
        if isinstance(hit, int) and hit > 0:
            return hit
    return pk_price(pkg.get("price") or 0)


def pk_ready():
    return bool((os.environ.get("PK_USER") or kv_get("cfg:pkuser", "") or "").strip()
                and (os.environ.get("PK_PASS") or kv_get("cfg:pkpass", "") or "").strip())


def cat_text():
    if not pk_ready():
        return ("🌐 <b>Catalog</b>\n\n"
                "Panel 2 is not connected.\n"
                "Send <code>/pklogin Angkor Angkor25346</code> as admin.")
    try:
        games = pk_games()
    except Exception as e:
        return "🌐 <b>Catalog</b>\n\npanel error: <code>%s</code>" % esc(str(e)[:120])
    if not games:
        return "🌐 <b>Catalog</b>\n\nempty or panel unreachable."
    out = ["🌐 <b>Catalog</b>", ""]
    shown = 0
    for g in games:
        if not (g.get("packages") or []):
            continue
        out.append("%d. %s" % (shown + 1, esc(g["name"])))
        shown += 1
    out.append("")
    out.append("%d products. Tap one for prices." % shown)
    return "\n".join(out)


def cat_kb():
    games = pk_games()
    rows = []
    for g in games:
        if not (g.get("packages") or []):
            continue
        rows.append([{"text": "%s %s" % (gicon(g), g["name"][:29]),
                      "callback_data": "cat:g:%d" % g["id"], "style": "primary"}])
    rows.append([{"text": "🏠 Menu", "callback_data": "home", "style": "danger"}])
    return rows


def cb_cat(uid, cid, mid, cb, gid):
    games = pk_games()
    g = next((x for x in games if int(x["id"]) == int(gid)), None)
    if not g:
        answer(cb, "gone")
        return
    rows = []
    for i, pkg in enumerate(g.get("packages") or []):
        if pkg.get("stock") == 0:
            continue
        rows.append([{"text": "%s · %s" % (pkg["name"], money(pk_sell_price(pkg, g["id"]))),
                      "callback_data": "cat:b:%d:%d" % (g["id"], i), "style": "success"}])
    rows.append([{"text": "⬅ Back", "callback_data": "cat:home", "style": "danger"}])
    answer(cb)
    show(uid, mid, "🎮 <b>%s</b>\n\nWallet <b>%s</b>\n\nPick a duration."
         % (esc(g["name"]), money(balance(uid))), rows)


def cb_cat_buy(uid, cid, mid, cb, gid, idx):
    games = pk_games()
    g = next((x for x in games if int(x["id"]) == int(gid)), None)
    if not g:
        answer(cb, "gone")
        return
    pkgs = g.get("packages") or []
    if not (0 <= idx < len(pkgs)):
        answer(cb, "bad")
        return
    pkg = pkgs[idx]
    cents = pk_sell_price(pkg, g["id"])
    answer(cb, "charging…")

    con = db()
    try:
        cur = con.execute("UPDATE users SET balance=balance-? WHERE uid=? AND balance>=?",
                          (cents, uid, cents))
        con.commit()
        paid = cur.rowcount == 1
    except Exception:
        con.rollback()
        paid = False
    finally:
        con.close()

    if not paid:
        show(uid, mid, "Not enough balance.\n\nWallet <b>%s</b> · price <b>%s</b>\n\n"
                       "Top up first." % (money(balance(uid)), money(cents)),
             [[{"text": "🔝 Top Up", "callback_data": "topup", "style": "success"}],
              [{"text": "⬅ Back", "callback_data": "cat:home", "style": "danger"}]])
        return

    st, res = pk_buy(g["id"], pkg["duration_days"], pkg.get("duration_unit") or "day")
    key = None
    if st in (200, 201):
        for path_ in (("key",), ("license_key",), ("data", "key"), ("item", "key")):
            node = res
            ok = True
            for k in path_:
                if isinstance(node, dict) and k in node:
                    node = node[k]
                else:
                    ok = False
                    break
            if ok and isinstance(node, str):
                key = node
                break
        if not key:
            for k in ("keys", "items"):
                arr = res.get(k)
                if isinstance(arr, list) and arr:
                    first = arr[0]
                    key = (first.get("license_key") or first.get("key")
                           if isinstance(first, dict) else str(first))
                    if key:
                        break

    if not key:
        con = db()
        con.execute("UPDATE users SET balance=balance+? WHERE uid=?", (cents, uid))
        con.commit()
        con.close()
        err = res.get("error") or res
        show(uid, mid, "Mint failed, refunded.\n<code>%s</code>" % esc(str(err)[:160]),
             [[{"text": "⬅ Back", "callback_data": "cat:home", "style": "danger"}]])
        for a in admins():
            send(a, "⚠️ panel2 mint failed %s: %s"
                 % (esc(g["name"]), esc(str(err)[:160])))
        return

    con = db()
    con.execute("INSERT INTO keys(uid,days,key,cents,at,mode) VALUES(?,?,?,?,?,?)",
                (uid, int(pkg["duration_days"]), key, cents, int(time.time()), g["name"]))
    con.commit()
    con.close()
    show(uid, mid,
         "✅ <b>%s</b> · %s\n\n<code>%s</code>\n\nCopy it. It is yours."
         % (esc(g["name"]), esc(pkg["name"]), esc(key)),
         [[{"text": "🔑 My orders", "callback_data": "orders", "style": "primary"}],
          [{"text": "🏠 Menu", "callback_data": "home", "style": "success"}]])
    for a in admins():
        send(a, "🌐 Sold %s %s → <code>%d</code> (%s)"
             % (esc(g["name"]), esc(pkg["name"]), uid, money(cents)))


# ================== PANEL 3 (strangercheat.shop) ==================
SC_BASE = "https://strangercheat.shop"
SC_USER = ""          # set from Telegram: /sclogin <user> <pass>
SC_PASS = ""
SC_HOURS = {"1d": 24, "3d": 72, "7d": 168, "15d": 360, "30d": 720}
_SC = {"op": None, "at": 0}
_SC_LOCK = threading.Lock()


def sc_creds():
    u = (os.environ.get("SC_USER") or kv_get("cfg:scuser", "") or SC_USER).strip()
    pwd = (os.environ.get("SC_PASS") or kv_get("cfg:scpass", "") or SC_PASS).strip()
    return u, pwd


def sc_login(force=False):
    """Cookie session with the CI4 CSRF handshake."""
    import http.cookiejar
    import urllib.parse
    if not force and _SC["op"] and time.time() - _SC["at"] < 900:
        return _SC["op"]
    user, pwd = sc_creds()
    if not (user and pwd):
        raise RuntimeError("panel3 login not configured -- /sclogin user pass")
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    op.addheaders = [("User-Agent", "Mozilla/5.0")]
    html = op.open(SC_BASE + "/", timeout=20).read().decode("utf-8", "replace")
    m = re.search(r'name="csrf-token"\s+content="([^"]+)"', html)
    if not m:
        raise RuntimeError("panel3: no csrf token")
    body = urllib.parse.urlencode({"csrf_test_name": m.group(1),
                                   "username": user, "password": pwd,
                                   "ip": ""}).encode()
    op.open(urllib.request.Request(SC_BASE + "/", data=body, method="POST",
                                   headers={"Content-Type": "application/x-www-form-urlencoded",
                                            "Referer": SC_BASE + "/"}), timeout=20).read()
    _SC["op"], _SC["at"] = op, time.time()
    return op


def sc_fetch(path):
    op = sc_login()
    return op.open(SC_BASE + path, timeout=20).read().decode("utf-8", "replace")


def sc_balance():
    html = sc_fetch("/dashboard")
    m = re.search(r"Balance\s*<b>([^<]+)</b>", html)
    return m.group(1).strip() if m else None


def sc_keys(page_len=1):
    """Newest keys from the DataTables JSON endpoint (client-side render)."""
    import urllib.parse
    op = sc_login()
    names = ["id", "game", "user_key", "devices", "duration", "expired",
             "health_score"]
    params = [("draw", "1"), ("start", "0"), ("length", str(page_len)),
              ("order[0][column]", "0"), ("order[0][dir]", "desc"),
              ("search[value]", "")]
    for i, nm in enumerate(names):
        params += [("columns[%d][data]" % i, nm),
                   ("columns[%d][name]" % i, nm),
                   ("columns[%d][searchable]" % i, "true"),
                   ("columns[%d][orderable]" % i, "true"),
                   ("columns[%d][search][value]" % i, ""),
                   ("columns[%d][search][regex]" % i, "false")]
    url = SC_BASE + "/keys/api?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "X-Requested-With": "XMLHttpRequest", "Accept": "application/json",
        "Referer": SC_BASE + "/keys"})
    with op.open(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def sc_generate(hours, devices=1, game="FREEFIRE"):
    """Generate one key and return it. Spends real money on the panel."""
    import urllib.parse
    before = sc_keys(1)
    top_before = str(((before.get("data") or [{}])[0] or {}).get("id") or "0")

    op = sc_login()
    page = op.open(SC_BASE + "/keys/generate", timeout=20).read().decode("utf-8", "replace")
    m = re.search(r'name="csrf-token"\s+content="([^"]+)"', page)
    if not m:
        raise RuntimeError("panel3: no csrf on generate page")
    fields = {"csrf_test_name": m.group(1), "game": game,
              "duration": str(hours), "max_devices": str(devices),
              "loopcount": "1"}
    custom = (os.environ.get("SC_CUSTOM") or kv_get("cfg:sccustom", "") or "").strip()
    if custom:
        # a bare prefix collides on the second mint -- always add a unique tail
        import secrets as _sec
        alpha = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        tail = "".join(_sec.choice(alpha) for _ in range(4))
        custom = (custom[:11] + "-" + tail)[:16]
    if 4 <= len(custom) <= 16:
        # the site's own toggle: check present (empty), cuslicense = key,
        # custominput = the literal word "custom"
        fields.update({"check": "", "cuslicense": custom,
                       "custominput": "custom"})
    form = urllib.parse.urlencode(fields).encode()
    raw = op.open(urllib.request.Request(
        SC_BASE + "/keys/generate", data=form, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Referer": SC_BASE + "/keys/generate"}), timeout=30).read().decode("utf-8", "replace")

    for attempt in range(3):
        time.sleep(1.5)
        try:
            after = sc_keys(3)
        except Exception:
            continue
        rows = after.get("data") or []
        fresh = [r for r in rows if str(r.get("id")) != top_before]
        if fresh:
            row = fresh[0]
            return row.get("user_key"), row
    return None, raw


def start_topup(uid, cents):
    last = kv_get("last_topup:%d" % uid)
    if last and time.time() - float(last) < 3:
        return
    kv_set("last_topup:%d" % uid, str(time.time()))
    # choosing a new amount makes the previous QR void
    con = db()
    con.execute("UPDATE topups SET status='expired', updated=? "
                "WHERE uid=? AND status='wait'", (int(time.time()), uid))
    con.commit()
    con.close()

    con = db()
    try:
        n = con.execute("SELECT COUNT(*) c FROM topups").fetchone()["c"] + 1
        code = "T%04d" % n
        amount, cur = free_amount(cents, code)
        con.execute("INSERT INTO topups(uid,cents,pay_khr,pay_amount,pay_currency,code,status,created,updated) "
                    "VALUES(?,?,?,?,?,?,'wait',?,?)",
                    (uid, cents, int(float(amount)) if cur == "KHR" else 0, amount, cur, code,
                     int(time.time()), int(time.time())))
        con.commit()
    except Exception as e:
        print("[topup] %s" % e)
        con.rollback()
        con.close()
        push(uid, "Try again.", kb_topup(uid))
        return
    finally:
        try:
            con.close()
        except Exception:
            pass

    expiry = time.strftime("%H:%M", time.localtime(time.time() + TOPUP_TTL))
    mins = TOPUP_TTL // 60
    deadline = int(time.time()) + TOPUP_TTL
    text = qr_caption(uid, cents, amount, cur, code)

    png = None
    if PAYWAY_ON:
        try:
            pw = payway_create(amount, code)
            png = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "qr_%s.png" % code)
            import khqr as _k
            _k.render(pw["qr"], png, box=9, border=3)
            print("[pw] qr %s %s" % (code, amount))
        except Exception as e:
            print("[pw] create failed: %s" % e)
            png = None

    if not png and STATIC_KHQR and qr_on():
        png = make_qr(code, amount, cur)

    if png:
        r = replace(uid, text, kb_topup(uid), media=png)
        try:
            os.remove(png)
        except Exception:
            pass
        if r.get("ok"):
            try:
                res = r["result"]
                fid = res["photo"][-1]["file_id"]
                mid = res["message_id"]
                con = db()
                con.execute("UPDATE topups SET qr_mid=?, qr_fid=?, deadline=?, next_tick=? "
                            "WHERE code=?",
                            (mid, fid, deadline, int(time.time()) + 30, code))
                con.commit()
                con.close()
            except Exception as e:
                print("[qr] register: %s" % e)
        return

    # QR switched off: the text screen is the whole answer, not a failure
    if not qr_on():
        replace(uid, text, kb_topup(uid))
        return
    replace(uid, text + "\n\nQR failed to render. Send the amount again "
                         "or use /start.", kb_topup(uid))


def cb_tu(uid, chat_id, mid, idx, cb):
    if not (0 <= idx < len(TOPUPS)):
        answer(cb, "bad amount")
        return
    answer(cb)
    start_topup(uid, TOPUPS[idx])


def make_qr(code, amount, currency):
    # tag 53 = 116 always. A 410 (riel) QR is what produced "$4,102" on scan.
    currency = "USD"
    if isinstance(amount, str) and "." not in amount:
        amount = "%.2f" % float(amount)
    try:
        import khqr as khqr_mod
    except Exception as e:
        print("[qr] module: %s" % e)
        return None
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qr_%s.png" % code)
    try:
        payload = khqr_mod.make(STATIC_KHQR.strip(), amount, currency)
        if not khqr_mod.check(payload):
            print("[qr] checksum failed")
            return None
        khqr_mod.render(payload, path, box=9, border=3)
        return path
    except Exception as e:
        print("[qr] %s" % e)
        return None


def cb_bal(uid, chat_id, mid, cb):
    con = db()
    r = user(con, uid)
    spent = con.execute("SELECT COALESCE(SUM(cents),0) s FROM keys WHERE uid=?",
                        (uid,)).fetchone()["s"]
    con.close()
    answer(cb)
    show(uid, mid,
         "%s <b>Wallet</b>\n\n"
         "<blockquote>%s Balance  <code>%s</code>\n"
         "%s Spent    <code>%s</code></blockquote>"
         % (prem("wallet"), prem("wallet"), money(r["balance"]),
            prem("money"), money(spent)),
         [[{"text": "Top Up", "callback_data": "topup", "style": "success"}],
          [{"text": "Menu", "callback_data": "home", "style": "danger"}]])

def cb_orders(uid, chat_id, mid, cb):
    con = db()
    rows = con.execute("SELECT days,key,mode FROM keys WHERE uid=? ORDER BY id DESC LIMIT 15",
                       (uid,)).fetchall()
    con.close()
    answer(cb)
    if not rows:
        show(uid, mid, "No orders yet.",
             [[{"text": "🛒 Buy Now", "callback_data": "buy"}],
              [{"text": "🏠 Menu", "callback_data": "home"}]])
        return
    out = ["<b>My orders</b>", ""]
    for r in rows:
        out.append("<code>%s</code>  %dd  %s" % (esc(r["key"]), r["days"], esc(r["mode"] or "")))
    show(uid, mid, "\n".join(out), [[{"text": "🏠 Menu", "callback_data": "home"}]])


# ============================== HANDLERS ==============================

def h_start(msg):
    uid = msg["from"]["id"]
    con = db()
    user(con, uid, msg["from"].get("username"), msg["from"].get("first_name"))
    con.close()
    set_state(uid, "menu")
    show_banner_reply(uid, home_text(uid), kb_menu(uid))
    set_commands()


def menu_action(msg, label):
    """A press on the persistent keyboard."""
    uid = msg["from"]["id"]
    handle_reply(uid, label)


def h_help(msg):
    uid = msg["from"]["id"]
    send(msg["chat"]["id"],
         "<b>%s</b>\n\n1. Top up your wallet\n2. Buy a key\n3. Copy it into the app\n\n"
         "/start  menu\n/mykeys  your keys\n/help   this text"
         % esc(BOT_NAME))


def h_mykeys(msg):
    uid = msg["from"]["id"]
    con = db()
    rows = con.execute("SELECT days,key FROM keys WHERE uid=? ORDER BY id DESC LIMIT 20",
                       (uid,)).fetchall()
    con.close()
    if not rows:
        send(msg["chat"]["id"], "No keys yet.")
        return
    send(msg["chat"]["id"], "\n".join(["<b>Your keys</b>", ""] +
                                      ["<code>%s</code>  %dd" % (esc(r["key"]), r["days"])
                                       for r in rows]))


def h_stock(msg):
    if msg["from"]["id"] not in admins():
        return
    me = panel_me()
    con = db()
    n = con.execute("SELECT COUNT(*) c FROM topups WHERE status='wait'").fetchone()["c"]
    nk = con.execute("SELECT COUNT(*) c FROM keys").fetchone()["c"]
    con.close()
    if me.get("success"):
        send(msg["chat"]["id"],
             "<b>Panel</b>\ncredits <b>%s</b>\nkeys sold %d\nwaiting topups %d"
             % (esc(me.get("tokens")), nk, n))
    else:
        send(msg["chat"]["id"], "panel error: " + esc(me.get("error")))


def h_give(msg, args):
    if msg["from"]["id"] not in admins():
        return
    try:
        uid = int(args[0])
        cents = int(round(float(args[1]) * 100))
    except Exception:
        send(msg["chat"]["id"], "usage: /give <uid> <usd>")
        return
    con = db()
    user(con, uid)
    con.execute("UPDATE users SET balance=balance+? WHERE uid=?", (cents, uid))
    con.commit()
    con.close()
    send(msg["chat"]["id"], "gave %s to %d" % (money(cents), uid))
    send(uid, "Admin added %s to your wallet. New balance %s"
         % (money(cents), money(balance(uid))))


def pay_chat_ids():
    """Groups allowed to report payments. Bound from inside the group with
    /paygroup, so no env var and no redeploy is needed."""
    raw = (kv_get("cfg:paychats", "") or "").strip()
    ids = set(PAY_CHAT_IDS)
    for part in re.split(r"[,\s]+", raw):
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            continue
    return ids


_RATE = {}
RATE_MAX = 2          # requests
RATE_WINDOW = 1.0     # per second


def rate_ok(uid, bucket="m", limit=RATE_MAX, window=RATE_WINDOW):
    """2 requests/second per user per bucket. Admins are exempt."""
    try:
        if int(uid) in admins():
            return True
    except Exception:
        pass
    key = (int(uid), bucket)
    now = time.time()
    hits = [t for t in _RATE.get(key, []) if now - t < window]
    if len(hits) >= limit:
        _RATE[key] = hits
        return False
    hits.append(now)
    _RATE[key] = hits
    if len(_RATE) > 5000:                     # keep the dict from growing
        for k in [k for k, v in _RATE.items() if now - max(v) > 60]:
            _RATE.pop(k, None)
    return True


def handle_update(u):
    try:
        # ---- payment notification groups / channels (ABA, PayWay, PPay) ----
        for kind in ("message", "channel_post"):
            if kind in u:
                g = u[kind]
                ctype = (g.get("chat") or {}).get("type", "private")
                if ctype in ("group", "supergroup", "channel"):
                    txt = g.get("text") or g.get("caption") or ""
                    cur, amt = norm_amount(txt)
                    cid = g["chat"]["id"]
                    mid = g.get("message_id")
                    src = g.get("sender_chat", {}).get("title") or g["chat"].get("title", "")

                    bound = pay_chat_ids()
                    if txt.strip().lower().startswith("/paygroup"):
                        who = (g.get("from") or {}).get("id")
                        if who not in admins():
                            print("[grp] /paygroup refused for %s" % who)
                            return
                        cur_ids = [i for i in re.split(r"[,\s]+",
                                                       kv_get("cfg:paychats", "") or "")
                                   if i]
                        if str(cid) not in cur_ids:
                            cur_ids.append(str(cid))
                        kv_set("cfg:paychats", ",".join(cur_ids))
                        send(cid, "✅ this chat now reports payments\n<code>%d</code>"
                                  "\n%s" % (cid, src))
                        print("[grp] bound chat=%s" % cid)
                        return
                    if cid not in bound:
                        print("[grp] ignored chat=%s (%s)" % (cid, src))
                        return

                    if amt and mid:
                        con = db()
                        try:
                            con.execute("INSERT INTO payments(chat_id,msg_id,at) VALUES(?,?,?)",
                                        (cid, mid, int(time.time())))
                            con.commit()
                            fresh = True
                        except Exception:
                            fresh = False
                        con.close()
                        if not fresh:
                            print("[grp] duplicate message %s/%s" % (cid, mid))
                            return

                    print("[grp] %s chat=%s amount=%s %r" % (ctype, cid, amt, txt[:80]))
                    if amt:
                        res = handle_payment(txt, "tg:%s/%s" % (cid, mid))
                        print("[grp] hook ->", json.dumps(res)[:200])
                    return

        if "message" in u:
            m0 = u["message"]
            print("[msg] uid=%d @%s %r" % (m0["from"]["id"], m0["from"].get("username"),
                                           (m0.get("text") or "")[:40]))
        elif "callback_query" in u:
            print("[cb] uid=%d @%s %s" % (u["callback_query"]["from"]["id"],
                                          u["callback_query"]["from"].get("username"),
                                          u["callback_query"].get("data")))
        if "message" in u:
            m = u["message"]
            text = (m.get("text") or "").strip()
            low = text.lower()

            uid0 = m["from"]["id"]
            if not rate_ok(uid0, "msg"):
                return

            want = kv_get("prem:wait", "") or ""
            if want and m["from"]["id"] in admins():
                got_id = ""
                for e in m.get("entities") or []:
                    if e.get("type") == "custom_emoji" and e.get("custom_emoji_id"):
                        got_id = e["custom_emoji_id"]
                        break
                if not got_id:
                    st_ = m.get("sticker") or {}
                    got_id = st_.get("custom_emoji_id") or ""
                print("[prem] wait=%s types=%s got=%s"
                      % (want, [e.get("type") for e in (m.get("entities") or [])],
                         got_id))
                if got_id:
                        slot = want.split("|")[0]
                        valid = set(v for v in prem_file().values() if v)
                        valid |= pack_ids()
                        if got_id not in valid:
                            kv_set("prem:wait", "")
                            send(m["chat"]["id"],
                                 "❌ that emoji is not from the ANGKORSTORE pack.\n"
                                 "Telegram rejects it with 400. Use an emoji from "
                                 "the pack itself.")
                            return
                        kv_set("prem:%s" % slot, got_id)
                        kv_set("prem:wait", "")
                        try:
                            tg("deleteMessage", {"chat_id": m["chat"]["id"],
                                                 "message_id": m["message_id"]})
                        except Exception:
                            pass
                        send(m["chat"]["id"],
                             "✅ slot <code>%s</code> is now premium\n%s"
                             % (esc(slot), prem(slot)))
                        return

            if (m["from"]["id"] in admins() and m.get("document")
                    and "restore" in (" ".join([low, (m.get("caption") or "").lower()]))):
                return restore_db(m)

            if (m["from"]["id"] in admins() and not low.startswith("/")
                    and admin_capture(m["from"]["id"], m)):
                return
            if not low.startswith("/") and take_binance_ref(m["from"]["id"], text):
                tg("deleteMessage", {"chat_id": m["chat"]["id"],
                                     "message_id": m["message_id"]})
                return
            if maint_on() and m["from"]["id"] not in admins():
                send(m["chat"]["id"], "🛠 <b>Under maintenance</b>\n\nBack shortly.")
                return
            parts = text.split()
            if low.startswith("/start"):
                h_start(m)
            elif low.startswith("/help"):
                h_help(m)
            elif low.startswith("/catalog"):
                replace_inline(m["from"]["id"], cat_text(), cat_kb())
            elif low.startswith("/gameexport"):
                if m["from"]["id"] not in admins():
                    return
                out = {}
                prem_out = {}
                for slot in PREM_SLOTS:
                    eid = (kv_get("prem:%s" % slot, "") or "").strip()
                    if eid:
                        prem_out[slot] = eid
                for m in MODES:
                    slot = m.get("emoji_slot") or ("mode_%s" % m["key"])
                    eid = (kv_get("prem:%s" % slot, "") or "").strip()
                    if eid:
                        out[slot] = {"name": m["label"], "id": eid}
                for g in (pk_games() or []):
                    eid = (kv_get("prem:game_%d" % g["id"], "") or "").strip()
                    if eid:
                        out["game_%d" % g["id"]] = {"name": g["name"], "id": eid}
                send(m["chat"]["id"],
                     "🎯 <b>game_icons.json</b>\n\n<code>%s</code>\n\n"
                     "🎨 <b>prem.json</b>\n\n<code>%s</code>"
                     % (esc(json.dumps(out, ensure_ascii=False)),
                        esc(json.dumps(prem_out, ensure_ascii=False))))
            elif low.startswith("/premexport"):
                if m["from"]["id"] not in admins():
                    return
                data = {}
                for slot in PREM_SLOTS:
                    eid = (kv_get("prem:%s" % slot, "") or "").strip()
                    if eid:
                        data[slot] = eid
                send(m["chat"]["id"],
                     "📦 <b>prem.json</b>\n\n<code>%s</code>\n\n"
                     "Send this to the bench and it becomes permanent."
                     % esc(json.dumps(data, ensure_ascii=False)))
            elif low.startswith("/prem"):
                if m["from"]["id"] not in admins():
                    return
                args = parts[1:]
                if args and args[0].lower() in PREM_SLOTS:
                    kv_set("prem:wait", args[0].lower())
                    send(m["chat"]["id"],
                         "Now send the premium emoji for <code>%s</code> "
                         "as a single message.\n\n"
                         "Slots:\n%s" % (esc(args[0].lower()), prem_status()))
                elif args and args[0].lower() == "off":
                    for slot in PREM_SLOTS:
                        kv_set("prem:%s" % slot, "")
                    send(m["chat"]["id"], "premium emoji cleared")
                else:
                    send(m["chat"]["id"],
                         "🎨 <b>Premium emoji</b>\n\n%s\n\n"
                         "Set one: <code>/prem hi</code>\n"
                         "Clear all: <code>/prem off</code>" % prem_status())
            elif low.startswith("/sclogin"):
                if m["from"]["id"] not in admins():
                    return
                args = parts[1:]
                if len(args) >= 2:
                    kv_set("cfg:scuser", args[0])
                    kv_set("cfg:scpass", args[1])
                    try:
                        sc_login(True)
                        bal = sc_balance()
                        note = "login ok · balance %s" % bal
                    except Exception as e:
                        note = "FAIL %s" % str(e)[:120]
                    try:
                        tg("deleteMessage", {"chat_id": m["chat"]["id"],
                                             "message_id": m["message_id"]})
                    except Exception:
                        pass
                    send(m["chat"]["id"], "🕵️ panel3: %s" % esc(note))
                else:
                    send(m["chat"]["id"], "usage: /sclogin <user> <pass>")
            elif low.startswith("/sckey"):
                if m["from"]["id"] not in admins():
                    return
                args = parts[1:]
                if args and 4 <= len(args[0]) <= 16:
                    kv_set("cfg:sccustom", args[0])
                    send(m["chat"]["id"], "🕵️ custom key set: <code>%s</code>"
                         % esc(args[0]))
                elif args and args[0].lower() == "off":
                    kv_set("cfg:sccustom", "")
                    send(m["chat"]["id"], "🕵️ custom key cleared")
                else:
                    cur = (kv_get("cfg:sccustom", "") or "off")
                    send(m["chat"]["id"],
                         "🕵️ custom key: <code>%s</code>\n\n"
                         "Set: /sckey ANGKOR   (4-16 chars)\n"
                         "Off: /sckey off" % esc(cur))
            elif low.startswith("/scbal"):
                if m["from"]["id"] in admins():
                    try:
                        send(m["chat"]["id"], "🕵️ panel3 balance: <b>%s</b>"
                             % esc(str(sc_balance())))
                    except Exception as e:
                        send(m["chat"]["id"], "🕵️ %s" % esc(str(e)[:140]))
            elif low.startswith("/scgen"):
                if m["from"]["id"] not in admins():
                    return
                args = parts[1:]
                hours = SC_HOURS.get(args[0].lower(), 0) if args else 0
                if not hours:
                    send(m["chat"]["id"], "usage: /scgen 1d | 3d | 7d | 15d | 30d")
                    return
                try:
                    key, raw = sc_generate(hours)
                except Exception as e:
                    send(m["chat"]["id"], "🕵️ mint failed: %s" % esc(str(e)[:160]))
                    return
                if key:
                    send(m["chat"]["id"], "🕵️ <b>%dh</b>\n<code>%s</code>"
                         % (hours, esc(key)))
                else:
                    send(m["chat"]["id"], "🕵️ no key parsed. First 300 chars:\n"
                         "<code>%s</code>" % esc(re.sub(r"<[^>]+>", " ", raw)[:300]))
            elif low.startswith("/pklogin"):
                if m["from"]["id"] not in admins():
                    return
                args = parts[1:]
                if len(args) >= 2:
                    kv_set("cfg:pkuser", args[0])
                    kv_set("cfg:pkpass", args[1])
                    try:
                        pk_token(True)
                        games = pk_games(True)
                        note = "login ok · %d games" % len(games)
                    except Exception as e:
                        note = "FAIL %s" % str(e)[:120]
                    try:
                        tg("deleteMessage", {"chat_id": m["chat"]["id"],
                                             "message_id": m["message_id"]})
                    except Exception:
                        pass
                    send(m["chat"]["id"], "🌐 panel2: %s" % esc(note))
                else:
                    send(m["chat"]["id"],
                         "usage: /pklogin <user> <pass>\n"
                         "current user: <code>%s</code>"
                         % esc((kv_get("cfg:pkuser", "") or "not set")))
            elif low.startswith("/pkbal"):
                if m["from"]["id"] in admins():
                    bal = pk_balance()
                    send(m["chat"]["id"], "🌐 panel2 balance: <b>%s</b>"
                         % esc(str(bal if bal is not None else "unreachable")))
            elif low.startswith("/mykeys"):
                h_mykeys(m)
            elif low.startswith("/testsell"):
                if m["from"]["id"] not in admins():
                    return
                args = parts[1:]
                mode_key = "angkor_txr"
                days = 7
                if args:
                    want = " ".join(args).upper()
                    if "ANGKOR" in want and "TXR" not in want:
                        mode_key = "angkor"
                if len(args) >= 2 and args[-1].isdigit():
                    days = int(args[-1])
                mi = 0 if MODES[0]["key"] == mode_key else 1
                pl = [i for i, p_ in enumerate(plans_for(mi)) if p_["days"] == days]
                if not pl:
                    send(m["chat"]["id"], "usage: /testsell ANGKOR 7")
                    return
                ok, msg, key = do_purchase(m["from"]["id"], mi, pl[0],
                                           charge=False, verified=True)
                if ok:
                    send(m["chat"]["id"],
                         "✅ delivery path works\n\n<code>%s</code>\n"
                         "%s · %dd" % (esc(key), MODES[mi]["label"], days))
                else:
                    send(m["chat"]["id"], "❌ %s" % esc(str(msg)[:160]))
            elif low.startswith("/pwtest"):
                if m["from"]["id"] not in admins():
                    return
                out = ["<b>PayWay self-test</b>", ""]
                try:
                    import qrcode  # noqa: F401
                    out.append("qrcode: ok")
                except Exception as e:
                    out.append("qrcode: FAIL %s" % esc(str(e)[:80]))
                try:
                    import PIL  # noqa: F401
                    out.append("pillow: ok")
                except Exception as e:
                    out.append("pillow: FAIL %s" % esc(str(e)[:80]))
                try:
                    pw = payway_create("1.00", "TEST01")
                    out.append("payway: ok")
                    out.append("client_id: <code>%s</code>" % esc(str(pw.get("client_id"))))
                    out.append("qr head: <code>%s</code>"
                               % esc(str(pw.get("qr"))[:40]))
                except Exception as e:
                    out.append("payway: FAIL %s: %s"
                               % (type(e).__name__, esc(str(e)[:160])))
                try:
                    png = make_qr("TEST02", "1.00", "USD")
                    out.append("local qr: %s" % ("ok" if png else "None"))
                    if png:
                        try:
                            os.remove(png)
                        except Exception:
                            pass
                except Exception as e:
                    out.append("local qr: FAIL %s" % esc(str(e)[:120]))
                send(m["chat"]["id"], "\n".join(out))
            elif low.startswith("/hookurl"):
                if m["from"]["id"] not in admins():
                    return
                base = (os.environ.get("RENDER_EXTERNAL_URL")
                        or "https://angkor.onrender.com").rstrip("/")
                send(m["chat"]["id"],
                     "🔗 <b>Payment callback URL</b>\n\n"
                     "<code>%s/hook?key=%s</code>\n\n"
                     "Paste this into the PayWay / ABA merchant callback field.\n"
                     "It answers JSON and credits the matching top-up."
                     % (base, WEBHOOK_SECRET))
            elif low.startswith("/qr"):
                if m["from"]["id"] not in admins():
                    return
                arg = parts[1].lower() if len(parts) > 1 else ""
                if arg in ("on", "1"):
                    kv_set("cfg:qr", "1")
                elif arg in ("off", "0"):
                    kv_set("cfg:qr", "0")
                send(m["chat"]["id"],
                     "🧾 QR image: <b>%s</b>\n\n"
                     "Off = price + PayWay link only (no riel conversion).\n"
                     "Use /qr on or /qr off."
                     % ("ON" if qr_on() else "OFF"))
            elif low.startswith("/currency"):
                if m["from"]["id"] not in admins():
                    return
                send(m["chat"]["id"],
                     "💵 charge currency: <b>USD</b> (locked)\n\n"
                     "Riel QR is disabled. Prices are charged at face value: "
                     "$1.00, $3.00, $5.00, $10.00.")
            elif low.startswith("/maint"):
                if m["from"]["id"] not in admins():
                    return
                arg = parts[1].lower() if len(parts) > 1 else ""
                if arg in ("on", "1", "true"):
                    kv_set("cfg:maintenance", "1")
                elif arg in ("off", "0", "false"):
                    kv_set("cfg:maintenance", "0")
                send(m["chat"]["id"],
                     "🛠 maintenance <b>%s</b>\n\nUse /maint on or /maint off."
                     % ("ON" if maint_on() else "OFF"))
            elif low.startswith("/stock"):
                h_stock(m)
            elif low.startswith("/backup"):
                if m["from"]["id"] in admins():
                    tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shop_backup.db")
                    db_snapshot(tmp)
                    r = tg_document(m["chat"]["id"], tmp, "💾 shop.db · %.0f KB"
                                    % (os.path.getsize(tmp) / 1024))
                    os.remove(tmp)
                    if not r.get("ok"):
                        send(m["chat"]["id"], "backup failed")
            elif low.startswith("/auto"):
                if m["from"]["id"] in admins():
                    parts2 = text.split()
                    if len(parts2) == 2 and parts2[1].lower() == "on":
                        send(m["chat"]["id"],
                             "🔒 auto credit is disabled.\n\n"
                             "No payment source is verified by the server yet, "
                             "so every payment waits for your Approve.")
                    elif len(parts2) == 2 and parts2[1].lower() == "off":
                        kv_set("cfg:auto", json.dumps({"ABA": False, "USDT": False, "BINANCE": False}))
                        send(m["chat"]["id"], "🔒 auto credit: all OFF (manual approve)")
                    elif len(parts2) == 3:
                        src = parts2[1].upper()
                        on = parts2[2].lower() in ("on", "1", "true", "yes")
                        cur = auto_map()
                        cur[src] = on
                        kv_set("cfg:auto", json.dumps(cur))
                        send(m["chat"]["id"], "⚡ %s auto = %s" % (src, "ON" if on else "OFF"))
                    else:
                        send(m["chat"]["id"], "auto: %s\n\n"
                                              "/auto on | /auto off | /auto USDT on"
                             % json.dumps(auto_map()))
            elif low.startswith("/panel"):
                if m["from"]["id"] in admins():
                    parts2 = text.split()
                    if len(parts2) >= 2 and len(parts2[1]) >= 16:
                        kv_set("cfg:panel_token", parts2[1].strip())
                        try:
                            me2 = panel_me()
                            got = me2.get("tokens") if me2.get("success") else None
                        except Exception:
                            got = None
                        tip = ("credits: %s" % got) if got is not None \
                            else "panel did not answer -- check with /stock"
                        try:
                            del_msg = m["message_id"]
                        except Exception:
                            del_msg = None
                        if del_msg:
                            tg("deleteMessage", {"chat_id": m["chat"]["id"],
                                                 "message_id": del_msg})
                        send(m["chat"]["id"],
                             "🔑 panel token saved. " + tip +
                             "\n\nThe token message was deleted.")
                    else:
                        cur = panel_token()
                        send(m["chat"]["id"],
                             "🔑 Panel token: %s\n\nSet it: /panel txr_xxxxx"
                             % ("<b>set</b>" if cur else "<b>missing</b>"))
            elif low.startswith("/binanceapi"):
                if m["from"]["id"] in admins():
                    parts2 = text.split()
                    if len(parts2) >= 3:
                        kv_set("cfg:binance_key", parts2[1])
                        kv_set("cfg:binance_secret", parts2[2])
                        send(m["chat"]["id"], "🔑 Binance API keys saved. "
                                              "Order IDs are now checked automatically.")
                    else:
                        k, _ = binance_keys()
                        send(m["chat"]["id"], "🔑 Binance API: %s\n\n"
                                              "Set: /binanceapi KEY SECRET"
                             % ("configured" if k else "not set"))
            elif low.startswith("/binance"):
                if m["from"]["id"] in admins():
                    parts2 = text.split()
                    if len(parts2) >= 2 and parts2[1].isdigit():
                        kv_set("cfg:binance", parts2[1])
                        send(m["chat"]["id"], "🟡 Binance Pay ID set: <code>%s</code>"
                             % html.escape(parts2[1]))
                    else:
                        send(m["chat"]["id"], "🟡 Binance Pay ID: <code>%s</code>\n\n"
                                              "Set it: /binance 123456789"
                             % html.escape(binance_id() or "not set"))
            elif low.startswith("/usdt"):
                if m["from"]["id"] in admins():
                    args = text.split()
                    if len(args) >= 2:
                        a = args[1].strip()
                        if a.lower().startswith("0x") and len(a) == 42:
                            kv_set("cfg:usdt", a)
                            send(m["chat"]["id"],
                                 "🪙 USDT address set:\n<code>%s</code>\n\n"
                                 "Network: BEP20 only." % html.escape(a))
                        else:
                            send(m["chat"]["id"], "not a valid 0x address")
                    else:
                        cur = usdt_addr() or "not set"
                        send(m["chat"]["id"],
                             "🪙 USDT (BEP20)\n<code>%s</code>\n\n"
                             "Set it: /usdt 0xYourAddress" % html.escape(cur))
            elif low.startswith("/stockadd"):
                if m["from"]["id"] in admins():
                    parts2 = text.split()
                    if len(parts2) >= 4:
                        ok = stock_add(int(parts2[1]), " ".join(parts2[2:-1]), parts2[-1])
                        send(m["chat"]["id"], "📦 stock add: " + ("ok" if ok else "failed"))
                    else:
                        send(m["chat"]["id"], "usage: /stockadd <days> <MODE> <key>")
            elif low.startswith("/stocklist"):
                if m["from"]["id"] in admins():
                    con = db()
                    rows = con.execute("SELECT days,mode,key FROM stock WHERE used=0 "
                                       "ORDER BY id").fetchall()
                    con.close()
                    if not rows:
                        send(m["chat"]["id"], "📦 stock empty")
                    else:
                        out = ["📦 <b>Stock</b>", ""]
                        for r in rows:
                            out.append("<code>%s</code>  %dd %s"
                                       % (r["key"], r["days"], r["mode"]))
                        send(m["chat"]["id"], "\n".join(out))
            elif low.startswith("/cast"):
                h_cast(m, text[5:].strip())
            elif low.startswith("/admin"):
                if m["from"]["id"] in admins():
                    replace_inline(m["from"]["id"], admin_panel_text(), admin_panel_kb())
            elif low.startswith("/id"):
                print("[id] %d @%s" % (m["from"]["id"], m["from"].get("username")))
                send(m["chat"]["id"], "your id: <code>%d</code>" % m["from"]["id"])
            elif low.startswith("/give"):
                h_give(m, parts[1:])
            elif low.startswith("/clean"):
                if m["from"]["id"] in admins():
                    mid = m["message_id"]
                    n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 40
                    killed = 0
                    for i in range(mid - 1, max(0, mid - 1 - n), -1):
                        r = tg("deleteMessage", {"chat_id": m["chat"]["id"], "message_id": i})
                        if r.get("ok"):
                            killed += 1
                    tg("deleteMessage", {"chat_id": m["chat"]["id"], "message_id": mid})
                    print("[clean] removed %d messages below %d" % (killed, mid))
            elif text:
                uid_x = m["from"]["id"]

                # a pasted block can hold the token and one or more commands.
                # Read the lines first so none of it is mistaken for a payment.
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                if uid_x in admins() and len(lines) > 1:
                    did = False
                    for ln in lines:
                        low_ln = ln.lower()
                        if ln.startswith("txr_") and " " not in ln and len(ln) >= 20:
                            kv_set("cfg:panel_token", ln)
                            try:
                                me4 = panel_me()
                                got4 = me4.get("tokens") if me4.get("success") else None
                            except Exception:
                                got4 = None
                            did = True
                            send(m["chat"]["id"], "🔑 panel token saved — credits: <b>%s</b>"
                                 % esc(str(got4 if got4 is not None else "?")))
                        elif low_ln.startswith("/stockadd"):
                            a4 = ln.split()
                            if len(a4) >= 4 and a4[1].isdigit():
                                ok4 = stock_add(int(a4[1]), " ".join(a4[2:-1]), a4[-1])
                                did = True
                                send(m["chat"]["id"], "📦 %s  %s"
                                     % ("ok" if ok4 else "failed", esc(a4[-1][:24])))
                        elif low_ln.startswith("/pklogin"):
                            args4 = ln.split()[1:]
                            if len(args4) >= 2:
                                kv_set("cfg:pkuser", args4[0])
                                kv_set("cfg:pkpass", args4[1])
                                try:
                                    pk_token(True)
                                    note4 = "login ok · %d games" % len(pk_games(True))
                                except Exception as e:
                                    note4 = "FAIL %s" % str(e)[:100]
                                did = True
                                send(m["chat"]["id"], "🌐 panel2: %s" % esc(note4))
                    if did:
                        try:
                            tg("deleteMessage", {"chat_id": m["chat"]["id"],
                                                 "message_id": m["message_id"]})
                        except Exception:
                            pass
                        return

                # an admin pasting the raw panel token is enough -- no command
                # needed, so the token can come straight from the clipboard.
                bare = text.strip()
                if (uid_x in admins() and bare.startswith("txr_")
                        and len(bare) >= 20 and " " not in bare):
                    kv_set("cfg:panel_token", bare)
                    try:
                        me3 = panel_me()
                        got3 = (me3.get("tokens") if me3.get("success")
                                else "panel said: %s" % me3.get("error"))
                    except Exception:
                        got3 = "panel did not answer"
                    tg("deleteMessage", {"chat_id": m["chat"]["id"],
                                         "message_id": m["message_id"]})
                    send(m["chat"]["id"],
                         "🔑 panel token saved — credits: <b>%s</b>\n\n"
                         "Message deleted." % esc(str(got3)))
                    return

                act = action_of(uid_x, text)
                prices = [money(pl["cents"]) for pl in plans_for(0)]
                modes = [x["label"] for x in MODES]
                amounts = [money(c) for c in TOPUPS]
                ui_press = (act is not None
                            or any(p in text for p in prices)
                            or any(p in text for p in amounts)
                            or any(x in text for x in modes)
                            or "⬅" in text or "🏠" in text)

                cur, amt = norm_amount(text)
                if (not ui_press and uid_x in admins() and amt
                        and "/" not in text and "txr_" not in text):
                    res = handle_payment(text, "admin:%d" % uid_x)
                    send(m["chat"]["id"], "hook → <code>%s</code>"
                         % esc(json.dumps(res)[:250]))
                else:
                    handle_reply(uid_x, text)
                tg("deleteMessage", {"chat_id": m["chat"]["id"],
                                     "message_id": m["message_id"]})

            return

        if "callback_query" in u:
            q = u["callback_query"]
            uid = q["from"]["id"]
            cid = q["message"]["chat"]["id"]
            mid = q["message"]["message_id"]
            d = q.get("data") or ""
            cb = q["id"]
            if not rate_ok(uid, "cb"):
                answer(cb, "slow down")
                return
            if d.startswith("adm:") or d.startswith("em:") or \
                    d.startswith("gem:") or d.startswith("gem_m:") or \
                    d.startswith("gem_page:"):
                if uid not in admins():
                    send_security_alert("non-admin used a private callback",
                                        str(uid), d[:120])
                    answer(cb, "no")
                    return

            if d.startswith("gem_page:"):
                if uid in admins():
                    cb_admin_gemoji(uid, cid, mid, cb, int(d.split(":")[1]))
                else:
                    answer(cb, "no")
            elif d.startswith("gem_m:"):
                if uid not in admins():
                    answer(cb, "no")
                else:
                    key = d.split(":", 1)[1]
                    kv_set("prem:wait", "mode_%s" % key)
                    answer(cb, "send the emoji")
                    send(cid, "Send the ANGKORSTORE emoji for mode "
                              "<b>%s</b>." % esc(key.upper()))
            elif d.startswith("gem:"):
                if uid not in admins():
                    answer(cb, "no")
                else:
                    gid = d.split(":")[1]
                    kv_set("prem:wait", "game_%s" % gid)
                    answer(cb, "send the emoji")
                    send(cid, "Send the ANGKORSTORE emoji for this mode "
                              "(id <code>%s</code>)." % esc(gid))
            elif d.startswith("em:"):
                if uid not in admins():
                    answer(cb, "no")
                else:
                    slot = d.split(":", 1)[1]
                    if slot == "__off":
                        for k in PREM_SLOTS:
                            kv_set("prem:%s" % k, "")
                        answer(cb, "cleared")
                        cb_admin_prem(uid, cid, mid, cb)
                    elif slot in PREM_SLOTS:
                        kv_set("prem:wait", slot)
                        answer(cb, "send the emoji")
                        send(cid, "Send the premium emoji for <code>%s</code> "
                                  "as a single message." % esc(slot))
            elif d.startswith("cat:"):
                part = d.split(":")
                if part[1] == "home":
                    answer(cb)
                    ui_clear(uid, keep=None)
                    replace_inline(uid, cat_text(), cat_kb())
                elif part[1] == "g":
                    cb_cat(uid, cid, mid, cb, int(part[2]))
                elif part[1] == "b":
                    cb_cat_buy(uid, cid, mid, cb, int(part[2]), int(part[3]))
            elif d.startswith("adm:"):
                part = d.split(":")
                if uid not in admins():
                    answer(cb, "no")
                elif len(part) == 2 and part[1] == "home":
                    answer(cb)
                    replace_inline(uid, admin_panel_text(), admin_panel_kb())
                elif part[1] == "texts":
                    cb_admin_texts(uid, cid, mid, cb)
                elif part[1] == "gem":
                    cb_admin_gemoji(uid, cid, mid, cb, 0)
                elif part[1] == "prem":
                    cb_admin_prem(uid, cid, mid, cb)
                elif part[1] == "maint":
                    cb_admin_maint(uid, cid, mid, cb)
                elif part[1] == "stats":
                    cb_admin_stats(uid, cid, mid, cb)
                elif part[1] == "cast":
                    cb_admin_cast(uid, cid, mid, cb)
                elif part[1] == "banner":
                    cb_admin_banner(uid, cid, mid, cb)
                elif part[1] == "emoji":
                    cb_admin_emoji(uid, cid, mid, cb)
                elif part[1] == "E":
                    cb_admin_emoji_key(uid, cid, mid, cb, part[2])
                elif part[1] == "L":
                    cb_admin_lang(uid, cid, mid, cb, part[2])
                elif part[1] == "K":
                    cb_admin_key(uid, cid, mid, cb, part[2], part[3])
            elif d == "home":
                cb_home(uid, cid, mid, cb)
            elif d.startswith("lang:"):
                set_lang(uid, d.split(":")[1])
                set_state(uid, "menu")
                answer(cb, "✓")
                replace(uid, home_text(uid), kb_menu(uid))
            elif d.startswith("pb:"):
                _, mi, pi = d.split(":")
                mi, pi = int(mi), int(pi)
                ok, msg, key = do_purchase(uid, mi, pi)
                set_state(uid, "menu")
                answer(cb)
                if ok and key:
                    replace_inline(uid, msg, [
                        [{"text": "📋 Copy key", "copy_text": {"text": key}, "style": "success"}],
                        [{"text": "🛒 Buy another", "callback_data": "buy", "style": "primary"}],
                    ])
                else:
                    replace(uid, msg, kb_menu(uid))
            elif d.startswith("pq:"):
                _, mi, pi = d.split(":")
                answer(cb)
                set_state(uid, "menu")
                start_buy_qr(uid, int(mi), int(pi))
            elif d == "back:0":
                answer(cb)
                set_state(uid, "menu")
                replace(uid, home_text(uid), kb_menu(uid))
            elif d == "buy":
                cb_buy(uid, cid, mid, cb)
            elif d.startswith("mode:"):
                cb_mode(uid, cid, mid, int(d.split(":")[1]), cb)
            elif d.startswith("pl:"):
                _, mi, pi = d.split(":")
                cb_plan(uid, cid, mid, int(mi), int(pi), cb)
            elif d == "topup":
                cb_topup(uid, cid, mid, cb)
            elif d.startswith("tu:"):
                cb_tu(uid, cid, mid, int(d.split(":")[1]), cb)
            elif d == "usdt":
                answer(cb)
                set_state(uid, "topup")
                replace_inline(uid, "🪙 <b>USDT top up</b>\n\nChoose an amount.",
                               [[{"text": "💵 %s" % money(c), "callback_data": "tuc:%d" % i,
                                  "style": "success"}] for i, c in enumerate(TOPUPS)])
            elif d.startswith("tuc:"):
                answer(cb)
                start_topup_usdt(uid, TOPUPS[int(d.split(":")[1])])
            elif d == "binance":
                answer(cb)
                set_state(uid, "topup")
                replace_inline(uid, "🟡 <b>Binance Pay</b>\n\nChoose an amount.",
                               [[{"text": "💵 %s" % money(c), "callback_data": "tub:%d" % i,
                                  "style": "primary"}] for i, c in enumerate(TOPUPS)])
            elif d.startswith("tub:"):
                answer(cb)
                start_topup_binance(uid, TOPUPS[int(d.split(":")[1])])
            elif d.startswith("tup:"):
                answer(cb, "send the Order ID")
                if not await_binance_ref(uid, int(d.split(":")[1])):
                    send(uid, "That request expired. Start again.")
            elif d.startswith("tua:") or d.startswith("tur:"):
                if uid not in admins():
                    answer(cb, "no")
                else:
                    tid = int(d.split(":")[1])
                    approve = d.startswith("tua:")
                    r = decide_binance(tid, approve)
                    answer(cb, "done" if r else "gone")
                    if r:
                        replace_inline(uid, "✅ credited <code>%s</code>" % html.escape(r["code"]),
                                       [[{"text": "⬅ Panel", "callback_data": "adm:home",
                                          "style": "danger"}]])
            elif d == "bal":
                cb_bal(uid, cid, mid, cb)
            elif d == "orders":
                cb_orders(uid, cid, mid, cb)
            return
    except Exception as e:
        print("[handle] %s" % e)
        try:
            import traceback as _tb
            kv_set("last_err", ("%s: %s" % (type(e).__name__, e))[:200]
                   + " @ " + _tb.format_exc().strip().splitlines()[-1][:140])
        except Exception:
            pass


# ============================== ADMIN PANEL ==============================

EDIT_KEYS = [
    "buy", "topup", "orders", "balance", "contact", "menu", "back", "lang",
    "tagline", "choose_product", "choose_amount", "choose_duration",
    "wallet", "key_ready", "copy_hint", "no_orders", "my_orders",
    "contact_title", "scan_pay", "valid", "auto", "not_enough",
    "lang_title", "use_buttons", "expired",
]

ADMIN_WAIT = {}          # uid -> ("text"|"lang", lang, key)


def maint_on():
    return kv_get("cfg:maintenance") == "1"


def admin_panel_kb():
    return [
        [{"text": "💬 Texts", "callback_data": "adm:texts", "style": "primary"},
         {"text": "🖼 Banner", "callback_data": "adm:banner", "style": "primary"}],
        [{"text": "📣 Broadcast", "callback_data": "adm:cast", "style": "primary"}],
        [{"text": "🎨 Emoji", "callback_data": "adm:prem", "style": "success"},
         {"text": "🎯 Mode Emoji", "callback_data": "adm:gem", "style": "primary"}],
        [{"text": "🔧 Maintenance", "callback_data": "adm:maint", "style": "danger"},
         {"text": "📊 Stats", "callback_data": "adm:stats", "style": "success"}],
    ]


def admin_panel_text():
    state = "🔴 ON" if maint_on() else "🟢 OFF"
    if not panel_token():
        line = "credits <b>?</b> — token missing, send <code>/panel txr_...</code>"
        return ("🛠 <b>Admin</b>\n\n%s\nmaintenance %s\n\nPick a section."
                % (line, state))
    me = panel_me()
    if me.get("success"):
        line = "credits <b>%s</b>" % esc(str(me.get("tokens")))
    else:
        line = ("credits <b>?</b> — panel said: <code>%s</code>"
                % esc(str(me.get("error") or "no answer")[:60]))
    return ("🛠 <b>Admin</b>\n\n%s · maintenance %s\n\nPick a section."
            % (line, state))


def cb_admin(uid, cid, mid, cb):
    if uid not in admins():
        return
    replace_inline(uid, admin_panel_text(), admin_panel_kb())
    answer(cb)


def cb_admin_texts(uid, cid, mid, cb):
    if uid not in admins():
        return
    rows, row = [], []
    for code, label in LANGS:
        row.append({"text": label, "callback_data": "adm:L:%s" % code, "style": "primary"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "⬅ Back", "callback_data": "adm:home", "style": "danger"}])
    replace_inline(uid, "💬 <b>Texts</b>\n\nChoose a language.", rows)
    answer(cb)


def cb_admin_lang(uid, cid, mid, cb, code):
    if uid not in admins():
        return
    rows = []
    for k in EDIT_KEYS:
        rows.append([{"text": k, "callback_data": "adm:K:%s:%s" % (code, k), "style": "primary"}])
    rows.append([{"text": "⬅ Back", "callback_data": "adm:texts", "style": "danger"}])
    replace_inline(uid, "💬 <b>%s</b>\n\nChoose the line to edit." % code, rows)
    answer(cb)


def cb_admin_key(uid, cid, mid, cb, code, key):
    if uid not in admins():
        return
    cur = T.get(code, {}).get(key, "")
    ADMIN_WAIT[uid] = ("text", code, key)
    replace_inline(uid,
                   "✏️ <b>%s · %s</b>\n\nNow: <code>%s</code>\n\n"
                   "Send the new text in the next message.\n"
                   "Send <code>-</code> to reset to default."
                   % (code, key, esc(cur)),
                   [[{"text": "Cancel", "callback_data": "adm:texts", "style": "danger"}]])
    answer(cb)


def save_override(lang, key, value):
    try:
        ovr = json.loads(kv_get("ovr:strings") or "{}")
    except Exception:
        ovr = {}
    ovr.setdefault(lang, {})
    if value == "-":
        ovr[lang].pop(key, None)
    else:
        ovr[lang][key] = value
    kv_set("ovr:strings", json.dumps(ovr, ensure_ascii=False))


def cb_admin_prem(uid, cid, mid, cb):
    if uid not in admins():
        return
    rows = []
    for slot, ch in PREM_SLOTS.items():
        eid = ((kv_get("prem:%s" % slot, "") or "").strip()
               or (prem_file().get(slot) or "").strip())
        rows.append([{"text": "%s %s %s" % (ch, slot, "✅" if eid else "·"),
                      "callback_data": "em:%s" % slot,
                      "style": "success" if eid else "primary"}])
    rows.append([{"text": "🧹 Clear all", "callback_data": "em:__off",
                  "style": "danger"},
                 {"text": "⬅ Back", "callback_data": "adm:home", "style": "danger"}])
    replace_inline(uid, "🎨 <b>Emoji</b>\n\n"
                        "Tap a slot, then send the premium emoji as one message.\n"
                        "Telegram shows at most 3 per message.",
                   rows)
    answer(cb)


def cb_admin_gemoji(uid, cid, mid, cb, page=0):
    if uid not in admins():
        return
    games = []
    try:
        games = pk_games()
    except Exception:
        games = []
    PER = 8
    page = max(0, min(page, max(0, (len(games) - 1) // PER)))
    rows = []
    if page == 0:
        for m in MODES:
            slot = m.get("emoji_slot") or ("mode_%s" % m["key"])
            eid = icon_of(slot) or (m.get("emoji_id") or "")
            rows.append([{"text": "%s %s" % ("✅" if eid else "·", m["label"]),
                          "callback_data": "gem_m:%s" % m["key"],
                          "style": "success" if eid else "primary"}])
    for g in games[page * PER:(page + 1) * PER]:
        eid = icon_of("game_%d" % g["id"])
        rows.append([{"text": "%s %s" % ("✅" if eid else "·", g["name"][:26]),
                      "callback_data": "gem:%d" % g["id"],
                      "style": "success" if eid else "primary"}])
    nav = []
    if page > 0:
        nav.append({"text": "⬅", "callback_data": "gem_page:%d" % (page - 1),
                    "style": "primary"})
    if (page + 1) * PER < len(games):
        nav.append({"text": "➡", "callback_data": "gem_page:%d" % (page + 1),
                    "style": "primary"})
    if nav:
        rows.append(nav)
    rows.append([{"text": "Back", "callback_data": "adm:home", "style": "danger"}])
    replace_inline(uid,
                   "🎯 <b>Mode Emoji</b>  ·  page %d/%d\n\n"
                   "Tap a mode, then send one emoji from ANGKORSTORE."
                   % (page + 1, max(1, (len(games) + PER - 1) // PER)), rows)
    answer(cb)


def cb_admin_maint(uid, cid, mid, cb):
    if uid not in admins():
        return
    kv_set("cfg:maintenance", "0" if maint_on() else "1")
    replace_inline(uid, admin_panel_text(), admin_panel_kb())
    answer(cb, "maintenance " + ("ON" if maint_on() else "OFF"))


def cb_admin_cast(uid, cid, mid, cb):
    if uid not in admins():
        return
    replace_inline(uid,
                   "📣 <b>Broadcast</b>\n\n"
                   "Send:\n<code>/cast Your message here</code>\n\n"
                   "It goes to every user who has started the bot.",
                   [[{"text": "⬅ Back", "callback_data": "adm:home", "style": "danger"}]])
    answer(cb)


def h_cast(msg, text):
    if msg["from"]["id"] not in admins() or not text:
        return
    con = db()
    uids = [r["uid"] for r in con.execute("SELECT uid FROM users")]
    con.close()
    sent = 0
    for u in uids:
        r = send(u, "📣 " + esc(text))
        if r.get("ok"):
            sent += 1
        time.sleep(0.05)
    send(msg["chat"]["id"], "📣 sent to <b>%d</b> of %d" % (sent, len(uids)))


def cb_admin_stats(uid, cid, mid, cb):
    if uid not in admins():
        return
    con = db()
    users = con.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    keys = con.execute("SELECT COUNT(*) c FROM keys").fetchone()["c"]
    rev = con.execute("SELECT COALESCE(SUM(cents),0) s FROM keys").fetchone()["s"]
    top = con.execute("SELECT COALESCE(SUM(cents),0) s FROM topups WHERE status='credited'").fetchone()["s"]
    con.close()
    me = panel_me()
    replace_inline(uid,
                   "📊 <b>Stats</b>\n\n"
                   "users      <b>%d</b>\n"
                   "keys sold  <b>%d</b>\n"
                   "revenue    <b>%s</b>\n"
                   "topped up  <b>%s</b>\n"
                   "panel      <b>%s</b> credits"
                   % (users, keys, money(rev), money(top), esc(str(me.get("tokens", "?")))),
                   [[{"text": "⬅ Back", "callback_data": "adm:home", "style": "danger"}]])
    answer(cb)


def cb_admin_emoji(uid, cid, mid, cb):
    if uid not in admins():
        return
    rows = []
    for k in EMOJI_KEYS:
        cur = cemoji_map().get(k, {}).get("alt") or emoji_of(k)
        rows.append([{"text": "%s  %s" % (cur, k), "callback_data": "adm:E:%s" % k,
                      "style": "primary"}])
    rows.append([{"text": "⬅ Back", "callback_data": "adm:home", "style": "danger"}])
    replace_inline(uid, "😀 <b>Emoji</b>\n\nPick a button, then send the emoji you want.\n"
                        "Animated premium emoji work — forward one from your pack.",
                   rows)
    answer(cb)


def cb_admin_emoji_key(uid, cid, mid, cb, key):
    if uid not in admins():
        return
    ADMIN_WAIT[uid] = ("cemoji", None, key)
    replace_inline(uid,
                   "😀 <b>%s</b>\n\nSend the emoji now.\n"
                   "Premium animated emoji: forward one from a pack.\n"
                   "Send <code>-</code> to reset." % key,
                   [[{"text": "Cancel", "callback_data": "adm:emoji", "style": "danger"}]])
    answer(cb)


def cb_admin_banner(uid, cid, mid, cb):
    if uid not in admins():
        return
    ADMIN_WAIT[uid] = ("banner", None, None)
    replace_inline(uid,
                   "🖼 <b>Banner</b>\n\nSend a photo or a GIF now — it replaces the menu banner.",
                   [[{"text": "Cancel", "callback_data": "adm:home", "style": "danger"}]])
    answer(cb)


def refresh_menu(uid):
    """Push the keyboard again so a changed label or emoji is visible at once."""
    try:
        show_banner_reply(uid, home_text(uid), kb_menu(uid))
    except Exception as e:
        print("[menu] refresh: %s" % e)


def admin_capture(uid, msg):
    """Admin is answering a prompt."""
    job = ADMIN_WAIT.get(uid)
    if not job:
        return False
    kind, lang, key = job

    if kind == "text":
        txt = (msg.get("text") or "").strip()
        if not txt:
            return True
        save_override(lang, key, txt)
        ADMIN_WAIT.pop(uid, None)
        replace_inline(uid, "✅ Saved <b>%s · %s</b>\n\n<code>%s</code>"
                       % (lang, key, esc(txt[:200])), admin_panel_kb())
        refresh_menu(uid)
        return True

    if kind == "cemoji":
        ents = msg.get("entities") or []
        cid = None
        for e in ents:
            if e.get("type") == "custom_emoji":
                cid = e.get("custom_emoji_id")
                break
        txt = (msg.get("text") or "").strip()
        if txt == "-":
            set_cemoji(key, None, None)
            ADMIN_WAIT.pop(uid, None)
            replace_inline(uid, "✅ Reset <b>%s</b>" % key, admin_panel_kb())
            refresh_menu(uid)
            return True
        if cid:
            set_cemoji(key, cid, txt or "⭐")
            ADMIN_WAIT.pop(uid, None)
            replace_inline(uid, "✅ Animated emoji set for <b>%s</b>" % key, admin_panel_kb())
            refresh_menu(uid)
            return True
        short = txt and len(txt) <= 8 and not any(c.isalnum() for c in txt)
        if short:
            set_emoji(key, txt)
            ADMIN_WAIT.pop(uid, None)
            replace_inline(uid, "✅ Plain emoji set for <b>%s</b>: %s" % (key, txt),
                           admin_panel_kb())
            refresh_menu(uid)
            return True
        # not an emoji — forget the prompt and let the normal handler run
        ADMIN_WAIT.pop(uid, None)
        print("[admin] emoji prompt cancelled by: %r" % txt[:40])
        return False

    if kind == "banner":
        file_id = None
        if msg.get("photo"):
            file_id = msg["photo"][-1]["file_id"]
        elif msg.get("animation"):
            file_id = msg["animation"]["file_id"]
        elif msg.get("document"):
            file_id = msg["document"]["file_id"]
        if not file_id:
            return True
        ADMIN_WAIT.pop(uid, None)
        kv_set("banner_file_id", file_id)
        replace_inline(uid, "🖼 Banner updated.", admin_panel_kb())
        refresh_menu(uid)
        return True

    return False


PID_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.pid")


_LOCK_SOCK = None


def claim_pid():
    """Refuse to start twice. A socket on 127.0.0.1:8778 is the lock —
    os.kill(pid, 0) does not work on Windows."""
    global _LOCK_SOCK
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 8778))
        s.listen(1)
    except OSError:
        print("[!] another instance already holds the lock")
        return False
    _LOCK_SOCK = s
    try:
        with open(PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    return True


def run():
    if not claim_pid():
        return
    me = tg("getMe")
    if not me.get("ok"):
        print("[!] bad token")
        return
    write_default_strings()
    print("[*] running as @%s (%s)" % (me["result"]["username"], me["result"]["first_name"]))
    db().close()
    seed_bootstrap()
    ensure_secret()
    if not admins():
        print("[!] no admin configured -- /admin will not answer")
    if admins() and not panel_token():
        for a in admins():
            try:
                send(a, "⚠️ fresh DB: panel token is missing.\n"
                        "Send the token as one line (starts with <code>txr_</code>) "
                        "and the bot will store it.")
            except Exception:
                pass
    start_webhook()
    threading.Thread(target=keep_alive_loop, daemon=True).start()
    threading.Thread(target=ticker, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    print("[*] qr ticker running")
    offset = int(kv_get("offset", "0") or 0)
    fails = 0
    while True:
        try:
            r = tg("getUpdates", {"offset": offset, "timeout": 25,
                                  "allowed_updates": ["message", "callback_query",
                                                      "channel_post", "edited_message"]},
                   timeout=40)
            if not r.get("ok"):
                fails += 1
                print("[poll] api said %s (fail %d)" % (r.get("description"), fails))
                time.sleep(min(2 * fails, 30))
                continue
            fails = 0
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                kv_set("offset", str(offset))
                handle_update(u)
        except KeyboardInterrupt:
            return
        except Exception as e:
            fails += 1
            print("[loop] %s (fail %d)" % (e, fails))
            time.sleep(min(2 * fails, 30))


def selftest():
    print("token set :", BOT_TOKEN[:12] + "...")
    print("admins    :", admins())
    print("db        :", DB_PATH)
    print("plans     :", ", ".join("%s %s" % (p["label"], money(p["cents"])) for p in PLANS))
    print("topups    :", ", ".join(money(c) for c in TOPUPS))
    print("panel     :", json.dumps(panel_me())[:170])
    con = db()
    print("keys sold :", con.execute("SELECT COUNT(*) c FROM keys").fetchone()["c"])
    print("open topup:", con.execute("SELECT COUNT(*) c FROM topups WHERE status='wait'").fetchone()["c"])
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
    else:
        run()
