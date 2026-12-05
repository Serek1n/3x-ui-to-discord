"""Привязка приложения Nexus к аккаунту: «Войти через Discord».

Протокол (общий для ботов Discord и Telegram, версия 1):

  POST /api/link/start   {"device": "Android"}
       -> {"code": "123456", "poll": "<секрет>", "expires_in": 600, "interval": 3,
           "open_url": "https://…", "how": "текст для человека", "kind": "discord"}
  POST /api/link/poll    {"poll": "<секрет>"}
       -> {"status": "pending"}
       -> {"status": "ok", "token": "<токен устройства>", "sub_url": "…",
           "account": "ник", "name": "NEXUS VPN", "api": "<адрес бота>"}
       -> 404 {"status": "expired"}
  POST /api/link/sync    Authorization: Bearer <токен устройства>
       -> {"active": true, "sub_url": "…", "account": "ник", "api": "<адрес бота>"}
       -> {"active": false}                 подписки сейчас нет
       -> 401                                устройство отвязано
  POST /api/link/unlink  Authorization: Bearer <токен устройства>  -> {"ok": true}

Человек видит код в приложении и подтверждает его в боте командой
/nexus <код> (кнопка «Подключить»). Код - 6 цифр, живёт 10 минут и
действует один раз. Подтвердить можно только код, который бот уже выдал;
перебор ограничен и по IP (выдача и опрос), и по аккаунту (ввод кода).
В приложение уходит токен устройства; в базе хранится только его SHA-256.
"""

import json
import logging
import secrets
import time

from aiohttp import web

import db

log = logging.getLogger("device_link")

CODE_TTL = 600
POLL_INTERVAL = 3
MAX_PENDING = 2000

HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class _Rate:
    """Не больше limit событий за window секунд на ключ."""

    def __init__(self, limit, window):
        self.limit, self.window, self.hits = limit, window, {}

    def hit(self, key, now=None) -> bool:
        """Засчитывает событие; True - лимит превышен (событие не засчитано)."""
        now = now or time.time()
        if len(self.hits) > 20000:
            self.hits.clear()
        h = [t for t in self.hits.get(key, ()) if now - t < self.window]
        if len(h) >= self.limit:
            self.hits[key] = h
            return True
        h.append(now)
        self.hits[key] = h
        return False


class DeviceLinker:
    """account_for(discord_id) -> (sub_url | None, ник) - актуальная подписка.
    api_base() -> публичный адрес бота (NEXUS_LINK_BASE)."""

    def __init__(self, account_for, api_base, *, kind="discord", title="NEXUS VPN",
                 open_url="https://discord.com/app", trusted_ips=()):
        self.account_for = account_for
        self.api_base = api_base
        self.kind = kind
        self.title = title
        self.open_url = open_url
        # Тот же набор, что у переходника: бот обновляет его на месте.
        self.trusted_ips = trusted_ips if isinstance(trusted_ips, set) else set(trusted_ips)
        self._codes = {}   # code -> {poll, device, until, result}
        self._polls = {}   # poll -> code
        # За одним IP у мобильных операторов бывают сотни людей - лимиты
        # по IP мягкие; опрос ограничен по своему секрету.
        self.rate_start = _Rate(30, 600)     # новые коды с одного IP
        self.rate_poll = _Rate(30, 60)       # опросы одного кода
        self.rate_sync = _Rate(120, 60)      # синхронизация с одного IP
        self.rate_code = _Rate(5, 600)       # ввод кода одним аккаунтом

    # ── для бота ──

    def _gc(self, now=None):
        now = now or time.time()
        for code in [c for c, v in self._codes.items() if v["until"] < now]:
            self._polls.pop(self._codes[code]["poll"], None)
            del self._codes[code]

    def pending(self, code):
        """Ожидающий код -> название устройства, иначе None."""
        self._gc()
        v = self._codes.get((code or "").strip().replace(" ", "").replace("-", ""))
        return v["device"] if v and v["result"] is None else None

    def confirm(self, code, discord_id, account="") -> bool:
        """Человек подтвердил код в боте: выпускаем токен устройства."""
        self._gc()
        code = (code or "").strip().replace(" ", "").replace("-", "")
        v = self._codes.get(code)
        if not v or v["result"] is not None:
            return False
        sub_url, nick = self.account_for(discord_id)
        if not sub_url:
            return False
        token = db.add_device(discord_id, v["device"], account or nick)
        v["result"] = {"status": "ok", "token": token, "sub_url": sub_url,
                       "account": account or nick or "", "name": self.title, "api": self.api_base()}
        # После подтверждения приложению хватит пары минут, чтобы забрать результат.
        v["until"] = min(v["until"], time.time() + 120)
        log.info("Устройство «%s» привязано к %s", v["device"], discord_id)
        return True

    # ── HTTP ──

    def _ip(self, request):
        return request.remote or "?"

    @staticmethod
    async def _json(request):
        if request.content_length and request.content_length > 4096:
            return {}
        try:
            data = json.loads(await request.text())
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    @staticmethod
    def _reply(data, status=200):
        return web.json_response(data, status=status, headers=HEADERS)

    @staticmethod
    def _bearer(request):
        h = request.headers.get("Authorization", "")
        return h[7:].strip() if h.lower().startswith("bearer ") else ""

    def _limited(self, rate, request):
        ip = self._ip(request)
        return ip not in self.trusted_ips and rate.hit(ip)

    async def handle_start(self, request):
        if self._limited(self.rate_start, request):
            return self._reply({"error": "rate"}, 429)
        self._gc()
        if len(self._codes) >= MAX_PENDING:
            return self._reply({"error": "busy"}, 503)
        data = await self._json(request)
        device = str(data.get("device") or "Nexus").strip()[:60] or "Nexus"
        while True:
            code = f"{secrets.randbelow(1_000_000):06d}"
            if code not in self._codes:
                break
        poll = secrets.token_urlsafe(32)
        self._codes[code] = {"poll": poll, "device": device, "until": time.time() + CODE_TTL, "result": None}
        self._polls[poll] = code
        return self._reply({
            "code": code, "poll": poll, "expires_in": CODE_TTL, "interval": POLL_INTERVAL,
            "kind": self.kind, "open_url": self.open_url,
            "how": f"Откройте бота в Discord и отправьте команду /nexus {code}",
        })

    async def handle_poll(self, request):
        poll = str((await self._json(request)).get("poll") or "")[:64]
        if self.rate_poll.hit(poll):
            return self._reply({"error": "rate"}, 429)
        self._gc()
        code = self._polls.get(poll)
        v = self._codes.get(code) if code else None
        if not v:
            return self._reply({"status": "expired"}, 404)
        if v["result"] is None:
            return self._reply({"status": "pending"})
        # Результат отдаётся один раз.
        self._polls.pop(poll, None)
        self._codes.pop(code, None)
        return self._reply(v["result"])

    async def handle_sync(self, request):
        if self._limited(self.rate_sync, request):
            return self._reply({"error": "rate"}, 429)
        dev = db.device_by_token(self._bearer(request))
        if not dev:
            return self._reply({"error": "unlinked"}, 401)
        sub_url, nick = self.account_for(dev["discord_id"])
        if not sub_url:
            return self._reply({"active": False, "account": dev["account"] or nick or "",
                                "api": self.api_base()})
        return self._reply({"active": True, "sub_url": sub_url, "account": dev["account"] or nick or "",
                            "api": self.api_base()})

    async def handle_unlink(self, request):
        if self._limited(self.rate_sync, request):
            return self._reply({"error": "rate"}, 429)
        db.delete_device_by_token(self._bearer(request))
        return self._reply({"ok": True})

    def add_routes(self, app):
        app.router.add_post("/api/link/start", self.handle_start)
        app.router.add_post("/api/link/poll", self.handle_poll)
        app.router.add_post("/api/link/sync", self.handle_sync)
        app.router.add_post("/api/link/unlink", self.handle_unlink)
