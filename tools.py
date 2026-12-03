"""Tools the agent can use, described for the model and implemented here."""
import asyncio
import json
import logging
from datetime import datetime, timedelta

import httpx
from bs4 import BeautifulSoup

import fileutil
import scheduler
import storage
from config import TIMEZONE

log = logging.getLogger(__name__)


def _ddg(kind: str, query: str, max_results: int, timelimit: str | None):
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS
    fn = DDGS().news if kind == "news" else DDGS().text
    try:
        return list(fn(query, max_results=max_results, timelimit=timelimit) or [])
    except Exception as e:  # noqa: BLE001
        log.warning("search %s failed: %s", kind, e)
        return []


async def search_items(query: str, recent: bool = False, max_results: int = 10, news: bool | None = None):
    """Web (+ news) search, de-duplicated. recent=True limits to the past week."""
    tl = "w" if recent else None
    tasks = [asyncio.to_thread(_ddg, "text", query, max_results, tl)]
    if news if news is not None else (recent and "site:" not in query):
        tasks.append(asyncio.to_thread(_ddg, "news", query, max_results, tl))
    out, seen = [], set()
    for batch in await asyncio.gather(*tasks):
        for r in batch:
            url = r.get("href") or r.get("url")
            if url and url not in seen:
                seen.add(url)
                out.append({"title": r.get("title", ""), "url": url,
                            "snippet": (r.get("body") or r.get("excerpt") or "")[:300],
                            **({"date": r["date"]} if r.get("date") else {})})
    return out


SITE_FILTERS = {
    "wuzzuf": "site:wuzzuf.net/jobs/p",
    "linkedin": "site:linkedin.com/jobs/view",
    "bayt": "site:bayt.com/en/egypt/jobs",
}


def _fn(name, description, properties=None, required=None):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": required or []},
    }}


TOOL_SCHEMAS = [
    _fn("web_search", "Search the web (and news) for current information. Returns titles, links and snippets. "
                      "For a good answer, search, then fetch_url the 2-3 best results and summarize with links.",
        {"query": {"type": "string"},
         "max_results": {"type": "integer", "description": "1-10, default 6"},
         "recent": {"type": "boolean", "description": "only results from the past week (adds news)"}},
        ["query"]),
    _fn("fetch_url", "Download a web page and return its readable text.",
        {"url": {"type": "string"}}, ["url"]),
    _fn("list_files", "List the user's files (uploaded by the user or created by you)."),
    _fn("read_file", "Read the text of a user file (pdf, docx, xlsx, csv, txt, md...). "
                     "Long files are returned in parts: use offset to continue.",
        {"filename": {"type": "string"}, "offset": {"type": "integer", "description": "character offset, default 0"}},
        ["filename"]),
    _fn("create_document", "Create a Word (.docx), Markdown (.md) or text (.txt) file. "
                           "Content may use simple markdown: # headings, - bullets, 1. numbers, **bold**, | tables |.",
        {"filename": {"type": "string", "description": "e.g. report.docx"},
         "content": {"type": "string"},
         "title": {"type": "string", "description": "optional document title (docx only)"}},
        ["filename", "content"]),
    _fn("create_spreadsheet", "Create an Excel (.xlsx) or .csv file from rows. First row = headers.",
        {"filename": {"type": "string", "description": "e.g. budget.xlsx"},
         "rows": {"type": "array", "description": "list of rows; each row is a list of cell values as strings",
                  "items": {"type": "array", "items": {"type": "string"}}},
         "sheet_name": {"type": "string"}},
        ["filename", "rows"]),
    _fn("send_file", "Send one of the user's files to them in Telegram. Always call this after creating a file.",
        {"filename": {"type": "string"}, "caption": {"type": "string"}}, ["filename"]),
    _fn("save_note", "Save something to long-term memory (a fact about the user, a preference, an idea, a to-do).",
        {"text": {"type": "string"}}, ["text"]),
    _fn("search_notes", "Search saved notes/memory. Empty query returns the latest notes.",
        {"query": {"type": "string"}}),
    _fn("delete_note", "Delete a saved note by id.", {"note_id": {"type": "integer"}}, ["note_id"]),
    _fn("set_reminder", "Set a one-time reminder. Give either 'when' (local time 'YYYY-MM-DD HH:MM') "
                        "or 'minutes_from_now'.",
        {"text": {"type": "string"}, "when": {"type": "string"}, "minutes_from_now": {"type": "integer"}},
        ["text"]),
    _fn("schedule_daily_task", "Automation: run a task automatically at a fixed time and send the user the result "
                               "(e.g. a morning news summary, a daily to-do review). "
                               "The task is a full instruction you will execute later, with tools.",
        {"time": {"type": "string", "description": "HH:MM, 24-hour, local time"},
         "task": {"type": "string", "description": "the instruction to run each time"},
         "days": {"type": "array", "items": {"type": "integer"},
                  "description": "optional days: 0=Sunday,1=Monday ... 6=Saturday. Omit for every day"}},
        ["time", "task"]),
    _fn("list_scheduled", "List active reminders and scheduled tasks."),
    # ----- LinkedIn -----
    _fn("linkedin_status", "Check whether LinkedIn is connected (needed before proposing posts/comments)."),
    _fn("linkedin_search", "Search PUBLIC LinkedIn content through the web search engine "
                           "(LinkedIn has no search API). kind: posts | people | companies | jobs.",
        {"query": {"type": "string"}, "kind": {"type": "string", "enum": ["posts", "people", "companies", "jobs"]},
         "recent": {"type": "boolean"}}, ["query"]),
    _fn("propose_linkedin_post", "Draft a LinkedIn post and show it to the user with Approve/Edit/Cancel buttons. "
                                 "NOTHING is published until the user taps Approve. Never say it was published.",
        {"text": {"type": "string", "description": "the full post text, max ~3000 chars"}}, ["text"]),
    _fn("propose_linkedin_comment", "Draft a comment on a LinkedIn post and show it with Approve/Edit/Cancel buttons. "
                                    "Nothing is posted until the user approves.",
        {"post_url": {"type": "string"}, "text": {"type": "string"}}, ["post_url", "text"]),
    # ----- jobs -----
    _fn("job_search", "Search job listings (Wuzzuf, LinkedIn Jobs, Bayt). Then use fetch_url on a job link to read "
                      "the full description.",
        {"query": {"type": "string", "description": "job title / skills, e.g. 'python developer'"},
         "location": {"type": "string", "description": "e.g. Cairo, Egypt, Remote"},
         "site": {"type": "string", "enum": ["wuzzuf", "linkedin", "bayt", "all"], "description": "default all"},
         "recent": {"type": "boolean", "description": "posted in the past week"}},
        ["query"]),
    _fn("propose_job_application", "Prepare a job application for the user's approval: shows the job, a tailored "
                                   "cover letter / message, attached files, and a button to open the application page. "
                                   "The user applies themselves on the site, then taps 'I applied' to log it. "
                                   "Before calling: fetch_url the job page and read the user's CV file if they have one; "
                                   "create any tailored files (e.g. cover letter .docx) and send_file them.",
        {"job_url": {"type": "string"}, "job_title": {"type": "string"}, "company": {"type": "string"},
         "text": {"type": "string", "description": "cover letter / application message tailored to the job"},
         "files": {"type": "array", "items": {"type": "string"}, "description": "file names prepared for this job"},
         "notes": {"type": "string", "description": "short fit analysis: matching skills, gaps"}},
        ["job_url", "job_title", "text"]),
    _fn("list_applications", "List jobs the user applied to (logged) and pending application drafts."),
    # ----- approvals -----
    _fn("update_pending_action", "Replace the text of a pending draft (post/comment/application) after the user asks "
                                 "for an edit; a fresh approval card is shown.",
        {"action_id": {"type": "integer"}, "text": {"type": "string"}}, ["action_id", "text"]),
    # ----- search alerts -----
    _fn("create_search_alert", "Create a search alert: the bot searches periodically and sends ONLY new results, "
                               "summarized. Works for news, topics, LinkedIn posts or jobs "
                               "(use site filters like 'site:wuzzuf.net/jobs/p python cairo').",
        {"query": {"type": "string", "description": "search query, may include site: filters"},
         "label": {"type": "string", "description": "short human name for the alert"},
         "every_hours": {"type": "number", "description": "how often to check, default 6, minimum 1"}},
        ["query", "label"]),
    _fn("list_alerts", "List active search alerts."),
    _fn("run_alert_now", "Check a search alert right now and return what is new.", {"alert_id": {"type": "integer"}},
        ["alert_id"]),
    _fn("delete_alert", "Delete a search alert.", {"alert_id": {"type": "integer"}}, ["alert_id"]),
    _fn("cancel_scheduled", "Cancel a reminder or scheduled task by id.", {"job_id": {"type": "integer"}}, ["job_id"]),
]


class ToolRunner:
    def __init__(self, chat_id: int, app):
        self.chat_id = chat_id
        self.app = app

    async def run(self, name: str, args: dict) -> str:
        fn = getattr(self, f"t_{name}", None)
        if not fn:
            return f"Error: unknown tool {name}"
        try:
            result = await fn(**args)
        except TypeError as e:
            result = f"Error: bad arguments: {e}"
        except Exception as e:  # noqa: BLE001
            log.exception("tool %s failed", name)
            result = f"Error: {e}"
        if not isinstance(result, str):
            result = json.dumps(result, ensure_ascii=False, default=str)
        return result[:30000]

    # ----- web -----
    async def t_web_search(self, query, max_results=6, recent=False):
        n = max(1, min(int(max_results or 6), 10))
        return (await search_items(query, recent=bool(recent), max_results=n))[: n * 2] or "No results."

    async def t_fetch_url(self, url):
        async with httpx.AsyncClient(follow_redirects=True, timeout=20,
                                     headers={"User-Agent": "Mozilla/5.0 (personal-assistant-bot)"}) as c:
            r = await c.get(url)
            r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "svg"]):
            tag.decompose()
        text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
        title = soup.title.string.strip() if soup.title and soup.title.string else ""
        return f"{title}\n\n{text[:15000]}"

    # ----- files -----
    async def t_list_files(self):
        return fileutil.list_files(self.chat_id) or "No files yet."

    async def t_read_file(self, filename, offset=0):
        path = fileutil.safe_path(self.chat_id, filename)
        if not path.exists():
            return f"Error: file not found. Available: {[f['name'] for f in fileutil.list_files(self.chat_id)]}"
        text = await asyncio.to_thread(fileutil.extract_text, path)
        offset = int(offset or 0)
        chunk = text[offset:offset + 20000]
        more = offset + 20000 < len(text)
        return (f"[{path.name}: {len(text)} chars, showing {offset}-{offset + len(chunk)}"
                f"{', call again with offset=' + str(offset + 20000) + ' for more' if more else ''}]\n{chunk}")

    async def t_create_document(self, filename, content, title=None):
        path = fileutil.safe_path(self.chat_id, filename)
        if path.suffix.lower() not in (".docx", ".md", ".txt"):
            path = path.with_suffix(".docx")
        if path.suffix.lower() == ".docx":
            await asyncio.to_thread(fileutil.create_docx, path, content, title)
        else:
            path.write_text(content, encoding="utf-8")
        return f"Created {path.name}. Now call send_file to deliver it."

    async def t_create_spreadsheet(self, filename, rows, sheet_name="Sheet1"):
        path = fileutil.safe_path(self.chat_id, filename)
        if path.suffix.lower() == ".csv":
            await asyncio.to_thread(fileutil.create_csv, path, rows)
        else:
            path = path.with_suffix(".xlsx")
            await asyncio.to_thread(fileutil.create_xlsx, path, rows, sheet_name)
        return f"Created {path.name} with {len(rows)} rows. Now call send_file to deliver it."

    async def t_send_file(self, filename, caption=None):
        path = fileutil.safe_path(self.chat_id, filename)
        if not path.exists():
            return "Error: file not found."
        with open(path, "rb") as f:
            await self.app.bot.send_document(self.chat_id, f, filename=path.name, caption=caption)
        return f"Sent {path.name} to the user."

    # ----- memory -----
    async def t_save_note(self, text):
        return f"Saved note #{storage.add_note(self.chat_id, text)}."

    async def t_search_notes(self, query=""):
        return storage.search_notes(self.chat_id, query) or "No matching notes."

    async def t_delete_note(self, note_id):
        return "Deleted." if storage.delete_note(self.chat_id, int(note_id)) else "Note not found."

    # ----- scheduling / automation -----
    async def t_set_reminder(self, text, when=None, minutes_from_now=None):
        if minutes_from_now:
            dt = datetime.now(TIMEZONE) + timedelta(minutes=int(minutes_from_now))
        elif when:
            dt = datetime.fromisoformat(when.strip().replace("T", " "))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TIMEZONE)
        else:
            return "Error: give 'when' or 'minutes_from_now'."
        if dt <= datetime.now(TIMEZONE):
            return "Error: that time is in the past."
        spec = {"when": dt.isoformat(timespec="minutes")}
        job_id = storage.add_job(self.chat_id, "reminder", spec, text)
        desc = scheduler.schedule_job(self.app, {"id": job_id, "chat_id": self.chat_id,
                                                 "kind": "reminder", "spec": spec, "text": text})
        return f"Reminder #{job_id} set for {desc}."

    async def t_schedule_daily_task(self, time, task, days=None):
        hh, mm = map(int, time.strip().split(":"))
        spec = {"time": f"{hh:02d}:{mm:02d}", "days": [int(d) for d in days] if days else None}
        job_id = storage.add_job(self.chat_id, "daily", spec, task)
        desc = scheduler.schedule_job(self.app, {"id": job_id, "chat_id": self.chat_id,
                                                 "kind": "daily", "spec": spec, "text": task})
        return f"Scheduled task #{job_id}: {desc}" + (f" (days {spec['days']})" if spec["days"] else "")

    async def t_list_scheduled(self):
        jobs = storage.list_jobs(self.chat_id)
        return [{"id": j["id"], "type": j["kind"], "when": j["spec"], "text": j["text"]} for j in jobs] \
            or "Nothing scheduled."

    async def t_cancel_scheduled(self, job_id):
        return "Cancelled." if scheduler.cancel_job(self.app, self.chat_id, int(job_id)) else "Not found."

    # ----- LinkedIn -----
    async def t_linkedin_status(self):
        import linkedin
        if not linkedin.configured():
            return "LinkedIn app keys are missing in .env (see README). Posting is unavailable; you can still draft text."
        if not linkedin.connected():
            return "Not connected. Ask the user to send /linkedin_login."
        return f"Connected as {storage.get_setting('li_name')}, {linkedin.days_left()} days until re-login."

    async def t_linkedin_search(self, query, kind="posts", recent=False):
        site = {"posts": "site:linkedin.com/posts", "people": "site:linkedin.com/in",
                "companies": "site:linkedin.com/company", "jobs": "site:linkedin.com/jobs/view"}.get(kind or "posts")
        return await search_items(f"{site} {query}", recent=bool(recent), news=False) or "No public results found."

    async def t_propose_linkedin_post(self, text):
        import approvals
        aid = await approvals.propose(self.app, self.chat_id, "linkedin_post", {"text": text})
        return (f"Draft #{aid} shown to the user with buttons. It is NOT published yet; tell the user to review it."
                + await self._li_hint())

    async def t_propose_linkedin_comment(self, post_url, text):
        import approvals
        aid = await approvals.propose(self.app, self.chat_id, "linkedin_comment", {"post_url": post_url, "text": text})
        return f"Comment draft #{aid} shown for approval. NOT posted yet." + await self._li_hint()

    async def _li_hint(self):
        import linkedin
        return "" if linkedin.connected() else \
            " Note: LinkedIn is not connected yet - tell the user to send /linkedin_login before approving."

    # ----- jobs -----
    async def t_job_search(self, query, location="", site="all", recent=False):
        sites = list(SITE_FILTERS) if site in (None, "", "all") else [site]
        batches = await asyncio.gather(*[
            search_items(f"{SITE_FILTERS[s]} {query} {location}".strip(), recent=bool(recent),
                         max_results=8, news=False) for s in sites if s in SITE_FILTERS])
        results = [dict(r, source=s) for s, b in zip(sites, batches) for r in b]
        return results or "No job listings found. Try fewer words or another site."

    async def t_propose_job_application(self, job_url, job_title, text, company="", files=None, notes=""):
        import approvals
        aid = await approvals.propose(self.app, self.chat_id, "job_application", {
            "job_url": job_url, "job_title": job_title, "company": company,
            "text": text, "files": files or [], "notes": notes})
        return f"Application card #{aid} shown. The user will apply on the site and tap 'I applied'."

    async def t_list_applications(self):
        applied = storage.search_notes(self.chat_id, "قدّمت")
        pending = storage.list_actions(self.chat_id, "job_application", "pending")
        return {"applied": [n["text"] + " (" + n["ts"][:10] + ")" for n in applied],
                "pending_drafts": [{"id": a["id"], "job": a["payload"].get("job_title"),
                                    "company": a["payload"].get("company")} for a in pending]}

    # ----- approvals -----
    async def t_update_pending_action(self, action_id, text):
        import approvals
        a = storage.get_action(int(action_id))
        if not a or a["chat_id"] != self.chat_id or a["status"] != "pending":
            return "Error: no pending draft with that id."
        a["payload"]["text"] = text
        storage.update_action_payload(a["id"], a["payload"])
        await approvals.send_card(self.app.bot, storage.get_action(a["id"]))
        return f"Draft #{a['id']} updated and shown again for approval."

    # ----- alerts -----
    async def t_create_search_alert(self, query, label, every_hours=6):
        hours = max(1.0, float(every_hours or 6))
        aid = storage.add_alert(self.chat_id, query, hours, label)
        scheduler.schedule_alert(self.app, {"id": aid, "chat_id": self.chat_id, "query": query,
                                  "every_hours": hours, "label": label})
        return f"Alert #{aid} created: checks every {hours:g}h. First results arrive in ~30 seconds."

    async def t_list_alerts(self):
        return [{"id": a["id"], "label": a["label"], "query": a["query"], "every_hours": a["every_hours"]}
                for a in storage.list_alerts(self.chat_id)] or "No alerts."

    async def t_run_alert_now(self, alert_id):
        a = next((x for x in storage.list_alerts(self.chat_id) if x["id"] == int(alert_id)), None)
        if not a:
            return "Alert not found."
        return await scheduler.run_alert(self.app, a, manual=True) or "Nothing new."

    async def t_delete_alert(self, alert_id):
        return "Deleted." if scheduler.cancel_alert(self.app, self.chat_id, int(alert_id)) else "Not found."
