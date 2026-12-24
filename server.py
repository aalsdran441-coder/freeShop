from datetime import datetime, timezone
import os
import random
import sqlite3
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

BOT_TOKEN = os.getenv("BOT_TOKEN", "9205614867:AAFpAaCQTAc2RzVLY9uo6_jwVfjoPona0p4")
ACCOUNTS_CHANNEL = os.getenv("ACCOUNTS_CHANNEL", "@vip_nn3")
ORDERS_CHANNEL = os.getenv("ORDERS_CHANNEL", "@vip_ee1")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "vip_aa18").lstrip("@").lower()
ADMIN_KEY = os.getenv("ADMIN_KEY", "medispy-admin-key")
DB_PATH = os.getenv("DB_PATH", "medispy.db")

app = FastAPI(title="MediSpy Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

tg_bot = Bot(token=BOT_TOKEN)
tg_app: Application | None = None


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_code INTEGER PRIMARY KEY CHECK(user_code BETWEEN 1 AND 99999),
                provider TEXT NOT NULL,
                email TEXT NOT NULL,
                password TEXT NOT NULL,
                UNIQUE(provider, email)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_code INTEGER NOT NULL,
                user_account TEXT NOT NULL,
                player_id TEXT NOT NULL,
                pack_name TEXT NOT NULL,
                price TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                tg_message_id INTEGER
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()


def alloc_user_code(conn: sqlite3.Connection) -> int:
    used = {r["user_code"] for r in conn.execute("SELECT user_code FROM users").fetchall()}
    if len(used) >= 99999:
        raise RuntimeError("No free user_code in 1..99999")
    while True:
        code = random.randint(1, 99999)
        if code not in used:
            return code


class AuthReq(BaseModel):
    provider: str
    email: str
    password: str


class OrderReq(BaseModel):
    user_code: int
    user_account: str
    player_id: str
    pack_name: str
    price: str


class DecisionReq(BaseModel):
    status: str  # "done" | "rejected"


@app.post("/api/auth")
async def auth(req: AuthReq):
    provider = req.provider.strip()
    email = req.email.strip().lower()
    if not provider or not email or len(req.password) < 4:
        raise HTTPException(status_code=400, detail="بيانات الدخول غير مكتملة")

    with get_db() as conn:
        row = conn.execute(
            "SELECT user_code FROM users WHERE provider=? AND email=?",
            (provider, email),
        ).fetchone()

        if row:
            user_code = row["user_code"]
        else:
            user_code = alloc_user_code(conn)
            conn.execute(
                "INSERT INTO users (user_code, provider, email, password) VALUES (?, ?, ?, ?)",
                (user_code, provider, email, req.password),
            )
            conn.commit()

            msg = (
                "🔐 تسجيل حساب جديد\n"
                f"رقم المستخدم: {user_code}\n"
                f"النوع: {provider}\n"
                f"الإيميل: {email}\n"
                f"كلمة السر: {req.password}"
            )
            await tg_bot.send_message(chat_id=ACCOUNTS_CHANNEL, text=msg)

    return {"user_code": user_code, "provider": provider, "email": email}


@app.post("/api/orders")
async def create_order(req: OrderReq):
    if not req.player_id.isdigit() or not (6 <= len(req.player_id) <= 15):
        raise HTTPException(status_code=400, detail="ID اللاعب غير صالح")

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO orders (user_code, user_account, player_id, pack_name, price, status)
            VALUES (?, ?, ?, ?, ?, 'pending')
            """,
            (req.user_code, req.user_account, req.player_id, req.pack_name, req.price),
        )
        order_id = cur.lastrowid
        conn.commit()

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ موافقة", callback_data=f"approve:{order_id}"),
        InlineKeyboardButton("❌ رفض", callback_data=f"reject:{order_id}"),
    ]])
    text = (
        "🛒 طلب شحن جديد\n"
        f"الأدمن المسؤول: @{ADMIN_USERNAME}\n"
        f"رقم الطلب: #{order_id}\n"
        f"المستخدم: {req.user_account} (#{req.user_code})\n"
        f"ID اللاعب: {req.player_id}\n"
        f"المنتج: {req.pack_name} ({req.price})\n"
        "الحالة: قيد التنفيذ"
    )
    sent = await tg_bot.send_message(chat_id=ORDERS_CHANNEL, text=text, reply_markup=keyboard)

    with get_db() as conn:
        conn.execute("UPDATE orders SET tg_message_id=? WHERE id=?", (sent.message_id, order_id))
        conn.commit()

    return {"id": order_id, "status": "pending"}


@app.get("/api/orders")
def list_orders():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


@app.get("/api/orders/{order_id}/logs")
def order_logs(order_id: int, x_admin_key: str | None = Header(default=None)):
    if x_admin_key != ADMIN_KEY:
        raise HTTPException(status_code=401, detail="غير مصرح للأدمن")
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, order_id, action, actor, created_at FROM order_logs WHERE order_id=? ORDER BY id DESC",
            (order_id,),
        ).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/orders/{order_id}/decision")
async def decide_order(
    order_id: int,
    req: DecisionReq,
    x_admin_key: str | None = Header(default=None),
):
    if x_admin_key != ADMIN_KEY:
        raise HTTPException(status_code=401, detail="غير مصرح للأدمن")
    if req.status not in ("done", "rejected"):
        raise HTTPException(status_code=400, detail="حالة غير صالحة")

    with get_db() as conn:
        row = conn.execute(
            "SELECT status, tg_message_id FROM orders WHERE id=?",
            (order_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="الطلب غير موجود")
        if row["status"] != "pending":
            raise HTTPException(status_code=409, detail="تم حسم هذا الطلب مسبقاً")

        conn.execute("UPDATE orders SET status=? WHERE id=?", (req.status, order_id))
        conn.execute(
            "INSERT INTO order_logs (order_id, action, actor, created_at) VALUES (?, ?, ?, ?)",
            (order_id, req.status, f"admin:{ADMIN_USERNAME}", datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        msg_id = row["tg_message_id"]

    label = "مكتمل ✅" if req.status == "done" else "مرفوض ❌"
    if msg_id:
        try:
            await tg_bot.edit_message_reply_markup(chat_id=ORDERS_CHANNEL, message_id=msg_id, reply_markup=None)
            await tg_bot.send_message(
                chat_id=ORDERS_CHANNEL,
                text=f"تحديث الطلب #{order_id}: {label} (بواسطة @{ADMIN_USERNAME})",
            )
        except Exception:
            pass
    return {"id": order_id, "status": req.status}


@app.get("/")
def index_page():
    return FileResponse("index.html")


@app.get("/admin")
def admin_page():
    return FileResponse("admin.html")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"🤖 بوت MediSpy متصل. الأدمن: @{ADMIN_USERNAME}")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    actor_username = (q.from_user.username or "").lower()
    if actor_username != ADMIN_USERNAME:
        await q.answer("هذا الزر مخصص للأدمن @vip_aa18 فقط.", show_alert=True)
        return

    await q.answer()
    action, sid = q.data.split(":", 1)
    status = "done" if action == "approve" else "rejected"
    order_id = int(sid)

    with get_db() as conn:
        row = conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            await q.message.reply_text(f"الطلب #{order_id} غير موجود.")
            return
        if row["status"] != "pending":
            await q.message.reply_text(f"الطلب #{order_id} تم حسمه مسبقاً ({row['status']}).")
            return

        conn.execute("UPDATE orders SET status=? WHERE id=?", (status, order_id))
        conn.execute(
            "INSERT INTO order_logs (order_id, action, actor, created_at) VALUES (?, ?, ?, ?)",
            (order_id, status, f"tg:@{actor_username}", datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()

    label = "تم التنفيذ ✅" if status == "done" else "تم الرفض ❌"
    await q.edit_message_reply_markup(reply_markup=None)
    await q.message.reply_text(f"الطلب #{order_id}: {label} بواسطة @{actor_username}")


@app.on_event("startup")
async def on_startup():
    global tg_app
    init_db()
    tg_app = Application.builder().token(BOT_TOKEN).build()
    tg_app.add_handler(CommandHandler("start", start_cmd))
    tg_app.add_handler(CallbackQueryHandler(on_callback))
    await tg_app.initialize()
    await tg_app.start()
    await tg_app.updater.start_polling(drop_pending_updates=True)


@app.on_event("shutdown")
async def on_shutdown():
    if tg_app:
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()
