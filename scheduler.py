"""Reminders and recurring daily tasks (automation), kept in the database so they survive restarts."""
import logging
from datetime import datetime, time as dtime

from telegram.ext import Application, ContextTypes

import storage
from config import TIMEZONE

log = logging.getLogger(__name__)


def _to_html(text: str) -> str:
    """Turn the model's light markdown (**bold**, # headings, `code`) into Telegram HTML."""
    import html
    import re
    t = html.escape(text)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", t)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    t = re.sub(r"(?m)^(\s*)[*-]\s+", r"\1• ", t)
    return t


async def send_long(bot, chat_id: int, text: str):
    """Telegram messages are limited to 4096 characters, so long replies are split."""
    text = text or "..."
    while text:
        cut = 3500
        if len(text) > cut:
            nl = text.rfind("\n", 0, cut)
            cut = nl if nl > 1000 else cut
        part = text[:cut]
        try:
            await bot.send_message(chat_id, _to_html(part), parse_mode="HTML", disable_web_page_preview=True)
        except Exception:  # noqa: BLE001  (bad formatting -> send as plain text)
            await bot.send_message(chat_id, part, disable_web_page_preview=True)
        text = text[cut:].lstrip("\n")


def _name(job_id: int) -> str:
    return f"job-{job_id}"


async def _reminder_cb(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    await context.bot.send_message(data["chat_id"], f"⏰ تذكير: {data['text']}")
    storage.deactivate_job(data["id"])


async def _daily_cb(context: ContextTypes.DEFAULT_TYPE):
    from agent import run_agent  # imported here to avoid a circular import
    data = context.job.data
    try:
        prompt = ("[مهمة مجدولة تلقائية - نفّذها الآن وأرسل النتيجة مباشرة بدون أسئلة]\n"
                  f"{data['text']}")
        reply = await run_agent(data["chat_id"], prompt, context.application, save_history=False)
        await send_long(context.bot, data["chat_id"], f"🔁 مهمة يومية #{data['id']}\n\n{reply}")
    except Exception as e:  # noqa: BLE001
        log.exception("daily task failed")
        await context.bot.send_message(data["chat_id"], f"⚠️ المهمة اليومية #{data['id']} فشلت: {e}")


def schedule_job(app: Application, job: dict) -> str:
    """Register a job row (from storage) with the scheduler. Returns a human description."""
    jq = app.job_queue
    data = {"id": job["id"], "chat_id": job["chat_id"], "text": job["text"]}
    spec = job["spec"]
    if job["kind"] == "reminder":
        when = datetime.fromisoformat(spec["when"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=TIMEZONE)
        if when <= datetime.now(TIMEZONE):
            # Missed while the bot was off: fire in a few seconds.
            jq.run_once(_reminder_cb, when=5, data=data, name=_name(job["id"]))
        else:
            jq.run_once(_reminder_cb, when=when, data=data, name=_name(job["id"]))
        return when.strftime("%Y-%m-%d %H:%M")
    if job["kind"] == "daily":
        hh, mm = map(int, spec["time"].split(":"))
        days = tuple(spec.get("days") or range(7))
        jq.run_daily(_daily_cb, time=dtime(hh, mm, tzinfo=TIMEZONE), days=days,
                     data=data, name=_name(job["id"]))
        return f"كل يوم الساعة {spec['time']}"
    raise ValueError("نوع مهمة غير معروف")


def cancel_job(app: Application, chat_id: int, job_id: int) -> bool:
    ok = storage.deactivate_job(job_id, chat_id)
    for j in app.job_queue.get_jobs_by_name(_name(job_id)):
        j.schedule_removal()
    return ok


def restore_all(app: Application):
    n = 0
    for job in storage.list_jobs():
        try:
            schedule_job(app, job)
            n += 1
        except Exception:  # noqa: BLE001
            log.exception("could not restore job %s", job["id"])
    log.info("restored %d scheduled jobs", n)


# ---------- search alerts ----------
def _alert_name(alert_id: int) -> str:
    return f"alert-{alert_id}"


async def run_alert(app, alert: dict, manual: bool = False) -> str | None:
    """Search, keep only results not seen before, summarize them. Returns the message or None."""
    from agent import summarize
    from tools import search_items
    items = await search_items(alert["query"], recent=True)
    first_run = not storage.alert_has_seen(alert["id"])
    new_urls = storage.filter_unseen(alert["id"], [i["url"] for i in items])
    new = [i for i in items if i["url"] in new_urls]
    storage.mark_seen(alert["id"], [i["url"] for i in items])
    if not new:
        return "مفيش جديد من آخر مرة." if manual else None
    new = new[:8]
    listing = "\n".join(f"- {i['title']}\n  {i['snippet']}\n  {i['url']}" for i in new)
    summary = await summarize(
        f"دي نتائج بحث جديدة لتنبيه بعنوان «{alert['label']}» (البحث: {alert['query']}).\n"
        "لخّصها للمستخدم بالمصري في نقط قصيرة: كل نتيجة في سطر أو اتنين، وبعدها الرابط. "
        "اتجاهل النتائج اللي مالهاش علاقة بالموضوع. ولو مفيش حاجة مفيدة اكتب: NOTHING\n\n" + listing)
    if summary.strip() == "NOTHING":
        return "مفيش جديد مهم." if manual else None
    head = "🔔 أول نتائج للتنبيه" if first_run else "🔔 جديد في التنبيه"
    return f"{head} #{alert['id']}: {alert['label']}\n\n{summary}"


async def _alert_cb(context: ContextTypes.DEFAULT_TYPE):
    alert = context.job.data
    try:
        msg = await run_alert(context.application, alert)
        if msg:
            await send_long(context.bot, alert["chat_id"], msg)
    except Exception:  # noqa: BLE001
        log.exception("alert %s failed", alert["id"])


def schedule_alert(app: Application, alert: dict, first_seconds: int = 30):
    app.job_queue.run_repeating(_alert_cb, interval=float(alert["every_hours"]) * 3600,
                                first=first_seconds, data=alert, name=_alert_name(alert["id"]))


def cancel_alert(app: Application, chat_id: int, alert_id: int) -> bool:
    ok = storage.deactivate_alert(alert_id, chat_id)
    for j in app.job_queue.get_jobs_by_name(_alert_name(alert_id)):
        j.schedule_removal()
    return ok


def restore_alerts(app: Application):
    for i, a in enumerate(storage.list_alerts()):
        schedule_alert(app, a, first_seconds=120 + i * 60)  # spread out after a restart


# ---------- LinkedIn token expiry reminder ----------
async def _linkedin_check(context: ContextTypes.DEFAULT_TYPE):
    import linkedin
    from config import ALLOWED_USER_IDS
    if not storage.get_setting("li_token"):
        return
    left = linkedin.days_left()
    if left in (5, 1) or left == 0:
        for uid in ALLOWED_USER_IDS:
            await context.bot.send_message(
                uid, f"🔑 تسجيل دخول لينكدإن هينتهي خلال {left} يوم. ابعت /linkedin_login عشان تجدده.")


def schedule_maintenance(app: Application):
    app.job_queue.run_daily(_linkedin_check, time=dtime(10, 0, tzinfo=TIMEZONE), name="li-check")
