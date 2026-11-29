import re
import html
import time
import asyncio
import logging
from datetime import datetime
import httpx
from config import (
    MUELLFACH_BASE_URL,
    MUELLFACH_AJAX_URL,
    MUELLFACH_API_V1_URL,
    MUELLFACH_SYNC_URL,
    MUELLFACH_API_URL,
)

logger = logging.getLogger("MuellfachAPI")

# Live diagnostics for Admin Panel
LAST_API_STATUS = {
    "sync": "Not run yet",
    "list": "Not run yet",
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "muellfach",
    "Referer": "https://www.muellfach.de/",
}

HEADERS_V1 = {
    "User-Agent": "MailPrimeBot/1.0",
    "Accept": "application/json",
}

def format_received_date(val) -> str:
    """Safely converts unix timestamp or string to human-readable date"""
    if not val:
        return ""
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return str(val)
    return str(val)

def _normalize_mail_summary(item: dict) -> dict:
    """Normalizes mail item from list response so bot handlers work seamlessly"""
    if not isinstance(item, dict):
        return {}
    mid = item.get("id")
    subject = item.get("subject") or "(No Subject)"
    preview = item.get("preview") or ""

    from_val = item.get("from")
    if isinstance(from_val, dict):
        sender_name = from_val.get("name") or from_val.get("email") or "Unknown"
        sender_email = from_val.get("email") or ""
    elif isinstance(from_val, str):
        sender_name = from_val
        sender_email = from_val
    else:
        sender_name = item.get("sender_name") or item.get("sender_email") or "Unknown"
        sender_email = item.get("sender_email") or ""

    rec_at = item.get("received_at")
    date_str = format_received_date(rec_at) or item.get("received_iso") or ""

    return {
        "id": mid,
        "subject": subject,
        "sender_name": sender_name,
        "sender_email": sender_email,
        "received_at": date_str,
        "preview": preview,
        "attachments": item.get("attachments", 0),
        "raw": item,
    }

def _normalize_mail_detail(item: dict) -> dict:
    """Normalizes single mail detail response for full view and OTP extraction"""
    if not isinstance(item, dict):
        return {}
    mid = item.get("id")
    subject = item.get("subject") or "(No Subject)"

    from_val = item.get("from")
    if isinstance(from_val, dict):
        sender_name = from_val.get("name") or from_val.get("email") or "Unknown"
        sender_email = from_val.get("email") or ""
    elif isinstance(from_val, str):
        sender_name = from_val
        sender_email = from_val
    else:
        sender_name = item.get("sender_name") or item.get("sender_email") or "Unknown"
        sender_email = item.get("sender_email") or ""

    rec_at = item.get("received_at")
    date_str = format_received_date(rec_at) or item.get("received_iso") or ""

    body_html = item.get("html") or item.get("body_html", "")
    body_text = item.get("text") or item.get("body_text") or strip_html_tags(body_html) or item.get("text_html", "")

    return {
        "id": mid,
        "subject": subject,
        "sender_name": sender_name,
        "sender_email": sender_email,
        "received_at": date_str,
        "body_text": body_text,
        "body_html": body_html,
        "to": item.get("to", ""),
        "raw": item,
    }

_SYNC_LOCK = asyncio.Lock()
_LAST_SYNC_TS = 0.0
_RATE_LIMIT_UNTIL = 0.0


def is_rate_limited() -> float:
    """Returns remaining cooldown seconds if rate-limited, else 0.0."""
    rem = _RATE_LIMIT_UNTIL - time.monotonic()
    return rem if rem > 0 else 0.0


async def sync_mailbox_with_status(client: httpx.AsyncClient) -> tuple[bool, str]:
    """Triggers IMAP fetch on muellfach.de server with global lock & rate-limit shield"""
    global _LAST_SYNC_TS, _RATE_LIMIT_UNTIL

    if is_rate_limited() > 0:
        return False, "limit"

    async with _SYNC_LOCK:
        now = time.monotonic()
        if now - _LAST_SYNC_TS < 4.5:
            return True, "cooldown"
        if is_rate_limited() > 0:
            return False, "limit"

        try:
            resp = await client.get(
                f"{MUELLFACH_BASE_URL}/ajax.php",
                params={"action": "sync"},
                headers=HEADERS,
                timeout=4.0,
            )
            _LAST_SYNC_TS = time.monotonic()
            if resp.status_code == 200:
                data = resp.json()
                reason = data.get("reason", "")
                ran = data.get("ran", False)
                if reason == "limit":
                    _RATE_LIMIT_UNTIL = time.monotonic() + 15.0
                    LAST_API_STATUS["sync"] = "Rate Limited (15s cooldown)"
                    logger.warning("Muellfach sync hit rate limit (reason: limit) - cooling down 15s")
                    return False, "limit"
                LAST_API_STATUS["sync"] = f"OK (ran={ran}, stored={data.get('stored', 0)})"
                return True, reason
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "15") or 15)
                _RATE_LIMIT_UNTIL = time.monotonic() + min(retry_after, 60.0)
                LAST_API_STATUS["sync"] = f"HTTP 429 (cooldown {int(retry_after)}s)"
                logger.warning(f"Muellfach sync returned HTTP 429, cooling down {retry_after}s")
                return False, "http_429"
            LAST_API_STATUS["sync"] = f"HTTP {resp.status_code}"
            logger.warning(f"Muellfach sync returned HTTP {resp.status_code}")
            return False, f"http_{resp.status_code}"
        except Exception as e:
            LAST_API_STATUS["sync"] = f"Error: {type(e).__name__}"
            logger.warning(f"Muellfach sync error: {e}")
            return False, "error"

async def sync_mailbox(client: httpx.AsyncClient):
    """Triggers IMAP fetch on muellfach.de server"""
    ok, _ = await sync_mailbox_with_status(client)
    return ok

async def get_mailbox_messages(client: httpx.AsyncClient, email: str, since: int = 0):
    """Fetches list of received emails for a given address via fast direct ajax endpoint"""
    global _RATE_LIMIT_UNTIL
    if is_rate_limited() > 0:
        return []
    try:
        resp = await client.get(
            f"{MUELLFACH_BASE_URL}/ajax.php",
            params={"action": "list", "address": email, "since": since},
            headers=HEADERS,
            timeout=4.0,
        )
        if resp.status_code == 200:
            data = resp.json()
            if data.get("ok") is True or data.get("status") == "ok":
                raw_mails = data.get("mails", [])
                LAST_API_STATUS["list"] = f"OK ({len(raw_mails)} mails)"
                return [_normalize_mail_summary(m) for m in raw_mails if isinstance(m, dict)]
            LAST_API_STATUS["list"] = f"API error: {data.get('error') or data.get('message')}"
        elif resp.status_code == 429:
            retry_after = float(resp.headers.get("Retry-After", "15") or 15)
            _RATE_LIMIT_UNTIL = time.monotonic() + min(retry_after, 60.0)
            LAST_API_STATUS["list"] = f"HTTP 429 (cooldown {int(retry_after)}s)"
            logger.warning(f"Muellfach list returned HTTP 429, cooling down {retry_after}s")
        else:
            LAST_API_STATUS["list"] = f"HTTP {resp.status_code}"
            logger.warning(f"Muellfach list for {email} returned HTTP {resp.status_code}")
    except Exception as e:
        LAST_API_STATUS["list"] = f"Error: {type(e).__name__}"
        logger.warning(f"Muellfach list error for {email}: {e}")
    return []

async def get_single_mail(client: httpx.AsyncClient, email: str, mail_id: int):
    """Fetches full content of an email by id via fast direct ajax endpoint"""
    try:
        resp = await client.get(
            f"{MUELLFACH_BASE_URL}/ajax.php",
            params={"action": "mail", "id": mail_id, "address": email},
            headers=HEADERS,
            timeout=3.5,
        )
        if resp.status_code == 200:
            data = resp.json()
            if (data.get("ok") is True or data.get("status") == "ok") and data.get("mail"):
                return _normalize_mail_detail(data["mail"])
        else:
            logger.warning(f"Muellfach mail {mail_id} returned HTTP {resp.status_code}")
    except Exception as e:
        logger.warning(f"Muellfach mail {mail_id} error: {e}")
    return None

def strip_html_tags(html_content: str) -> str:
    """Removes script, style and HTML tags, preserves links, and unescapes entities"""
    if not html_content:
        return ""
    # remove scripts and styles
    clean = re.sub(r'<(script|style)[^>]*>[\s\S]*?</\1>', '', html_content, flags=re.IGNORECASE)
    # preserve links
    def _link_sub(m):
        href = m.group(1).strip()
        label = re.sub(r'<[^>]+>', '', m.group(2)).strip()
        if not label or label.lower() in ('click here', 'link', 'here', 'verify', 'confirm'):
            return f" {href} "
        if href in label:
            return f" {label} "
        return f" {label} ({href}) "
    clean = re.sub(r'<a\s+[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>([\s\S]*?)</a>', _link_sub, clean, flags=re.IGNORECASE)
    # replace block elements with newlines
    clean = re.sub(r'<(?:br|p|div|tr|li|h[1-6])[\s/]*>', '\n', clean, flags=re.IGNORECASE)
    # strip remaining tags
    clean = re.sub(r'<[^>]+>', ' ', clean)
    # decode HTML entities
    text = html.unescape(clean)
    # normalize whitespace
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return '\n'.join(lines)

STOPWORDS = {
    'lautet', 'please', 'thanks', 'verify', 'verifying', 'action', 'support',
    'security', 'account', 'expire', 'expires', 'minutes', 'seconds', 'button',
    'client', 'device', 'request', 'browser', 'system', 'service', 'online',
    'portal', 'update', 'status', 'sender', 'domain', 'mailer', 'notice'
}

def clean_val(val: str) -> str:
    """Removes whitespace and hyphens from code string"""
    if not val:
        return ""
    return re.sub(r'[\s\-]+', '', val).strip()

def is_valid_otp(val: str) -> bool:
    """Validates extracted code: filters out years, lengths, and non-code words"""
    if not val:
        return False
    if val.isdigit():
        if len(val) == 4 and int(val) in range(1950, 2035):
            return False
        if len(val) < 4 or len(val) > 8:
            return False
    elif len(val) < 4 or len(val) > 10:
        return False
    if val.lower() in STOPWORDS:
        return False
    return True

def extract_otp_code(text: str, html_content: str = "") -> str | None:
    """
    Universal OTP/Code extractor supporting all global services and languages
    (Instagram, WhatsApp, Google, Facebook, Microsoft, Telegram, TikTok, Netflix,
     Binance, Steam, Discord, Apple, Amazon, OpenAI, Banks, etc.).
    """
    if not text and not html_content:
        return None

    combined_raw = f"{text or ''} {html_content or ''}"
    clean = re.sub(r'https?://\S+', ' ', combined_raw)
    clean = re.sub(r'<[^>]+>', ' ', clean)
    clean = re.sub(r'[\r\n\t]+', ' ', clean)

    # 1. Provider-prefixed codes: G-123456, FB-12345, V-123456, etc.
    m = re.search(r'\b([A-Z]{1,4}-[0-9]{4,8})\b', clean)
    if m:
        return m.group(1)

    # 2. Instagram: any 6-digit number in an Instagram email
    if 'instagram' in clean.lower():
        ig_any = re.search(r'\b([0-9]{3}\s?[0-9]{3})\b', clean)
        if ig_any and is_valid_otp(clean_val(ig_any.group(1))):
            return clean_val(ig_any.group(1))

    # 3. WhatsApp: 123-456 or 123 456
    if 'whatsapp' in clean.lower():
        wa = re.search(r'\b([0-9]{3}[-\s][0-9]{3})\b', clean)
        if wa and is_valid_otp(clean_val(wa.group(1))):
            return clean_val(wa.group(1))

    # 4. Steam Guard code: 5 uppercase letters/digits
    if 'steam' in clean.lower():
        stm = re.search(r'\b([A-Z0-9]{5})\b', clean)
        if stm and not stm.group(1).isdigit() and stm.group(1).lower() not in STOPWORDS:
            return stm.group(1)

    # 5. Telegram code: 5 digits
    if 'telegram' in clean.lower():
        tg = re.search(r'\b([0-9]{5})\b', clean)
        if tg and is_valid_otp(clean_val(tg.group(1))):
            return clean_val(tg.group(1))

    # 6. HTML visual highlights (Large fonts, header tags, code tags)
    if html_content:
        hl = re.search(
            r'(?:font-size:\s*(?:[2-9]\d|[1-9]\d{2})px|letter-spacing)[^>]*>[\s\n\r]*([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})[\s\n\r]*<',
            html_content,
            re.IGNORECASE,
        )
        if hl and is_valid_otp(clean_val(hl.group(1))):
            return clean_val(hl.group(1))
        hl_tag = re.search(
            r'<(?:h[1-3]|code|big|strong)\b[^>]*>[\s\n\r]*([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})[\s\n\r]*</(?:h[1-3]|code|big|strong)>',
            html_content,
            re.IGNORECASE,
        )
        if hl_tag and is_valid_otp(clean_val(hl_tag.group(1))):
            return clean_val(hl_tag.group(1))

    # 7. Multilingual Keyword Proximity Patterns
    # Covers: English, German, Bengali, Russian, Spanish, French, Italian, Turkish, Hindi, etc.
    kw_core = (
        r'(?:verification|security|confirm(?:ation)?|one[- ]time|bestätigung|sicherheit|'
        r'prüf|verif|código|clave|kod|auth(?:entication)?|login|sign[- ]in|aktiv|access|'
        r'validation|einmalkennwort|passcode|passwort|password|'
        r'код|подтвержд|проверочн|пароль|'
        r'কোড|ওটিপি|পিন|'
        r'\bcode\b|\botp\b|\bpin\b)'
    )

    # 7A. Number before keyword: '123456 is your verification code', '849201 ist Ihr Amazon Einmalkennwort'
    m_before = re.search(
        r'\b([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})\b[\s\w\W]{0,35}?'
        r'(?:is|ist|es|to|for|dein|ihr|your|le|la|ва|это|হলো|হল|হয়)?[\s:=-]*'
        + kw_core,
        clean,
        re.IGNORECASE,
    )
    if m_before and is_valid_otp(clean_val(m_before.group(1))):
        return clean_val(m_before.group(1))

    # 7B. Keyword before number: 'code: 123456', 'verification code 123456', 'код: 123456'
    m_after = re.search(
        kw_core
        + r'[\s\w\W]{0,35}?'
        r'[:\s=—–#-]+\s*'
        r'([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3}|(?=[A-Z0-9]*[0-9])(?=[A-Z0-9]*[A-Z])[A-Z0-9]{5,8})\b',
        clean,
        re.IGNORECASE,
    )
    if m_after and is_valid_otp(clean_val(m_after.group(1))):
        return clean_val(m_after.group(1))

    # 8. Action phrases: 'enter 123456', 'use 123456', 'with 123456', 'geben sie 123456'
    m_action = re.search(
        r'\b(?:use|enter|input|geben\s+sie|utilisez|ingrese|with|mit|avec|c)\s+[:\s]*'
        r'([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})\b',
        clean,
        re.IGNORECASE,
    )
    if m_action and is_valid_otp(clean_val(m_action.group(1))):
        return clean_val(m_action.group(1))

    # 9. Short subject line checks (pure digits or code in subject)
    if len(clean) < 120:
        if re.match(r'^\s*([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})\s*$', clean):
            return clean_val(clean)
        has_subj_kw = bool(re.search(kw_core, clean, re.IGNORECASE))
        if has_subj_kw:
            subj_m = re.search(r'\b([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})\b', clean)
            if subj_m and is_valid_otp(clean_val(subj_m.group(1))):
                return clean_val(subj_m.group(1))

    # 10. Fallback: If email has ANY verification intent, pick the most prominent 4-8 digit number
    has_verify_intent = bool(re.search(
        r'(?:verify|verification|confirm|security|code|otp|pin|bestätig|sicherheit|einmalkennwort|код|কোড)',
        clean,
        re.IGNORECASE,
    ))
    if has_verify_intent:
        for p in [r'\b([0-9]{6}|[0-9]{3}[-\s][0-9]{3})\b', r'\b([0-9]{5})\b', r'\b([0-9]{4})\b', r'\b([0-9]{7,8})\b']:
            fb = re.search(p, clean)
            if fb and is_valid_otp(clean_val(fb.group(1))):
                return clean_val(fb.group(1))

    return None

KNOWN_SERVICES = [
    ("AdsPower", "⚡", ["adspower"]),
    ("Instagram", "📸", ["instagram"]),
    ("WhatsApp", "💬", ["whatsapp"]),
    ("Google", "🇬", ["google", "gmail", "youtube"]),
    ("Facebook", "👥", [r"\bfacebook\b", r"\bmeta\b"]),
    ("Telegram", "✈️", ["telegram"]),
    ("TikTok", "🎵", ["tiktok", "byteplus"]),
    ("X (Twitter)", "✖️", ["twitter", r"\bx\b"]),
    ("Binance", "🪙", ["binance"]),
    ("Bybit", "🪙", ["bybit"]),
    ("Steam", "🎮", ["steam", "valvesoftware"]),
    ("Discord", "🎮", ["discord"]),
    ("Microsoft", "🪟", ["microsoft", "outlook", "azure"]),
    ("Netflix", "🎬", ["netflix"]),
    ("Amazon", "📦", ["amazon", "aws"]),
    ("Apple", "🍎", ["apple", "icloud"]),
    ("OpenAI", "🤖", ["openai", "chatgpt"]),
    ("Uber", "🚗", ["uber"]),
    ("PayPal", "💳", ["paypal"]),
    ("GitHub", "🐙", ["github"]),
    ("LinkedIn", "💼", ["linkedin"]),
    ("Spotify", "🎧", ["spotify"]),
    ("Roblox", "🧱", ["roblox"]),
    ("Snapchat", "👻", ["snapchat"]),
    ("Pinterest", "📌", ["pinterest"]),
    ("Reddit", "🤖", ["reddit"]),
]

GENERIC_NAMES = {
    "unknown", "noreply", "no-reply", "notification", "notifications",
    "support", "service", "team", "info", "mailer", "system", "admin", "mail"
}

def detect_service_info(sender: str, subject: str, body: str = "") -> tuple[str, str]:
    """
    Accurately detects service brand name and icon.
    Prioritizes sender and subject so footer links (like 'Follow us on Facebook')
    never misidentify the brand.
    """
    sender_clean = str(sender or "").strip()
    subject_clean = str(subject or "").strip()

    # 1. Strip URLs and footer social invite phrases from body
    body_clean = re.sub(r'https?://\S+', ' ', str(body or ''))
    body_clean = re.sub(r'(?:follow|contact|find|join)\s+us\s+(?:on|via|at)[^.\n\r]+', ' ', body_clean, flags=re.IGNORECASE)

    # 2. Primary check: sender + subject
    pri_text = f"{sender_clean} {subject_clean}".lower()
    for name, icon, patterns in KNOWN_SERVICES:
        for p in patterns:
            pattern = p if p.startswith(r"\b") else re.escape(p)
            if re.search(pattern, pri_text, re.IGNORECASE):
                return name, icon

    # 3. Secondary check: clean body
    for name, icon, patterns in KNOWN_SERVICES:
        for p in patterns:
            pattern = p if p.startswith(r"\b") else r"\b" + re.escape(p) + r"\b"
            if re.search(pattern, body_clean, re.IGNORECASE):
                return name, icon

    # 4. Smart Brand Extractor from sender or email domain
    if sender_clean and sender_clean.lower() not in GENERIC_NAMES and not sender_clean.isdigit():
        if "@" in sender_clean:
            domain_part = sender_clean.split("@")[-1].split(".")[0]
            if domain_part.lower() not in GENERIC_NAMES and len(domain_part) >= 3:
                return domain_part.title(), "🔑"
        else:
            s_name = re.sub(r'[^a-zA-Z0-9\s]', '', sender_clean).strip()
            if s_name and s_name.lower() not in GENERIC_NAMES and len(s_name) <= 25:
                return s_name.title(), "🔑"

    # 5. Smart Brand from Subject: e.g. "AdsPower Sign Up..."
    first_word = subject_clean.split()[0] if subject_clean else ""
    first_word_clean = re.sub(r'[^a-zA-Z0-9]', '', first_word).strip()
    if first_word_clean and first_word_clean.lower() not in GENERIC_NAMES and len(first_word_clean) >= 3:
        if first_word_clean.lower() not in {"your", "the", "new", "welcome", "please", "confirm", "verify", "security"}:
            return first_word_clean.title(), "🔑"

    return "", "🔑"


LINK_BLACKLIST_RE = re.compile(
    r'(?:unsubscribe|opt[-_]?out|privacy|terms|policy|cookie|help\.|support\.|/help|/support|/faq|'
    r'facebook\.com|fb\.com|twitter\.com|x\.com|instagram\.com|linkedin\.com|youtube\.com|'
    r'tiktok\.com|t\.me/|telegram\.me|discord\.gg|play\.google\.com|apps\.apple\.com|'
    r'/download\b|\.(?:png|jpe?g|gif|svg|webp|ico|css|js)(?:\?|$))',
    re.IGNORECASE,
)

VERIFY_LABEL_RE = re.compile(
    r'(?:verify|confirm|activate|activation|validate|accept\s+invite|complete\s+(?:sign|reg)|'
    r'reset\s+password|sign\s*in|log\s*in|magic\s+link|click\s+here|continue|get\s+started|'
    r'bestätigen|verifizieren|aktivieren|ভেরিফাই|কনফার্ম)',
    re.IGNORECASE,
)

VERIFY_URL_RE = re.compile(
    r'(?:verify|confirm|activate|activation|validate|token=|oobcode=|magic|one[-_]?time|'
    r'email[-_]?verif|confirm[-_]?email|verify[-_]?email|auth/callback|action=verify|'
    r'signup/confirm|account/confirm|reset[-_]?password)',
    re.IGNORECASE,
)


def _clean_candidate_url(raw_url: str) -> str:
    url = html.unescape(raw_url or "").strip()
    url = url.rstrip(".,;)]}'\"")
    if not url.startswith(("http://", "https://")) or " " in url or len(url) > 2000:
        return ""
    return url


def extract_verification_link(text: str, html_content: str = "") -> str | None:
    """
    Extracts the primary verification / confirmation / magic-login link from an email,
    ignoring unsubscribe, social media, image, and help/footer links.
    """
    if not text and not html_content:
        return None

    best_url = None
    best_score = 0

    # 1. Inspect HTML <a> tags first (buttons and links have clear labels)
    if html_content:
        for m in re.finditer(
            r'<a\s+[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>([\s\S]*?)</a>',
            html_content,
            re.IGNORECASE,
        ):
            url = _clean_candidate_url(m.group(1))
            if not url or LINK_BLACKLIST_RE.search(url):
                continue
            label = html.unescape(re.sub(r'<[^>]+>', ' ', m.group(2))).strip()
            if LINK_BLACKLIST_RE.search(label):
                continue

            score = 0
            if VERIFY_LABEL_RE.search(label):
                score += 5
            if VERIFY_URL_RE.search(url):
                score += 4
            if "?" in url and len(url) > 35:
                score += 1

            if score >= 4 and score > best_score:
                best_score = score
                best_url = url

    if best_url and best_score >= 5:
        return best_url

    # 2. Scan plain text & HTML URLs for explicit verification URL patterns
    combined = f"{text or ''}\n{html_content or ''}"
    for m in re.finditer(r'https?://[^\s"\'<>()]+', combined):
        url = _clean_candidate_url(m.group(0))
        if not url or LINK_BLACKLIST_RE.search(url):
            continue
        if VERIFY_URL_RE.search(url):
            score = 4 + (1 if "?" in url and len(url) > 35 else 0)
            if score > best_score:
                best_score = score
                best_url = url

    return best_url
