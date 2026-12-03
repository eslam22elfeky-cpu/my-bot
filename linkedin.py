"""LinkedIn through the OFFICIAL API only (Sign In with LinkedIn + Share on LinkedIn).

Allowed by LinkedIn for personal accounts: posting on your own profile, and commenting
(w_member_social). Reading the feed, messages, connections and job applications are NOT
offered by LinkedIn's API, and we do not automate the website (that breaks LinkedIn's terms).
"""
import re
import secrets
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, quote, urlencode, urlparse

import httpx

import storage
from config import LINKEDIN_CLIENT_ID, LINKEDIN_CLIENT_SECRET, LINKEDIN_REDIRECT_URI, LINKEDIN_VERSION, TIMEZONE

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
SCOPES = "openid profile email w_member_social"


class LinkedInError(Exception):
    pass


def configured() -> bool:
    return bool(LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET)


def connected() -> bool:
    return bool(storage.get_setting("li_token")) and days_left() > 0


def days_left() -> int:
    exp = float(storage.get_setting("li_expires", "0") or 0)
    return int((exp - time.time()) // 86400)


def login_url() -> str:
    state = secrets.token_urlsafe(16)
    storage.set_setting("li_state", state)
    return AUTH_URL + "?" + urlencode({
        "response_type": "code", "client_id": LINKEDIN_CLIENT_ID,
        "redirect_uri": LINKEDIN_REDIRECT_URI, "state": state, "scope": SCOPES,
    })


async def finish_login(pasted_url: str) -> str:
    """The user pastes the URL they were redirected to (it contains ?code=...)."""
    q = parse_qs(urlparse(pasted_url.strip()).query)
    if "error" in q:
        raise LinkedInError(q.get("error_description", q["error"])[0])
    code, state = q.get("code", [None])[0], q.get("state", [None])[0]
    if not code:
        raise LinkedInError("الرابط مفيهوش code. انسخ الرابط كامل من شريط العنوان بعد الموافقة.")
    if state != storage.get_setting("li_state"):
        raise LinkedInError("الرابط ده قديم أو مش بتاعك. ابعت /linkedin_login تاني.")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(TOKEN_URL, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": LINKEDIN_REDIRECT_URI,
            "client_id": LINKEDIN_CLIENT_ID, "client_secret": LINKEDIN_CLIENT_SECRET})
        if r.status_code != 200:
            raise LinkedInError(f"فشل الحصول على التوكن: {r.text[:300]}")
        tok = r.json()
        u = await c.get("https://api.linkedin.com/v2/userinfo",
                        headers={"Authorization": f"Bearer {tok['access_token']}"})
        if u.status_code != 200:
            raise LinkedInError(f"فشل قراءة البروفايل: {u.text[:300]}")
        info = u.json()
    storage.set_setting("li_token", tok["access_token"])
    storage.set_setting("li_expires", str(time.time() + int(tok.get("expires_in", 5184000))))
    storage.set_setting("li_person", f"urn:li:person:{info['sub']}")
    storage.set_setting("li_name", info.get("name", ""))
    storage.set_setting("li_state", "")
    return info.get("name", "")


def _candidate_versions():
    """LinkedIn wants a monthly API version (YYYYMM) that is no older than about a year."""
    if LINKEDIN_VERSION:
        yield LINKEDIN_VERSION
    cached = storage.get_setting("li_version")
    if cached:
        yield cached
    d = datetime.now(TIMEZONE).replace(day=1)
    for _ in range(11):
        d = (d - timedelta(days=1)).replace(day=1)
        yield d.strftime("%Y%m")


async def _rest_post(path: str, body: dict) -> httpx.Response:
    token = storage.get_setting("li_token")
    if not token or days_left() <= 0:
        raise LinkedInError("لينكدإن مش متوصل أو التوكن انتهى. ابعت /linkedin_login")
    last = None
    async with httpx.AsyncClient(timeout=30) as c:
        for v in dict.fromkeys(_candidate_versions()):
            r = await c.post(f"https://api.linkedin.com/rest/{path}", json=body, headers={
                "Authorization": f"Bearer {token}", "LinkedIn-Version": v,
                "X-Restli-Protocol-Version": "2.0.0", "Content-Type": "application/json"})
            version_problem = r.status_code == 426 or (r.status_code == 400 and "version" in r.text.lower())
            if not version_problem:
                if r.is_success:
                    storage.set_setting("li_version", v)
                return r
            last = r
    return last


async def create_post(text: str, visibility: str = "PUBLIC") -> str:
    r = await _rest_post("posts", {
        "author": storage.get_setting("li_person"),
        "commentary": text,
        "visibility": visibility,
        "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                         "thirdPartyDistributionChannels": []},
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    })
    if not r.is_success:
        raise LinkedInError(f"لينكدإن رفض النشر ({r.status_code}): {r.text[:300]}")
    urn = r.headers.get("x-restli-id") or r.headers.get("x-linkedin-id") or ""
    return f"https://www.linkedin.com/feed/update/{urn}/" if urn else "https://www.linkedin.com/feed/"


def post_urn_from_url(url: str) -> str | None:
    for pat, kind in [(r"urn:li:(activity|share|ugcPost):(\d+)", None),
                      (r"activity[-:](\d+)", "activity"),
                      (r"ugcPost[-:](\d+)", "ugcPost"),
                      (r"share[-:](\d+)", "share")]:
        m = re.search(pat, url)
        if m:
            return f"urn:li:{m.group(1)}:{m.group(2)}" if kind is None else f"urn:li:{kind}:{m.group(1)}"
    return None


async def create_comment(post_url: str, text: str) -> str:
    urn = post_urn_from_url(post_url)
    if not urn:
        raise LinkedInError("مقدرتش أطلع رقم البوست من الرابط. استخدم زرار Copy link to post في لينكدإن.")
    r = await _rest_post(f"socialActions/{quote(urn, safe='')}/comments", {
        "actor": storage.get_setting("li_person"), "object": urn, "message": {"text": text}})
    if not r.is_success:
        raise LinkedInError(f"لينكدإن رفض التعليق ({r.status_code}): {r.text[:200]}")
    return post_url
