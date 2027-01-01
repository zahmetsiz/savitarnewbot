import os
import re
import sqlite3
import threading
import time
import requests
import telebot
from telebot import types

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8788227583"))
API_KEY = os.getenv("GRIZZLY_API_KEY", "").strip()
BASE_URL = os.getenv(
    "SMS_API_URL", "https://api.grizzlysms.com/stubs/handler_api.php"
).strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.db").strip()

if not BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN ortam değişkeni tanımlı değil.")
if not API_KEY:
    raise RuntimeError("GRIZZLY_API_KEY ortam değişkeni tanımlı değil.")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
db_lock = threading.Lock()

SERVICES = {
    "ig": {"name": "📸 Instagram"},
    "wb": {"name": "💼 WhatsApp Business"},
    "tg": {"name": "✈️ Telegram"},
}

COUNTRIES = {
    "id": {"name": "🇮🇩 Endonezya", "code": "6", "price": 50},
    "ph": {"name": "🇵🇭 Filipinler", "code": "4", "price": 50},
    "us": {"name": "🇺🇸 Amerika", "code": "187", "price": 150},
    "tr": {"name": "🇹🇷 Türkiye", "code": "62", "price": 600},
}

STAR_PACKAGES = [150, 300, 600, 1000]


def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    balance INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    activation_id TEXT NOT NULL,
                    service TEXT NOT NULL,
                    country TEXT NOT NULL,
                    number TEXT NOT NULL,
                    price INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'waiting',
                    sms_code TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()
        finally:
            conn.close()


def ensure_user(uid: int):
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            conn.execute(
                "INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, 0)",
                (uid,),
            )
            conn.commit()
        finally:
            conn.close()


def get_balance(uid: int) -> int:
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            row = conn.execute(
                "SELECT balance FROM users WHERE user_id = ?",
                (uid,),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()


def change_balance(uid: int, delta: int) -> int:
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            conn.execute(
                "INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, 0)",
                (uid,),
            )
            conn.execute(
                "UPDATE users SET balance = balance + ? WHERE user_id = ?",
                (delta, uid),
            )
            conn.commit()
            row = conn.execute(
                "SELECT balance FROM users WHERE user_id = ?",
                (uid,),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()


def try_deduct_balance(uid: int, price: int) -> bool:
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            conn.execute(
                "INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, 0)",
                (uid,),
            )
            cur = conn.execute(
                "UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
                (price, uid, price),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def get_user_count() -> int:
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()


def create_order(uid: int, aid: str, service: str, country: str, number: str, price: int):
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            conn.execute(
                """
                INSERT INTO orders (user_id, activation_id, service, country, number, price, status)
                VALUES (?, ?, ?, ?, ?, ?, 'waiting')
                """,
                (uid, aid, service, country, number, price),
            )
            conn.commit()
        finally:
            conn.close()


def update_order(aid: str, status: str, sms_code: str = None):
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            conn.execute(
                "UPDATE orders SET status = ?, sms_code = COALESCE(?, sms_code) WHERE activation_id = ?",
                (status, sms_code, aid),
            )
            conn.commit()
        finally:
            conn.close()


def is_admin(uid: int) -> bool:
    return uid == ADMIN_ID


def _call_api(params: dict) -> str:
    payload = {"api_key": API_KEY, **params}
    r = requests.get(BASE_URL, params=payload, timeout=15)
    r.raise_for_status()
    return r.text.strip()


def api_get_balance() -> str:
    try:
        raw = _call_api({"action": "getBalance"})
        if "ACCESS_BALANCE:" in raw:
            return raw.split(":", 1)[1].strip()
        return f"Hata: {raw}"
    except Exception as e:
        return f"Hata: {e}"


def api_buy_number(service: str, country: str) -> dict:
    try:
        raw = _call_api({
            "action": "getNumber",
            "service": service,
            "country": country,
        })
        print(f"[NUMARA ALIM]: {raw}")
        if "ACCESS_NUMBER:" in raw:
            parts = raw.split(":")
            if len(parts) >= 3:
                return {
                    "status": "ok",
                    "id": parts[1].strip(),
                    "number": parts[2].strip(),
                }
        return {"status": "error", "message": raw}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def api_test_stock(service: str, country: str) -> dict:
    """Numara veriyor mu kontrol eder; gelirse hemen iptal edip serbest bırakır."""
    res = api_buy_number(service, country)
    if res["status"] == "ok":
        aid = res["id"]
        num = res["number"]
        api_cancel_number(aid)
        return {
            "available": True,
            "message": f"Numara VERİYOR (Test: <code>+{num}</code>, ID: <code>{aid}</code> — otomatik iptal edildi)",
        }
    return {"available": False, "message": res["message"]}


def api_check_sms(aid: str) -> dict:
    try:
        raw = _call_api({"action": "getStatus", "id": aid})
        print(f"[SMS KONTROL - {aid}]: {raw}")
        upper = raw.upper()
        if "STATUS_OK:" in upper:
            return {"status": "received", "code": raw.split(":", 1)[1].strip()}
        if "STATUS_CANCEL" in upper or "ERROR" in upper or "BAD_" in upper:
            return {"status": "failed", "message": raw}
        if "WAIT" in upper:
            return {"status": "waiting"}
        m = re.search(r"\b\d{3}-?\d{3}\b|\b\d{4,8}\b", raw)
        if m:
            return {"status": "received", "code": m.group(0)}
        return {"status": "waiting"}
    except Exception:
        return {"status": "waiting"}


def api_cancel_number(aid: str):
    try:
        _call_api({"action": "setStatus", "status": "8", "id": aid})
    except Exception:
        pass


def main_menu(uid: int = 0):
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton(text="📱 Numara Al", callback_data="select_service"))
    m.add(
        types.InlineKeyboardButton(text="💰 Bakiyem", callback_data="balance"),
        types.InlineKeyboardButton(text="⭐ Yıldız Yükle", callback_data="deposit"),
    )
    if is_admin(uid):
        m.add(types.InlineKeyboardButton(text="🛠️ Admin Paneli", callback_data="admin_panel"))
    return m


def admin_menu():
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton(text="🧪 Stok / Numara Testi", callback_data="adm_test_srv"))
    m.add(types.InlineKeyboardButton(text="🏦 API Bakiyesi", callback_data="adm_bal"))
    m.add(types.InlineKeyboardButton(text="👥 Kayıtlı Kullanıcı Sayısı", callback_data="adm_users"))
    m.add(types.InlineKeyboardButton(text="🔙 Ana Menüye Dön", callback_data="back_main"))
    return m


def admin_service_menu():
    m = types.InlineKeyboardMarkup()
    for k, v in SERVICES.items():
        m.add(types.InlineKeyboardButton(text=v["name"], callback_data=f"adm_srv_{k}"))
    m.add(types.InlineKeyboardButton(text="🔙 Admin Paneline Dön", callback_data="admin_panel"))
    return m


def admin_country_menu(sk: str):
    m = types.InlineKeyboardMarkup()
    for k, v in COUNTRIES.items():
        m.add(
            types.InlineKeyboardButton(
                text=f"Test: {v['name']}",
                callback_data=f"adm_chk_{sk}_{k}",
            )
        )
    m.add(types.InlineKeyboardButton(text="🔙 Platform Seçimine Dön", callback_data="adm_test_srv"))
    return m


def deposit_menu():
    m = types.InlineKeyboardMarkup()
    for a in STAR_PACKAGES:
        m.add(types.InlineKeyboardButton(text=f"⭐ {a} Yıldız Yükle", callback_data=f"topup_{a}"))
    m.add(types.InlineKeyboardButton(text="🔙 Ana Menüye Dön", callback_data="back_main"))
    return m


def service_menu():
    m = types.InlineKeyboardMarkup()
    for k, v in SERVICES.items():
        m.add(types.InlineKeyboardButton(text=v["name"], callback_data=f"srv_{k}"))
    m.add(types.InlineKeyboardButton(text="🔙 Ana Menüye Dön", callback_data="back_main"))
    return m


def country_menu(sk: str):
    m = types.InlineKeyboardMarkup()
    for k, v in COUNTRIES.items():
        m.add(
            types.InlineKeyboardButton(
                text=f"{v['name']} - {v['price']} ⭐",
                callback_data=f"buy_{sk}_{k}",
            )
        )
    m.add(types.InlineKeyboardButton(text="🔙 Platform Seçimine Dön", callback_data="select_service"))
    return m


def get_welcome_text(u):
    bal = get_balance(u.id)
    return (
        f"👋 <b>Merhaba {u.first_name}!</b>\n\n"
        f"👺 <b>Savitar No Alma Sistemine Hoş Geldin!</b> Burada birçok ülke ve servis için "
        f"sanal numara alabilirsin. Tek yapman gereken alttaki butonlardan ne yapmak istediğini seçmek. "
        f"İyi kullanımlar dilerim! 👺\n\n"
        f"🆔 <b>Kullanıcı ID:</b> <code>{u.id}</code>\n"
        f"💰 <b>Mevcut Bakiye:</b> <code>{bal} ⭐</code>\n\n"
        f"👉🏼 Bu bot @savitar_xxq tarafından kodlanmıştır 👈🏼"
    )


def get_admin_text() -> str:
    user_count = get_user_count()
    return (
        "🛠️ <b>Savitar Admin Paneli</b>\n\n"
        f"👥 <b>SQLite Kullanıcı Sayısı:</b> <code>{user_count}</code>\n"
        "➕ <b>Bakiye Ekleme:</b> <code>/ekle ID MİKTAR</code>\n"
        "🏦 <b>API Bakiye Komutu:</b> <code>/apibakiye</code>\n\n"
        "<i>Not: Stok testi gerçek getNumber çağrısı atar; numara gelirse anında iptal edilir.</i>"
    )


@bot.message_handler(commands=["start"])
def cmd_start(m):
    ensure_user(m.from_user.id)
    bot.send_message(
        m.chat.id,
        get_welcome_text(m.from_user),
        reply_markup=main_menu(m.from_user.id),
    )


@bot.message_handler(commands=["admin"])
def cmd_admin(m):
    if not is_admin(m.from_user.id):
        return
    bot.send_message(m.chat.id, get_admin_text(), reply_markup=admin_menu())


@bot.message_handler(commands=["ekle"])
def add_bal(m):
    if not is_admin(m.from_user.id):
        return
    try:
        _, tid, amt = m.text.split()
        tid, amt = int(tid), int(amt)
        change_balance(tid, amt)
        bot.reply_to(m, f"✅ <code>{tid}</code> ID'li kullanıcıya <b>{amt} ⭐</b> eklendi.")
        bot.send_message(tid, f"🎉 Hesabınıza <b>{amt} ⭐</b> bakiye tanımlandı!")
    except Exception:
        bot.reply_to(m, "❌ Örnek: <code>/ekle 123456789 150</code>")


@bot.message_handler(commands=["apibakiye"])
def api_bal(m):
    if is_admin(m.from_user.id):
        bot.reply_to(m, f"🏦 <b>Grizzly API Bakiyeniz:</b> <code>{api_get_balance()} $</code>")


@bot.pre_checkout_query_handler(func=lambda q: True)
def checkout(q):
    bot.answer_pre_checkout_query(q.id, ok=True)


@bot.message_handler(content_types=["successful_payment"])
def got_payment(m):
    uid, paid = m.from_user.id, m.successful_payment.total_amount
    new_bal = change_balance(uid, paid)
    bot.send_message(
        m.chat.id,
        f"✅ <b>Ödeme Başarılı!</b>\n⭐ <b>{paid} Yıldız</b> yüklendi.\n💰 Bakiye: <b>{new_bal} ⭐</b>",
        reply_markup=main_menu(uid),
    )
    bot.send_message(ADMIN_ID, f"💰 <b>Yeni Yıldız Ödemesi!</b>\n👤 <code>{uid}</code> | ⭐ <b>{paid}</b>")


def wait_sms(uid: int, cid: int, aid: str, num: str, price: int):
    for _ in range(120):
        time.sleep(5)
        res = api_check_sms(aid)
        if res["status"] == "received":
            update_order(aid, "received", res["code"])
            bot.send_message(
                cid,
                f"✅ <b>SMS Geldi!</b>\n\n📱 Numara: <code>+{num}</code>\n🔑 Onay Kodu: <code>{res['code']}</code>",
            )
            return
        if res["status"] == "failed":
            update_order(aid, "failed")
            change_balance(uid, price)
            bot.send_message(
                cid,
                f"❌ <b>Aktivasyon İptal/Hata!</b>\n<code>{res['message']}</code>\n<b>{price} ⭐</b> iade edildi.",
            )
            return
    api_cancel_number(aid)
    update_order(aid, "expired_refunded")
    change_balance(uid, price)
    bot.send_message(
        cid,
        f"⏳ <b>Süre Doldu!</b>\n<code>+{num}</code> numarasına SMS gelmedi, <b>{price} ⭐</b> iade edildi.",
    )


@bot.callback_query_handler(func=lambda c: True)
def callbacks(c):
    uid, d = c.from_user.id, c.data

    if d == "admin_panel":
        if not is_admin(uid):
            bot.answer_callback_query(c.id, "Yetkisiz işlem.", show_alert=True)
            return
        bot.edit_message_text(get_admin_text(), c.message.chat.id, c.message.message_id, reply_markup=admin_menu())
    elif d == "adm_bal":
        if not is_admin(uid):
            return
        bot.answer_callback_query(c.id, f"API Bakiye: {api_get_balance()} $", show_alert=True)
    elif d == "adm_users":
        if not is_admin(uid):
            return
        bot.answer_callback_query(c.id, f"Kayıtlı kullanıcı: {get_user_count()}", show_alert=True)
    elif d == "adm_test_srv":
        if not is_admin(uid):
            return
        bot.edit_message_text(
            "🧪 <b>Stok Testi — Platform Seçin:</b>",
            c.message.chat.id,
            c.message.message_id,
            reply_markup=admin_service_menu(),
        )
    elif d.startswith("adm_srv_"):
        if not is_admin(uid):
            return
        sk = d.split("_")[2]
        bot.edit_message_text(
            f"🧪 <b>{SERVICES[sk]['name']}</b> için test edilecek ülkeyi seçin:",
            c.message.chat.id,
            c.message.message_id,
            reply_markup=admin_country_menu(sk),
        )
    elif d.startswith("adm_chk_"):
        if not is_admin(uid):
            return
        _, _, sk, ck = d.split("_")
        s_inf, c_inf = SERVICES[sk], COUNTRIES[ck]
        bot.answer_callback_query(c.id, "Test ediliyor...")
        bot.edit_message_text(
            f"⏳ <b>{s_inf['name']} - {c_inf['name']}</b> stok testi yapılıyor...",
            c.message.chat.id,
            c.message.message_id,
        )
        res = api_test_stock(sk, c_inf["code"])
        durum = "🟢 AKTİF" if res["available"] else "🔴 VERMİYOR"
        bot.edit_message_text(
            f"🧪 <b>Stok Test Sonucu</b>\n\n"
            f"📲 Platform: <b>{s_inf['name']}</b>\n"
            f"🌍 Ülke: <b>{c_inf['name']}</b>\n"
            f"📊 Durum: <b>{durum}</b>\n"
            f"📝 Detay: {res['message']}",
            c.message.chat.id,
            c.message.message_id,
            reply_markup=admin_country_menu(sk),
        )
    elif d == "back_main":
        bot.edit_message_text(
            get_welcome_text(c.from_user),
            c.message.chat.id,
            c.message.message_id,
            reply_markup=main_menu(uid),
        )
    elif d == "select_service":
        bot.edit_message_text("📲 <b>Platform Seçin:</b>", c.message.chat.id, c.message.message_id, reply_markup=service_menu())
    elif d.startswith("srv_"):
        sk = d.split("_")[1]
        bot.edit_message_text(
            f"🌍 <b>{SERVICES[sk]['name']}</b>\nÜlke seçin:",
            c.message.chat.id,
            c.message.message_id,
            reply_markup=country_menu(sk),
        )
    elif d == "balance":
        bot.answer_callback_query(c.id, f"Bakiyeniz: {get_balance(uid)} ⭐", show_alert=True)
    elif d == "deposit":
        bot.edit_message_text(
            "⭐ <b>Yüklemek İstediğiniz Yıldız Paketini Seçin:</b>",
            c.message.chat.id,
            c.message.message_id,
            reply_markup=deposit_menu(),
        )
    elif d.startswith("topup_"):
        amt = int(d.split("_")[1])
        bot.send_invoice(
            c.message.chat.id,
            "Savitar No Alma Bakiyesi",
            f"{amt} Yıldız yükleme",
            f"stars_{uid}_{amt}",
            "",
            "XTR",
            [types.LabeledPrice(label=f"{amt} Yıldız", amount=amt)],
        )
        bot.answer_callback_query(c.id)
    elif d.startswith("buy_"):
        _, sk, ck = d.split("_")
        s_inf, c_inf = SERVICES[sk], COUNTRIES[ck]
        price = c_inf["price"]
        if not try_deduct_balance(uid, price):
            bot.answer_callback_query(c.id, f"❌ Yetersiz bakiye! ({price} ⭐ gerekli)", show_alert=True)
            return
        bot.answer_callback_query(c.id)
        bot.edit_message_text(
            f"⏳ <b>{s_inf['name']} - {c_inf['name']}</b> numarası alınıyor...",
            c.message.chat.id,
            c.message.message_id,
        )
        res = api_buy_number(sk, c_inf["code"])
        if res["status"] == "ok":
            create_order(uid, res["id"], sk, ck, res["number"], price)
            bot.edit_message_text(
                f"🎉 <b>Numara Alındı!</b>\n\n📲 Platform: <b>{s_inf['name']}</b>\n🌍 Ülke: <b>{c_inf['name']}</b>\n"
                f"📱 Numara: <code>+{res['number']}</code>\n💰 Ödenen: <b>{price} ⭐</b>\n\n⏳ SMS bekleniyor (Maksimum 10 dakika)...",
                c.message.chat.id,
                c.message.message_id,
            )
            threading.Thread(
                target=wait_sms,
                args=(uid, c.message.chat.id, res["id"], res["number"], price),
                daemon=True,
            ).start()
        else:
            change_balance(uid, price)
            bot.edit_message_text(
                f"❌ <b>Numara Alınamadı!</b>\nSebep: <code>{res['message']}</code>\n<b>{price} ⭐</b> iade edildi.",
                c.message.chat.id,
                c.message.message_id,
                reply_markup=country_menu(sk),
            )


init_db()
print("Savitar No Alma Botu (Grizzly SMS + SQLite + Admin Paneli) çalışmaya başladı...")
bot.infinity_polling()
