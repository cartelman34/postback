import os
import logging
import json
import time
from datetime import datetime, timezone

import httpx

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, EmailStr


# ==========================================================
# LOAD ENV
# ==========================================================




# ==========================================================
# CONFIG
# ==========================================================

AUTH_TOKEN = os.getenv("AUTH_TOKEN")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

TELEGRAM_CHAT_GREEN = os.getenv("TELEGRAM_CHAT_GREEN")
TELEGRAM_CHAT_BLUE = os.getenv("TELEGRAM_CHAT_BLUE")
TELEGRAM_CHAT_PINK = os.getenv("TELEGRAM_CHAT_PINK")
TELEGRAM_CHAT_WHITE = os.getenv("TELEGRAM_CHAT_WHITE")
TELEGRAM_MONITOR_CHAT_ID = os.getenv(
    "TELEGRAM_MONITOR_CHAT_ID",
    "-4997489718",
)


# ==========================================================
# VALIDATE CONFIG
# ==========================================================

required_config = {
    "AUTH_TOKEN": AUTH_TOKEN,
    "TELEGRAM_BOT_TOKEN": TELEGRAM_BOT_TOKEN,
    "TELEGRAM_CHAT_GREEN": TELEGRAM_CHAT_GREEN,
    "TELEGRAM_CHAT_BLUE": TELEGRAM_CHAT_BLUE,
    "TELEGRAM_CHAT_PINK": TELEGRAM_CHAT_PINK,
    "TELEGRAM_CHAT_WHITE": TELEGRAM_CHAT_WHITE,
}

missing_config = [
    key for key, value in required_config.items()
    if not value
]

if missing_config:
    raise RuntimeError(
        f"Missing environment variables: {', '.join(missing_config)}"
    )


# ==========================================================
# TEAM -> TELEGRAM CHAT ID
# ==========================================================

TEAM_CHAT_IDS = {
    "green": TELEGRAM_CHAT_GREEN,
    "blue": TELEGRAM_CHAT_BLUE,
    "pink": TELEGRAM_CHAT_PINK,
    "white": TELEGRAM_CHAT_WHITE,
}


# ==========================================================
# LOGGING
# ==========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger(__name__)


# ==========================================================
# FASTAPI
# ==========================================================

app = FastAPI(
    title="Lead Telegram Webhook",
    version="1.0.0"
)


# ==========================================================
# REQUEST MONITORING
# ==========================================================

SENSITIVE_HEADERS = {
    "authorization",
    "cookie",
    "proxy-authorization",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
}


def _request_body_for_log(body: bytes) -> str:
    if not body:
        return "<empty>"

    text = body.decode("utf-8", errors="replace")
    try:
        return json.dumps(
            json.loads(text),
            ensure_ascii=False,
            indent=2,
        )
    except (json.JSONDecodeError, TypeError):
        return text


def _split_telegram_message(text: str, limit: int = 4000) -> list[str]:
    return [text[index:index + limit] for index in range(0, len(text), limit)]


async def _send_monitor_message(message: str) -> None:
    telegram_url = (
        f"https://api.telegram.org/bot"
        f"{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            chunks = _split_telegram_message(message)
            for index, chunk in enumerate(chunks, start=1):
                prefix = (
                    f"[part {index}/{len(chunks)}]\n"
                    if len(chunks) > 1
                    else ""
                )
                response = await client.post(
                    telegram_url,
                    data={
                        "chat_id": TELEGRAM_MONITOR_CHAT_ID,
                        "text": prefix + chunk,
                    },
                )
                response.raise_for_status()

                telegram_response = response.json()
                if telegram_response.get("ok") is not True:
                    raise RuntimeError(str(telegram_response))
    except (httpx.HTTPError, ValueError, RuntimeError) as exc:
        logger.error("Failed to send request log to Telegram: %s", exc)


@app.middleware("http")
async def monitor_webhook_requests(request: Request, call_next):
    if request.url.path != "/webhook":
        return await call_next(request)

    started_at = time.perf_counter()
    body = await request.body()

    # Restore the body so FastAPI can still validate and parse it.
    body_delivered = False

    async def receive():
        nonlocal body_delivered
        if body_delivered:
            return {"type": "http.request", "body": b"", "more_body": False}
        body_delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    request._receive = receive
    status_code = 500
    error = None

    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        client_address = (
            f"{request.client.host}:{request.client.port}"
            if request.client
            else "unknown"
        )
        headers = "\n".join(
            f"{name}: {'<redacted>' if name.lower() in SENSITIVE_HEADERS else value}"
            for name, value in request.headers.items()
        ) or "<empty>"

        report = (
            "Incoming /webhook request\n"
            f"Time (UTC): {datetime.now(timezone.utc).isoformat()}\n"
            f"Method: {request.method}\n"
            f"URL: {request.url}\n"
            f"Client: {client_address}\n"
            f"Status: {status_code}\n"
            f"Duration: {elapsed_ms:.2f} ms\n"
            f"Error: {error or '<none>'}\n\n"
            f"Headers:\n{headers}\n\n"
            f"Body:\n{_request_body_for_log(body)}"
        )
        await _send_monitor_message(report)


# ==========================================================
# REQUEST MODEL
# ==========================================================

class Lead(BaseModel):
    email: EmailStr
    subid: str
    buyer: str
    team: str
    teamleader: str
    buyertag: str


# ==========================================================
# HEALTH CHECK
# ==========================================================

@app.get("/")
async def root():
    return {
        "success": True,
        "service": "Lead Telegram Webhook"
    }


# ==========================================================
# WEBHOOK
# ==========================================================

@app.post("/webhook")
async def webhook(
    lead: Lead,
    x_auth_token: str | None = Header(default=None)
):

    # ------------------------------------------------------
    # AUTH
    # ------------------------------------------------------

    if not x_auth_token:
        raise HTTPException(
            status_code=401,
            detail="Authorization token is missing"
        )

    if x_auth_token != AUTH_TOKEN:
        raise HTTPException(
            status_code=401,
            detail="Invalid authorization token"
        )

    # ------------------------------------------------------
    # NORMALIZE TEAM
    # ------------------------------------------------------

    team = lead.team.strip().lower()

    # ------------------------------------------------------
    # FIND TELEGRAM CHAT
    # ------------------------------------------------------

    if team not in TEAM_CHAT_IDS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown team: {team}. "
                f"Allowed values: green, blue, pink, white"
            )
        )

    chat_id = TEAM_CHAT_IDS[team]

    # ------------------------------------------------------
    # TELEGRAM MESSAGE
    # ------------------------------------------------------

    message = (
        "📩 <b>New DEP</b>\n\n"
        f"📧 <b>Email:</b> {lead.email}\n"
        f"🔗 <b>SubID:</b> {lead.subid}\n"
        f"👤 <b>Buyer:</b> {lead.buyer}\n"
        f"👥 <b>Team:</b> {team}\n"
        f"🦁 <b>teamleader:</b> {lead.teamleader}\n"
        f"🎁 <b>buyertag:</b> {lead.buyertag}"
    )

    # ------------------------------------------------------
    # TELEGRAM API
    # ------------------------------------------------------

    telegram_url = (
        f"https://api.telegram.org/bot"
        f"{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    telegram_data = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:

            response = await client.post(
                telegram_url,
                data=telegram_data
            )

    except httpx.RequestError as e:

        logger.error(
            "Telegram connection error: %s",
            str(e)
        )

        raise HTTPException(
            status_code=502,
            detail="Failed to connect to Telegram"
        )

    # ------------------------------------------------------
    # TELEGRAM RESPONSE
    # ------------------------------------------------------

    try:
        telegram_response = response.json()
    except Exception:
        telegram_response = {}

    if (
        response.status_code != 200
        or telegram_response.get("ok") is not True
    ):

        logger.error(
            "Telegram API error: %s",
            telegram_response
        )

        raise HTTPException(
            status_code=502,
            detail="Telegram API error"
        )

    # ------------------------------------------------------
    # SUCCESS
    # ------------------------------------------------------

    logger.info(
        "Lead sent successfully | team=%s | subid=%s",
        team,
        lead.subid
    )

    return {
        "success": True,
        "message": "Lead successfully sent to Telegram",
        "team": team
    }
