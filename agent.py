"""The agent loop: think -> use tools -> answer, with automatic fallback between free providers."""
import asyncio
import copy
import json
import logging
import re
import time
import uuid
from datetime import datetime

from openai import AsyncOpenAI

import storage
from config import HISTORY_LIMIT, PROVIDERS, TIMEZONE
from tools import TOOL_SCHEMAS, ToolRunner

log = logging.getLogger(__name__)
MAX_STEPS = 10
COOLDOWN_SECONDS = 90

_clients = {p["name"]: AsyncOpenAI(base_url=p["base_url"], api_key=p["api_key"], timeout=90, max_retries=0)
            for p in PROVIDERS}
_cooldown_until: dict[str, float] = {}

SYSTEM_PROMPT = """أنت مساعد شخصي ذكي يعمل داخل تيليجرام. اسمك "مساعد".
- رد بنفس لغة ولهجة المستخدم (مصري لو كتب مصري). كن مختصراً وعملياً.
- استخدم الأدوات بدل التخمين: ابحث على الويب للمعلومات الحالية، اقرأ الملفات قبل الإجابة عنها.
- عندما يطلب ملفاً (Word/Excel/تقرير/جدول) أنشئه ثم أرسله بـ send_file.
- عند طلب تذكير أو مهمة تتكرر استخدم set_reminder أو schedule_daily_task، واحسب الوقت من الوقت الحالي أدناه.
- احفظ بـ save_note أي معلومة مهمة عن المستخدم أو تفضيلاته ليتذكرها لاحقاً.
- لا تخترع نتائج أدوات. إذا فشلت أداة قل ذلك بوضوح.

قواعد الموافقة (مهمة جداً):
- أي حاجة بتطلع برّا البوت (نشر بوست أو تعليق على لينكدإن، تقديم على وظيفة) لازم تتعمل كمسودة بأدوات propose_*،
  والمستخدم هو اللي يوافق بالزرار. عمرك ما تقول إن حاجة اتنشرت أو اتبعتت؛ قول إن المسودة مستنية موافقته.
- لما المستخدم يطلب تعديل مسودة، عدّلها واستخدم update_pending_action بنفس الرقم.
- لينكدإن: تقدر تنشر وتعلّق بموافقته فقط. البحث في لينكدإن بيكون في المحتوى العام بس (linkedin_search).
  مفيش وصول للفيد أو الرسايل أو الـ connections.
- الوظايف: ابحث بـ job_search، واقرأ صفحة الوظيفة بـ fetch_url، وقارنها بالـ CV بتاع المستخدم لو موجود في ملفاته،
  وجهّز رسالة تقديم مخصصة (وملف Word لو طلب)، وبعدين propose_job_application. التقديم نفسه المستخدم بيعمله من الرابط.
- تنبيهات البحث: create_search_alert بيبعت الجديد بس كل فترة. لوظايف وظّف استخدم query فيها site:wuzzuf.net/jobs/p.
- تنسيق الرد: نص عادي مع قوائم بسيطة، بدون جداول Markdown طويلة (تيليجرام لا يعرضها جيداً).

الوقت الحالي: {now} ({tz})
ملفات المستخدم: {files}
ملاحظات محفوظة عن المستخدم:
{notes}"""


def _system(chat_id: int) -> str:
    import fileutil
    files = ", ".join(f["name"] for f in fileutil.list_files(chat_id)[:30]) or "لا يوجد"
    return SYSTEM_PROMPT.format(
        now=datetime.now(TIMEZONE).strftime("%A %Y-%m-%d %H:%M"), tz=str(TIMEZONE),
        files=files, notes=storage.all_notes_brief(chat_id) or "لا يوجد")


def _for_provider(messages, provider_name):
    """Gemini needs its 'thought signatures' sent back with tool calls; other providers reject that field."""
    msgs = copy.deepcopy(messages)
    for m in msgs:
        for tc in m.get("tool_calls") or []:
            if provider_name == "Gemini":
                tc.setdefault("extra_content", {"google": {"thought_signature": "skip_thought_signature_validator"}})
            else:
                tc.pop("extra_content", None)
    return msgs


def _wait_seconds(err: Exception) -> float | None:
    """Groq says e.g. 'Please try again in 4.23s' when the per-minute limit is hit."""
    m = re.search(r"try again in ([\d.]+)\s*(ms|s)", str(err))
    if not m:
        return None
    sec = float(m.group(1)) / (1000 if m.group(2) == "ms" else 1)
    return sec if sec <= 30 else None


def _models_of(p):
    seen, out = set(), []
    for m in [p.get("working_model") or p["model"], p["model"], *p.get("backup_models", [])]:
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out


def _estimate_tokens(msgs, use_tools) -> int:
    text = json.dumps(msgs, ensure_ascii=False)
    return int(len(text) / 2.6) + (2500 if use_tools else 0)  # Arabic uses more tokens per character


def _fit(msgs, budget, use_tools):
    """Shrink a request for small-limit providers: drop old chat history, then shorten tool results."""
    if not budget or _estimate_tokens(msgs, use_tools) <= budget:
        return msgs
    msgs = copy.deepcopy(msgs)
    last_user = max(i for i, m in enumerate(msgs) if m["role"] == "user")
    while last_user > 1 and _estimate_tokens(msgs, use_tools) > budget:
        msgs.pop(1)
        last_user -= 1
    for limit in (4000, 2000, 1000, 500):
        if _estimate_tokens(msgs, use_tools) <= budget:
            break
        for m in msgs:
            if m["role"] == "tool" and len(m["content"]) > limit:
                m["content"] = m["content"][:limit] + "\n...[اتقص عشان الحجم]"
            if m["role"] == "user" and isinstance(m["content"], str) and len(m["content"]) > limit * 2:
                m["content"] = m["content"][: limit * 2] + "\n...[اتقص عشان الحجم]"
    return msgs


async def _complete(messages, use_tools=True, need_vision=False):
    """Try each provider (and its backup models) in order.
    - busy (503) / missing model (404): try the provider's next model
    - per-minute limit with a short wait: wait and retry
    - daily limit / repeated failures: rest that provider for a while and use the next one"""
    errors, resting = [], []
    for p in PROVIDERS:
        if need_vision and not p["vision"]:
            continue
        if _cooldown_until.get(p["name"], 0) > time.time():
            resting.append(p["name"])
            continue
        client = _clients[p["name"]]
        msgs = _fit(_for_provider(messages, p["name"]), p.get("max_input_tokens"), use_tools)
        rate_limited, last_err = False, ""
        for model in _models_of(p):
            for attempt in range(3):
                try:
                    kwargs = {"model": model, "messages": msgs, "temperature": 0.4}
                    if use_tools:
                        kwargs["tools"] = TOOL_SCHEMAS
                    resp = await client.chat.completions.create(**kwargs)
                    if not resp.choices:
                        raise RuntimeError("empty response")
                    p["working_model"] = model
                    return resp.choices[0].message, p["name"]
                except Exception as e:  # noqa: BLE001
                    status = getattr(e, "status_code", None)
                    last_err = str(e).lower()
                    log.warning("provider %s/%s failed (%s): %s", p["name"], model, status, str(e)[:300])
                    wait = _wait_seconds(e) if status == 429 else None
                    if wait is not None and attempt < 2:
                        log.info("waiting %.1fs for %s rate limit", wait + 1, p["name"])
                        await asyncio.sleep(wait + 1)
                        continue
                    if status in (500, 502, 503) and attempt == 0:
                        await asyncio.sleep(2)
                        continue
                    errors.append(f"{p['name']}/{model}: {status or type(e).__name__}")
                    if status in (429, 413):
                        rate_limited = True
                    break
            if rate_limited and "model" not in last_err:
                break  # account-wide limit: other models of this provider won't help
        # This provider failed on every model: rest it so the next messages don't wait on it.
        _cooldown_until[p["name"]] = time.time() + (COOLDOWN_SECONDS if rate_limited else 300)
    if not errors and resting:
        raise RuntimeError("المزودين واصلين للحد مؤقتاً، جرّب كمان دقيقة.")
    raise RuntimeError("كل المزودين مش متاحين حالياً (" + "; ".join(errors or ["مفيش مفاتيح في .env"]) + ")")


async def run_agent(chat_id: int, user_text: str, app, save_history: bool = True,
                    image_data_url: str | None = None) -> str:
    runner = ToolRunner(chat_id, app)
    history = storage.get_history(chat_id, HISTORY_LIMIT) if save_history else []
    user_content = user_text
    if image_data_url:
        user_content = [{"type": "text", "text": user_text},
                        {"type": "image_url", "image_url": {"url": image_data_url}}]
    messages = [{"role": "system", "content": _system(chat_id)}, *history,
                {"role": "user", "content": user_content}]

    answer = None
    for _ in range(MAX_STEPS):
        msg, provider = await _complete(messages, need_vision=bool(image_data_url))
        if not msg.tool_calls:
            answer = (msg.content or "").strip() or "تمام ✅"
            break
        calls = []
        for tc in msg.tool_calls:
            call = tc.model_dump(exclude_none=True)  # keeps Gemini's extra_content (thought signature)
            call["id"] = tc.id or f"call_{uuid.uuid4().hex[:8]}"
            call["type"] = "function"
            call["function"] = {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}
            calls.append(call)
        messages.append({"role": "assistant", "content": msg.content or "", "tool_calls": calls})
        for c in calls:
            try:
                args = json.loads(c["function"]["arguments"]) or {}
            except json.JSONDecodeError:
                args = {}
            log.info("[%s] tool %s %s", provider, c["function"]["name"], str(args)[:200])
            result = await runner.run(c["function"]["name"], args)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
    if answer is None:
        answer = "وصلت للحد الأقصى من الخطوات في الطلب ده. جرّب تقسّمه لطلبات أصغر."

    if save_history:
        storage.add_message(chat_id, "user", user_text)
        storage.add_message(chat_id, "assistant", answer)
    return answer


async def summarize(prompt: str) -> str:
    """A single answer without tools (used by search alerts)."""
    msg, _ = await _complete([{"role": "user", "content": prompt}], use_tools=False)
    return (msg.content or "").strip()
