"""Every action that leaves the bot (LinkedIn post/comment, job application) waits for the user's tap."""
import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import linkedin
import storage

log = logging.getLogger(__name__)

TITLES = {
    "linkedin_post": "📢 بوست لينكدإن",
    "linkedin_comment": "💬 تعليق على لينكدإن",
    "job_application": "💼 تقديم على وظيفة",
}


def _card_text(action: dict) -> str:
    p = action["payload"]
    parts = [f"<b>{TITLES.get(action['kind'], action['kind'])} — مسودة #{action['id']}</b>"]
    if action["kind"] == "linkedin_comment":
        parts.append(f"على البوست: {html.escape(p['post_url'])}")
    if action["kind"] == "job_application":
        parts.append(f"<b>{html.escape(p.get('job_title', ''))}</b> — {html.escape(p.get('company', ''))}")
        parts.append(f"الرابط: {html.escape(p['job_url'])}")
        if p.get("files"):
            parts.append("الملفات المرفقة: " + ", ".join(html.escape(f) for f in p["files"]))
        if p.get("notes"):
            parts.append(html.escape(p["notes"]))
    if p.get("text"):
        label = "رسالة التقديم:" if action["kind"] == "job_application" else "النص:"
        parts.append(f"\n{label}\n<blockquote>{html.escape(p['text'][:3300])}</blockquote>")
    if action["kind"] == "job_application":
        parts.append("التقديم بيتم منك انت على صفحة الوظيفة (وظّف ولينكدإن مش بيسمحوا للبوتات تقدّم). "
                     "افتح الرابط، قدّم، وبعدين دوس «قدّمت» عشان أسجّلها.")
    else:
        parts.append("مش هيتنشر حاجة غير لما تدوس ✅")
    return "\n".join(parts)


def _keyboard(action: dict) -> InlineKeyboardMarkup:
    aid = action["id"]
    if action["kind"] == "job_application":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔗 افتح صفحة التقديم", url=action["payload"]["job_url"])],
            [InlineKeyboardButton("✅ قدّمت", callback_data=f"act:ok:{aid}"),
             InlineKeyboardButton("✏️ عدّل", callback_data=f"act:edit:{aid}"),
             InlineKeyboardButton("❌ إلغاء", callback_data=f"act:no:{aid}")],
        ])
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ نفّذ", callback_data=f"act:ok:{aid}"),
        InlineKeyboardButton("✏️ عدّل", callback_data=f"act:edit:{aid}"),
        InlineKeyboardButton("❌ إلغاء", callback_data=f"act:no:{aid}"),
    ]])


async def propose(app, chat_id: int, kind: str, payload: dict) -> int:
    aid = storage.add_action(chat_id, kind, payload)
    await send_card(app.bot, storage.get_action(aid))
    return aid


async def send_card(bot, action: dict):
    await bot.send_message(action["chat_id"], _card_text(action), parse_mode="HTML",
                           reply_markup=_keyboard(action), disable_web_page_preview=True)


async def _execute(action: dict) -> str:
    p = action["payload"]
    if action["kind"] == "linkedin_post":
        url = await linkedin.create_post(p["text"])
        return f"✅ اتنشر على لينكدإن:\n{url}"
    if action["kind"] == "linkedin_comment":
        try:
            await linkedin.create_comment(p["post_url"], p["text"])
            return f"✅ التعليق اتنشر:\n{p['post_url']}"
        except linkedin.LinkedInError as e:
            # LinkedIn sometimes limits comments on other people's posts for personal apps.
            return (f"⚠️ لينكدإن مسمحش بالتعليق من البوت ({e}).\n"
                    f"انسخ التعليق ده وحطه بنفسك:\n\n{p['text']}\n\n{p['post_url']}")
    if action["kind"] == "job_application":
        storage.add_note(action["chat_id"],
                         f"قدّمت على وظيفة: {p.get('job_title', '')} - {p.get('company', '')} - {p['job_url']}")
        return "✅ اتسجّلت في الوظايف اللي قدّمت عليها. بالتوفيق! 🍀"
    raise ValueError("نوع غير معروف")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from config import ALLOWED_USER_IDS
    q = update.callback_query
    if q.from_user.id not in ALLOWED_USER_IDS:
        return await q.answer("مش مسموح", show_alert=True)
    _, op, aid = q.data.split(":")
    action = storage.get_action(int(aid))
    if not action or action["chat_id"] != q.message.chat_id:
        return await q.answer("المسودة دي مش موجودة")
    if action["status"] != "pending":
        await q.answer(f"المسودة دي حالتها: {action['status']}")
        return await q.edit_message_reply_markup(None)

    if op == "no":
        storage.finish_action(action["id"], "cancelled")
        await q.answer("اتلغت")
        return await q.edit_message_text(_card_text(action) + "\n\n❌ <b>اتلغت</b>", parse_mode="HTML",
                                         disable_web_page_preview=True)
    if op == "edit":
        context.user_data["editing_action"] = action["id"]
        await q.answer()
        return await q.message.reply_text(
            f"✏️ قولّي عاوز تعدّل إيه في المسودة #{action['id']}، "
            "مثلاً «خليه أقصر» أو «زوّد هاشتاجات»، أو ابعت النص الجديد كامل.")
    if op == "ok":
        if not storage.claim_action(action["id"]):
            return await q.answer("بيتنفّذ بالفعل")
        await q.answer("جاري التنفيذ...")
        await q.edit_message_reply_markup(None)
        try:
            result = await _execute(action)
            storage.finish_action(action["id"], "done", result)
        except Exception as e:  # noqa: BLE001
            log.exception("action failed")
            storage.finish_action(action["id"], "pending", str(e))  # keep it so the user can retry
            await q.message.reply_text(f"⚠️ فشل التنفيذ: {e}\nالمسودة لسه موجودة، تقدر تجرب تاني:")
            return await send_card(context.bot, storage.get_action(action["id"]))
        await q.message.reply_text(result)
