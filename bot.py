"""Telegram bot entry point. Run:  python bot.py"""
import asyncio
import base64
import logging

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import approvals
import fileutil
import linkedin
import scheduler
from scheduler import send_long
import storage
from agent import run_agent
from config import ALLOWED_USER_IDS, PROVIDERS, TELEGRAM_BOT_TOKEN

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

HELP = """أهلاً! أنا مساعدك الشخصي 🤖

تقدر تكلمني عادي، وكمان تقدر:
📄 تبعتلي PDF أو Word أو Excel وتسألني عنه، أو تطلب ألخّصه
📝 تطلب أعملك ملف Word أو Excel (تقرير، جدول، ميزانية...)
🔎 تسألني عن أي حاجة محتاجة بحث على النت
⏰ تقولي "فكرني بكرة 9 الصبح بالاجتماع"
🔁 تقولي "كل يوم 8 الصبح ابعتلي ملخص أخبار التكنولوجيا"
🧠 تقولي "افتكر إن ..." وأنا هحفظها
🖼 تبعتلي صورة وتسألني عنها
💼 "دوّرلي على وظايف Python في القاهرة على وظّف" ← وأجهزلك رسالة تقديم مخصصة
📢 "اكتبلي بوست لينكدإن عن ..." ← يتنشر بعد ما توافق بس
🔔 "نبهني بأي وظيفة جديدة Data Analyst على وظّف" أو "تابعلي أخبار ..."

🔒 أي حاجة بتطلع برّا (نشر، تعليق، تقديم) بتجيلك الأول بزراير ✅ نفّذ / ✏️ عدّل / ❌ إلغاء

الأوامر:
/tasks التذكيرات والمهام المجدولة
/alerts تنبيهات البحث
/linkedin_login ربط لينكدإن
/files ملفاتك
/reset أبدأ محادثة جديدة (الملاحظات والملفات بتفضل)
/id رقمك على تيليجرام"""


def allowed(update: Update) -> bool:
    return update.effective_user and update.effective_user.id in ALLOWED_USER_IDS


async def deny(update: Update):
    await update.effective_message.reply_text(
        f"🔒 البوت ده خاص.\nرقمك: {update.effective_user.id}\n"
        "لو ده البوت بتاعك، حط الرقم ده في ALLOWED_USER_IDS في ملف .env وأعد تشغيل البوت.")


async def _keep_typing(bot, chat_id, stop: asyncio.Event):
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=4)
        except asyncio.TimeoutError:
            pass


async def _handle(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, image_data_url=None):
    chat_id = update.effective_chat.id
    stop = asyncio.Event()
    typing = asyncio.create_task(_keep_typing(context.bot, chat_id, stop))
    try:
        reply = await run_agent(chat_id, text, context.application, image_data_url=image_data_url)
    except Exception as e:  # noqa: BLE001
        log.exception("agent failed")
        reply = f"⚠️ حصلت مشكلة: {e}"
    finally:
        stop.set()
        await typing
    await send_long(context.bot, chat_id, reply)


# ---------- handlers ----------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await update.message.reply_text(HELP)


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"رقمك: {update.effective_user.id}")


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    storage.clear_history(update.effective_chat.id)
    await update.message.reply_text("🧹 بدأنا محادثة جديدة.")


async def cmd_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    jobs = storage.list_jobs(update.effective_chat.id)
    if not jobs:
        return await update.message.reply_text("مفيش تذكيرات أو مهام مجدولة.")
    lines = []
    for j in jobs:
        when = j["spec"].get("when") or f"يومياً {j['spec']['time']}"
        icon = "⏰" if j["kind"] == "reminder" else "🔁"
        lines.append(f"{icon} #{j['id']} | {when}\n   {j['text'][:150]}")
    await update.message.reply_text("\n".join(lines) + "\n\nللإلغاء: اكتب مثلاً \"الغي المهمة 3\"")


async def cmd_files(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    files = fileutil.list_files(update.effective_chat.id)
    await update.message.reply_text(
        "\n".join(f"📎 {f['name']} ({f['size_kb']} KB)" for f in files) if files else "مفيش ملفات لسه.")


async def cmd_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    alerts = storage.list_alerts(update.effective_chat.id)
    if not alerts:
        return await update.message.reply_text("مفيش تنبيهات بحث. قولّي مثلاً: «نبهني بأي وظيفة جديدة ...»")
    await update.message.reply_text("\n".join(
        f"🔔 #{a['id']} {a['label']} (كل {a['every_hours']:g} ساعة)\n   {a['query']}" for a in alerts)
        + "\n\nللإلغاء: «امسح التنبيه 2»")


async def cmd_linkedin_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    if not linkedin.configured():
        return await update.message.reply_text(
            "لازم الأول تحط LINKEDIN_CLIENT_ID و LINKEDIN_CLIENT_SECRET في ملف .env (الخطوات في README).")
    await update.message.reply_text(
        "1️⃣ افتح الرابط ده ووافق:\n" + linkedin.login_url() +
        "\n\n2️⃣ هيحوّلك لصفحة مش هتفتح (localhost)، وده طبيعي.\n"
        "3️⃣ انسخ الرابط كامل من شريط العنوان وابعتهولي هنا.", disable_web_page_preview=True)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    text = update.message.text
    # LinkedIn login: the user pastes the redirect URL
    if "code=" in text and "state=" in text and text.strip().startswith(("http://localhost", "https://localhost",
                                                                          linkedin.LINKEDIN_REDIRECT_URI)):
        try:
            name = await linkedin.finish_login(text)
            return await update.message.reply_text(f"✅ لينكدإن اتربط: {name}\nصالح لمدة {linkedin.days_left()} يوم.")
        except Exception as e:  # noqa: BLE001
            return await update.message.reply_text(f"⚠️ {e}")
    # Editing a pending draft
    editing = context.user_data.pop("editing_action", None)
    if editing:
        a = storage.get_action(editing)
        if a and a["status"] == "pending":
            text = (f"[المستخدم عاوز يعدّل المسودة #{editing} ({a['kind']})]\n"
                    f"النص الحالي:\n{a['payload'].get('text', '')}\n\n"
                    f"طلب التعديل: {text}\n"
                    f"عدّل النص واستدعِ update_pending_action بـ action_id={editing}.")
    await _handle(update, context, text)


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    doc = update.message.document
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        return await update.message.reply_text("الملف أكبر من 20 ميجا، وده حد تيليجرام للبوتات.")
    path = fileutil.safe_path(update.effective_chat.id, doc.file_name or "file")
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(str(path))
    caption = update.message.caption or "لخّص الملف ده باختصار وقولّي أهم النقاط."
    await _handle(update, context, f"[رفع المستخدم ملفاً باسم: {path.name}]\n{caption}")


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    if not any(p["vision"] for p in PROVIDERS):
        return await update.message.reply_text("تحليل الصور محتاج GEMINI_API_KEY في ملف .env")
    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    data = bytes(await tg_file.download_as_bytearray())
    path = fileutil.safe_path(update.effective_chat.id, f"photo_{photo.file_unique_id}.jpg")
    path.write_bytes(data)
    url = "data:image/jpeg;base64," + base64.b64encode(data).decode()
    caption = update.message.caption or "إيه اللي في الصورة دي؟ لو فيها نص اكتبهولي."
    await _handle(update, context, caption, image_data_url=url)


async def on_other(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return await deny(update)
    await update.message.reply_text("لسه مش بفهم النوع ده من الرسائل. ابعتلي نص أو ملف أو صورة.")


async def post_init(app: Application):
    scheduler.restore_all(app)
    scheduler.restore_alerts(app)
    scheduler.schedule_maintenance(app)
    await app.bot.set_my_commands([
        ("start", "المساعدة"), ("tasks", "التذكيرات والمهام"), ("alerts", "تنبيهات البحث"),
        ("files", "ملفاتي"), ("linkedin_login", "ربط لينكدإن"), ("reset", "محادثة جديدة"), ("id", "رقمي"),
    ])
    log.info("Bot ready. Providers: %s", [p["name"] for p in PROVIDERS])


def start_health_server():
    """Hosting sites like Render need a web page to visit; visiting it also keeps the bot awake."""
    import os
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    port = os.getenv("PORT")
    if not port:
        return

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("البوت شغال ✅".encode())

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = HTTPServer(("0.0.0.0", int(port)), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("health page on port %s", port)


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("❌ حط TELEGRAM_BOT_TOKEN في ملف .env")
    if not PROVIDERS:
        raise SystemExit("❌ حط مفتاح واحد على الأقل (GEMINI_API_KEY أو GROQ_API_KEY أو OPENROUTER_API_KEY) في .env")
    if not ALLOWED_USER_IDS:
        log.warning("ALLOWED_USER_IDS فاضي: البوت هيرد على أي حد برقمه بس. ابعتله /id وحط رقمك في .env")

    start_health_server()
    app = (Application.builder().token(TELEGRAM_BOT_TOKEN).post_init(post_init)
           .concurrent_updates(True).build())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("tasks", cmd_tasks))
    app.add_handler(CommandHandler("files", cmd_files))
    app.add_handler(CommandHandler("alerts", cmd_alerts))
    app.add_handler(CommandHandler("linkedin_login", cmd_linkedin_login))
    app.add_handler(CallbackQueryHandler(approvals.on_callback, pattern=r"^act:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(~filters.COMMAND, on_other))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
