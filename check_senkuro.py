#!/usr/bin/env python3
"""
Senkuro Smart Auto-Trade & Bank Assistant v95.0
-----------------------------------------------
- Рабочее окно авто-обменов: 09:00–18:00 по Киеву (ZoneInfo("Europe/Kyiv"), авто зимнее/летнее время).
- Ультра-экономный расход украинского резидентского прокси (< 0.5 МБ/день):
  * ВСЁ сканирование целей и 20-минутный мониторинг cesium254 идут через бесплатный Opera VPN (0 байт твоего прокси).
  * Украинский прокси (UKRAINE_PROXY_URL) используется ТОЛЬКО для голых GraphQL-мутаций отправки/отмены трейдов (~5-10 КБ/запрос).
- Вход БЕЗ пароля и БЕЗ браузера для отправки: используется только SENKURO_MAIN_TOKEN (access_token от senkuro.com).
- Ранги: ВСЕ (F, D, C, B, A, S). Закреплённые (locked) и дорогие (>= 1.50 чистыми) карты никогда не тратятся.
- Математика ставок (строго в плюс):
  * net >= 2.60 -> строго 2x того же ранга
  * 2.00 <= net < 2.60 -> 1x того же ранга + 1x младшего ранга (приоритетно) или 1-в-1
  * 1.60 <= net < 2.00 -> строго 1-в-1
- Мониторинг каждые 20 мин: как только залетела дорогая карта (>= 1.50 чистыми), приходит уведомление с кнопкой "🏦 Отправить в банк (goldlotus)".
"""

import argparse
import asyncio
import html
import io
import json
import os
import random
import re
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from playwright.async_api import BrowserContext, Page, async_playwright

# Принудительно IPv4 для api.telegram.org (убирает Errno 101 на IPv6 в GitHub Actions)
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if host and "telegram.org" in str(host):
        return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


socket.getaddrinfo = _ipv4_only_getaddrinfo

# ==============================================================================
# 1. КОНФИГУРАЦИЯ
# ==============================================================================

APP_VERSION_TAG = "v95.0"
APP_HEADER_VERSION = "2.2.1"
GRAPHQL_API_URL = "https://api.senkuro.com/graphql"

KYIV_TZ = ZoneInfo("Europe/Kyiv")
WORK_START_HOUR = 9
WORK_END_HOUR = 18
WAVE_INTERVAL_SEC = 61 * 60       # Скользящее окно 61 мин от времени КАЖДОГО трейда (без лишнего простоя)
RATE_LIMIT_RETRY_SEC = 10 * 60    # Если сайт вернул лимит — повторная проверка через 10 мин
MIN_WAVE_COOLDOWN_SEC = 5 * 60    # Минимум 5 мин между авто-прогонами
MONITOR_INTERVAL_SEC = 20 * 60
MAX_TRADES_PER_WAVE = 9           # До 9 обменов в скользящем часе (1 слот держим в запасе под банк)
MAX_ORDERS_PER_BATCH = 5          # До 5 человек на 1 комбинацию (до 9, если комбинация одна)
DAILY_CAP_MIN = 50                # Случайный дневной потолок (минимум) для «очеловечивания»
DAILY_CAP_MAX = 62                # Случайный дневной потолок (максимум)

MAIN_ACCOUNT_SLUG = os.environ.get("SENKURO_MAIN_SLUG", "cesium254").strip() or "cesium254"
MAIN_ACCOUNT_UID = os.environ.get("SENKURO_MAIN_UID", "VVNFUjoxODAxNDM0ODEzOTI0ODE4MDE").strip() or "VVNFUjoxODAxNDM0ODEzOTI0ODE4MDE"
MAIN_ACCOUNT_URL = f"https://senkuro.com/users/{MAIN_ACCOUNT_SLUG}"
MAIN_CARDS_URL = f"https://senkuro.com/users/{MAIN_ACCOUNT_SLUG}/cards"

BANK_ACCOUNT_SLUG = os.environ.get("SENKURO_BANK_SLUG", "goldlotus").strip() or "goldlotus"
BANK_ACCOUNT_URL = f"https://senkuro.com/users/{BANK_ACCOUNT_SLUG}"
DAO_BANK_SLUG = os.environ.get("SENKURO_DAO_SLUG", "tpdao").strip() or "tpdao"
DAO_BANK_URL = f"https://senkuro.com/users/{DAO_BANK_SLUG}"
DAO_SITE_URL = "https://trading-platform-manga.xyz"
BANK_ACCOUNTS_EXCLUDE = {BANK_ACCOUNT_SLUG.lower(), DAO_BANK_SLUG.lower(), "inquisition"}
SENT_USER_COOLDOWN_SEC = 7 * 86400       # 7 дней: не более 1 предложения одному игроку раз в неделю
DECLINED_USER_COOLDOWN_SEC = 14 * 86400  # 14 дней: если игрок отклонил обмен, не беспокоим его 2 недели
DEFAULT_MANUAL_BLACKLIST: dict[str, dict[str, Any]] = {}

SENKURO_MAIN_TOKEN = os.environ.get("SENKURO_MAIN_TOKEN", "").strip()
SENKURO_TRADE_CHECK_RAW = os.environ.get("SENKURO_TRADE_CHECK", "").strip()
UKRAINE_PROXY_RAW = os.environ.get("UKRAINE_PROXY_URL", "").strip()

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = (os.environ.get("TELEGRAM_CHAT_ID", "").strip() or "457787014")

SESSIONS_DIR = Path(".sessions")
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
DEBUG_LOG_FILE = Path("/tmp/senkuro_trader_debug.log")
TG_OFFSET_FILE = Path("/tmp/tg_offset.txt")
EARLY_QUEUE_FILE = Path("/tmp/senkuro_early_queue.jsonl")
TRADE_CHECK_COOKIES_FILE = SESSIONS_DIR / "trade_check_cookies.json"

SENKUTOOLS_AMO_API_URL = "https://addons.mozilla.org/api/v5/addons/addon/senkutools/"
SENKUTOOLS_AMO_PAGE_URL = "https://addons.mozilla.org/ru/firefox/addon/senkutools/"
SENKUTOOLS_PRICES_FILE = SESSIONS_DIR / "senkutools_prices.json"
SENKUTOOLS_META_FILE = SESSIONS_DIR / "senkutools_meta.json"
TRADE_DB_FILE = SESSIONS_DIR / "trade_targets_db.json"
AUTO_STATE_FILE = SESSIONS_DIR / "auto_trade_state.json"

BANK_COMMISSION_MULT = 0.80
DAO_COMMISSION_MULT = 0.90        # Комиссия DAO 10% (выкуп x0.90)
MIN_BANK_PROFIT_NET = 1.50
MIN_TARGET_NET_PRICE = 1.60
TARGET_TTL_SECONDS = 72 * 3600

SEARCHABLE_RANKS = ("D", "C", "B", "A", "S")
LOWER_RANK_MAP = {"D": "F", "C": "D", "B": "C", "A": "B", "S": "A"}
LOWER2_RANK_MAP = {"C": "F", "B": "D", "A": "C", "S": "B"}
RANK_ORDER = ("R", "S", "A", "B", "C", "D", "F")
RANK_BADGE = {
    "R": "💠[R]",
    "S": "🔴[S]",
    "A": "🟡[A]",
    "B": "🟣[B]",
    "C": "🔵[C]",
    "D": "🟢[D]",
    "F": "⚪[F]",
}

SENKUTOOLS_DB: dict[str, dict[str, Any]] = {}
SENKUTOOLS_META: dict[str, Any] = {}
STOP_FLAG: bool = False
ACTIVE_JOB_TASK: Optional[asyncio.Task] = None
ACTIVE_JOB_NAME: str = ""
QUEUED_KEYS: set[str] = set()
BANK_PENDING_CARDS: dict[str, dict[str, Any]] = {}


def kyiv_now() -> datetime:
    return datetime.now(KYIV_TZ)


def is_working_hours_kyiv() -> bool:
    h = kyiv_now().hour
    return WORK_START_HOUR <= h < WORK_END_HOUR


def parse_proxy_url(raw: str) -> Optional[str]:
    """Поддерживает оба формата: 'host:port:user:pass' и 'http://user:pass@host:port'."""
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith("http://") or s.startswith("https://"):
        return s
    parts = s.split(":")
    if len(parts) == 4:
        host, port, user, pwd = parts
        return f"http://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pwd, safe='')}@{host}:{port}"
    if len(parts) == 2:
        return f"http://{parts[0]}:{parts[1]}"
    return None


def log_debug(msg: str) -> None:
    ts = kyiv_now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts} Kyiv] {msg}"
    print(line, flush=True)
    try:
        if DEBUG_LOG_FILE.exists() and DEBUG_LOG_FILE.stat().st_size > 220_000:
            DEBUG_LOG_FILE.write_bytes(DEBUG_LOG_FILE.read_bytes()[-130_000:])
        with open(DEBUG_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ==============================================================================
# 2. TELEGRAM API + МЕНЮ
# ==============================================================================

def get_reply_keyboard() -> dict:
    return {
        "keyboard": [
            [{"text": "🃏 Мои карты"}, {"text": "🎯 Найти обмены"}],
            [{"text": "⚡ Авто-волна"}, {"text": "📜 Лог"}],
        ],
        "resize_keyboard": True,
        "is_persistent": False,
        "input_field_placeholder": "Выберите действие 🎛 👇",
    }


def tg_request(method: str, payload: dict, max_retries: int = 4) -> dict:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return {"ok": True}
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            if e.code == 429 and attempt < max_retries:
                retry_after = 5
                try:
                    retry_after = int((json.loads(err_body).get("parameters") or {}).get("retry_after") or 5)
                except Exception:
                    pass
                time.sleep(max(2, min(retry_after + 1, 30)))
                continue
            log_debug(f"[TG ERROR] {method} ({e.code}): {err_body[:200]}")
            return {"ok": False, "error_code": e.code, "error": err_body}
        except Exception as e:
            if attempt < max_retries:
                time.sleep(2.0)
                continue
            log_debug(f"[TG ERROR] {method}: {e}")
            return {"ok": False, "error": str(e)}
    return {"ok": False}


def _split_long_text(text: str, limit: int = 3800) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, cur, cur_len = [], [], 0
    for ln in text.splitlines(keepends=True):
        if cur_len + len(ln) > limit and cur:
            parts.append("".join(cur).rstrip())
            cur, cur_len = [ln], len(ln)
        else:
            cur.append(ln)
            cur_len += len(ln)
    if cur:
        parts.append("".join(cur).rstrip())
    return parts or [text[:limit]]


def send_tg_message(text: str, add_keyboard: bool = True, inline_markup: Optional[dict] = None) -> dict:
    chunks = _split_long_text(text)
    last_res: dict[str, Any] = {"ok": False}
    for idx, ch in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        payload: dict[str, Any] = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": ch,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if is_last:
            if inline_markup:
                payload["reply_markup"] = inline_markup
            elif add_keyboard:
                payload["reply_markup"] = get_reply_keyboard()
        res = tg_request("sendMessage", payload)
        if not res.get("ok"):
            plain = dict(payload)
            plain.pop("parse_mode", None)
            res = tg_request("sendMessage", plain)
        last_res = res
        if not is_last:
            time.sleep(0.5)
    return last_res


def send_tg_multipart(method: str, file_field: str, filename: str, file_bytes: bytes, mime_type: str, extra_fields: dict[str, str]) -> dict:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return {"ok": False}
    boundary = f"----SenkuroTrader{int(time.time() * 1000)}"
    body = bytearray()
    for k, v in extra_fields.items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        body.extend(f"{v}\r\n".encode("utf-8"))
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode("utf-8"))
    body.extend(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
    body.extend(file_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    req = urllib.request.Request(
        url,
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    last_err = ""
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=35) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = str(e)
            log_debug(f"[TG MULTIPART ERR #{attempt}/3] {method}: {e}")
            if attempt < 3:
                time.sleep(1.5 * attempt)
    return {"ok": False, "error": last_err}


def send_tg_media_album(images_bytes: list[bytes], caption: str = "") -> bool:
    if not images_bytes or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    if len(images_bytes) == 1:
        fields = {"chat_id": str(TELEGRAM_CHAT_ID), "parse_mode": "HTML"}
        if caption:
            fields["caption"] = caption[:960]
        res = send_tg_multipart("sendPhoto", "photo", "card.jpg", images_bytes[0], "image/jpeg", fields)
        return bool(res.get("ok"))

    boundary = f"----SenkuroAlbum{int(time.time() * 1000)}"
    media = []
    for i in range(len(images_bytes)):
        item: dict[str, Any] = {"type": "photo", "media": f"attach://p{i}"}
        if i == 0 and caption:
            item["caption"] = caption[:960]
            item["parse_mode"] = "HTML"
        media.append(item)
    body = bytearray()
    for k, v in [("chat_id", str(TELEGRAM_CHAT_ID)), ("media", json.dumps(media, ensure_ascii=False))]:
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        body.extend(f"{v}\r\n".encode("utf-8"))
    for i, b in enumerate(images_bytes):
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="p{i}"; filename="card_{i}.jpg"\r\n'.encode("utf-8"))
        body.extend(b"Content-Type: image/jpeg\r\n\r\n")
        body.extend(b)
        body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMediaGroup"
    req = urllib.request.Request(
        url,
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                if json.loads(resp.read().decode("utf-8")).get("ok"):
                    return True
        except Exception as e:
            log_debug(f"[TG ALBUM ERR #{attempt}/3] {e}")
            if attempt < 3:
                time.sleep(1.5 * attempt)
    return False


def send_debug_log() -> None:
    if not DEBUG_LOG_FILE.exists():
        send_tg_message("ℹ️ Файл лога пока пуст.", add_keyboard=True)
        return
    raw = DEBUG_LOG_FILE.read_bytes()[-150_000:]
    fields = {
        "chat_id": str(TELEGRAM_CHAT_ID),
        "caption": f"📜 <b>Лог помощника Senkuro {APP_VERSION_TAG}</b> ({max(1, len(raw)//1024)} КБ)",
        "parse_mode": "HTML",
        "reply_markup": json.dumps(get_reply_keyboard(), ensure_ascii=False),
    }
    res = send_tg_multipart("sendDocument", "document", "senkuro_trader_log.txt", raw, "text/plain", fields)
    if not res.get("ok"):
        tail = raw[-2800:].decode("utf-8", errors="ignore").replace("<", "&lt;").replace(">", "&gt;")
        send_tg_message(f"<pre>{tail}</pre>", add_keyboard=True)


# ==============================================================================
# 3. БАЗА ЦЕН SENKUTOOLS (АВТООБНОВЛЕНИЕ) + ЛОКАЛЬНАЯ БАЗА ЦЕЛЕЙ И СОСТОЯНИЯ
# ==============================================================================

def _load_cached_senkutools() -> None:
    global SENKUTOOLS_DB, SENKUTOOLS_META
    if not SENKUTOOLS_DB and SENKUTOOLS_PRICES_FILE.exists():
        try:
            SENKUTOOLS_DB = json.loads(SENKUTOOLS_PRICES_FILE.read_text(encoding="utf-8"))
        except Exception:
            SENKUTOOLS_DB = {}
    if not SENKUTOOLS_META and SENKUTOOLS_META_FILE.exists():
        try:
            SENKUTOOLS_META = json.loads(SENKUTOOLS_META_FILE.read_text(encoding="utf-8"))
        except Exception:
            SENKUTOOLS_META = {}


def ensure_senkutools_db(force_check: bool = True) -> dict[str, Any]:
    global SENKUTOOLS_DB, SENKUTOOLS_META
    _load_cached_senkutools()
    cached_ver = str(SENKUTOOLS_META.get("version") or "")
    note = "из кэша"
    if force_check or not SENKUTOOLS_DB:
        try:
            req = urllib.request.Request(
                SENKUTOOLS_AMO_API_URL,
                headers={"User-Agent": f"Mozilla/5.0 SenkuroTrader/{APP_VERSION_TAG}"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                amo = json.loads(resp.read().decode("utf-8"))
            cur_v = amo.get("current_version") or {}
            latest_ver = str(cur_v.get("version") or "").strip()
            xpi_url = str((cur_v.get("file") or {}).get("url") or "").strip()
            last_upd = str(amo.get("last_updated") or "")[:10]

            if latest_ver and xpi_url and (latest_ver != cached_ver or not SENKUTOOLS_DB):
                log_debug(f"[SENKUTOOLS] Загружаю новую версию v{latest_ver}...")
                req_x = urllib.request.Request(xpi_url, headers={"User-Agent": f"Mozilla/5.0 SenkuroTrader/{APP_VERSION_TAG}"})
                with urllib.request.urlopen(req_x, timeout=25) as xr:
                    xpi_bytes = xr.read()
                with zipfile.ZipFile(io.BytesIO(xpi_bytes)) as zf:
                    raw_db = json.loads(zf.read("database.json").decode("utf-8"))
                parsed_db: dict[str, dict[str, Any]] = {}
                if isinstance(raw_db, dict):
                    for slug_k, val in raw_db.items():
                        if isinstance(val, dict) and val.get("price") is not None:
                            try:
                                parsed_db[str(slug_k).strip().lower()] = {
                                    "price": float(val["price"]),
                                    "rank": str(val.get("rank") or "?").upper(),
                                    "name": str(val.get("name") or slug_k),
                                    "manga": str(val.get("manga") or ""),
                                }
                            except Exception:
                                pass
                if parsed_db:
                    SENKUTOOLS_DB = parsed_db
                    SENKUTOOLS_META = {
                        "version": latest_ver,
                        "last_updated": last_upd,
                        "cards_count": len(parsed_db),
                        "checked_at": kyiv_now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    SENKUTOOLS_PRICES_FILE.write_text(json.dumps(parsed_db, ensure_ascii=False), encoding="utf-8")
                    SENKUTOOLS_META_FILE.write_text(json.dumps(SENKUTOOLS_META, ensure_ascii=False), encoding="utf-8")
                    note = f"обновлена до {latest_ver}"
                    log_debug(f"[SENKUTOOLS OK] Сохранена база v{latest_ver} ({len(parsed_db)} карт).")
            elif latest_ver:
                SENKUTOOLS_META["version"] = latest_ver
                SENKUTOOLS_META["last_updated"] = last_upd or SENKUTOOLS_META.get("last_updated", "")
                SENKUTOOLS_META["cards_count"] = len(SENKUTOOLS_DB)
                note = "актуальна"
        except Exception as e:
            log_debug(f"[SENKUTOOLS WARN] {e}")
            note = "из кэша" if SENKUTOOLS_DB else "недоступна"

    return {
        "version": str(SENKUTOOLS_META.get("version") or "—"),
        "last_updated": str(SENKUTOOLS_META.get("last_updated") or ""),
        "cards_count": len(SENKUTOOLS_DB),
        "note": note,
    }


def get_net_price(slug: str) -> Optional[float]:
    clean = str(slug or "").strip("/").split("/")[-1].lower()
    entry = SENKUTOOLS_DB.get(clean)
    if not entry:
        return None
    raw_p = entry["price"] if isinstance(entry, dict) else float(entry)
    return round(float(raw_p) * BANK_COMMISSION_MULT, 2)


def format_st_header(st_info: dict[str, Any]) -> str:
    upd = f", от {st_info['last_updated']}" if st_info.get("last_updated") else ""
    return (
        f"🏦 <b><a href='{SENKUTOOLS_AMO_PAGE_URL}'>SenkuTools</a>:</b> "
        f"v<b>{st_info['version']}</b> ({st_info['note']}{upd} | {st_info['cards_count']} карт)"
    )


def load_trade_db() -> dict[str, Any]:
    default_db: dict[str, Any] = {
        "guild_blacklist": {},
        "banned_blacklist": {},  # owner_slug -> {"reason": ..., "ts": ts} (пропуск на 7 дней)
        "manual_blacklist": {k: dict(v) for k, v in DEFAULT_MANUAL_BLACKLIST.items()},  # вечный ЧС (исключённые навсегда)
        "sent_users": {},        # owner_slug -> ts (14 дней: не более 1 трейда человеку раз в 2 недели)
        "declined_users": {},    # owner_slug -> ts (30 дней: отклонил наш обмен -> не беспокоим месяц)
        "declined_seen": {},     # "owner_slug|cards_sig" -> ts (маркер уже просмотренных отказов)
        "shown_users": {},
        "sent_trades": {},       # "owner_slug|card_slug" -> ts (не шлём повторно 48 ч)
        "targets": {},
        "scanned_cards": {},
        "dao_price_cache": {},
    }
    if TRADE_DB_FILE.exists():
        try:
            loaded = json.loads(TRADE_DB_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k, v in default_db.items():
                    if k not in loaded or not isinstance(loaded[k], dict):
                        loaded[k] = v
                # Фильтр гильдий снят в v91.0 — очищаем старый guild_blacklist автоматически
                loaded["guild_blacklist"] = {}
                now_ts = time.time()
                loaded["banned_blacklist"] = {
                    u_k: u_v for u_k, u_v in loaded.get("banned_blacklist", {}).items()
                    if isinstance(u_v, dict) and now_ts - float(u_v.get("ts") or 0) < 7 * 86400
                }
                loaded["sent_users"] = {
                    str(u_k).strip().lower(): float(u_ts or 0)
                    for u_k, u_ts in loaded.get("sent_users", {}).items()
                    if now_ts - float(u_ts or 0) < SENT_USER_COOLDOWN_SEC
                }
                # Переносим свежие отправки из старого sent_trades ("owner|card") в sent_users, чтобы не спамить сразу после обновления
                for st_k, st_ts in loaded.get("sent_trades", {}).items():
                    if "|" in str(st_k) and now_ts - float(st_ts or 0) < SENT_USER_COOLDOWN_SEC:
                        u_slug = str(st_k).split("|", 1)[0].strip().lower()
                        if u_slug and float(st_ts or 0) > loaded["sent_users"].get(u_slug, 0.0):
                            loaded["sent_users"][u_slug] = float(st_ts or 0)
                loaded["declined_users"] = {
                    str(u_k).strip().lower(): float(u_ts or 0)
                    for u_k, u_ts in loaded.get("declined_users", {}).items()
                    if now_ts - float(u_ts or 0) < DECLINED_USER_COOLDOWN_SEC
                }
                loaded["declined_seen"] = {
                    str(d_k).strip().lower(): float(d_ts or 0)
                    for d_k, d_ts in loaded.get("declined_seen", {}).items()
                    if now_ts - float(d_ts or 0) < DECLINED_USER_COOLDOWN_SEC
                }
                # Ручной ЧС снят в v91.0 — очищаем автоматически
                loaded["manual_blacklist"] = {}
                return loaded
        except Exception:
            pass
    return default_db


def _is_user_blocked(owner_slug: Optional[str], db: dict[str, Any]) -> bool:
    low = str(owner_slug or "").strip().lower()
    if not low or low == MAIN_ACCOUNT_SLUG.lower() or low in BANK_ACCOUNTS_EXCLUDE:
        return True
    if low in db.get("banned_blacklist", {}):
        return True
    if low in db.get("sent_users", {}):
        return True
    if low in db.get("declined_users", {}):
        return True
    return False


def save_trade_db(db: dict[str, Any]) -> None:
    try:
        now = time.time()
        db["scanned_cards"] = {k: ts for k, ts in db.get("scanned_cards", {}).items() if now - float(ts or 0) < TARGET_TTL_SECONDS}
        db["dao_price_cache"] = {
            k: v for k, v in db.get("dao_price_cache", {}).items()
            if isinstance(v, dict) and now - float(v.get("ts") or 0) < 12 * 3600
        }
        db["sent_trades"] = {k: ts for k, ts in db.get("sent_trades", {}).items() if now - float(ts or 0) < 48 * 3600}
        db["sent_users"] = {str(k).strip().lower(): float(ts or 0) for k, ts in db.get("sent_users", {}).items() if now - float(ts or 0) < SENT_USER_COOLDOWN_SEC}
        db["declined_users"] = {str(k).strip().lower(): float(ts or 0) for k, ts in db.get("declined_users", {}).items() if now - float(ts or 0) < DECLINED_USER_COOLDOWN_SEC}
        db["declined_seen"] = {str(k).strip().lower(): float(ts or 0) for k, ts in db.get("declined_seen", {}).items() if now - float(ts or 0) < DECLINED_USER_COOLDOWN_SEC}
        db["guild_blacklist"] = {}
        db["manual_blacklist"] = {}
        db["banned_blacklist"] = {k: v for k, v in db.get("banned_blacklist", {}).items() if now - float(v.get("ts") or 0) < 7 * 86400}
        # Чистим targets от протухших, уже отправленных и заблокированных (гильдии/баны/отказы/14д-кулдаун)
        sent_tr = db.get("sent_trades", {})
        db["targets"] = {
            k: v for k, v in db.get("targets", {}).items()
            if isinstance(v, dict)
            and now - float(v.get("verified_at") or 0) < TARGET_TTL_SECONDS
            and k not in sent_tr
            and not _is_user_blocked(v.get("user_slug"), db)
        }
        TRADE_DB_FILE.write_text(json.dumps(db, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log_debug(f"[DB SAVE WARN] {e}")


_LAST_GH_STATE_SYNC_TS: float = 0.0
GH_STATE_SYNC_INTERVAL_SEC = 20 * 60


def sync_state_to_github_branch(force: bool = False) -> None:
    """
    Сохраняет trade_db.json и auto_state.json в отдельную ветку bot-state (НЕ main!) каждые ~20 мин и после волн.
    Это гарантирует, что база не потеряется даже при отмене запуска GitHub Actions новым коммитом.
    """
    global _LAST_GH_STATE_SYNC_TS
    token = os.environ.get("GH_STATE_TOKEN", "").strip()
    repo = os.environ.get("GH_REPO", "").strip()
    if not token or not repo:
        return
    now = time.time()
    if not force and (now - _LAST_GH_STATE_SYNC_TS) < GH_STATE_SYNC_INTERVAL_SEC:
        return
    if not TRADE_DB_FILE.exists() and not AUTO_STATE_FILE.exists():
        return
    try:
        import shutil
        sync_dir = Path("/tmp/senkuro_state_sync")
        if sync_dir.exists():
            shutil.rmtree(sync_dir, ignore_errors=True)
        sync_dir.mkdir(parents=True, exist_ok=True)
        copied = 0
        for p in (TRADE_DB_FILE, AUTO_STATE_FILE):
            if p.exists():
                (sync_dir / p.name).write_bytes(p.read_bytes())
                copied += 1
        if not copied:
            return
        remote_url = f"https://x-access-token:{token}@github.com/{repo}.git"
        cmds = [
            ["git", "init", "-b", "bot-state"],
            ["git", "config", "user.name", "senkuro-bot"],
            ["git", "config", "user.email", "bot@users.noreply.github.com"],
            ["git", "add", "."],
            ["git", "commit", "-m", f"state sync {kyiv_now().strftime('%Y-%m-%d %H:%M Kyiv')}"],
            ["git", "push", "--force", remote_url, "bot-state:bot-state"],
        ]
        for c in cmds:
            r = subprocess.run(c, cwd=str(sync_dir), capture_output=True, text=True, timeout=25)
            if r.returncode != 0:
                log_debug(f"[STATE SYNC WARN] {c[1]} rc={r.returncode}")
                return
        _LAST_GH_STATE_SYNC_TS = time.time()
        log_debug("[STATE SYNC OK] trade_db.json и auto_state.json сохранены в ветку bot-state.")
    except Exception as e:
        log_debug(f"[STATE SYNC WARN] {e}")


def load_auto_state() -> dict[str, Any]:
    default_st: dict[str, Any] = {
        "last_morning_reset_date": "",
        "last_wave_ts": 0.0,
        "last_monitor_ts": 0.0,
        "notified_profitable_ids": [],
        "bank_uid": "",
        "token_warned_ts": 0.0,
    }
    if AUTO_STATE_FILE.exists():
        try:
            d = json.loads(AUTO_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                default_st.update(d)
        except Exception:
            pass
    return default_st


def save_auto_state(st: dict[str, Any]) -> None:
    try:
        AUTO_STATE_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


# ==============================================================================
# 4. ГОЛЫЕ GRAPHQL-ЗАПРОСЫ ЧЕРЕЗ УКРАИНСКИЙ ПРОКСИ (~5 КБ/ЗАПРОС!)
# ==============================================================================

GQL_FETCH_USER_BY_SLUG = """
query fetchUserBySlug($slug: String!) {
  user(slug: $slug) { id slug name }
}
"""

GQL_FETCH_USER_CARDS = """
query fetchUserCards($userId: ID!, $after: String, $modifier: UserCardModifierFilter) {
  userCards(
    first: 40
    after: $after
    userId: $userId
    modifier: $modifier
    orderBy: { field: CREATED_AT, direction: DESC }
  ) {
    edges {
      node {
        cardId
        quantity
        modifier
        shard
        locked
        card {
          id
          slug
          rank
          titles { lang content }
          image { original { url } }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

GQL_FETCH_CARD_TRADES = """
query fetchCardTrades($userId: ID!, $status: CardTradeStatus) {
  cardTrades(first: 40, userId: $userId, status: $status, orderBy: { field: CREATED_AT, direction: DESC }) {
    edges {
      node {
        id
        status
        createdAt
        viewerCanDecline
        source { id slug }
        destination { id slug }
      }
    }
  }
}
"""

GQL_SUGGEST_CARD_TRADE = """
mutation suggestCardTrade($input: SuggestCardTradeInput!) {
  suggestCardTrade(input: $input) { success }
}
"""

GQL_DECLINE_CARD_TRADE = """
mutation declineCardTrade($input: DeclineCardTradeInput!) {
  declineCardTrade(input: $input) { success }
}
"""

GQL_CANCEL_CARD_TRADE = """
mutation cancelCardTrade($input: CancelCardTradeInput!) {
  cancelCardTrade(input: $input) { success }
}
"""


def _build_proxy_candidates(raw_proxy: str) -> list[str]:
    """
    Возвращает основной прокси + 2 резервных порта Node Proxy (если формат вида host:10000:..._s_0:pass),
    чтобы при зависании или 407 на одном порту бот сам переключался на соседний порт из того же пакета.
    """
    primary = parse_proxy_url(raw_proxy)
    if not primary:
        return []
    out = [primary]
    m_port = re.search(r"@([^:]+):(\d+)$", primary)
    m_sess = re.search(r"_s_(\d+):", primary)
    if m_port and m_sess:
        base_port = int(m_port.group(2))
        base_sess = int(m_sess.group(1))
        for delta in (1, 2):
            alt = re.sub(r"_s_\d+:", f"_s_{base_sess + delta}:", primary, count=1)
            alt = re.sub(r"@([^:]+):\d+$", rf"@:{base_port + delta}", alt, count=1)
            if alt not in out:
                out.append(alt)
    return out


def direct_ua_gql_call(query: str, variables: dict, op_name: str) -> dict:
    """
    Отправляет голый GraphQL-запрос от имени cesium254 строго через украинский резидентский прокси
    (UKRAINE_PROXY_URL) с авто-фоллбэком по соседним портам Node Proxy при 407/таймауте.
    """
    if not SENKURO_MAIN_TOKEN:
        return {"errors": [{"message": "NO_TOKEN"}]}
    candidates = _build_proxy_candidates(UKRAINE_PROXY_RAW)
    if not candidates:
        return {"errors": [{"message": "NO_UA_PROXY"}]}

    token_hdr = SENKURO_MAIN_TOKEN if SENKURO_MAIN_TOKEN.startswith("Bearer ") else f"Bearer {SENKURO_MAIN_TOKEN}"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "App-Version": APP_HEADER_VERSION,
        "Origin": "https://senkuro.com",
        "Referer": "https://senkuro.com/",
        "Authorization": token_hdr,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    }
    payload = json.dumps({"query": query, "variables": variables, "operationName": op_name}).encode("utf-8")
    last_err = ""
    for attempt in range(1, 4):
        proxy_url = candidates[(attempt - 1) % len(candidates)]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        req = urllib.request.Request(GRAPHQL_API_URL, data=payload, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=22) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")
            log_debug(f"[UA GQL HTTP {e.code}] op={op_name}: {body[:200]}")
            return {"errors": [{"message": f"HTTP {e.code}: {body[:160]}"}]}
        except Exception as e:
            last_err = str(e)
            log_debug(f"[UA GQL ERR try {attempt}/3] op={op_name}: {last_err}")
            if attempt < 3:
                time.sleep(2.0 * attempt)
    return {"errors": [{"message": last_err}]}


def _check_and_alert_token_error(res: dict) -> bool:
    errs = res.get("errors") or []
    err_txt = " ".join(str(e.get("message") or "") for e in errs if isinstance(e, dict)).lower()
    if "407" in err_txt or "proxy authentication" in err_txt:
        st = load_auto_state()
        st["rate_limit_until"] = time.time() + 30 * 60
        if time.time() - float(st.get("proxy407_warned_ts") or 0) > 3 * 3600:
            st["proxy407_warned_ts"] = time.time()
            send_tg_message(
                "⚠️ <b>Прокси вернул ошибку 407 (Proxy Authentication Required) на всех резервных портах!</b>\n"
                "Проверьте баланс/срок пакета в боте <b>NODE Proxy</b> (или обновите секрет <code>UKRAINE_PROXY_URL</code> в GitHub). "
                "Бот поставил паузу 30 мин, чтобы не крутить пустые ошибки.",
                add_keyboard=True,
            )
        save_auto_state(st)
        log_debug("[PROXY 407 STOP] Остановил волну на 30 мин из-за 407 Proxy Authentication Required.")
        return True
    if any(w in err_txt for w in ("unauthorized", "unauthenticated", "401", "invalid token", "expired")):
        st = load_auto_state()
        if time.time() - float(st.get("token_warned_ts") or 0) > 6 * 3600:
            st["token_warned_ts"] = time.time()
            save_auto_state(st)
            send_tg_message(
                "⚠️ <b>Токен авторизации Senkuro устарел!</b>\n"
                "Обновите секрет <code>SENKURO_MAIN_TOKEN</code> на GitHub, чтобы авто-обмены и кнопка банка снова заработали.",
                add_keyboard=True,
            )
        return True
    return False


# ==============================================================================
# 5. БЕСПЛАТНЫЙ OPERA VPN ДЛЯ ПУБЛИЧНОГО СКАНИРОВАНИЯ (0 БАЙТ UA ПРОКСИ)
# ==============================================================================

class LightweightProxyPool:
    def __init__(self) -> None:
        self.procs: list[subprocess.Popen] = []
        self.ports: list[int] = []

    def _port_open(self, port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except Exception:
            return False

    def start_pool(self, count: int = 3) -> list[str]:
        bin_path = Path("bin/opera-proxy")
        if not bin_path.exists():
            return []
        regions = ["EU", "AM", "AS"]
        urls: list[str] = []
        for idx in range(count):
            port = 25410 + idx
            reg = regions[idx % len(regions)]
            if self._port_open(port):
                self.ports.append(port)
                urls.append(f"http://127.0.0.1:{port}")
                continue
            proc = subprocess.Popen(
                [
                    str(bin_path),
                    "-country", reg,
                    "-bind-address", f"127.0.0.1:{port}",
                    "-bootstrap-dns", "https://1.1.1.1/dns-query,https://12.8.8.8/dns-query",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.procs.append(proc)
            for _ in range(25):
                if proc.poll() is not None or self._port_open(port):
                    break
                time.sleep(0.2)
            if self._port_open(port):
                self.ports.append(port)
                urls.append(f"http://127.0.0.1:{port}")
        return urls

    def stop_all(self) -> None:
        for proc in self.procs:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.procs.clear()
        self.ports.clear()


async def gql_public_call(page: Page, query: str, variables: dict, op_name: str) -> dict:
    payload = {"query": query, "variables": variables, "operationName": op_name}
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "App-Version": APP_HEADER_VERSION,
        "Origin": "https://senkuro.com",
        "Referer": "https://senkuro.com/",
    }
    for attempt in range(3):
        try:
            resp = await page.context.request.post(GRAPHQL_API_URL, headers=headers, data=json.dumps(payload), timeout=15000)
            if resp.ok:
                data = await resp.json()
                if isinstance(data, dict) and not data.get("errors"):
                    return data
        except Exception:
            pass
        await asyncio.sleep(1.2)
    return {}


async def fetch_public_user_cards(page: Page, user_id: str, modifier_val: int = 0, max_pages: int = 12) -> list[dict]:
    nodes: list[dict] = []
    after: Optional[str] = None
    for _ in range(max_pages):
        vars_d: dict[str, Any] = {"userId": user_id, "modifier": {"include": [modifier_val]}}
        if after:
            vars_d["after"] = after
        res = await gql_public_call(page, GQL_FETCH_USER_CARDS, vars_d, "fetchUserCards")
        uc = (res.get("data") or {}).get("userCards") or {}
        edges = uc.get("edges") or []
        for e in edges:
            nd = e.get("node")
            if nd:
                nodes.append(nd)
        pi = uc.get("pageInfo") or {}
        if not pi.get("hasNextPage") or not pi.get("endCursor"):
            break
        after = pi["endCursor"]
    return nodes


def extract_card_title(card_obj: dict) -> str:
    titles = card_obj.get("titles") or []
    for lang in ("RU", "EN"):
        for t in titles:
            if str(t.get("lang") or "").upper() == lang and t.get("content"):
                return str(t["content"]).strip()
    if titles and titles[0].get("content"):
        return str(titles[0]["content"]).strip()
    return str(card_obj.get("slug") or "Карта")


def render_card_with_price_badge(raw_bytes: bytes, net_price: Optional[float]) -> Optional[bytes]:
    if not raw_bytes or len(raw_bytes) < 64:
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont
        with Image.open(io.BytesIO(raw_bytes)) as im:
            if getattr(im, "is_animated", False):
                im.seek(0)
            rgb = im.convert("RGB")
            if rgb.width > 1600 or rgb.height > 1600:
                rgb.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            if net_price is not None:
                base = rgb.convert("RGBA")
                w, h = base.size
                font_sz = max(18, min(44, int(w * 0.085)))
                font = None
                for fp in (
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                ):
                    if Path(fp).exists():
                        try:
                            font = ImageFont.truetype(fp, font_sz)
                            break
                        except Exception:
                            pass
                if font is None:
                    font = ImageFont.load_default()
                label = f"{net_price:.2f}"
                ov = Image.new("RGBA", base.size, (0, 0, 0, 0))
                dr = ImageDraw.Draw(ov)
                bb = dr.textbbox((0, 0), label, font=font)
                tw, th = bb[2] - bb[0], bb[3] - bb[1]
                px, py = max(10, int(font_sz * 0.45)), max(6, int(font_sz * 0.28))
                mg = max(10, int(w * 0.035))
                x1, y1 = max(4, w - mg - tw - px * 2), max(4, h - mg - th - py * 2)
                x2, y2 = w - mg, h - mg
                if net_price >= 2.00:
                    bg, brd = (220, 50, 75, 230), (255, 215, 90, 255)
                elif net_price >= MIN_BANK_PROFIT_NET:
                    bg, brd = (26, 155, 72, 230), (145, 255, 175, 255)
                else:
                    bg, brd = (20, 22, 30, 210), (130, 138, 155, 200)
                dr.rounded_rectangle([x1, y1, x2, y2], radius=max(8, int((y2 - y1) * 0.28)), fill=bg, outline=brd, width=max(2, int(w * 0.005)))
                dr.text((x1 + px - bb[0], y1 + py - bb[1]), label, font=font, fill=(255, 255, 255, 255))
                rgb = Image.alpha_composite(base, ov).convert("RGB")
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=94, subsampling=0)
            return out.getvalue()
    except Exception:
        return None


async def launch_browser(pw):
    exe = "/usr/bin/google-chrome-stable" if Path("/usr/bin/google-chrome-stable").exists() else None
    kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
    }
    if exe:
        kwargs["executable_path"] = exe
    return await pw.chromium.launch(**kwargs)


# ==============================================================================
# 6. ИНСПЕКЦИЯ ОСНОВЫ CESIUM254 + СКАНЕР ЦЕЛЕЙ (БЕЗ ГИЛЬДИИ + НЕ ЗАКРЕПЛЕНЫ)
# ==============================================================================

async def inspect_main_account(page: Page) -> dict[str, Any]:
    self_banned = False
    try:
        await page.goto(f"https://senkuro.com/users/{MAIN_ACCOUNT_SLUG}", wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(1.0)
        sb_chk = await page.evaluate(
            """() => {
                const banRe = /пользователь забанен|забанен за нарушение|account is banned|user is banned/i;
                for (const el of Array.from(document.querySelectorAll('*'))) {
                    if (el.closest('header, nav, footer')) continue;
                    for (const attr of ['title', 'aria-label', 'data-tooltip', 'data-tippy-content', 'data-original-title']) {
                        const v = el.getAttribute ? (el.getAttribute(attr) || '') : '';
                        if (v && banRe.test(v)) return {banned: true, redIcon: null};
                    }
                }
                if (banRe.test((document.body.innerText || '').slice(0, 600))) return {banned: true, redIcon: null};
                for (const svg of Array.from(document.querySelectorAll('svg'))) {
                    if (svg.closest('header, nav, footer')) continue;
                    const r = svg.getBoundingClientRect();
                    if (r.width < 10 || r.width > 34 || r.height < 10 || r.height > 34 || r.top < 80 || r.top > 480) continue;
                    const parentBtn = svg.closest('button, a');
                    if (parentBtn && (parentBtn.innerText || '').trim().length >= 3) continue;
                    const cs = window.getComputedStyle(svg);
                    const pCs = svg.parentElement ? window.getComputedStyle(svg.parentElement) : cs;
                    const colStr = (cs.color || '') + ' ' + (cs.fill || '') + ' ' + (cs.stroke || '') + ' ' + (pCs.color || '');
                    const mRgb = colStr.match(/rgb\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)/i);
                    const isRed = mRgb && parseInt(mRgb[1], 10) > 175 && parseInt(mRgb[2], 10) < 105 && parseInt(mRgb[3], 10) < 105;
                    if (isRed || /gavel|hammer/.test((svg.outerHTML || '').toLowerCase())) {
                        return {banned: false, redIcon: {cx: Math.round(r.left + r.width / 2), cy: Math.round(r.top + r.height / 2)}};
                    }
                }
                return {banned: false, redIcon: null};
            }"""
        )
        if (sb_chk or {}).get("banned"):
            self_banned = True
        elif (sb_chk or {}).get("redIcon"):
            ri = sb_chk["redIcon"]
            await page.mouse.move(ri["cx"], ri["cy"])
            await asyncio.sleep(0.35)
            if re.search(r"забанен|нарушение правил|banned", await page.evaluate("() => document.body.innerText || ''"), re.I):
                self_banned = True
    except Exception:
        pass

    cards_nodes = await fetch_public_user_cards(page, MAIN_ACCOUNT_UID, modifier_val=0)
    shards_nodes = await fetch_public_user_cards(page, MAIN_ACCOUNT_UID, modifier_val=1)

    cards_info = []
    fodder_units_by_rank: dict[str, list[dict[str, Any]]] = {r: [] for r in ("F", "D", "C", "B", "A", "S")}
    fodder_by_rank: Counter = Counter()
    profitable_cards = []

    for nd in cards_nodes:
        c = nd.get("card") or {}
        cid = str(c.get("id") or nd.get("cardId") or "")
        slug = str(c.get("slug") or "")
        rank = str(c.get("rank") or "?").upper()
        qty = int(nd.get("quantity") or 1)
        mod = int(nd.get("modifier") or 0)
        locked = bool(nd.get("locked"))
        name = extract_card_title(c)
        img_url = str(((c.get("image") or {}).get("original") or {}).get("url") or "")
        net_p = get_net_price(slug)
        item = {
            "cardId": cid,
            "slug": slug,
            "rank": rank,
            "qty": qty,
            "modifier": mod,
            "locked": locked,
            "name": name,
            "img": img_url,
            "net_price": net_p,
        }
        cards_info.append(item)
        if not locked and cid and qty > 0:
            if net_p is not None and net_p >= MIN_BANK_PROFIT_NET:
                profitable_cards.append(item)
            elif rank in ("F", "D", "C", "B", "A", "S"):
                if rank in SEARCHABLE_RANKS:
                    fodder_by_rank[rank] += qty
                for _ in range(qty):
                    fodder_units_by_rank[rank].append({"cardId": cid, "modifier": mod, "rank": rank, "name": name})

    return {
        "cards": cards_info,
        "shards_count": sum(int(n.get("quantity") or 1) for n in shards_nodes),
        "fodder_by_rank": fodder_by_rank,
        "fodder_units_by_rank": fodder_units_by_rank,
        "profitable": profitable_cards,
        "self_banned": self_banned,
    }


def _is_real_decline_against_inventory(
    offered_slugs: list[str],
    offered_texts: list[str],
    inv_slugs: set[str],
    inv_names: set[str],
) -> Optional[bool]:
    """
    Возвращает:
      True  — все предложенные нами карты до сих пор лежат в нашем инвентаре (человек сам отклонил обмен),
      False — хотя бы одна наша карта уже исчезла (авто-отмена после другого сработавшего обмена/банка),
      None  — не удалось распознать предложенные карты (консервативно пропускаем).
    """
    clean_slugs = [str(s or "").strip().lower() for s in (offered_slugs or []) if str(s or "").strip()]
    if clean_slugs:
        return all(s in inv_slugs for s in clean_slugs)
    clean_texts = [re.sub(r"\s+", " ", str(t or "").strip().lower()) for t in (offered_texts or []) if str(t or "").strip()]
    if clean_texts:
        return all(any(nm and nm in txt for nm in inv_names) for txt in clean_texts)
    return None


async def _is_guest_page(page: Page) -> bool:
    """Возвращает True, если на странице Senkuro пользователь НЕ авторизован (гость)."""
    try:
        if "/login" in (page.url or "").lower():
            return True
        return bool(await page.evaluate(
            """() => {
                // Ищем явную кнопку/ссылку «Войти» в шапке или на странице
                const els = Array.from(document.querySelectorAll('header a, header button, nav a, nav button, a[href*="/login"], button'));
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (!r || r.width === 0 || r.height === 0) continue;
                    const t = (el.textContent || '').trim().toLowerCase();
                    const href = (el.getAttribute('href') || '').toLowerCase();
                    if (t === 'войти' || t === 'вход' || t === 'sign in' || t === 'log in' || href.includes('/login')) {
                        return true;
                    }
                }
                return false;
            }"""
        ))
    except Exception:
        return True


async def _login_trade_check_account(page: Page, ctx: BrowserContext) -> bool:
    """Авторизуется под техническим аккаунтом SENKURO_TRADE_CHECK через реальную кнопку «Войти» на сайте (бесплатный VPN)."""
    if ":" not in SENKURO_TRADE_CHECK_RAW:
        return False
    email_val, pass_val = SENKURO_TRADE_CHECK_RAW.split(":", 1)
    email_val, pass_val = email_val.strip(), pass_val.strip()
    if not email_val or not pass_val:
        return False
    try:
        # 1. Если мы ещё не на senkuro.com — открываем главную
        if "senkuro.com" not in (page.url or "").lower():
            await page.goto("https://senkuro.com/", wait_until="domcontentloaded", timeout=25000)
            await asyncio.sleep(random.uniform(2.0, 2.8))

        # 2. Кликаем реальную кнопку/ссылку «Войти» в шапке (Senkuro открывает модалку или реальный auth-роут)
        clicked_login = bool(await page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('header a, header button, nav a, nav button, a, button'));
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (!r || r.width === 0 || r.height === 0) continue;
                    const t = (el.textContent || '').trim().toLowerCase();
                    if (t === 'войти' || t === 'вход' || t === 'sign in' || t === 'log in') {
                        el.click();
                        return true;
                    }
                }
                return false;
            }"""
        ))
        await asyncio.sleep(random.uniform(2.2, 3.0))

        # 3. Если поля пароля ещё не видны (например, открылся экран выбора способа входа) — ищем вкладку/кнопку почты
        pass_loc = page.locator('input[type="password"]:visible').first
        if await pass_loc.count() == 0:
            await page.evaluate(
                """() => {
                    const els = Array.from(document.querySelectorAll('button, a, div[role="tab"], span'));
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (!r || r.width === 0 || r.height === 0) continue;
                        const t = (el.textContent || '').trim().toLowerCase();
                        if (t.includes('почт') || t.includes('email') || t.includes('логин') || t === 'войти по почте') {
                            el.click();
                            return true;
                        }
                    }
                    return false;
                }"""
            )
            await asyncio.sleep(random.uniform(1.5, 2.2))

        try:
            await page.wait_for_selector('input[type="password"]', timeout=6000)
        except Exception:
            pass

        pass_loc = page.locator('input[type="password"]').first
        email_loc = page.locator(
            'input[type="email"], input[name="email"], input[name="login"], input[name="username"], '
            'input[placeholder*="почт" i], input[placeholder*="email" i], input[placeholder*="логин" i]'
        ).first
        if await email_loc.count() == 0:
            email_loc = page.locator('form input[type="text"], div[role="dialog"] input[type="text"], input[type="text"]').first

        if await email_loc.count() == 0 or await pass_loc.count() == 0:
            diag = await page.evaluate(
                """() => {
                    const ins = Array.from(document.querySelectorAll('input')).map(i => (i.type||'')+':'+(i.name||i.placeholder||'')).slice(0, 6);
                    return {url: location.href, inputs: ins};
                }"""
            )
            log_debug(f"[DECLINED SYNC WARN] Не найдены поля входа (clicked={clicked_login}, diag={diag}).")
            return False

        await email_loc.fill(email_val)
        await asyncio.sleep(0.35)
        await pass_loc.fill(pass_val)
        await asyncio.sleep(0.35)

        submit_loc = page.locator('form button[type="submit"], div[role="dialog"] button[type="submit"], button[type="submit"]').first
        if await submit_loc.count() > 0:
            await submit_loc.click()
        else:
            await pass_loc.press("Enter")
        await asyncio.sleep(random.uniform(3.8, 5.0))

        has_login_btn = await _is_guest_page(page)
        if has_login_btn:
            log_debug(f"[DECLINED SYNC LOGIN WARN] После отправки формы вход не подтверждён (url={page.url}, guest={has_login_btn}).")
            return False

        cookies = await ctx.cookies()
        if cookies:
            try:
                TRADE_CHECK_COOKIES_FILE.write_text(json.dumps(cookies, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        log_debug(f"[DECLINED SYNC] Технический аккаунт SENKURO_TRADE_CHECK авторизован (cookies={len(cookies)}).")
        return True
    except Exception as e:
        log_debug(f"[DECLINED SYNC LOGIN WARN] {e}")
        return False


def _extract_declined_trades_from_gql_payload(payload: Any, main_slug: str) -> list[dict[str, Any]]:
    """Рекурсивно извлекает исходящие отклонённые обмены из GraphQL-ответа Senkuro."""
    found: list[dict[str, Any]] = []
    main_low = (main_slug or "").strip().lower()

    def _walk(obj: Any) -> None:
        if isinstance(obj, list):
            for el in obj:
                _walk(el)
            return
        if not isinstance(obj, dict):
            return
        # Ищем объект обмена: есть sender/initiator/fromUser и receiver/recipient/toUser (или users) + status
        status = str(obj.get("status") or obj.get("state") or "").strip().upper()
        sender = obj.get("sender") or obj.get("initiator") or obj.get("fromUser") or obj.get("creator")
        receiver = obj.get("receiver") or obj.get("recipient") or obj.get("toUser") or obj.get("targetUser")
        if isinstance(sender, dict) and isinstance(receiver, dict) and (
            not status or any(k in status for k in ("DECLIN", "REJECT", "CANCEL"))
        ):
            s_slug = str(sender.get("slug") or sender.get("username") or "").strip().lower()
            r_slug = str(receiver.get("slug") or receiver.get("username") or "").strip().lower()
            if s_slug == main_low and r_slug and r_slug != main_low:
                raw_offer = obj.get("offer") or obj.get("offeredCards") or obj.get("senderCards") or obj.get("fromCards") or []
                if isinstance(raw_offer, dict):
                    raw_offer = raw_offer.get("edges") or raw_offer.get("nodes") or []
                o_slugs: list[str] = []
                o_texts: list[str] = []
                for it in (raw_offer if isinstance(raw_offer, list) else []):
                    if not isinstance(it, dict):
                        continue
                    node = it.get("node") if isinstance(it.get("node"), dict) else it
                    c_obj = node.get("card") if isinstance(node.get("card"), dict) else node
                    c_slug = str(c_obj.get("slug") or "").strip().lower()
                    c_name = str(c_obj.get("name") or c_obj.get("title") or "").strip()
                    if c_slug:
                        o_slugs.append(c_slug)
                    if c_name:
                        o_texts.append(c_name)
                if o_slugs or o_texts:
                    found.append({
                        "trade_id": str(obj.get("id") or "").strip(),
                        "counterparty": r_slug,
                        "offered_slugs": o_slugs,
                        "offered_texts": o_texts,
                    })
                    return
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk(v)

    _walk(payload)
    return found


def _process_declined_trade_items(
    items: list[dict[str, Any]],
    db: dict[str, Any],
    inv_slugs: set[str],
    inv_names: set[str],
    prev_declined_seen: set[str],
    processed_sigs: set[str],
    first_run_limit: int = 10,
) -> dict[str, Any]:
    """
    Чистая 2-режимная обработка исходящих отклонённых обменов (сверху вниз, от новых к старым):
    - Режим 1 (первый запуск, prev_declined_seen пуст): проверяет первые `first_run_limit` (10) исходящих обменов,
      не останавливаясь на авто-отменах. Реальные отказы -> 30 дней в declined_users; авто-отмены -> пропуск без штрафа;
      все просмотренные обмены запоминаются в declined_seen как точка отсчёта.
    - Режим 2 (последующие запуски): идёт сверху вниз, пока не встретит уже знакомый обмен из prev_declined_seen.
      Авто-отмены по пути просто пропускает (не обрывая проверку), реальные отказы -> 30 дней в declined_users.
    """
    is_first_run = len(prev_declined_seen) == 0
    now_ts = time.time()
    declined_map = db.setdefault("declined_users", {})
    declined_seen = db.setdefault("declined_seen", {})
    targets_map = db.get("targets", {})

    checked = 0
    added = 0
    skipped_missing = 0
    stop_reason = ""

    for item in (items or []):
        s = str(item.get("counterparty") or "").strip().lower()
        if not s or s == MAIN_ACCOUNT_SLUG.lower() or s in BANK_ACCOUNTS_EXCLUDE:
            continue
        t_id = str(item.get("trade_id") or "").strip()
        o_slugs = sorted(str(x).strip().lower() for x in (item.get("offered_slugs") or []) if str(x).strip())
        o_texts = sorted(re.sub(r"\s+", " ", str(x).strip().lower())[:40] for x in (item.get("offered_texts") or []) if str(x).strip())
        sig = f"id:{t_id}" if t_id else f"{s}|{'+'.join(o_slugs) if o_slugs else '+'.join(o_texts)}"
        if sig in processed_sigs:
            continue

        # В обычном режиме (не первый запуск) останавливаемся сразу на уже знакомом обмене из прошлого запуска
        if not is_first_run and sig in prev_declined_seen:
            stop_reason = f"already_seen:{s}"
            break

        processed_sigs.add(sig)
        checked += 1
        declined_seen[sig] = now_ts

        verdict = _is_real_decline_against_inventory(
            item.get("offered_slugs") or [],
            item.get("offered_texts") or [],
            inv_slugs,
            inv_names,
        )
        if verdict is True:
            if s not in declined_map:
                declined_map[s] = now_ts
                added += 1
            for tk in [k for k, v in list(targets_map.items()) if str((v or {}).get("user_slug") or "").strip().lower() == s]:
                targets_map.pop(tk, None)
        elif verdict is False:
            skipped_missing += 1

        if is_first_run and len(processed_sigs) >= first_run_limit:
            stop_reason = f"first_run_limit:{first_run_limit}"
            break

    return {
        "checked": checked,
        "added": added,
        "skipped_missing": skipped_missing,
        "stop_reason": stop_reason,
        "mode": "first10" if is_first_run else "incremental",
    }


async def sync_declined_users_from_public_trades(
    page: Page,
    ctx: BrowserContext,
    db: dict[str, Any],
    my_cards: list[dict[str, Any]],
) -> bool:
    """
    Проверка вкладки «Отклонённые» на https://senkuro.com/users/{MAIN_ACCOUNT_SLUG}/card-trades
    под техническим аккаунтом SENKURO_TRADE_CHECK через бесплатный Opera VPN (0 байт UA-прокси).
    Возвращает True, если база (declined_users или declined_seen) обновилась и требует сохранения.
    """
    total_checked = 0
    total_added = 0
    total_skipped = 0
    stop_reason = "end_of_list"
    source_used = "none"
    gql_captured: list[dict[str, Any]] = []

    try:
        inv_slugs = {
            str(c.get("slug") or "").strip().lower()
            for c in (my_cards or [])
            if int(c.get("qty") or 0) > 0 and c.get("slug")
        }
        inv_names = {
            re.sub(r"\s+", " ", str(c.get("name") or "").strip().lower())
            for c in (my_cards or [])
            if int(c.get("qty") or 0) > 0 and c.get("name")
        }
        if not inv_slugs and not inv_names:
            log_debug("[DECLINED SYNC] Инвентарь пуст — пропускаю проверку.")
            return False

        # v91.0: прямая авторизация по access_token из секрета SENKURO_TRADE_CHECK (без sso.senkuro.org и капчи!)
        raw_tc = (SENKURO_TRADE_CHECK_RAW or "").strip()
        is_token_mode = bool(raw_tc) and (":" not in raw_tc or raw_tc.lower().startswith("access_token="))
        if is_token_mode:
            clean_tc_tok = raw_tc.split("=", 1)[1].strip() if raw_tc.lower().startswith("access_token=") else raw_tc
            clean_tc_tok = clean_tc_tok.strip('"').strip("'").strip()
            await ctx.add_cookies([
                {
                    "name": "access_token",
                    "value": clean_tc_tok,
                    "domain": ".senkuro.com",
                    "path": "/",
                    "secure": True,
                    "sameSite": "Lax",
                },
                {
                    "name": "access_token",
                    "value": clean_tc_tok,
                    "domain": "senkuro.com",
                    "path": "/",
                    "secure": True,
                    "sameSite": "Lax",
                },
            ])
        elif TRADE_CHECK_COOKIES_FILE.exists():
            try:
                saved_ck = json.loads(TRADE_CHECK_COOKIES_FILE.read_text(encoding="utf-8"))
                if isinstance(saved_ck, list) and saved_ck:
                    await ctx.add_cookies(saved_ck)
            except Exception:
                pass

        async def _on_resp(resp: Any) -> None:
            try:
                u = str(resp.url or "").lower()
                if "graphql" not in u or resp.status != 200:
                    return
                data = await resp.json()
                extracted = _extract_declined_trades_from_gql_payload(data, MAIN_ACCOUNT_SLUG)
                if extracted:
                    gql_captured.extend(extracted)
            except Exception:
                pass

        page.on("response", _on_resp)

        trades_url = f"https://senkuro.com/users/{MAIN_ACCOUNT_SLUG}/card-trades"
        await page.goto(trades_url, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(random.uniform(2.0, 2.8))

        async def _click_declined_tab() -> bool:
            return bool(await page.evaluate(
                """() => {
                    const btns = Array.from(document.querySelectorAll('button, a, div[role="tab"], span'));
                    for (const b of btns) {
                        const t = (b.textContent || '').trim().toLowerCase();
                        if (t === 'отклонённые' || t === 'отклоненные') {
                            b.click();
                            return true;
                        }
                    }
                    return false;
                }"""
            ))

        # Всегда проверяем реальную авторизацию (кнопка «Войти» в шапке), т.к. вкладка «Отклонённые» видна и гостям!
        if await _is_guest_page(page):
            if is_token_mode:
                log_debug(f"[DECLINED SYNC TOKEN EXPIRED] Токен в SENKURO_TRADE_CHECK не сработал (url={page.url}).")
                st_tc = load_auto_state()
                if time.time() - float(st_tc.get("trade_check_token_warned_ts") or 0) > 24 * 3600:
                    st_tc["trade_check_token_warned_ts"] = time.time()
                    save_auto_state(st_tc)
                    send_tg_message(
                        "⚠️ <b>Токен проверочного аккаунта Senkuro устарел!</b>\n"
                        "Обновите секрет <code>SENKURO_TRADE_CHECK</code> на GitHub (вставьте новый <code>access_token</code> проверочного аккаунта), "
                        "чтобы снова работала проверка отклонённых обменов.\n"
                        "<i>Основные авто-обмены продолжают работать в штатном режиме (7-дневный кулдаун активен).</i>",
                        add_keyboard=True,
                    )
                return False
            if not await _login_trade_check_account(page, ctx):
                log_debug(f"[DECLINED SYNC] Не удалось войти под SENKURO_TRADE_CHECK (url={page.url}).")
                return False
            gql_captured.clear()
            await page.goto(trades_url, wait_until="domcontentloaded", timeout=25000)
            await asyncio.sleep(random.uniform(2.2, 3.0))

        # Очищаем GraphQL-буфер ДО клика по «Отклонённые», чтобы не потерять ответ сайта на сам клик!
        gql_captured.clear()
        clicked_tab = await _click_declined_tab()
        if not clicked_tab:
            log_debug(f"[DECLINED SYNC WARN] Вкладка «Отклонённые» не найдена после входа (url={page.url}).")
            return False
        await asyncio.sleep(random.uniform(2.6, 3.5))

        prev_declined_seen: set[str] = set(db.get("declined_seen", {}).keys())
        processed_sigs: set[str] = set()
        mode_tag = "first10" if not prev_declined_seen else "incremental"

        for scroll_step in range(12):
            items_batch: list[dict[str, Any]] = []
            if gql_captured:
                items_batch = list(gql_captured)
                gql_captured.clear()
                source_used = "gql"
            else:
                dom_items = await page.evaluate(
                    """(mainSlug) => {
                        const results = [];
                        const seenBoxes = new Set();
                        const mainLow = (mainSlug || '').toLowerCase();
                        const allEls = Array.from(document.querySelectorAll('div, span, p, button'));

                        for (const el of allEls) {
                            const txt = (el.textContent || '').trim().toLowerCase();
                            if (txt !== 'отклонён' && txt !== 'отклонен') continue;
                            if (el.children && el.children.length > 2) continue;

                            const bannerRect = el.getBoundingClientRect();
                            if (!bannerRect || bannerRect.height === 0) continue;
                            const bannerY = bannerRect.top;

                            let box = el.parentElement;
                            for (let step = 0; step < 9 && box && box !== document.body; step++) {
                                const uLinks = Array.from(box.querySelectorAll('a[href*="/users/"]'));
                                const slugsSet = new Set();
                                for (const a of uLinks) {
                                    const m = (a.getAttribute('href') || '').match(/\/users\/([^/?#]+)/i);
                                    if (m && m[1]) slugsSet.add(m[1].trim().toLowerCase());
                                }
                                if (slugsSet.size >= 2 && slugsSet.size <= 4) {
                                    if (seenBoxes.has(box)) break;
                                    seenBoxes.add(box);

                                    const topUsers = new Set();
                                    const bottomUsers = new Set();
                                    for (const a of uLinks) {
                                        const m = (a.getAttribute('href') || '').match(/\/users\/([^/?#]+)/i);
                                        if (!m || !m[1]) continue;
                                        const s = m[1].trim().toLowerCase();
                                        const r = a.getBoundingClientRect();
                                        if (r.top < bannerY) topUsers.add(s);
                                        else if (r.top > bannerY) bottomUsers.add(s);
                                    }

                                    if (!topUsers.has(mainLow)) break;
                                    let counterparty = '';
                                    for (const s of bottomUsers) {
                                        if (s && s !== mainLow) { counterparty = s; break; }
                                    }
                                    if (!counterparty) break;

                                    const offeredSlugs = new Set();
                                    const cardLinks = Array.from(box.querySelectorAll('a[href*="/cards/"]'));
                                    for (const cl of cardLinks) {
                                        const cr = cl.getBoundingClientRect();
                                        if (cr.bottom <= bannerY + 6) {
                                            const cm = (cl.getAttribute('href') || '').match(/\/cards\/([^/?#]+)/i);
                                            if (cm && cm[1]) offeredSlugs.add(cm[1].trim().toLowerCase());
                                        }
                                    }

                                    const offeredTexts = [];
                                    if (offeredSlugs.size === 0) {
                                        const imgs = Array.from(box.querySelectorAll('img'));
                                        for (const im of imgs) {
                                            const ir = im.getBoundingClientRect();
                                            if (ir.width < 65 || ir.height < 80 || ir.bottom > bannerY + 10) continue;
                                            const tile = im.closest('a, button, div') || im.parentElement;
                                            const alt = (im.getAttribute('alt') || '').trim();
                                            const tileTxt = tile ? (tile.textContent || '').trim() : '';
                                            const combined = (alt + ' ' + tileTxt).trim();
                                            if (combined) offeredTexts.push(combined);
                                        }
                                    }

                                    results.push({
                                        trade_id: '',
                                        counterparty,
                                        offered_slugs: Array.from(offeredSlugs),
                                        offered_texts: offeredTexts,
                                    });
                                    break;
                                }
                                if (slugsSet.size > 4) break;
                                box = box.parentElement;
                            }
                        }
                        return results;
                    }""",
                    MAIN_ACCOUNT_SLUG,
                )
                if dom_items:
                    items_batch = dom_items
                    source_used = "dom"

            res = _process_declined_trade_items(
                items_batch, db, inv_slugs, inv_names, prev_declined_seen, processed_sigs, first_run_limit=10
            )
            total_checked += res["checked"]
            total_added += res["added"]
            total_skipped += res["skipped_missing"]
            if res["stop_reason"]:
                stop_reason = res["stop_reason"]
                break
            if scroll_step > 0 and res["checked"] == 0:
                stop_reason = "no_more_items"
                break

            try:
                await page.evaluate("() => window.scrollBy(0, 1400)")
                await asyncio.sleep(1.2)
            except Exception:
                break

        diag_extra = ""
        if total_checked == 0:
            try:
                guest_now = await _is_guest_page(page)
                diag_extra = f" [diag: guest={guest_now}, url={page.url}]"
            except Exception:
                pass
        log_debug(
            f"[DECLINED SYNC] mode={mode_tag} src={source_used} checked={total_checked} "
            f"added=+{total_added} skipped_auto={total_skipped} stop={stop_reason} "
            f"(14д-список: {len(db.get('declined_users', {}))}, seen: {len(db.get('declined_seen', {}))}){diag_extra}"
        )
        return total_checked > 0 or total_added > 0
    except Exception as e:
        log_debug(f"[DECLINED SYNC WARN] {e}")
        return False

async def check_owner_profile_and_card(page: Page, owner_slug: str, card_slug: str, db: dict[str, Any]) -> tuple[bool, Optional[dict[str, str]]]:
    low_slug = owner_slug.strip().lower()
    if _is_user_blocked(low_slug, db):
        return False, None

    try:
        await page.goto(f"https://senkuro.com/users/{owner_slug}", wait_until="domcontentloaded", timeout=22000)
        await asyncio.sleep(random.uniform(1.4, 2.0))
        prof_chk = await page.evaluate(
            """() => {
                // Фильтр гильдий снят в v91.0 — проверяем только бан на сайте

                // 2. Прямая проверка бана по атрибутам / тексту
                const banRe = /пользователь забанен|забанен за нарушение|account is banned|user is banned/i;
                const all = Array.from(document.querySelectorAll('*'));
                for (const el of all) {
                    if (el.closest('header, nav, footer')) continue;
                    for (const attr of ['title', 'aria-label', 'data-tooltip', 'data-tippy-content', 'data-original-title']) {
                        const v = el.getAttribute ? (el.getAttribute(attr) || '') : '';
                        if (v && banRe.test(v)) return {guild: '', banned: v.slice(0, 80), redIcon: null};
                    }
                }
                const bodyTop = (document.body.innerText || '').slice(0, 600);
                if (banRe.test(bodyTop)) return {guild: '', banned: 'забанен', redIcon: null};

                // 3. Поиск маленькой красной иконки молоточка в шапке профиля для точной проверки тултипа по наведению
                let redIcon = null;
                for (const svg of Array.from(document.querySelectorAll('svg'))) {
                    if (svg.closest('header, nav, footer')) continue;
                    const r = svg.getBoundingClientRect();
                    if (r.width < 10 || r.width > 34 || r.height < 10 || r.height > 34) continue;
                    if (r.top < 80 || r.top > 480) continue;
                    const parentBtn = svg.closest('button, a');
                    if (parentBtn && (parentBtn.innerText || '').trim().length >= 3) continue;
                    const cs = window.getComputedStyle(svg);
                    const pCs = svg.parentElement ? window.getComputedStyle(svg.parentElement) : cs;
                    const colStr = (cs.color || '') + ' ' + (cs.fill || '') + ' ' + (cs.stroke || '') + ' ' + (pCs.color || '');
                    const mRgb = colStr.match(/rgb\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)/i);
                    const isRed = mRgb && parseInt(mRgb[1], 10) > 175 && parseInt(mRgb[2], 10) < 105 && parseInt(mRgb[3], 10) < 105;
                    const htmlLow = (svg.outerHTML || '').toLowerCase();
                    if (isRed || /gavel|hammer/.test(htmlLow)) {
                        redIcon = {cx: Math.round(r.left + r.width / 2), cy: Math.round(r.top + r.height / 2)};
                        break;
                    }
                }
                return {guild: '', banned: '', redIcon};
            }"""
        )
        # Фильтр гильдий снят в v91.0

        ban_reason = (prof_chk or {}).get("banned") or ""
        if not ban_reason and (prof_chk or {}).get("redIcon"):
            ri = prof_chk["redIcon"]
            try:
                await page.mouse.move(ri["cx"], ri["cy"])
                await asyncio.sleep(0.35)
                tip_txt = await page.evaluate("() => (document.body.innerText || '')")
                if re.search(r"забанен|нарушение правил|banned", tip_txt, re.I):
                    ban_reason = "забанен на сайте"
            except Exception:
                pass

        if ban_reason:
            db.setdefault("banned_blacklist", {})[low_slug] = {"reason": str(ban_reason)[:80], "ts": time.time()}
            log_debug(f"[SCAN SKIP BANNED] {owner_slug} ({ban_reason}) -> пропуск на 7 дней.")
            return False, None
    except Exception:
        return False, None

    u_res = await gql_public_call(page, GQL_FETCH_USER_BY_SLUG, {"slug": owner_slug}, "fetchUserBySlug")
    uid = ((u_res.get("data") or {}).get("user") or {}).get("id")
    if not uid:
        return False, None

    u_cards = await fetch_public_user_cards(page, str(uid), modifier_val=0, max_pages=6)
    target_clean = card_slug.strip().lower()
    for nd in u_cards:
        c_obj = nd.get("card") or {}
        c_s = str(c_obj.get("slug") or "").strip().lower()
        if c_s == target_clean:
            if bool(nd.get("locked")):
                return False, None
            if int(nd.get("quantity") or 0) > 0:
                return True, {"user_id": str(uid), "card_id": str(c_obj.get("id") or nd.get("cardId") or "")}
    return False, None


async def scan_cards_batch_into_db(
    target_ranks: list[str],
    max_cards_to_scan: int = 10,
    stop_when_found: int = 8,
    min_net: float = MIN_TARGET_NET_PRICE,
    max_net: float = 999.0,
) -> dict[str, int]:
    db = load_trade_db()
    now = time.time()
    ranks_set = {r.upper() for r in target_ranks if r.upper() in SEARCHABLE_RANKS} or set(SEARCHABLE_RANKS)

    def _collect_candidates(mode: str = "normal") -> list[tuple[str, dict[str, Any], float]]:
        out = []
        for c_slug, c_info in SENKUTOOLS_DB.items():
            if not isinstance(c_info, dict):
                continue
            r = str(c_info.get("rank") or "").upper()
            if r not in ranks_set:
                continue
            net_p = round(float(c_info.get("price") or 0) * BANK_COMMISSION_MULT, 2)
            if net_p < min_net or net_p > max_net:
                continue
            if mode == "normal":
                cd_sec = (3 * 3600) if net_p >= 2.00 else (8 * 3600)
                if now - float(db["scanned_cards"].get(c_slug) or 0) < cd_sec:
                    continue
            elif mode == "relaxed":
                cd_sec = 45 * 60
                if now - float(db["scanned_cards"].get(c_slug) or 0) < cd_sec:
                    continue
            # mode == "oldest": берём все подходящие карты и отсортируем от самых давно сканированных
            out.append((c_slug, c_info, net_p))
        return out

    candidates = _collect_candidates(mode="normal")
    if len(candidates) < 4:
        candidates = _collect_candidates(mode="relaxed")
    if len(candidates) < 4:
        candidates = _collect_candidates(mode="oldest")

    # Равномерный обход всех карт диапазона: сначала НИКОГДА не сканированные (ts=0) в случайном порядке,
    # затем самые давно проверенные — чтобы не топтаться на одних и тех же верхних картах!
    random.shuffle(candidates)
    candidates.sort(key=lambda x: float(db["scanned_cards"].get(x[0]) or 0))
    batch = candidates[:max_cards_to_scan]
    stats = {"cards_scanned": 0, "owners_seen": 0, "skipped_blocked": 0, "owners_checked": 0, "new_targets": 0}
    if not batch:
        return stats

    proxy_pool = LightweightProxyPool()
    try:
        proxies = await asyncio.to_thread(proxy_pool.start_pool, 3)
        async with async_playwright() as pw:
            browser = await launch_browser(pw)
            contexts, pages = [], []
            dao_ctx = None
            dao_page = None
            try:
                for i in range(max(1, len(proxies))):
                    p_cfg = {"server": proxies[i]} if i < len(proxies) else None
                    ctx = await browser.new_context(proxy=p_cfg, viewport={"width": 1280, "height": 800})
                    contexts.append(ctx)
                    pages.append(await ctx.new_page())
                # Отдельная прямая вкладка для быстрой проверки живой цены DAO (0 байт UA-прокси)
                dao_ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
                dao_page = await dao_ctx.new_page()
                dao_cache = db.setdefault("dao_price_cache", {})

                for idx_c, (c_slug, c_info, net_p) in enumerate(batch):
                    if STOP_FLAG or stats["new_targets"] >= stop_when_found:
                        break
                    pg = pages[idx_c % len(pages)]
                    db["scanned_cards"][c_slug] = time.time()

                    # Защита от устаревшего SenkuTools (v94.0): сверяем живую цену карты на сайте DAO по имени + тайтлу (кэш 12ч, v=3)
                    c_key_low = c_slug.lower()
                    cached_dao = dao_cache.get(c_key_low)
                    if (
                        isinstance(cached_dao, dict)
                        and cached_dao.get("v") == 3
                        and (time.time() - float(cached_dao.get("ts") or 0)) < 12 * 3600
                    ):
                        live_dao_net = cached_dao.get("net_dao")
                    else:
                        dao_had_err = False
                        dao_res = None
                        try:
                            dao_res = await fetch_dao_price_for_card(
                                dao_page,
                                str(c_info.get("name") or ""),
                                str(c_info.get("rank") or ""),
                                manga_title=str(c_info.get("manga") or ""),
                                raise_on_error=True,
                            )
                        except Exception as e_dao_guard:
                            dao_had_err = True
                            log_debug(f"[DAO PRICE WARN] {c_info.get('name')} ({c_info.get('rank')}): {e_dao_guard}")
                        if dao_res:
                            live_dao_raw, live_dao_net = dao_res
                            dao_cache[c_key_low] = {"raw": live_dao_raw, "net_dao": live_dao_net, "ts": time.time(), "v": 3}
                        else:
                            live_dao_net = None
                            if not dao_had_err:
                                dao_cache[c_key_low] = {"raw": None, "net_dao": None, "ts": time.time(), "v": 3}

                    if live_dao_net is None or float(live_dao_net) < min_net or float(live_dao_net) > max_net:
                        log_debug(
                            f"[DAO GUARD SKIP] {c_info.get('rank')} «{c_info.get('name')}»: "
                            f"SenkuTools={net_p:.2f}, живой DAO={live_dao_net if live_dao_net is not None else 'нет'} "
                            f"(нужно {min_net:.2f}–{max_net:.2f}) -> пропуск."
                        )
                        save_trade_db(db)
                        continue
                    # Используем гарантированную живую цену DAO как актуальную чистую цену цели
                    net_p = float(live_dao_net)
                    stats["cards_scanned"] += 1
                    try:
                        await pg.goto(f"https://senkuro.com/cards/{c_slug}", wait_until="domcontentloaded", timeout=25000)
                        await asyncio.sleep(random.uniform(1.4, 2.2))
                        owner_slugs = await pg.evaluate(
                            """() => {
                                const out = [], seen = new Set();
                                document.querySelectorAll('a[href*="/users/"]').forEach(a => {
                                    const m = (a.getAttribute('href') || '').match(/\\/users\\/([^/?#]+)/);
                                    if (m && m[1] && !seen.has(m[1].toLowerCase())) {
                                        seen.add(m[1].toLowerCase());
                                        out.push(m[1]);
                                    }
                                });
                                return out.slice(0, 20);
                            }"""
                        )
                    except Exception:
                        continue

                    for o_slug in (owner_slugs or []):
                        if STOP_FLAG or stats["new_targets"] >= stop_when_found:
                            break
                        stats["owners_seen"] += 1
                        key = f"{o_slug.lower()}|{c_slug.lower()}"
                        if key in db["targets"] or _is_user_blocked(o_slug, db):
                            stats["skipped_blocked"] += 1
                            continue
                        stats["owners_checked"] += 1
                        ok, ids_obj = await check_owner_profile_and_card(pg, o_slug, c_slug, db)
                        if ok and ids_obj and ids_obj.get("user_id") and ids_obj.get("card_id"):
                            db["targets"][key] = {
                                "user_slug": o_slug,
                                "user_id": ids_obj["user_id"],
                                "card_slug": c_slug,
                                "card_id": ids_obj["card_id"],
                                "card_name": str(c_info.get("name") or c_slug),
                                "rank": str(c_info.get("rank") or "?").upper(),
                                "net_price": net_p,
                                "raw_price": float(c_info.get("price") or 0),
                                "verified_at": time.time(),
                            }
                            stats["new_targets"] += 1
                            log_debug(f"[TARGET FOUND] {o_slug} -> {c_info.get('rank')} «{c_info.get('name')}» ({net_p:.2f} чистыми)")
                        await asyncio.sleep(random.uniform(0.7, 1.2))
                    save_trade_db(db)
            finally:
                if dao_ctx is not None:
                    try:
                        await dao_ctx.close()
                    except Exception:
                        pass
                for ctx in contexts:
                    try:
                        await ctx.close()
                    except Exception:
                        pass
                await browser.close()
    finally:
        proxy_pool.stop_all()
        save_trade_db(db)
    ranks_lbl = "/".join(sorted(ranks_set))
    log_debug(
        f"[SCAN DONE] {ranks_lbl} ({min_net:.2f}–{max_net:.2f}): карт={stats['cards_scanned']}/{len(candidates)}, "
        f"владельцев={stats['owners_seen']}, в_блоке={stats['skipped_blocked']}, "
        f"проверено={stats['owners_checked']}, найдено=+{stats['new_targets']}"
    )
    return stats


# ==============================================================================
# 7. АВТО-ВОЛНА ОБМЕНОВ (09:00–18:00 KYIV) + УТРЕННЯЯ ОТМЕНА + КНОПКА В БАНК
# ==============================================================================

def _compress_offer_units(units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: Counter = Counter()
    for u in units:
        counts[(str(u["cardId"]), int(u.get("modifier") or 0))] += 1
    return [{"cardId": cid, "modifier": mod, "quantity": q} for (cid, mod), q in counts.items()]


async def cancel_stale_outgoing_trades_morning() -> int:
    if not SENKURO_MAIN_TOKEN or not UKRAINE_PROXY_RAW:
        return 0
    res = await asyncio.to_thread(
        direct_ua_gql_call,
        GQL_FETCH_CARD_TRADES,
        {"userId": MAIN_ACCOUNT_UID, "status": "PENDING"},
        "fetchCardTrades",
    )
    if _check_and_alert_token_error(res):
        return 0
    edges = ((res.get("data") or {}).get("cardTrades") or {}).get("edges") or []
    cancelled = 0
    for e in edges:
        nd = e.get("node") or {}
        src_slug = str((nd.get("source") or {}).get("slug") or "").lower()
        dst_slug = str((nd.get("destination") or {}).get("slug") or "").lower()
        # Отменяем только свои исходящие обмены (и не трогаем обмен в банк goldlotus)
        if src_slug != MAIN_ACCOUNT_SLUG.lower() or dst_slug == BANK_ACCOUNT_SLUG.lower():
            continue
        tid = nd.get("id")
        if not tid:
            continue
        await asyncio.sleep(random.uniform(2.0, 4.0))
        c_res = await asyncio.to_thread(direct_ua_gql_call, GQL_CANCEL_CARD_TRADE, {"input": {"tradeId": tid}}, "cancelCardTrade")
        ok = ((c_res.get("data") or {}).get("cancelCardTrade") or {}).get("success")
        if not ok:
            d_res = await asyncio.to_thread(direct_ua_gql_call, GQL_DECLINE_CARD_TRADE, {"input": {"tradeId": tid}}, "declineCardTrade")
            ok = ((d_res.get("data") or {}).get("declineCardTrade") or {}).get("success")
        if ok:
            cancelled += 1
    if cancelled:
        log_debug(f"[MORNING RESET] Отменено {cancelled} вчерашних непринятых трейдов.")
    return cancelled


def _dao_norm_ns(s: str) -> str:
    s_clean = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(s or ""))
    return re.sub(r'[\s\-–—·.,\'"`!?:;()\[\]«»]+', "", s_clean.lower().replace("ё", "е"))


def _dao_is_alt_name(name: str) -> bool:
    return bool(re.search(r"(?:\bальт\b|\balt\b)", str(name or ""), re.IGNORECASE))


def _dao_title_match_score(cand_title: str, target_title: str) -> int:
    """
    Оценивает совпадение тайтла DAO с тайтлом из SenkuTools:
    3 = точное совпадение, 2 = вхождение, 1 = совпадение по значимым словам (>=60%),
    0 = target_title не задан, -1 = явное несовпадение тайтла.
    """
    if not target_title or not target_title.strip():
        return 0
    if not cand_title or not cand_title.strip():
        return -1
    cn = _dao_norm_ns(cand_title)
    tn = _dao_norm_ns(target_title)
    if not cn or not tn:
        return -1
    if cn == tn:
        return 3
    if len(cn) >= 4 and len(tn) >= 4 and (cn in tn or tn in cn):
        return 2
    cw = {w for w in re.findall(r"[a-zа-я0-9]{3,}", cand_title.lower().replace("ё", "е"))}
    tw = {w for w in re.findall(r"[a-zа-я0-9]{3,}", target_title.lower().replace("ё", "е"))}
    if cw and tw:
        overlap = len(cw & tw) / max(1, min(len(cw), len(tw)))
        if overlap >= 0.6:
            return 1
    return -1


def _extract_dao_price_from_json(
    obj: Any,
    char_low: str,
    rank_up: str,
    want_alt: bool = False,
    target_title: str = "",
) -> Optional[float]:
    """Рекурсивно ищет цену карты (rank + name + title, с отсечкой чужих (Альт)) в JSON-ответах API сайта trading-platform-manga.xyz."""
    if isinstance(obj, list):
        for it in obj:
            res = _extract_dao_price_from_json(it, char_low, rank_up, want_alt=want_alt, target_title=target_title)
            if res is not None:
                return res
    elif isinstance(obj, dict):
        r_val = str(obj.get("rank") or obj.get("rarity") or "").strip().upper()
        n_val = str(
            obj.get("character") or obj.get("char") or obj.get("name") or obj.get("character_name") or obj.get("characterName") or ""
        ).strip()
        t_val = str(
            obj.get("title") or obj.get("manga") or obj.get("title_name") or obj.get("manga_name") or ""
        ).strip()
        p_raw = obj.get("price") or obj.get("buyout") or obj.get("buyout_price") or obj.get("cost") or obj.get("value")
        if r_val == rank_up and n_val and p_raw is not None:
            if (not want_alt) and _dao_is_alt_name(n_val):
                pass
            elif target_title and t_val and _dao_title_match_score(t_val, target_title) < 1:
                pass
            else:
                n_low = n_val.lower()
                if _dao_norm_ns(n_val) == _dao_norm_ns(char_low) or char_low == n_low:
                    try:
                        pf = float(str(p_raw).replace(",", "."))
                        if 0.5 <= pf <= 50.0:
                            return pf
                    except Exception:
                        pass
        for v in obj.values():
            if isinstance(v, (dict, list)):
                res = _extract_dao_price_from_json(v, char_low, rank_up, want_alt=want_alt, target_title=target_title)
                if res is not None:
                    return res
    return None


async def fetch_dao_price_for_card(
    dao_page: Page,
    char_name: str,
    rank: str,
    manga_title: str = "",
    raise_on_error: bool = False,
) -> Optional[tuple[float, float]]:
    """
    Читает официальную цену выкупа карты на https://trading-platform-manga.xyz/cards (раздел Карточки, БЕЗ логина).
    v94.0:
    - Исправлены raw JS-строки в Page.evaluate (проверено через node --check).
    - Строго отсекает варианты «(Альт)» / «Alt», если в искомом имени нет «Альт».
    - Учитывает тайтл (`manga_title` из SenkuTools), чтобы не хватать тёзок из других тайтлов.
    - Перебирает слитные/раздельные варианты имени («Шин Ю Сын» -> «Шин Юсын»).
    Возвращает (грязная_цена, чистая_цена_x0.90) или None.
    """
    from urllib.parse import quote_plus

    raw_name = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(char_name or "")).strip()
    want_alt = _dao_is_alt_name(raw_name)
    clean_name = re.sub(r"\s*\([^)]*\)\s*", " ", raw_name).strip()
    rank_up = str(rank or "").strip().upper()
    target_title = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(manga_title or "")).strip()
    if not clean_name or not rank_up:
        return None
    char_low = clean_name.lower()
    target_ns = _dao_norm_ns(clean_name)

    rank_alt_map = {"A": "[AА]", "B": "[BВ]", "C": "[CС]"}
    rank_pat = rank_alt_map.get(rank_up, re.escape(rank_up))
    price_re = re.compile(rf"(\d+(?:[.,]\d+)?)\s*{rank_pat}(?![A-Za-zА-Яа-я0-9])")

    captured_json: list[Any] = []

    async def _on_resp(resp):
        try:
            u = resp.url or ""
            if "trading-platform-manga" not in u:
                return
            ct = (resp.headers or {}).get("content-type", "").lower()
            if "json" in ct or "/api/" in u:
                data = await resp.json()
                captured_json.append(data)
        except Exception:
            pass

    async def _poll_price_on_page(max_wait_s: float = 5.5) -> Optional[tuple[float, float]]:
        steps = max(1, int(max_wait_s / 0.35))
        for _ in range(steps):
            for cj in list(captured_json):
                pf = _extract_dao_price_from_json(cj, char_low, rank_up, want_alt=want_alt, target_title=target_title)
                if pf is not None:
                    return pf, round(pf * DAO_COMMISSION_MULT, 2)
            body_txt = await dao_page.evaluate("() => document.body.innerText || ''")
            m = price_re.search(body_txt)
            if m:
                raw_p = float(m.group(1).replace(",", "."))
                if 0.05 <= raw_p <= 500.0:
                    return raw_p, round(raw_p * DAO_COMMISSION_MULT, 2)
            await asyncio.sleep(0.35)
        return None

    async def _search_dropdown(query_text: str) -> list[dict[str, Any]]:
        inp = dao_page.locator("input").first
        await inp.wait_for(state="visible", timeout=15000)
        await inp.click()
        await inp.fill("")
        await asyncio.sleep(0.15)
        await inp.type(query_text, delay=35)
        for _ in range(10):
            await asyncio.sleep(0.35)
            found = await dao_page.evaluate(
                r"""([targetName, targetNs]) => {
                    const normNs = (s) => (s || '').replace(/[\u200b\u200c\u200d\ufeff]/g, '').toLowerCase().replace(/ё/g, 'е').replace(/[\s\-–—·.,'"`!?:;()\[\]«»]+/g, '');
                    const low = targetName.toLowerCase().trim();
                    const inp = document.querySelector('input');
                    if (!inp) return [];
                    const ir = inp.getBoundingClientRect();
                    const results = [];
                    const seen = new Set();

                    for (const el of Array.from(document.querySelectorAll('a, button, li, div, span'))) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 20 || r.height < 14 || r.height > 75) continue;
                        if (r.top < ir.bottom - 2 || r.top > ir.bottom + 420) continue;
                        if (r.left < ir.left - 30 || r.right > ir.right + 30) continue;
                        const ownTxt = (el.innerText || '').trim();
                        if (!ownTxt || ownTxt.length > 180) continue;
                        if (/\d+\s*карт/i.test(ownTxt)) continue;

                        const lines = ownTxt.split('\n').map(s => s.trim()).filter(Boolean);
                        if (!lines.length) continue;
                        const firstLow = lines[0].toLowerCase();
                        const firstNs = normNs(lines[0]);
                        if (firstNs !== targetNs && !firstLow.includes(low) && !firstNs.includes(targetNs)) continue;

                        let row = el;
                        let p = el.parentElement;
                        for (let d = 0; d < 4 && p; d++) {
                            const pr = p.getBoundingClientRect();
                            const pTxt = (p.innerText || '').trim();
                            if (pr.height <= 75 && pr.width <= ir.width + 40 && pTxt.length <= 200 && !/\d+\s*карт/i.test(pTxt)) {
                                row = p;
                                if (pr.width >= ir.width * 0.65) break;
                            } else {
                                break;
                            }
                            p = p.parentElement;
                        }

                        const rr = row.getBoundingClientRect();
                        const childParts = Array.from(row.children).map(ch => (ch.innerText || '').trim()).filter(Boolean);
                        const rowLines = childParts.length >= 2 ? childParts : (row.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
                        if (!rowLines.length) continue;
                        const cName = rowLines[0];
                        const tName = rowLines.length >= 2 ? rowLines[rowLines.length - 1] : '';
                        const key = cName + '||' + tName;
                        if (seen.has(key)) continue;
                        seen.add(key);

                        const exact = normNs(cName) === targetNs ? 2 : (cName.toLowerCase() === low ? 1 : 0);
                        results.push({
                            charName: cName,
                            titleName: tName,
                            exact: exact,
                            cx: Math.round(rr.left + rr.width / 2),
                            cy: Math.round(rr.top + rr.height / 2),
                        });
                    }
                    results.sort((a, b) => (b.exact - a.exact) || ((b.titleName ? 1 : 0) - (a.titleName ? 1 : 0)));
                    return results.slice(0, 10);
                }""",
                [query_text, target_ns],
            )
            if found:
                return found
        return []

    def _filter_candidates(raw_cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
        valid: list[dict[str, Any]] = []
        for cand in raw_cands:
            c_name = str(cand.get("charName") or "").strip()
            t_name = str(cand.get("titleName") or "").strip()
            if not c_name:
                continue
            if (not want_alt) and _dao_is_alt_name(c_name):
                continue
            t_score = _dao_title_match_score(t_name, target_title)
            if target_title and t_score < 1:
                continue
            item = dict(cand)
            item["titleScore"] = t_score
            valid.append(item)
        valid.sort(key=lambda x: (x.get("titleScore", 0), x.get("exact", 0), 1 if x.get("titleName") else 0), reverse=True)
        return valid

    dao_page.on("response", _on_resp)
    try:
        await dao_page.goto(f"{DAO_SITE_URL}/cards", wait_until="domcontentloaded", timeout=25000)
        await dao_page.locator("input").first.wait_for(state="visible", timeout=15000)
        await asyncio.sleep(0.7)

        # 1. Может каталог уже прилетел в JSON
        for cj in list(captured_json):
            pf = _extract_dao_price_from_json(cj, char_low, rank_up, want_alt=want_alt, target_title=target_title)
            if pf is not None:
                log_debug(f"[DAO PRICE OK/API] {clean_name} ({rank_up}) -> {pf} (net {round(pf * DAO_COMMISSION_MULT, 2)})")
                return pf, round(pf * DAO_COMMISSION_MULT, 2)

        # 2. Ищем в выпадашке по всем вариантам (исходное + слитные для 2-3 слов), пока не найдём валидных кандидатов
        query_variants = [clean_name]
        words = clean_name.split()
        if len(words) >= 3:
            query_variants.append(f"{words[0]} {words[1]}{words[2].lower()}")
            query_variants.append(f"{words[0]}{words[1].lower()} {words[2]}")
            query_variants.append("".join(words))
        elif len(words) == 2:
            query_variants.append(f"{words[0]}{words[1].lower()}")

        matches: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        for qv in query_variants:
            raw_m = await _search_dropdown(qv)
            filtered = _filter_candidates(raw_m)
            for fm in filtered:
                k = (str(fm.get("charName") or ""), str(fm.get("titleName") or ""))
                if k not in seen_keys:
                    seen_keys.add(k)
                    matches.append(fm)
            if matches:
                break

        # 3. Прямой переход по URL /cards?title=<тайтл>&char=<персонаж>
        direct_sn = ""
        checked_pairs: set[tuple[str, str]] = set()
        titles_seen: list[str] = []
        for cand in matches:
            c_name = cand.get("charName") or clean_name
            t_name = cand.get("titleName") or ""
            if t_name and t_name not in titles_seen:
                titles_seen.append(t_name)
            if t_name and (t_name, c_name) not in checked_pairs:
                checked_pairs.add((t_name, c_name))
                direct_url = f"{DAO_SITE_URL}/cards?title={quote_plus(t_name)}&char={quote_plus(c_name)}"
                await dao_page.goto(direct_url, wait_until="domcontentloaded", timeout=20000)
                res = await _poll_price_on_page(5.5)
                if res:
                    log_debug(f"[DAO PRICE OK/DIRECT] {c_name} [{t_name}] ({rank_up}) -> {res[0]} (net {res[1]})")
                    return res
                if not direct_sn:
                    direct_sn = await dao_page.evaluate("() => (document.body.innerText || '').slice(0, 200)")

        # 3.5. Ищем дубли-варианты имени внутри нужного тайтла без пробелов/дефисов/ё
        if target_title and target_title not in titles_seen:
            titles_seen.append(target_title)
        for t_name in titles_seen[:2]:
            title_url = f"{DAO_SITE_URL}/cards?title={quote_plus(t_name)}"
            await dao_page.goto(title_url, wait_until="domcontentloaded", timeout=20000)
            alt_chars: list[str] = []
            for _ in range(10):
                await asyncio.sleep(0.4)
                alt_chars = await dao_page.evaluate(
                    r"""([targetNs, wantAlt]) => {
                        const normNs = (s) => (s || '').replace(/[\u200b\u200c\u200d\ufeff]/g, '').toLowerCase().replace(/ё/g, 'е').replace(/[\s\-–—·.,'"`!?:;()\[\]«»]+/g, '');
                        const isAlt = (s) => /(?:(^|[^а-яёa-z0-9])(альт|alt)($|[^а-яёa-z0-9]))/i.test(s || '');
                        const out = [];
                        const seen = new Set();
                        for (const el of Array.from(document.querySelectorAll('a, button, div'))) {
                            const txt = (el.innerText || '').trim();
                            if (!txt || txt.length > 140) continue;
                            const firstLine = (txt.split('\n')[0] || '').trim();
                            if (!firstLine) continue;
                            if (!wantAlt && isAlt(firstLine)) continue;
                            if (normNs(firstLine) === targetNs && !seen.has(firstLine)) {
                                const href = el.getAttribute ? (el.getAttribute('href') || '') : '';
                                if (href.includes('char=') || /\d+\s*карт/i.test(txt)) {
                                    seen.add(firstLine);
                                    out.push(firstLine);
                                }
                            }
                        }
                        return out;
                    }""",
                    [target_ns, want_alt],
                )
                if alt_chars:
                    break

            for alt_c in alt_chars:
                if (t_name, alt_c) in checked_pairs:
                    continue
                checked_pairs.add((t_name, alt_c))
                alt_url = f"{DAO_SITE_URL}/cards?title={quote_plus(t_name)}&char={quote_plus(alt_c)}"
                await dao_page.goto(alt_url, wait_until="domcontentloaded", timeout=20000)
                res = await _poll_price_on_page(5.5)
                if res:
                    log_debug(f"[DAO PRICE OK/ALT] {clean_name} -> {alt_c} [{t_name}] ({rank_up}) -> {res[0]} (net {res[1]})")
                    return res

        log_debug(f"[DAO DEBUG MISS] {clean_name} [{target_title}] ({rank_up}) titles={titles_seen[:2]} checked={list(checked_pairs)[:4]} direct_sn={direct_sn[:150]!r}")
    except Exception as e:
        if raise_on_error:
            raise
        log_debug(f"[DAO PRICE WARN] {clean_name} ({rank_up}): {e}")
    finally:
        try:
            dao_page.remove_listener("response", _on_resp)
        except Exception:
            pass
    return None

async def send_profitable_card_to_bank(param: str) -> None:
    if not SENKURO_MAIN_TOKEN or not UKRAINE_PROXY_RAW:
        send_tg_message("⚠️ Для отправки в банк нужно добавить секреты <code>SENKURO_MAIN_TOKEN</code> и <code>UKRAINE_PROXY_URL</code> на GitHub.", add_keyboard=True)
        return

    # Поддержка формата "lotus:all", "dao:all" или старого "all"
    bank_key = "lotus"
    card_id = param.strip()
    if ":" in card_id:
        parts = card_id.split(":", 1)
        if parts[0] in ("lotus", "dao"):
            bank_key, card_id = parts[0], parts[1].strip()

    target_slug = DAO_BANK_SLUG if bank_key == "dao" else BANK_ACCOUNT_SLUG
    target_url = DAO_BANK_URL if bank_key == "dao" else BANK_ACCOUNT_URL
    target_label = "DAO" if bank_key == "dao" else "Lotus"
    uid_state_key = "bank_uid_dao" if bank_key == "dao" else "bank_uid"

    st = load_auto_state()
    bank_uid = st.get(uid_state_key) or ""
    if not bank_uid:
        u_res = await asyncio.to_thread(direct_ua_gql_call, GQL_FETCH_USER_BY_SLUG, {"slug": target_slug}, "fetchUserBySlug")
        bank_uid = str(((u_res.get("data") or {}).get("user") or {}).get("id") or "")
        if bank_uid:
            st[uid_state_key] = bank_uid
            save_auto_state(st)
    if not bank_uid:
        send_tg_message(f"⚠️ Не удалось получить ID банка <b>{target_label}</b> (<code>{target_slug}</code>).", add_keyboard=True)
        return

    if card_id == "all":
        items = list(BANK_PENDING_CARDS.items())
        if not items:
            send_tg_message("ℹ️ Список выгодных карт пуст — нажмите <b>«🃏 Мои карты»</b> для обновления.", add_keyboard=True)
            return
        offer_list = [
            {"cardId": cid, "modifier": 0, "quantity": int(meta.get("qty") or 1)}
            for cid, meta in items
        ]
        labels = [str(meta.get("label") or cid) for cid, meta in items]
    else:
        meta = BANK_PENDING_CARDS.get(card_id) or {}
        offer_list = [{"cardId": card_id, "modifier": 0, "quantity": int(meta.get("qty") or 1)}]
        labels = [str(meta.get("label") or card_id)]

    res = await asyncio.to_thread(
        direct_ua_gql_call,
        GQL_SUGGEST_CARD_TRADE,
        {
            "input": {
                "userId": bank_uid,
                "offer": offer_list,
                "request": [],
                "description": [],
            }
        },
        "suggestCardTrade",
    )
    if _check_and_alert_token_error(res):
        return
    if ((res.get("data") or {}).get("suggestCardTrade") or {}).get("success"):
        if card_id == "all":
            BANK_PENDING_CARDS.clear()
        else:
            BANK_PENDING_CARDS.pop(card_id, None)
        body = "\n".join(f"• {lb}" for lb in labels)
        send_tg_message(
            f"✅ <b>Отправлено в {target_label} (<a href='{target_url}'>{target_slug}</a>) одним трейдом ({len(offer_list)} шт.):</b>\n{body}\n\n"
            f"👉 Заходите в {target_label} и подтверждайте продажу!",
            add_keyboard=True,
        )
        log_debug(f"[BANK SENT OK] {len(offer_list)} cards -> {target_slug} ({target_label})")
    else:
        errs = res.get("errors") or []
        msg = errs[0].get("message", "ошибка API") if errs else "неизвестная ошибка"
        send_tg_message(f"⚠️ Не удалось отправить в {target_label}: <code>{html.escape(str(msg)[:200])}</code>", add_keyboard=True)


async def check_and_notify_new_profitable_cards(my_data: dict[str, Any]) -> None:
    """Тихий режим v83.0: не шлёт пуши в Telegram днём и ночью. Просто обновляет кэш выгодных карт для вечерней кнопки '🃏 Мои карты' -> '🏦 Отправить всё в банк'."""
    BANK_PENDING_CARDS.clear()
    for p_it in my_data["profitable"]:
        cid = p_it["cardId"]
        badge = RANK_BADGE.get(p_it["rank"], p_it["rank"])
        qty = int(p_it.get("qty") or 1)
        q_sfx = f" ×{qty}" if qty > 1 else ""
        lbl = f"{badge} «{p_it['name']}»{q_sfx} (<b>{p_it['net_price']:.2f}</b> чистыми)"
        BANK_PENDING_CARDS[cid] = {"label": lbl, "net_price": p_it["net_price"], "qty": qty}
    st = load_auto_state()
    st["last_monitor_ts"] = time.time()
    save_auto_state(st)


def _build_profitable_combo_blueprints(
    fodder_units: dict[str, list[dict[str, Any]]],
    usage_today: Counter,
) -> list[dict[str, Any]]:
    """
    Математический оптимизатор v83.0 (НИКАКИХ бессмысленных 1-в-1, всегда 2–3 карты в предложении):
      1) 2×R + 1×(R-1)  [cost=2.92, цели >= 3.20 -> профит +0.28..+1.08, 3 карты за дорогую цель вроде 3.60!]
      2) 1×R + 1×(R-1)  [cost=1.67, цели 2.00–2.99 -> профит +0.33..+1.32]
      3) 2×R            [cost=2.50, цели 2.60–3.19 (или >=2.60 если нет R-1) -> профит +0.10..+0.69]
      4) 1×R + 2×(R-2)  [cost=1.53, цели 1.80–2.59 -> профит +0.27..+1.06, 3 карты за 1]
      * Сухой 1-в-1 полностью убран — если карта ранга одна и нет младших доплат, слоты идут в старшие выгодные связки.
    """
    rank_weight = {"S": 27.0, "A": 9.0, "B": 3.0, "C": 1.6, "D": 1.0}
    blueprints: list[dict[str, Any]] = []

    def _sorted_pool(r_name: str) -> list[dict[str, Any]]:
        units = list(fodder_units.get(r_name) or [])
        units.sort(key=lambda u: (usage_today.get(str(u.get("cardId") or ""), 0), str(u.get("cardId") or "")))
        return units

    higher_rank_map = {v: k for k, v in LOWER_RANK_MAP.items()}

    for rank in reversed(SEARCHABLE_RANKS):  # S -> A -> B -> C -> D
        p_same = _sorted_pool(rank)
        if not p_same:
            continue
        # Защита расколотых доноров v83.0: карты A с раскола S стоят 1.875 A (3.75 / 2).
        # Пока есть активный S и карт A <= 2, бережём A строго под 1×S+1×A (+0.525 S = +1.58 A, в 14x выгоднее A-обменов)
        # и НЕ тратим A отдельно — но ранги B, C, D каскадом НЕ блокируются и крутятся в чистый плюс!
        s_active = len(fodder_units.get("S") or []) >= 1
        if rank == "A" and s_active and len(p_same) <= 2:
            continue
        block_2x_split = False
        primary_card = p_same[0]
        low1_r = LOWER_RANK_MAP.get(rank)
        low2_r = LOWER2_RANK_MAP.get(rank)
        p_low1 = _sorted_pool(low1_r) if low1_r else []
        p_low2 = _sorted_pool(low2_r) if low2_r else []
        rw = rank_weight.get(rank, 1.0)

        # Комбинация 1: 2×R + 1×(R-1) для сверхдорогих целей >= 3.20 (например, 3.60 -> +0.68 чистыми и 3 карты в оффере!)
        if len(p_same) >= 2 and p_low1 and not block_2x_split:
            offer = [p_same[0], p_same[1], p_low1[0]]
            avg_u = sum(usage_today.get(str(u.get("cardId") or ""), 0) for u in offer) / 3.0
            fresh_bonus = 2.25 if avg_u == 0 else (1.0 / (1.0 + 0.45 * avg_u))
            blueprints.append({
                "rank": rank,
                "kind": "2+low1",
                "desc": f"2×{rank}+1×{low1_r}",
                "offer": offer,
                "cost": 2.92,
                "min_net": 3.20,
                "max_net": 999.0,
                "round_num": int(avg_u) + 1,
                "base_score": rw * 1.42 * fresh_bonus,
            })

        # Комбинация 2: 1×R + 1×(R-1) строго для диапазона 2.00–2.59 (выше 2.59 идёт 2×R!)
        if p_low1:
            offer = [primary_card, p_low1[0]]
            avg_u = sum(usage_today.get(str(u.get("cardId") or ""), 0) for u in offer) / 2.0
            fresh_bonus = 2.25 if avg_u == 0 else (1.0 / (1.0 + 0.45 * avg_u))
            blueprints.append({
                "rank": rank,
                "kind": "1+low1",
                "desc": f"1×{rank}+1×{low1_r}",
                "offer": offer,
                "cost": 1.67,
                "min_net": 2.00,
                "max_net": 2.59,
                "round_num": int(avg_u) + 1,
                "base_score": rw * 1.50 * fresh_bonus,
            })

        # Комбинация 3: 1×R + 2×(R-2) (3 карты за 1, себестоимость 1.53, цели 1.80–2.59 — профит +0.27..+1.06 выше, чем 2×R!)
        if len(p_low2) >= 2:
            offer = [primary_card, p_low2[0], p_low2[1]]
            avg_u = sum(usage_today.get(str(u.get("cardId") or ""), 0) for u in offer) / 3.0
            fresh_bonus = 2.05 if avg_u == 0 else (1.0 / (1.0 + 0.45 * avg_u))
            blueprints.append({
                "rank": rank,
                "kind": "1+2low2",
                "desc": f"1×{rank}+2×{low2_r}",
                "offer": offer,
                "cost": 1.53,
                "min_net": 1.80,
                "max_net": 2.59,
                "round_num": int(avg_u) + 1,
                "base_score": rw * 1.30 * fresh_bonus,
            })

        # Комбинация 4: 2×R для 2.60–3.19 (если есть R-1 для >=3.20) или >=2.60 (если R-1 нет);
        # приоритет ниже, т.к. средний профит (+0.10) скромнее связок с младшим рангом
        if len(p_same) >= 2 and not block_2x_split:
            max_2x = 3.19 if p_low1 else 999.0
            num_pairs = min(3, len(p_same) // 2)
            for idx_p in range(num_pairs):
                offer = [p_same[idx_p * 2], p_same[idx_p * 2 + 1]]
                avg_u = sum(usage_today.get(str(u.get("cardId") or ""), 0) for u in offer) / 2.0
                fresh_bonus = 1.90 if avg_u == 0 else (1.0 / (1.0 + 0.45 * avg_u))
                blueprints.append({
                    "rank": rank,
                    "kind": "2xsame",
                    "desc": f"2×{rank}",
                    "offer": offer,
                    "cost": 2.50,
                    "min_net": 2.60,
                    "max_net": max_2x,
                    "round_num": int(avg_u) + 1,
                    "base_score": rw * 0.85 * fresh_bonus,
                })

    blueprints.sort(key=lambda b: b["base_score"], reverse=True)
    return blueprints


async def run_auto_trade_wave(manual_trigger: bool = False) -> None:
    if not SENKURO_MAIN_TOKEN or not UKRAINE_PROXY_RAW:
        if manual_trigger:
            send_tg_message(
                "⚠️ <b>Авто-обмены пока не подключены:</b> добавьте секреты <code>SENKURO_MAIN_TOKEN</code> и <code>UKRAINE_PROXY_URL</code> в GitHub Secrets.",
                add_keyboard=True,
            )
        return

    if not manual_trigger and not is_working_hours_kyiv():
        return

    st = load_auto_state()
    now_ts = time.time()

    # 1. Адаптивный скользящий контроль лимита (61 мин от КАЖДОГО трейда + 10 мин после ответа лимита от сайта)
    rl_until = float(st.get("rate_limit_until") or 0)
    if rl_until > now_ts:
        mins_rl = max(1, int((rl_until - now_ts) // 60) + 1)
        if manual_trigger:
            send_tg_message(
                f"⏳ <b>Сайт временно ограничил частоту обменов.</b>\n"
                f"Следующая авто-проверка примерно через <b>{mins_rl} мин</b>.",
                add_keyboard=True,
            )
        return

    # Суточный плавающий потолок (50–62 трейдов/день) — включается только для фоновых волн (ручная кнопка работает всегда)
    today_cap_day = kyiv_now().strftime("%Y-%m-%d")
    if st.get("daily_cap_date") != today_cap_day:
        st["daily_cap_date"] = today_cap_day
        st["daily_cap_limit"] = random.randint(DAILY_CAP_MIN, DAILY_CAP_MAX)
        st["daily_sent_count"] = 0
        save_auto_state(st)
    daily_cap_limit = int(st.get("daily_cap_limit") or 56)
    daily_sent_count = int(st.get("daily_sent_count") or 0)
    if not manual_trigger and daily_sent_count >= daily_cap_limit:
        log_debug(f"[DAILY CAP] Достигнут плавающий дневной лимит ({daily_sent_count}/{daily_cap_limit}) — отдыхаем до завтра 09:00.")
        st["last_wave_ts"] = now_ts
        st["next_wave_not_before"] = now_ts + 30 * 60
        save_auto_state(st)
        return

    recent_ts = [float(x) for x in (st.get("recent_trade_ts") or []) if now_ts - float(x) < WAVE_INTERVAL_SEC]
    hourly_free = max(0, MAX_TRADES_PER_WAVE - len(recent_ts))
    if not manual_trigger:
        # Живой размер волны (6–9 шт.), не превышает ни часовой лимит, ни дневной потолок
        wave_target = random.randint(6, MAX_TRADES_PER_WAVE)
        remaining_slots = min(hourly_free, wave_target, max(0, daily_cap_limit - daily_sent_count))
    else:
        remaining_slots = hourly_free
    if remaining_slots <= 0:
        oldest = min(recent_ts) if recent_ts else now_ts
        mins_left = max(1, int((WAVE_INTERVAL_SEC - (now_ts - oldest)) // 60) + 1)
        if manual_trigger:
            send_tg_message(
                f"⏳ <b>Скользящий лимит выбран ({len(recent_ts)}/{MAX_TRADES_PER_WAVE} обменов за последний час).</b>\n"
                f"Первый слот освободится через <b>{mins_left} мин</b> — бот сам продолжит работу.",
                add_keyboard=True,
            )
        return

    # Всегда обновляем базу SenkuTools перед волной
    await asyncio.to_thread(ensure_senkutools_db, True)

    # Всегда сканируем актуальный инвентарь cesium254 (через бесплатный Opera VPN — 0 байт UA прокси)
    proxy_pool = LightweightProxyPool()
    my_data: dict[str, Any] = {}
    try:
        proxies = await asyncio.to_thread(proxy_pool.start_pool, 1)
        p_cfg = {"server": proxies[0]} if proxies else None
        async with async_playwright() as pw:
            browser = await launch_browser(pw)
            ctx = await browser.new_context(proxy=p_cfg)
            page = await ctx.new_page()
            try:
                my_data = await inspect_main_account(page)
            finally:
                await ctx.close()
                await browser.close()
    finally:
        proxy_pool.stop_all()

    if not my_data:
        return

    if my_data.get("self_banned"):
        st["self_banned"] = True
        st["self_banned_ts"] = time.time()
        st["last_wave_ts"] = time.time()
        save_auto_state(st)
        log_debug("[SELF-BAN GUARD] Аккаунт cesium254 забанен — авто-обмены остановлены (тихий режим).")
        await asyncio.to_thread(sync_state_to_github_branch, True)
        return
    elif st.get("self_banned"):
        st["self_banned"] = False
        save_auto_state(st)
        log_debug("[SELF-BAN GUARD] Бан снят — авто-обмены возобновлены.")

    await check_and_notify_new_profitable_cards(my_data)

    fodder_units = my_data["fodder_units_by_rank"]
    active_ranks = [r for r in SEARCHABLE_RANKS if len(fodder_units.get(r) or []) > 0]
    if not active_ranks:
        if manual_trigger:
            send_tg_message("ℹ️ На основе сейчас нет свободных дешёвых карт рангов D–S для авто-обмена.", add_keyboard=True)
        return

    # 2. Суточный счётчик использований карт (ТОЛЬКО для приоритета новых карт и ротации кругов — НИКОГДА не стопит работу!)
    today_kyiv = kyiv_now().strftime("%Y-%m-%d")
    if st.get("usage_today_date") != today_kyiv:
        st["usage_today_date"] = today_kyiv
        st["card_usage_today"] = {}
    usage_today: Counter = Counter({str(k): int(v) for k, v in (st.get("card_usage_today") or {}).items()})

    blueprints = _build_profitable_combo_blueprints(fodder_units, usage_today)
    if not blueprints:
        if manual_trigger:
            send_tg_message("ℹ️ Под текущие карты пока не собирается прибыльная комбинация.", add_keyboard=True)
        return

    # Если доступна только 1 комбинация — отдаём ей ВСЕ свободные слоты часа (до 9); иначе до 5 на комбинацию (чтобы комбинировать!)
    effective_cap = remaining_slots if len(blueprints) == 1 else MAX_ORDERS_PER_BATCH

    # 3. Проактивно досканируем свежие цели для топ-комбинаций (бесплатный Opera VPN)
    db = load_trade_db()
    now = time.time()

    def _load_fresh(cur_db: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        return [
            (k, t) for k, t in cur_db.get("targets", {}).items()
            if t.get("rank") in active_ranks
            and t.get("user_id")
            and t.get("card_id")
            and not _is_user_blocked(t.get("user_slug"), cur_db)
            and now - float(t.get("verified_at") or 0) < TARGET_TTL_SECONDS
            and k not in cur_db.get("sent_trades", {})
        ]

    fresh_targets = _load_fresh(db)
    scanned_any = False
    checked_scan_keys: set[tuple[str, float, float]] = set()
    for bp in blueprints[:6]:
        if STOP_FLAG:
            break
        sk = (bp["rank"], bp["min_net"], bp["max_net"])
        if sk in checked_scan_keys:
            continue
        checked_scan_keys.add(sk)
        cnt_ok = sum(
            1 for _, t in fresh_targets
            if t.get("rank") == bp["rank"] and bp["min_net"] <= float(t.get("net_price") or 0) <= bp["max_net"]
        )
        if cnt_ok < effective_cap:
            log_debug(f"[SCAN NEED] {bp['desc']} ({bp['min_net']:.2f}–{bp['max_net']:.2f}): в базе {cnt_ok}/{effective_cap}, досканирую...")
            await scan_cards_batch_into_db(
                [bp["rank"]],
                max_cards_to_scan=24,
                stop_when_found=effective_cap - cnt_ok,
                min_net=bp["min_net"],
                max_net=bp["max_net"],
            )
            scanned_any = True

    if scanned_any:
        db = load_trade_db()
        fresh_targets = _load_fresh(db)

    if not fresh_targets:
        st["last_wave_ts"] = time.time()
        save_auto_state(st)
        if manual_trigger:
            send_tg_message("ℹ️ Новых непроверенных владельцев пока не нашлось — попробую снова через 5–10 мин.", add_keyboard=True)
        return

    # 4. Безостановочная отправка по лучшим прибыльным комбинациям (Круг 1: новые карты -> Круг 2, 3...: новые цели/люди)
    sent_count = 0
    sent_logs: list[str] = []
    used_user_ids_wave: set[str] = set()
    hit_rate_limit = False

    for bp in blueprints:
        if sent_count >= remaining_slots or STOP_FLAG or hit_rate_limit:
            break

        rank = bp["rank"]
        bp_targets = [
            (k, t) for k, t in fresh_targets
            if t.get("rank") == rank
            and bp["min_net"] <= float(t.get("net_price") or 0) <= bp["max_net"]
            and t.get("user_id") not in used_user_ids_wave
            and not _is_user_blocked(t.get("user_slug"), db)
            and k not in db.get("sent_trades", {})
        ]
        if not bp_targets:
            continue

        # Сортируем цели по чистой прибыли (net_price - cost) с лёгким перемешиванием внутри одной цены
        random.shuffle(bp_targets)
        bp_targets.sort(key=lambda x: float(x[1].get("net_price") or 0) - bp["cost"], reverse=True)

        offer_units = bp["offer"]
        offer_payload = _compress_offer_units(offer_units)
        offer_names = " + ".join(u.get("name", "?") for u in offer_units)
        batch_sent = 0

        for t_key, t_obj in bp_targets:
            if sent_count >= remaining_slots or batch_sent >= effective_cap or STOP_FLAG:
                break
            if t_obj["user_id"] in used_user_ids_wave or _is_user_blocked(t_obj.get("user_slug"), db):
                continue

            if sent_count > 0:
                await asyncio.sleep(random.uniform(22.0, 48.0))

            t_res = await asyncio.to_thread(
                direct_ua_gql_call,
                GQL_SUGGEST_CARD_TRADE,
                {
                    "input": {
                        "userId": t_obj["user_id"],
                        "offer": offer_payload,
                        "request": [{"cardId": t_obj["card_id"], "modifier": 0, "quantity": 1}],
                        "description": [],
                    }
                },
                "suggestCardTrade",
            )
            if _check_and_alert_token_error(t_res):
                hit_rate_limit = True
                break
            if ((t_res.get("data") or {}).get("suggestCardTrade") or {}).get("success"):
                sent_count += 1
                batch_sent += 1
                used_user_ids_wave.add(t_obj["user_id"])
                now_sent = time.time()
                recent_ts.append(now_sent)
                db["sent_trades"][t_key] = now_sent
                u_slug = t_obj["user_slug"]
                u_low_sent = str(u_slug).strip().lower()
                db.setdefault("sent_users", {})[u_low_sent] = now_sent
                for _tk in [k for k, v in list(db.get("targets", {}).items()) if str((v or {}).get("user_slug") or "").strip().lower() == u_low_sent]:
                    db["targets"].pop(_tk, None)
                u_link = f"<a href='https://senkuro.com/users/{u_slug}'>{u_slug}</a>"
                net_p = float(t_obj.get("net_price") or 0)
                est_prof = net_p - bp["cost"]
                sent_logs.append(
                    f"• <b>{bp['desc']}</b> ({offer_names}) ➡️ {RANK_BADGE.get(rank, rank)} «{t_obj['card_name']}» "
                    f"(<b>{net_p:.2f}</b>, +{est_prof:.2f}) у {u_link}"
                )
                log_debug(
                    f"[AUTO TRADE OK] [Круг {bp['round_num']}] {bp['desc']} [{offer_names}] -> "
                    f"{u_slug} ({t_obj['card_name']} {net_p:.2f}, профит +{est_prof:.2f})"
                )
            else:
                errs = t_res.get("errors") or []
                err_m = errs[0].get("message", "") if errs else ""
                err_low = err_m.lower()
                log_debug(f"[AUTO TRADE WARN] {t_obj['user_slug']}: {err_m}")
                if "offer" in err_low and any(w in err_low for w in ("don't have", "doesn't have", "locked")):
                    log_debug(f"[OFFER GONE] Своя карта из связки {bp['desc']} уже ушла — прерываю текущую связку.")
                    break
                if any(w in err_low for w in ("locked", "don't have", "doesn't have", "not found", "заблок", "нет карт")):
                    db["targets"].pop(t_key, None)
                    db["sent_trades"][t_key] = time.time()
                    log_debug(f"[TARGET PRUNED] Удалил неактуальную цель {t_obj['user_slug']} ({t_obj['card_name']}).")
                if any(w in err_low for w in ("too many", "a lot of trades", "limit", "много", "rate")):
                    st["rate_limit_until"] = time.time() + RATE_LIMIT_RETRY_SEC
                    log_debug("[AUTO TRADE LIMIT] Сайт вернул лимит — повторная проверка через 10 мин.")
                    hit_rate_limit = True
                    break

        if batch_sent > 0:
            for u in offer_units:
                cid = str(u.get("cardId") or "")
                if cid:
                    usage_today[cid] += 1

    # Сохраняем sent_trades из 1-го прохода на диск ДО запуска добивки, чтобы load_trade_db() не стёр их!
    save_trade_db(db)

    # 5. Добивка оставшихся слотов (v83.0): если в первом проходе часть связок (напр. 2×S >=2.60) дала 0 целей
    #    и остались свободные слоты (напр. отправилось 5/9), НЕ выходим с 5/9 — пересчитываем следующую пару
    #    для рабочей связки, при нехватке целей сразу досканируем и добиваем волну до конца!
    if sent_count < remaining_slots and not STOP_FLAG and not hit_rate_limit:
        need_more = remaining_slots - sent_count
        pass2_bps = _build_profitable_combo_blueprints(fodder_units, usage_today)
        # Предпочитаем связки с широким рабочим диапазоном (1+low1, 1+2low2), где реально есть цели
        preferred_order = sorted(
            pass2_bps,
            key=lambda b: (0 if b["kind"] in ("1+low1", "1+2low2") else 1, -b["base_score"]),
        )
        for bp2 in preferred_order:
            if sent_count >= remaining_slots or STOP_FLAG or hit_rate_limit:
                break
            need_more = remaining_slots - sent_count
            rank2 = bp2["rank"]
            bp2_targets = [
                (k, t) for k, t in fresh_targets
                if t.get("rank") == rank2
                and bp2["min_net"] <= float(t.get("net_price") or 0) <= bp2["max_net"]
                and t.get("user_id") not in used_user_ids_wave
                and not _is_user_blocked(t.get("user_slug"), db)
                and k not in db.get("sent_trades", {})
            ]
            if len(bp2_targets) < need_more:
                save_trade_db(db)
                log_debug(f"[FILL SCAN] Добиваю {need_more} слотов для {bp2['desc']} ({bp2['min_net']:.2f}–{bp2['max_net']:.2f}), в базе {len(bp2_targets)}...")
                await scan_cards_batch_into_db(
                    [rank2],
                    max_cards_to_scan=16,
                    stop_when_found=need_more - len(bp2_targets),
                    min_net=bp2["min_net"],
                    max_net=bp2["max_net"],
                )
                db = load_trade_db()
                fresh_targets = _load_fresh(db)
                bp2_targets = [
                    (k, t) for k, t in fresh_targets
                    if t.get("rank") == rank2
                    and bp2["min_net"] <= float(t.get("net_price") or 0) <= bp2["max_net"]
                    and t.get("user_id") not in used_user_ids_wave
                    and not _is_user_blocked(t.get("user_slug"), db)
                    and k not in db.get("sent_trades", {})
                ]
            if not bp2_targets:
                continue

            random.shuffle(bp2_targets)
            bp2_targets.sort(key=lambda x: float(x[1].get("net_price") or 0) - bp2["cost"], reverse=True)
            offer_units2 = bp2["offer"]
            offer_payload2 = _compress_offer_units(offer_units2)
            offer_names2 = " + ".join(u.get("name", "?") for u in offer_units2)
            batch2_sent = 0

            for t_key, t_obj in bp2_targets:
                if sent_count >= remaining_slots or STOP_FLAG:
                    break
                if t_obj["user_id"] in used_user_ids_wave or _is_user_blocked(t_obj.get("user_slug"), db):
                    continue
                if sent_count > 0:
                    await asyncio.sleep(random.uniform(22.0, 48.0))
                t_res = await asyncio.to_thread(
                    direct_ua_gql_call,
                    GQL_SUGGEST_CARD_TRADE,
                    {
                        "input": {
                            "userId": t_obj["user_id"],
                            "offer": offer_payload2,
                            "request": [{"cardId": t_obj["card_id"], "modifier": 0, "quantity": 1}],
                            "description": [],
                        }
                    },
                    "suggestCardTrade",
                )
                if _check_and_alert_token_error(t_res):
                    hit_rate_limit = True
                    break
                if ((t_res.get("data") or {}).get("suggestCardTrade") or {}).get("success"):
                    sent_count += 1
                    batch2_sent += 1
                    used_user_ids_wave.add(t_obj["user_id"])
                    now_sent2 = time.time()
                    recent_ts.append(now_sent2)
                    db["sent_trades"][t_key] = now_sent2
                    u_slug = t_obj["user_slug"]
                    u_low_sent = str(u_slug).strip().lower()
                    db.setdefault("sent_users", {})[u_low_sent] = now_sent2
                    for _tk in [k for k, v in list(db.get("targets", {}).items()) if str((v or {}).get("user_slug") or "").strip().lower() == u_low_sent]:
                        db["targets"].pop(_tk, None)
                    u_link = f"<a href='https://senkuro.com/users/{u_slug}'>{u_slug}</a>"
                    net_p = float(t_obj.get("net_price") or 0)
                    est_prof = net_p - bp2["cost"]
                    sent_logs.append(
                        f"• <b>{bp2['desc']}</b> ({offer_names2}) ➡️ {RANK_BADGE.get(rank2, rank2)} «{t_obj['card_name']}» "
                        f"(<b>{net_p:.2f}</b>, +{est_prof:.2f}) у {u_link}"
                    )
                    log_debug(
                        f"[AUTO TRADE OK] [Добивка] {bp2['desc']} [{offer_names2}] -> "
                        f"{u_slug} ({t_obj['card_name']} {net_p:.2f}, профит +{est_prof:.2f})"
                    )
                else:
                    errs = t_res.get("errors") or []
                    err_m = errs[0].get("message", "") if errs else ""
                    err_low = err_m.lower()
                    log_debug(f"[AUTO TRADE WARN] {t_obj['user_slug']}: {err_m}")
                    if "offer" in err_low and any(w in err_low for w in ("don't have", "doesn't have", "locked")):
                        log_debug(f"[OFFER GONE] Своя карта из связки {bp2['desc']} уже ушла — прерываю добивку этой связки.")
                        break
                    if any(w in err_low for w in ("locked", "don't have", "doesn't have", "not found", "заблок", "нет карт")):
                        db["targets"].pop(t_key, None)
                        db["sent_trades"][t_key] = time.time()
                        log_debug(f"[TARGET PRUNED] Удалил неактуальную цель {t_obj['user_slug']} ({t_obj['card_name']}).")
                    if any(w in err_low for w in ("too many", "a lot of trades", "limit", "много", "rate")):
                        st["rate_limit_until"] = time.time() + RATE_LIMIT_RETRY_SEC
                        log_debug("[AUTO TRADE LIMIT] Сайт вернул лимит — повторная проверка через 10 мин.")
                        hit_rate_limit = True
                        break
            if batch2_sent > 0:
                for u in offer_units2:
                    cid = str(u.get("cardId") or "")
                    if cid:
                        usage_today[cid] += 1

    save_trade_db(db)
    st["recent_trade_ts"] = recent_ts[-30:]
    st["usage_today_date"] = today_kyiv
    st["card_usage_today"] = dict(usage_today)
    st["daily_sent_count"] = daily_sent_count + sent_count
    st["last_wave_ts"] = time.time()
    # Случайный «человеческий» сдвиг следующей волны (+4..16 мин после освобождения слотов), чтобы не бить по минутам как робот
    if sent_count > 0:
        st["next_wave_jitter_sec"] = random.randint(4 * 60, 16 * 60)
    if not hit_rate_limit:
        st["rate_limit_until"] = 0
    save_auto_state(st)

    # 6. Проверка вкладки «Отклонённые» ПОСЛЕ отправки волны (бесплатный Opera VPN, 0 байт UA-прокси)
    declined_updated = False
    if not STOP_FLAG:
        if not SENKURO_TRADE_CHECK_RAW:
            log_debug("[DECLINED SYNC] Секрет SENKURO_TRADE_CHECK не задан — пропускаю проверку отклонённых.")
        else:
            decl_pool = LightweightProxyPool()
            try:
                d_proxies = await asyncio.to_thread(decl_pool.start_pool, 1)
                d_cfg = {"server": d_proxies[0]} if d_proxies else None
                async with async_playwright() as pw_d:
                    b_d = await launch_browser(pw_d)
                    ctx_d = await b_d.new_context(proxy=d_cfg)
                    page_d = await ctx_d.new_page()
                    try:
                        _db_decl = load_trade_db()
                        _decl_res = await sync_declined_users_from_public_trades(
                            page_d, ctx_d, _db_decl, my_data.get("cards") or []
                        )
                        if _decl_res:
                            save_trade_db(_db_decl)
                            declined_updated = True
                    finally:
                        await ctx_d.close()
                        await b_d.close()
            except Exception as e_d:
                log_debug(f"[DECLINED SYNC ERR] {e_d}")
            finally:
                decl_pool.stop_all()

    if sent_count > 0 or scanned_any or declined_updated:
        await asyncio.to_thread(sync_state_to_github_branch, True)

    if manual_trigger:
        if sent_logs:
            rl_note = "\n\n⏳ <i>Достигнут лимит сайта — бот сам продолжит через 10 мин.</i>" if hit_rate_limit else ""
            send_tg_message(
                f"⚡ <b>Авто-волна выполнена ({sent_count} обменов, за час: {len(recent_ts)}/{MAX_TRADES_PER_WAVE}):</b>\n\n"
                + "\n".join(sent_logs)
                + rl_note,
                add_keyboard=True,
            )
        else:
            send_tg_message(
                "ℹ️ Сейчас не удалось отправить новые обмены (возможно, временный лимит сайта — повторю через 10 мин).",
                add_keyboard=True,
            )


# ==============================================================================
# 8. РУЧНЫЕ КНОПКИ: 🃏 МОИ КАРТЫ и 🎯 НАЙТИ ОБМЕНЫ
# ==============================================================================

async def run_check_my_cards() -> None:
    send_tg_message("⏳ Проверяю инвентарь и сверяю цены в Lotus и DAO...", add_keyboard=False)
    st_info = await asyncio.to_thread(ensure_senkutools_db, True)
    proxy_pool = LightweightProxyPool()
    try:
        proxies = await asyncio.to_thread(proxy_pool.start_pool, 1)
        p_cfg = {"server": proxies[0]} if proxies else None
        async with async_playwright() as pw:
            browser = await launch_browser(pw)
            ctx = await browser.new_context(proxy=p_cfg, viewport={"width": 1280, "height": 800})
            page = await ctx.new_page()
            try:
                data = await inspect_main_account(page)
                cards = data["cards"]
                fodder = data["fodder_by_rank"]
                prof = data["profitable"]

                def _download_card_img_direct(url: str) -> Optional[bytes]:
                    hdrs = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                        "Referer": "https://senkuro.com/",
                        "Origin": "https://senkuro.com",
                        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                    }
                    for attempt in range(2):
                        try:
                            req = urllib.request.Request(url, headers=hdrs)
                            with urllib.request.urlopen(req, timeout=12) as resp:
                                if resp.status == 200:
                                    return resp.read()
                        except Exception:
                            if attempt == 0:
                                time.sleep(0.5)
                    return None

                photo_bytes_list: list[bytes] = []
                img_failed = 0
                for c in cards[:20]:
                    if not c["img"]:
                        img_failed += 1
                        continue
                    raw_img = await asyncio.to_thread(_download_card_img_direct, c["img"])
                    if not raw_img:
                        # Фоллбэк через браузер/Opera VPN с 2 попытками
                        for _att in range(2):
                            try:
                                r = await page.context.request.get(
                                    c["img"],
                                    headers={"Referer": "https://senkuro.com/", "Origin": "https://senkuro.com"},
                                    timeout=16000,
                                )
                                if r.ok:
                                    raw_img = await r.body()
                                    break
                            except Exception:
                                await asyncio.sleep(0.5)
                    if raw_img:
                        jpg = render_card_with_price_badge(raw_img, c["net_price"])
                        if jpg:
                            photo_bytes_list.append(jpg)
                        else:
                            img_failed += 1
                            log_debug(f"[IMG RENDER ERR] Не удалось отрендерить {c['name']} ({c['img'][:60]})")
                    else:
                        img_failed += 1
                        log_debug(f"[IMG FETCH ERR] Не удалось скачать {c['name']} ({c['img'][:60]})")

                cnt_all = Counter()
                for c in cards:
                    cnt_all[c["rank"]] += c["qty"]
                rank_str = " | ".join(f"<b>{cnt_all[r]}</b> {RANK_BADGE.get(r, r)}" for r in RANK_ORDER if cnt_all.get(r)) or "нет"
                fodder_str = ", ".join(f"{RANK_BADGE.get(r, r)} ×<b>{fodder[r]}</b>" for r in SEARCHABLE_RANKS if fodder.get(r)) or "нет"

                lines = [
                    format_st_header(st_info),
                    "",
                    f"👤 <b><a href='{MAIN_CARDS_URL}'>{MAIN_ACCOUNT_SLUG}</a></b>",
                    f"🃏 <b>Карты ({sum(cnt_all.values())}):</b> {rank_str}",
                    f"🧩 <b>Осколки:</b> {data['shards_count']} шт.",
                    f"🔄 <b>Свободные расходники:</b> {fodder_str}",
                ]
                inline_rows = []
                BANK_PENDING_CARDS.clear()
                if prof:
                    # Сравниваем цены выгодных карт с DAO (https://trading-platform-manga.xyz/cards, комиссия 10%, прямой доступ без UA-прокси)
                    dao_prices: dict[str, Optional[tuple[float, float]]] = {}
                    dao_ctx = None
                    try:
                        dao_ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
                        dao_page = await dao_ctx.new_page()
                        for p_it in prof[:6]:
                            dao_prices[p_it["cardId"]] = await fetch_dao_price_for_card(dao_page, p_it["name"], p_it["rank"], manga_title=str(p_it.get("manga") or ""))
                    except Exception as e_dao:
                        log_debug(f"[DAO CTX WARN] {e_dao}")
                    finally:
                        if dao_ctx:
                            try:
                                await dao_ctx.close()
                            except Exception:
                                pass

                    lines.append("")
                    lines.append(f"💎 <b>Выгодно сдать (≥ {MIN_BANK_PROFIT_NET:.2f} чистыми):</b>")
                    for p_it in prof:
                        qty = int(p_it.get("qty") or 1)
                        q_sfx = f" ×{qty}" if qty > 1 else ""
                        lotus_net = float(p_it["net_price"])
                        dao_res = dao_prices.get(p_it["cardId"])
                        if dao_res:
                            dao_net = dao_res[1]
                            if dao_net > lotus_net:
                                cmp_str = f"Lotus: <b>{lotus_net:.2f}</b> | DAO: <b>{dao_net:.2f}</b> ✅"
                            elif lotus_net > dao_net:
                                cmp_str = f"Lotus: <b>{lotus_net:.2f}</b> ✅ | DAO: <b>{dao_net:.2f}</b>"
                            else:
                                cmp_str = f"Lotus: <b>{lotus_net:.2f}</b> | DAO: <b>{dao_net:.2f}</b>"
                        else:
                            cmp_str = f"Lotus: <b>{lotus_net:.2f}</b> | DAO: н/д"
                        lbl = f"{RANK_BADGE.get(p_it['rank'], p_it['rank'])} «{p_it['name']}»{q_sfx} — {cmp_str}"
                        lines.append(f"  • {lbl}")
                        BANK_PENDING_CARDS[p_it["cardId"]] = {"label": lbl, "net_price": lotus_net, "qty": qty}

                    inline_rows.append([
                        {"text": "🏦 В Lotus", "callback_data": "bank:lotus:all"},
                        {"text": "☯️ В DAO", "callback_data": "bank:dao:all"},
                    ])

                caption = "\n".join(lines)
                if photo_bytes_list:
                    sent_any = False
                    for i in range(0, len(photo_bytes_list), 10):
                        if send_tg_media_album(photo_bytes_list[i : i + 10], caption=caption if i == 0 else ""):
                            sent_any = True
                        if i + 10 < len(photo_bytes_list):
                            await asyncio.sleep(1.0)
                    if not sent_any:
                        send_tg_message(caption, add_keyboard=True)
                else:
                    send_tg_message(caption, add_keyboard=True)

                if inline_rows:
                    send_tg_message("👇 Куда отправить выгодные карты одним трейдом?", add_keyboard=False, inline_markup={"inline_keyboard": inline_rows})
            finally:
                await ctx.close()
                await browser.close()
    finally:
        proxy_pool.stop_all()


async def run_find_trades_for_my_ranks() -> None:
    st_info = await asyncio.to_thread(ensure_senkutools_db, True)
    send_tg_message(f"{format_st_header(st_info)}\n\n🎯 Подбираю цели без гильдии под твои свободные карты...", add_keyboard=False)

    proxy_pool = LightweightProxyPool()
    fodder_ranks, fodder_counter = [], Counter()
    try:
        proxies = await asyncio.to_thread(proxy_pool.start_pool, 1)
        p_cfg = {"server": proxies[0]} if proxies else None
        async with async_playwright() as pw:
            browser = await launch_browser(pw)
            ctx = await browser.new_context(proxy=p_cfg)
            page = await ctx.new_page()
            try:
                my_data = await inspect_main_account(page)
                fodder_counter = my_data["fodder_by_rank"]
                fodder_ranks = [r for r in SEARCHABLE_RANKS if fodder_counter.get(r, 0) > 0]
            finally:
                await ctx.close()
                await browser.close()
    finally:
        proxy_pool.stop_all()

    if not fodder_ranks:
        send_tg_message(f"ℹ️ На <b>{MAIN_ACCOUNT_SLUG}</b> сейчас нет свободных дешёвых карт для обмена.", add_keyboard=True)
        return

    db = load_trade_db()
    now = time.time()

    def _pick_ready(cur_db: dict[str, Any]):
        out = [
            (k, t) for k, t in cur_db.get("targets", {}).items()
            if t.get("rank") in fodder_ranks and not _is_user_blocked(t.get("user_slug"), cur_db) and now - float(t.get("verified_at") or 0) < TARGET_TTL_SECONDS and k not in cur_db.get("shown_users", {})
        ]
        out.sort(key=lambda x: float(x[1].get("net_price") or 0), reverse=True)
        return out

    ready = _pick_ready(db)
    if len(ready) < 6 and not STOP_FLAG:
        await scan_cards_batch_into_db(fodder_ranks, max_cards_to_scan=10, stop_when_found=8 - len(ready))
        db = load_trade_db()
        ready = _pick_ready(db)

    if not ready:
        send_tg_message("ℹ️ Новых целей без гильдии пока не нашлось — нажми <b>«🎯 Найти обмены»</b> ещё раз.", add_keyboard=True)
        return

    ranks_with_targets = list({t.get("rank") for _, t in ready if t.get("rank")})
    chosen_rank = random.choice(ranks_with_targets)
    rank_items = [(k, t) for k, t in ready if t.get("rank") == chosen_rank]
    random.shuffle(rank_items)
    by_card: dict[str, list] = {}
    for k, t in rank_items:
        by_card.setdefault(t["card_slug"], []).append((k, t))
    best_card = random.choice(list(by_card.keys()))
    single_mode = len(by_card[best_card]) >= 2
    chosen = by_card[best_card][:8] if single_mode else rank_items[:8]

    for k, _ in chosen:
        db["shown_users"][k] = time.time()
    save_trade_db(db)

    r_badge = RANK_BADGE.get(chosen_rank, chosen_rank)
    if single_mode:
        t0 = chosen[0][1]
        c_url = f"https://senkuro.com/cards/{t0['card_slug']}"
        lines = [
            f"🎯 <b>Карта ранга {r_badge}:</b> <a href='{c_url}'>{t0['card_name']}</a>",
            f"💎 <b>Чистыми в банке:</b> <b>{t0['net_price']:.2f}</b> (банк {t0['raw_price']:g})",
            f"<i>Владельцы без гильдии ({len(chosen)} чел.):</i>\n",
        ]
        for idx, (_, t) in enumerate(chosen, start=1):
            lines.append(f"{idx}. 👤 <a href='https://senkuro.com/users/{t['user_slug']}'>{t['user_slug']}</a>")
    else:
        lines = [f"🎯 <b>Случайные цели строго ранга {r_badge}:</b>\n"]
        for idx, (_, t) in enumerate(chosen, start=1):
            lines.append(
                f"{idx}. <a href='https://senkuro.com/cards/{t['card_slug']}'>{t['card_name']}</a> — <b>{t['net_price']:.2f}</b> чистыми\n"
                f"   👤 <a href='https://senkuro.com/users/{t['user_slug']}'>{t['user_slug']}</a>"
            )

    send_tg_message("\n".join(lines), add_keyboard=False, inline_markup={"inline_keyboard": [[{"text": "🎲 Ещё цели", "callback_data": "find_trades"}]]})


# ==============================================================================
# 9. ФОНОВЫЙ ПЛАНИРОВЩИК (МОНИТОРИНГ 20 МИН + ВОЛНЫ 09:00–18:00 KYIV) + POLLER
# ==============================================================================

_LAST_BG_PRESCAN_TS: float = 0.0
BG_PRESCAN_INTERVAL_SEC = 18 * 60


async def run_background_prescan() -> None:
    """
    Тихий фоновый доскан в паузах между волнами (0 байт UA-прокси, только бесплатный Opera VPN).
    Поддерживает запас свежих целей по всем рангам (приоритет S -> A -> B -> C -> D),
    чтобы к следующей волне или при появлении новой карты в инвентаре цели уже были готовы в базе.
    """
    await asyncio.to_thread(ensure_senkutools_db, False)
    db = load_trade_db()
    now = time.time()

    # Минимальный запас свежих целей по каждому рангу (сверху вниз по приоритету)
    rank_quotas = [
        ("S", 2.00, 999.0, 6, 18),
        ("A", 1.50, 999.0, 5, 14),
        ("B", 1.20, 999.0, 5, 12),
        ("C", 0.60, 999.0, 5, 10),
        ("D", 0.40, 999.0, 5, 10),
    ]

    def _count_fresh_for(rank_code: str, min_p: float) -> int:
        sent_tr = db.get("sent_trades", {})
        return sum(
            1 for k, t in db.get("targets", {}).items()
            if isinstance(t, dict)
            and t.get("rank") == rank_code
            and float(t.get("net_price") or 0) >= min_p
            and t.get("user_id")
            and t.get("card_id")
            and k not in sent_tr
            and now - float(t.get("verified_at") or 0) < TARGET_TTL_SECONDS
            and not _is_user_blocked(t.get("user_slug"), db)
        )

    ranks_worked = 0
    for r_code, min_p, max_p, target_min, max_cards in rank_quotas:
        if STOP_FLAG or ranks_worked >= 2:
            break
        have = _count_fresh_for(r_code, min_p)
        if have >= target_min:
            continue
        need = target_min - have
        log_debug(f"[BG PRESCAN] Ранг {r_code} (>={min_p:.2f}): в базе {have}/{target_min}, добираю в фоне...")
        st_scan = await scan_cards_batch_into_db(
            [r_code],
            max_cards_to_scan=max_cards,
            stop_when_found=need,
            min_net=min_p,
            max_net=max_p,
        )
        log_debug(
            f"[BG PRESCAN OK] Ранг {r_code}: проверено карт={st_scan['cards_scanned']}, "
            f"владельцев={st_scan['owners_checked']}, новых целей=+{st_scan['new_targets']}"
        )
        db = load_trade_db()
        ranks_worked += 1

    if ranks_worked > 0:
        await asyncio.to_thread(sync_state_to_github_branch, False)


async def background_scheduler_loop(q: asyncio.Queue, deadline: float) -> None:
    global _LAST_BG_PRESCAN_TS
    while time.time() < deadline:
        await asyncio.sleep(60.0)
        if STOP_FLAG:
            continue
        st = load_auto_state()
        now = time.time()

        # Адаптивный безостановочный планировщик (09:00–18:00 по Киеву):
        # Не ждёт лишний час после волны — запускает новую волну сразу, как освобождаются слоты в скользящем окне 61 мин
        # (или через 10 мин после ответа лимита от сайта).
        wave_queued = False
        if SENKURO_MAIN_TOKEN and UKRAINE_PROXY_RAW and is_working_hours_kyiv():
            can_wave = True
            if st.get("self_banned") and (now - float(st.get("self_banned_ts") or 0)) < 2 * 3600:
                can_wave = False
            if now < float(st.get("rate_limit_until") or 0) or now < float(st.get("next_wave_not_before") or 0):
                can_wave = False
            if now - float(st.get("last_wave_ts") or 0) < MIN_WAVE_COOLDOWN_SEC:
                can_wave = False
            if can_wave:
                jitter_s = int(st.get("next_wave_jitter_sec") or 0)
                recent_ts = [float(x) for x in (st.get("recent_trade_ts") or []) if now - float(x) < (WAVE_INTERVAL_SEC + jitter_s)]
                slots_free = MAX_TRADES_PER_WAVE - len(recent_ts)
                if slots_free >= 1:
                    if "auto_wave" not in QUEUED_KEYS and ACTIVE_JOB_NAME != "auto_wave":
                        QUEUED_KEYS.add("auto_wave")
                        await q.put(("auto_wave", ""))
                        wave_queued = True

            # Пока ждём следующую волну — раз в 18 мин тихо пополняем базу свежих целей (S -> A -> B -> C -> D)
            if (
                not wave_queued
                and not ACTIVE_JOB_NAME
                and not QUEUED_KEYS
                and (now - _LAST_BG_PRESCAN_TS) >= BG_PRESCAN_INTERVAL_SEC
            ):
                _LAST_BG_PRESCAN_TS = now
                QUEUED_KEYS.add("bg_prescan")
                await q.put(("bg_prescan", ""))

        # Автосохранение базы каждые 20 минут в ветку bot-state (защита от потери базы при перезапусках/обновлениях)
        await asyncio.to_thread(sync_state_to_github_branch, False)


async def run_silent_monitor() -> None:
    await asyncio.to_thread(ensure_senkutools_db, False)
    proxy_pool = LightweightProxyPool()
    try:
        proxies = await asyncio.to_thread(proxy_pool.start_pool, 1)
        p_cfg = {"server": proxies[0]} if proxies else None
        async with async_playwright() as pw:
            browser = await launch_browser(pw)
            ctx = await browser.new_context(proxy=p_cfg)
            page = await ctx.new_page()
            try:
                my_data = await inspect_main_account(page)
                await check_and_notify_new_profitable_cards(my_data)
            finally:
                await ctx.close()
                await browser.close()
    finally:
        proxy_pool.stop_all()


def read_tg_offset() -> int:
    vals = [0]
    for p in (TG_OFFSET_FILE, SESSIONS_DIR / "tg_offset.txt"):
        try:
            if p.exists():
                vals.append(int(p.read_text(encoding="utf-8").strip()))
        except Exception:
            pass
    return max(vals)


def write_tg_offset(val: int) -> None:
    for p in (TG_OFFSET_FILE, SESSIONS_DIR / "tg_offset.txt"):
        try:
            p.write_text(str(val), encoding="utf-8")
        except Exception:
            pass


def fetch_tg_updates(offset: int, timeout_s: int = 4) -> list[dict]:
    if not TELEGRAM_BOT_TOKEN:
        time.sleep(2)
        return []
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?offset={offset}&timeout={timeout_s}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout_s + 5) as resp:
            d = json.loads(resp.read().decode("utf-8"))
            if d.get("ok") and isinstance(d.get("result"), list):
                return d["result"]
            if d.get("error_code") == 409:
                tg_request("deleteWebhook", {"drop_pending_updates": False})
    except Exception:
        time.sleep(1)
    return []


async def execute_action(act: str, param: str = "") -> None:
    global STOP_FLAG
    STOP_FLAG = False
    if act == "my_cards":
        await run_check_my_cards()
    elif act == "find_trades":
        await run_find_trades_for_my_ranks()
    elif act == "auto_wave":
        await run_auto_trade_wave(manual_trigger=False)
    elif act == "auto_wave_manual":
        await run_auto_trade_wave(manual_trigger=True)
    elif act == "monitor_main":
        await run_silent_monitor()
    elif act == "send_bank":
        await send_profitable_card_to_bank(param)
    elif act == "refill_db_silent":
        await asyncio.to_thread(ensure_senkutools_db, True)
        await run_background_prescan()
    elif act == "bg_prescan":
        await run_background_prescan()
    elif act == "log":
        await asyncio.to_thread(send_debug_log)


async def handle_update(upd: dict, q: asyncio.Queue) -> None:
    cb = upd.get("callback_query")
    if cb:
        cb_id = cb.get("id")
        data = str(cb.get("data") or "").strip()
        if data == "find_trades":
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "🎲 Подбираю новую порцию..."})
            if "find_trades" not in QUEUED_KEYS and ACTIVE_JOB_NAME != "find_trades":
                QUEUED_KEYS.add("find_trades")
                await q.put(("find_trades", ""))
        elif data.startswith("bank:"):
            cid = data.split(":", 1)[1].strip()
            tg_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "🏦 Отправляю карту в банк..."})
            await q.put(("send_bank", cid))
        return

    msg = upd.get("message")
    if not msg or not msg.get("text"):
        return
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    if TELEGRAM_CHAT_ID and chat_id and chat_id != str(TELEGRAM_CHAT_ID):
        return
    low = str(msg.get("text") or "").strip().lower()

    if low in ("/start", "/menu", "меню"):
        ua_ok = "✅" if (SENKURO_MAIN_TOKEN and UKRAINE_PROXY_RAW) else "⚠️ (добавьте секреты)"
        send_tg_message(
            f"🤖 <b>Senkuro Auto-Trade {APP_VERSION_TAG}</b>\n"
            f"• Рабочее время авто-волн: <b>09:00–18:00 (Киев)</b>\n"
            f"• Авто-отправка (UA-прокси + токен): {ua_ok}\n"
            f"• Банки для слива: <b>{BANK_ACCOUNT_SLUG}</b> (20%) / <b>{DAO_BANK_SLUG}</b> (10%)",
            add_keyboard=True,
        )
        return

    if low in ("📜 лог", "/log", "лог"):
        await asyncio.to_thread(send_debug_log)
        return

    btn_map = {
        "🃏 мои карты": "my_cards",
        "/cards": "my_cards",
        "🎯 найти обмены": "find_trades",
        "/find": "find_trades",
        "⚡ авто-волна": "auto_wave_manual",
        "/wave": "auto_wave_manual",
    }
    if low in btn_map:
        act = btn_map[low]
        if act in QUEUED_KEYS or (ACTIVE_JOB_NAME == act and ACTIVE_JOB_TASK and not ACTIVE_JOB_TASK.done()):
            send_tg_message("ℹ️ Эта задача уже выполняется.", add_keyboard=True)
            return
        if ACTIVE_JOB_TASK and not ACTIVE_JOB_TASK.done():
            send_tg_message("⏳ Сейчас завершается фоновая задача — ваша команда поставлена следующей!", add_keyboard=True)
        QUEUED_KEYS.add(act)
        await q.put((act, ""))
        return

    send_tg_message("👇 Выберите действие кнопкой ниже:", add_keyboard=True)


async def poller_loop(q: asyncio.Queue, deadline: float) -> None:
    offset = read_tg_offset()
    if offset == 0:
        init_u = await asyncio.to_thread(fetch_tg_updates, -1, 1)
        if init_u:
            offset = int(init_u[-1]["update_id"]) + 1
            write_tg_offset(offset)
    log_debug(f"[DAEMON READY] Senkuro Auto-Trade {APP_VERSION_TAG} запущен (UA_PROXY={'OK' if UKRAINE_PROXY_RAW else 'NO'}, TOKEN={'OK' if SENKURO_MAIN_TOKEN else 'NO'}, TRADE_CHECK={'OK' if SENKURO_TRADE_CHECK_RAW else 'NO'}).")
    if os.environ.get("GH_EVENT_NAME") in ("push", "workflow_dispatch") and os.environ.get("IS_CONTINUATION_JOB") != "true":
        send_tg_message(
            f"🟢 <b>Senkuro Auto-Trade {APP_VERSION_TAG} запущен (24/7 эстафета)!</b>\n"
            f"Рабочие часы авто-волн: <b>09:00–18:00 по Киеву</b> | Авто-отправка: <b>{'✅ Включена' if (SENKURO_MAIN_TOKEN and UKRAINE_PROXY_RAW) else '⚠️ Ждёт секреты'}</b>",
            add_keyboard=True,
        )
    while time.time() < deadline or (ACTIVE_JOB_TASK is not None and not ACTIVE_JOB_TASK.done()):
        updates = await asyncio.to_thread(fetch_tg_updates, offset, 4)
        for upd in updates:
            uid = int(upd.get("update_id") or 0)
            if uid >= offset:
                offset = uid + 1
                write_tg_offset(offset)
            try:
                await handle_update(upd, q)
            except Exception as e:
                log_debug(f"[UPDATE ERR] {e}")
        await asyncio.sleep(0.3)


async def executor_loop(q: asyncio.Queue, deadline: float) -> None:
    global ACTIVE_JOB_TASK, ACTIVE_JOB_NAME, STOP_FLAG
    while time.time() < deadline:
        try:
            act, prm = await asyncio.wait_for(q.get(), timeout=2.0)
        except asyncio.TimeoutError:
            continue
        QUEUED_KEYS.discard(act)
        ACTIVE_JOB_NAME = act
        STOP_FLAG = False
        try:
            ACTIVE_JOB_TASK = asyncio.create_task(execute_action(act, prm))
            await ACTIVE_JOB_TASK
        except asyncio.CancelledError:
            log_debug(f"[CANCELLED] {act}")
        except Exception as e:
            log_debug(f"[EXEC ERR] {act}: {e}")
            send_tg_message(f"⚠️ Ошибка задачи <code>{html.escape(str(act))}</code>: <code>{html.escape(str(e)[:250])}</code>", add_keyboard=True)
        finally:
            ACTIVE_JOB_TASK = None
            ACTIVE_JOB_NAME = ""
            q.task_done()


async def async_main() -> None:
    parser = argparse.ArgumentParser(description=f"Senkuro Auto-Trade {APP_VERSION_TAG}")
    parser.add_argument("--action", default=os.environ.get("SENKURO_ACTION", "daemon").strip().lower() or "daemon")
    args = parser.parse_args()

    try:
        Path("/tmp/senkuro_main_ready.flag").write_text("1", encoding="utf-8")
    except Exception:
        pass
    q: asyncio.Queue = asyncio.Queue()
    deadline = time.time() + 4.1 * 3600.0

    if EARLY_QUEUE_FILE.exists():
        try:
            for ln in EARLY_QUEUE_FILE.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                e_act = str(obj.get("action") or "").strip()
                if e_act and e_act not in QUEUED_KEYS:
                    QUEUED_KEYS.add(e_act)
                    await q.put((e_act, ""))
            EARLY_QUEUE_FILE.unlink(missing_ok=True)
        except Exception:
            pass

    if args.action != "daemon":
        await execute_action(args.action)
        return

    if os.environ.get("GH_EVENT_NAME") == "schedule":
        await q.put(("refill_db_silent", ""))

    await asyncio.gather(
        poller_loop(q, deadline),
        executor_loop(q, deadline),
        background_scheduler_loop(q, deadline),
        return_exceptions=True,
    )


if __name__ == "__main__":
    asyncio.run(async_main())
