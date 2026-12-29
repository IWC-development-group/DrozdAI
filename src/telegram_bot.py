import requests
import os
import sys
import time
import hashlib
import asyncio

# On Windows + Python 3.11.5 ProactorEventLoop can segfault (0xc0000005) during GC
# of transports (proactor_events __del__ -> __repr__). SelectorEventLoop avoids it.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from telethon import TelegramClient, events, connection, Button
from collections import defaultdict
from dotenv import load_dotenv

load_dotenv("config.env")

TOKEN = os.environ.get("TOKEN", "")
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")

PROXY_HOST = os.environ.get("PROXY_HOST", "")
PROXY_PORT = int(os.environ.get("PROXY_PORT", "0"))
PROXY_SECRET = os.environ.get("PROXY_SECRET", "")

MAX_TOKEN_COUNT = 2048
DEFAULT_TEMP = 0.85
DEFAULT_LEN = 128
SERVER_CACHE_TTL = 60
SERVER_CACHE_NEGATIVE_TTL = 10
SERVER_CONNECT_TIMEOUT = 1.5
SERVER_READ_TIMEOUT = 3
DEFAULT_RETRY_AFTER = 3

# Per-chat settings: {chat_id: {"temp": float, "length": int, "server_url": str|None, "model_name": str|None}}
chat_settings = {}
_server_cache = {"ts": 0.0, "items": []}
# Per-server request queues/locks to avoid dropping prompts when a model is busy.
_server_locks = {}
_server_queue_counts = defaultdict(int)


def get_server_lock(server_url):
    lock = _server_locks.get(server_url)
    if lock is None:
        lock = asyncio.Lock()
        _server_locks[server_url] = lock
    return lock


def get_settings(chat_id):
    if chat_id not in chat_settings:
        chat_settings[chat_id] = {
            "temp": DEFAULT_TEMP,
            "length": DEFAULT_LEN,
            "server_url": None,
            "model_name": None,
        }
    return chat_settings[chat_id]


def normalize_server_url(url):
    """Normalize a server base URL; replace localhost with 127.0.0.1.

    On Windows 'localhost' resolves to IPv6 ::1 first, while Flask listens on IPv4
    only, causing a ~2 second timeout before falling back to 127.0.0.1.
    """
    url = url.strip().rstrip("/")
    low = url.lower()
    for scheme in ("http://", "https://"):
        prefix = scheme + "localhost"
        if low.startswith(prefix) and (len(url) == len(prefix) or url[len(prefix)] in (":", "/")):
            return scheme + "127.0.0.1" + url[len(prefix):]
    return url


def load_server_urls():
    # MODEL_SERVERS is a comma-separated list of server base URLs, e.g.:
    # MODEL_SERVERS=http://127.0.0.1:5001,http://192.168.1.10:5001
    raw = os.environ.get("MODEL_SERVERS", "")
    urls = [normalize_server_url(u) for u in raw.split(",") if u.strip()]
    if not urls:
        # Backward compatibility: single local server
        urls = ["http://127.0.0.1:5001"]
    # Preserve order but remove duplicates
    seen = set()
    result = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            result.append(url)
    return result


def _probe_server(url):
    try:
        r = requests.get(
            f"{url}/about",
            timeout=(SERVER_CONNECT_TIMEOUT, SERVER_READ_TIMEOUT),
        )
        r.raise_for_status()
        data = r.json()
        name = str(data.get("model_name") or "Без названия").strip()
        description = str(data.get("model_description") or "").strip()
        return {"url": url, "name": name, "description": description}
    except Exception:
        # Unreachable or invalid server - skip it from the user-facing list
        return None


def fetch_servers(force=False):
    """Query configured servers and return available models.

    Returns a list of dicts: {"url": ..., "name": ..., "description": ...}
    Only servers that respond to /about are included. Servers are probed in parallel.
    """
    now = time.time()
    cached = _server_cache["items"]
    ttl = SERVER_CACHE_TTL if cached else SERVER_CACHE_NEGATIVE_TTL
    if not force and _server_cache["ts"] and (now - _server_cache["ts"] < ttl):
        return cached

    from concurrent.futures import ThreadPoolExecutor

    urls = load_server_urls()
    items = []
    with ThreadPoolExecutor(max_workers=max(1, len(urls))) as pool:
        for result in pool.map(_probe_server, urls):
            if result is not None:
                items.append(result)

    _server_cache["items"] = items
    _server_cache["ts"] = now
    return items


async def fetch_servers_async(force=False):
    return await asyncio.to_thread(fetch_servers, force)


def resolve_server(chat_id):
    """Return (server_url, model_name) for the chat from cached data (no network I/O)."""
    settings = get_settings(chat_id)
    servers = _server_cache["items"]

    # If chat already has a selection and it is still known to be available, keep it.
    if settings["server_url"]:
        for srv in servers:
            if srv["url"] == settings["server_url"]:
                settings["model_name"] = srv["name"]
                return srv["url"], srv["name"]
        # If cache is populated and selected server dropped from it, fall through to default.
        if servers:
            settings["server_url"] = None
            settings["model_name"] = None

    if servers:
        settings["server_url"] = servers[0]["url"]
        settings["model_name"] = servers[0]["name"]
        return servers[0]["url"], servers[0]["name"]

    # Cache is empty (servers still being probed or unreachable); fall back without blocking.
    urls = load_server_urls()
    if settings["server_url"]:
        return settings["server_url"], settings["model_name"] or "Модель по умолчанию"
    return urls[0], settings["model_name"] or "Модель по умолчанию"


def format_model_label(name, index, total_counts):
    """Disambiguate duplicate model names without exposing server details."""
    if total_counts.get(name, 0) > 1:
        return f"{name} ({index + 1})"
    return name


def build_model_menu(servers, current_url):
    name_counts = {}
    for srv in servers:
        name_counts[srv["name"]] = name_counts.get(srv["name"], 0) + 1

    buttons = []
    for i, srv in enumerate(servers):
        label = format_model_label(srv["name"], i, name_counts)
        if srv["url"] == current_url:
            label = f"✅ {label}"
        # Store index; handlers refresh/validate against the cached list.
        data = f"setmodel:{i}:{_server_digest(srv['url'])}".encode("utf-8")
        buttons.append([Button.inline(label, data=data)])

    current_name = "Неизвестная модель"
    description = ""
    for srv in servers:
        if srv["url"] == current_url:
            current_name = srv["name"]
            description = srv.get("description") or ""
            break

    text = f"Текущая модель: {current_name}"
    if description:
        text += f"\n\nОписание:\n{description}"
    text += "\n\nВыберите модель:"
    return text, buttons


client_kwargs = {}
if PROXY_HOST:
    client_kwargs["connection"] = connection.ConnectionTcpMTProxyRandomizedIntermediate
    client_kwargs["proxy"] = (PROXY_HOST, PROXY_PORT, PROXY_SECRET)

client = TelegramClient(
    'bot_session',
    API_ID,
    API_HASH,
    **client_kwargs,
)


# === /params ===
@client.on(events.NewMessage(pattern=r'^/params(?:@\w+)?(?:\s|$)'))
async def printparams(event):
    settings = get_settings(event.chat_id)
    _, model_name = resolve_server(event.chat_id)
    await event.reply(
        f"Текущие настройки чата:\n"
        f"Модель: {model_name}\n"
        f"Температура: {settings['temp']}\n"
        f"Длина ответа (токенов): {settings['length']}"
    )


# === /sett ===
@client.on(events.NewMessage(pattern=r'^/sett(?:@\w+)?(?:\s|$)'))
async def sett(event):
    settings = get_settings(event.chat_id)
    try:
        value = float(event.text.split()[1])
        if value > 1:
            value = 1.0
        if value < 0.1:
            value = 0.1
        settings["temp"] = value
        await event.reply(f"Температура для этого чата установлена: {settings['temp']}")
    except Exception:
        await event.reply("Ошибка. Использование: /sett 0.85 (значение от 0.1 до 1.0)")


# === /setl ===
@client.on(events.NewMessage(pattern=r'^/setl(?:@\w+)?(?:\s|$)'))
async def setl(event):
    settings = get_settings(event.chat_id)
    try:
        value = int(event.text.split()[1])
        if value > MAX_TOKEN_COUNT:
            value = MAX_TOKEN_COUNT
        if value < 5:
            value = 5
        settings["length"] = value
        await event.reply(f"Длина ответа для этого чата установлена: {settings['length']} токенов")
    except Exception:
        await event.reply(f"Ошибка. Использование: /setl 128 (значение от 5 до {MAX_TOKEN_COUNT})")


# === /model ===
@client.on(events.NewMessage(pattern=r'^/model(?:@\w+)?(?:\s|$)'))
async def model_cmd(event):
    servers = await fetch_servers_async(force=True)
    if not servers:
        await event.reply(
            "Нет доступных моделей. Проверьте, что серверы запущены и перечислены в MODEL_SERVERS в config.env."
        )
        return

    current_url, _ = resolve_server(event.chat_id)
    text, buttons = build_model_menu(servers, current_url)
    await event.reply(text, buttons=buttons)


def _server_digest(url):
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]


@client.on(events.CallbackQuery(pattern=b"setmodel:"))
async def setmodel_callback(event):
    settings = get_settings(event.chat_id)
    try:
        parts = event.data.decode("utf-8").split(":")
        index = int(parts[1])
        digest = parts[2] if len(parts) > 2 else None
    except Exception:
        await event.answer("Некорректный выбор.", alert=True)
        return

    servers = _server_cache["items"] or await fetch_servers_async()
    selected = None
    if digest:
        # Prefer matching by URL digest so stale menu indexes never pick the wrong server.
        for srv in servers:
            if _server_digest(srv["url"]) == digest:
                selected = srv
                break

    if selected is None and 0 <= index < len(servers) and not digest:
        selected = servers[index]

    if selected is None:
        await event.answer("Модель недоступна. Откройте /model ещё раз.", alert=True)
        return
    settings["server_url"] = selected["url"]
    settings["model_name"] = selected["name"]

    await event.answer(f"Выбрана модель: {selected['name']}")

    text, buttons = build_model_menu(servers, selected["url"])
    try:
        await event.edit(text, buttons=buttons)
    except Exception:
        # If message can't be edited (e.g. too old), ignore silently.
        pass


@client.on(events.NewMessage(incoming=True, func=lambda e: e.text and not e.text.startswith('/')))
async def sendPrompt(event):
    settings = get_settings(event.chat_id)
    server_url, _model_name = resolve_server(event.chat_id)
    prompt_text = event.text

    req_temp = float(settings["temp"])
    req_length = int(settings["length"])

    queue_pos = _server_queue_counts[server_url]
    _server_queue_counts[server_url] += 1
    if queue_pos > 0:
        msg = await event.reply(f"В очереди (перед вами: {queue_pos})...")
    else:
        msg = await event.reply("В очереди...")

    def do_request():
        response = requests.get(
            f"{server_url}/prompt",
            params={
                "prompt": prompt_text,
                "temperature": req_temp,
                "length": req_length,
            },
            timeout=300,
        )
        try:
            payload = response.json()
        except Exception:
            payload = {"error": f"HTTP_{response.status_code}", "message": ""}
        return response.status_code, payload

    try:
        async with get_server_lock(server_url):
            await client.edit_message(event.chat_id, msg.id, "Думаю...")
            while True:
                try:
                    status_code, payload = await asyncio.to_thread(do_request)
                except requests.exceptions.RequestException:
                    await client.edit_message(event.chat_id, msg.id, "Не удалось связаться с сервером модели.")
                    return

                if not payload.get("error"):
                    await client.edit_message(event.chat_id, msg.id, str(payload.get("message", "")))
                    return

                error = str(payload.get("error"))
                if error == "MODEL_IS_BUSY":
                    retry_after = payload.get("retry_after", DEFAULT_RETRY_AFTER)
                    try:
                        retry_after = max(1, int(retry_after))
                    except Exception:
                        retry_after = DEFAULT_RETRY_AFTER
                    await client.edit_message(
                        event.chat_id,
                        msg.id,
                        f"Модель занята, повторю запрос через {retry_after} сек...",
                    )
                    await asyncio.sleep(retry_after)
                    continue

                if status_code >= 500 and not str(payload.get("message", "")):
                    await client.edit_message(event.chat_id, msg.id, f"Ошибка сервера: HTTP {status_code}")
                else:
                    await client.edit_message(event.chat_id, msg.id, f"Ошибка: {error}")
                return
    finally:
        _server_queue_counts[server_url] = max(0, _server_queue_counts[server_url] - 1)


async def _server_cache_refresher():
    while True:
        try:
            await fetch_servers_async(force=True)
        except Exception:
            pass
        await asyncio.sleep(SERVER_CACHE_TTL)


async def main():
    await client.start(bot_token=TOKEN)
    # Warm up model cache in the background so commands never wait on HTTP probes.
    refresher_task = asyncio.create_task(_server_cache_refresher())
    try:
        await fetch_servers_async(force=True)
    except Exception:
        pass
    print("Бот запущен и готов к работе.", flush=True)
    try:
        await client.run_until_disconnected()
    finally:
        refresher_task.cancel()
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass