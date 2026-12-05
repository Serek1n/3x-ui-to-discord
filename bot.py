"""
Discord-бот для выдачи и управления VPN-подписками через 3x-ui.

Команды:
    /myvpn              - показать свою подписку, срок, трафик и QR-код
    /status_server      - [Админ/VPN/Trial] статус сервера и Xray (через Discord Webhook)
    /revoke @user       - [Админ] отозвать подписку пользователя (и снять VPN-роли)
    /sync               - [Админ] сверить роли участников с подписками прямо сейчас
    /reset_trial @user  - [Админ] разрешить пользователю пробный период ещё раз
    /vpn_stats          - [Админ] сколько сейчас подписок
    /support [тема]     - открыть обращение (приватная ветка с админами)
    /announce           - [Админ] рассылка подписчикам в ЛС
    /ips @user          - [Админ] IP-адреса подключений пользователя (режим API)

Доступ управляется ролями (Boosty сам выдаёт/снимает роль подписчикам):
    роль VPN_ROLE_NAME   -> бессрочная платная подписка (Boosty), пока роль есть;
    роли VPN_GIFT_ROLES  -> то же самое, но выданное вручную (розыгрыши, подарки);
    роль TRIAL_ROLE_NAME -> пробный период на TRIAL_DAYS дней, один раз на человека;
    ни одной роли        -> клиент удаляется из 3x-ui.

Логика "какой доступ должен быть у участника" собрана в одной функции
sync_member(). Она вызывается при изменении ролей, при входе в /myvpn и
периодически для всех участников (reconcile_loop) - так бот догоняет
изменения ролей, пропущенные, пока он был выключен или перезапускался.

Фоновая задача check_expired раз в час удаляет истёкшие пробные подписки.
Перед удалением бот сверяется с фактическим сроком в панели: при включённом
"Start After First Use" срок начинается с первого подключения, а не с выдачи.

Подключение к 3x-ui: если задан XUI_API_TOKEN - через официальный API
(xui_api.py, быстро и без браузера), иначе через headless-браузер
(xui_client.py). Дополнительные серверы (XUI2_*, XUI3_*...) работают только
через API: бот сам создаёт на них клиента и прописывает его подписку как
внешнюю в подписке основного сервера - у пользователя одна ссылка на все
локации.
"""

import asyncio
import io
import logging
import os
import re
import time
import math
import random
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler

from urllib.parse import urlparse

import httpx
import psutil
import qrcode
from PIL import Image, ImageDraw, ImageFont
from dotenv import load_dotenv
import discord
from discord import app_commands
from discord.ext import tasks

load_dotenv()

import db  # noqa: E402  (после load_dotenv, чтобы учитывался DB_PATH из .env)
from xui_client import XUIClient, XUIError  # noqa: E402
from xui_api import XUIApi, recent_ips  # noqa: E402
import rf_check  # noqa: E402
from link_server import LinkServer  # noqa: E402
from device_link import DeviceLinker  # noqa: E402
from bot_sub import SubAggregator, rename as sub_rename  # noqa: E402
from sub_guard import SubGuard  # noqa: E402
from admin_log import AdminLog  # noqa: E402

log = logging.getLogger("nexus")


def _env(name: str, default: str = "") -> str:
    """Значение из окружения без комментария в конце строки. systemd
    (EnvironmentFile) не отрезает "  # комментарий" после значения, и без
    этого, например, TEST_GUILD_ID превращается в "123...  # id сервера"."""
    value = os.environ.get(name, default)
    return re.sub(r"\s+#.*$", "", value).strip()


def _env_int(name: str, default: str) -> int:
    value = _env(name, default)
    try:
        return int(value)
    except ValueError:
        raise SystemExit(f"Ошибка в .env: {name}={value!r} - должно быть целое число")


def _env_bool(name: str, default: str) -> bool:
    return _env(name, default).lower() in ("1", "true", "yes", "on")


DISCORD_TOKEN = os.environ["DISCORD_TOKEN"].strip()
XUI_BASE_URL = _env("XUI_BASE_URL", "http://127.0.0.1:2053")
# Токен API панели (Настройки → Безопасность → API Token). Задан - бот
# работает через API; пусто - через браузер по логину и паролю.
XUI_API_TOKEN = os.environ.get("XUI_API_TOKEN", "").strip()
XUI_USERNAME = _env("XUI_USERNAME")
XUI_PASSWORD = os.environ.get("XUI_PASSWORD", "").strip()
if not XUI_API_TOKEN and not (XUI_USERNAME and XUI_PASSWORD):
    raise SystemExit("Ошибка в .env: задайте XUI_API_TOKEN или XUI_USERNAME + XUI_PASSWORD")
# Какие inbound'ы получают клиента в режиме API: all или список id через запятую.
XUI_INBOUND_IDS = _env("XUI_INBOUND_IDS", "all")
XUI_NAME = _env("XUI_NAME", "Сервер 1")
XUI_INBOUND_ID = _env_int("XUI_INBOUND_ID", "1")
XUI_SUB_BASE = _env("XUI_SUB_BASE", "http://127.0.0.1:2096/sub").rstrip("/")
XUI_VERIFY_SSL = _env_bool("XUI_VERIFY_SSL", "true")
XUI_WEB_BASE_PATH = _env("XUI_WEB_BASE_PATH", "")
XUI_STATIC_CSRF_TOKEN = _env("XUI_STATIC_CSRF_TOKEN", "")
ADMIN_ROLE_NAME = _env("ADMIN_ROLE_NAME", "VPN Admin")
HAPP_PROVIDER_ID = _env("HAPP_PROVIDER_ID", "")
TRIAL_DAYS = _env_int("TRIAL_DAYS", "10")
DEVICE_LIMIT = _env_int("DEVICE_LIMIT", "3")
TEST_GUILD_ID = _env("TEST_GUILD_ID", "")

# Одна универсальная роль вместо тарифных: пока она есть - VPN работает.
VPN_ROLE_NAME = _env("VPN_ROLE_NAME", "VPN Access")
# Роли, которые дают такой же постоянный доступ, но выдаются вручную - для
# розыгрышей и подарков (Boosty их не трогает). Несколько - через запятую.
VPN_GIFT_ROLES = {r.strip() for r in _env("VPN_GIFT_ROLES", "").split(",") if r.strip()}
# Любая из этих ролей = платный (бессрочный) доступ.
PAID_ROLES = {VPN_ROLE_NAME} | VPN_GIFT_ROLES


def _env_ids(name: str) -> set:
    return {int(x) for x in re.split(r"[\s,;]+", _env(name)) if x.isdigit()}


# ID своего сервера Discord. Роли и админ-команды признаются ТОЛЬКО на нём:
# без этого владелец любого сервера, куда добавили бота, мог бы создать у себя
# роль с таким же названием и получить VPN или права администратора.
# Если не задан, берётся TEST_GUILD_ID; если и его нет - единственный сервер бота.
GUILD_ID = next(iter(_env_ids("GUILD_ID") or _env_ids("TEST_GUILD_ID")), 0)
# ID ролей (необязательно, но надёжнее названий: роль можно переименовать, и
# нельзя подделать, создав одноимённую). Если ID задан, название не учитывается.
VPN_ROLE_IDS = _env_ids("VPN_ROLE_ID")
VPN_GIFT_ROLE_IDS = _env_ids("VPN_GIFT_ROLE_IDS")
TRIAL_ROLE_IDS = _env_ids("TRIAL_ROLE_ID")
ADMIN_ROLE_IDS = _env_ids("ADMIN_ROLE_ID")
# Отсрочка удаления после снятия роли или выхода с сервера, минут. Если роль
# за это время вернулась (Boosty иногда снимает и возвращает роли), клиент и
# ссылка остаются прежними. 0 - удалять сразу.
REVOKE_GRACE_MINUTES = _env_int("REVOKE_GRACE_MINUTES", "15")
# Сколько подписок бот может отозвать за час без подтверждения админа.
# 0 - авто: 20% от числа подписок, но не меньше 2.
REVOKE_LIMIT_PER_HOUR = _env_int("REVOKE_LIMIT_PER_HOUR", "0")
# Не выдавать пробный период аккаунтам Discord моложе N дней (0 - не проверять).
TRIAL_MIN_ACCOUNT_AGE_DAYS = _env_int("TRIAL_MIN_ACCOUNT_AGE_DAYS", "0")
# Вебхук закрытого канала, куда раз в сутки отправляется копия базы (пусто - выключено).
# В базе есть ссылки подписок - канал должен быть доступен только вам.
DB_BACKUP_WEBHOOK_URL = _env("DB_BACKUP_WEBHOOK_URL", "")
# Роль разового пробного доступа.
TRIAL_ROLE_NAME = _env("TRIAL_ROLE_NAME", "VPN Trial")

# URL вебхука канала, куда /status_server публикует карточку статуса.
STATUS_WEBHOOK_URL = _env("STATUS_WEBHOOK_URL", "")
# Необязательный вебхук закрытого канала для админов: туда бот пишет об
# ошибках выдачи/удаления, чтобы о проблеме с оплатившим клиентом узнали сразу.
ADMIN_LOG_WEBHOOK_URL = _env("ADMIN_LOG_WEBHOOK_URL", "")
# Куда слать оповещения: dm - в личку администраторам (по умолчанию), channel - в канал
# по вебхуку, both - туда и туда. ADMIN_DM_IDS - кому в личку (пусто - владельцу бота).
ADMIN_LOG_MODE = (_env("ADMIN_LOG_MODE", "dm") or "dm").lower()
ADMIN_DM_IDS = _env_ids("ADMIN_DM_IDS")
# Как часто сверять роли всех участников с подписками (минуты, 0 = выключить).
SYNC_INTERVAL_MINUTES = _env_int("SYNC_INTERVAL_MINUTES", "30")
# Снимать роль VPN Trial после окончания пробного периода (нужно право
# "Управление ролями", и роль бота должна быть выше роли VPN Trial).
REMOVE_TRIAL_ROLE_ON_EXPIRY = _env_bool("REMOVE_TRIAL_ROLE_ON_EXPIRY", "true")
# Защита от спама /status_server (секунд на одного пользователя).
STATUS_COOLDOWN_SEC = _env_int("STATUS_COOLDOWN_SEC", "30")
# Ссылка на страницу Boosty - в напоминаниях о конце пробного периода.
BOOSTY_URL = _env("BOOSTY_URL", "")
# Канал, в котором /support создаёт приватные ветки обращений.
SUPPORT_CHANNEL_ID = _env("SUPPORT_CHANNEL_ID", "")
# Проверять доступность серверов из РФ в /status_server (через check-host.net).
RF_CHECK = _env_bool("RF_CHECK", "true")
# Контроль «шаринга»: оповещать админов, если с одной подписки за сутки
# подключались с большего числа разных IP, чем этот порог (только режим API).
SHARING_CHECK = _env_bool("SHARING_CHECK", "true")
SHARING_IP_THRESHOLD = _env_int("SHARING_IP_THRESHOLD", str(DEVICE_LIMIT + 2))
# Не чаще одного перевыпуска ссылки за это время (секунд) на человека.
REISSUE_COOLDOWN_SEC = _env_int("REISSUE_COOLDOWN_SEC", "600")
# Кнопка «Добавить в Nexus»: публичный https-адрес переходника (домен и порт),
# например https://vpn.example.com:8444. Пусто - кнопки нет.
NEXUS_LINK_BASE = _env("NEXUS_LINK_BASE", "").rstrip("/")
# Подписку выдаёт сам бот: {NEXUS_LINK_BASE}/sub/<токен>. Все серверы равноправны,
# страны можно добавлять, убирать и менять, ссылка у людей не меняется.
BOT_SUBSCRIPTION = _env_bool("BOT_SUBSCRIPTION", "false")
SUB_TITLE = _env("SUB_TITLE", "NEXUS VPN")
SUB_RENAME_CONFIGS = _env_bool("SUB_RENAME_CONFIGS", "true")   # конфиги называются как серверы
SUB_UPDATE_HOURS = _env_int("SUB_UPDATE_HOURS", "12")
# Ссылка на каждый сервер: у человека постоянная ссылка подписки на каждом сервере
# (адрес подписок сервера/токен), и каждая отдаёт ВСЕ страны - бот прописывает в
# панели готовые конфиги остальных серверов. Заблокировали IP одного сервера -
# работают ссылки остальных.
SUB_PER_SERVER = _env_bool("SUB_PER_SERVER", "false")
# Защита адреса подписки от блокировки IP в РФ (см. sub_guard.py):
# SUB_RELAYS - IP запасных точек входа (deploy/relay.sh на VPN-серверах), через запятую;
# DUCKDNS_TOKEN - чтобы бот сам переключал домен из NEXUS_LINK_BASE на доступную точку.
# SUB_RELAYS: IP или домены через запятую; auto - все серверы из блоков XUI_… этого .env.
SUB_RELAYS_RAW = [x for x in re.split(r"[\s,;]+", _env("SUB_RELAYS")) if x]
SUB_RELAY_IPS: set = set()   # IP запасных точек: обновляется при каждой проверке
DUCKDNS_TOKEN = _env("DUCKDNS_TOKEN", "")
BOT_PUBLIC_IP = _env("BOT_PUBLIC_IP", "")
SUB_GUARD_MINUTES = _env_int("SUB_GUARD_MINUTES", "15")
NEXUS_LINK_HOST = _env("NEXUS_LINK_HOST", "0.0.0.0")
NEXUS_LINK_PORT = _env_int("NEXUS_LINK_PORT", "8444")
# Куда ведёт кнопка «Открыть Discord» в окне привязки Nexus (сервер или канал бота).
NEXUS_LINK_OPEN_URL = _env("NEXUS_LINK_OPEN_URL", "https://discord.com/app")
# Сертификат и ключ (те же файлы, что у панели 3x-ui). Без них переходник
# слушает только 127.0.0.1 - для варианта за nginx с https.
NEXUS_LINK_CERT = _env("NEXUS_LINK_CERT", "")
NEXUS_LINK_KEY = _env("NEXUS_LINK_KEY", "")
# Где скачать Nexus - кнопка на странице переходника (необязательно).
NEXUS_DOWNLOAD_URL = _env("NEXUS_DOWNLOAD_URL", "")
# Лог с автоматической ротацией: bot.log до LOG_MAX_MB, LOG_BACKUPS старых копий.
LOG_FILE = _env("LOG_FILE", "bot.log")
LOG_MAX_MB = _env_int("LOG_MAX_MB", "5")
LOG_BACKUPS = _env_int("LOG_BACKUPS", "3")


def _plural_days(n: int) -> str:
    """Возвращает 'день'/'дня'/'дней' в правильной форме для числа n."""
    n_abs = abs(n) % 100
    last = n_abs % 10
    if 11 <= n_abs <= 14:
        return "дней"
    if last == 1:
        return "день"
    if 2 <= last <= 4:
        return "дня"
    return "дней"


db.init_db()

xui = None  # основной сервер: XUIApi (по токену) или XUIClient (браузер)


@dataclass
class Panel:
    """Сервер 3x-ui: название, адрес подписок и адрес для проверки из РФ."""
    name: str
    sub_base: str
    check_target: str = ""
    check_explicit: bool = False   # адрес проверки задан в .env (иначе - порт VPN из панели)
    api: XUIApi | None = None
    env: dict = field(default_factory=dict)
    retired: bool = False   # выводится: новых клиентов не получает, но удаление идёт и на нём

    @property
    def client(self):
        return self.api


def _host_port(url: str) -> str:
    """host:port для проверки из РФ по адресу подписки (порт по схеме, если не указан)."""
    m = re.match(r"^(https?)://([^/:]+)(?::(\d+))?", url or "")
    if not m:
        return ""
    port = m.group(3) or ("443" if m.group(1) == "https" else "80")
    return f"{m.group(2)}:{port}"


primary = Panel(
    name=XUI_NAME, sub_base=XUI_SUB_BASE,
    check_target=_env("XUI_CHECK_TARGET", "") or _host_port(XUI_SUB_BASE),
    check_explicit=bool(_env("XUI_CHECK_TARGET", "")),
)

# Дополнительные серверы: XUI2_*, XUI3_*, ... (только через API-токен).
extra_panels: list[Panel] = []
# Адреса подписок серверов, которые больше не используются (через запятую). Их
# ссылки сверка удалит из подписок людей - иначе после удаления сервера из .env
# у всех остался бы мёртвый сервер (бот считал бы ссылку добавленной вручную).
OLD_SUB_BASES = [x.rstrip("/") for x in re.split(r"[\s,;]+", _env("XUI_OLD_SUB_BASES")) if x.startswith("http")]

for _n in range(2, 21):
    _base = _env(f"XUI{_n}_BASE_URL")
    if not _base:
        continue
    _sub = _env(f"XUI{_n}_SUB_BASE").rstrip("/")
    extra_panels.append(Panel(
        name=_env(f"XUI{_n}_NAME", f"Сервер {_n}"),
        sub_base=_sub,
        check_target=_env(f"XUI{_n}_CHECK_TARGET") or _host_port(_sub),
        check_explicit=bool(_env(f"XUI{_n}_CHECK_TARGET")),
        retired=_env_bool(f"XUI{_n}_RETIRED", "false"),
        env={
            "base_url": _base,
            "token": os.environ.get(f"XUI{_n}_API_TOKEN", "").strip(),
            "web_base_path": _env(f"XUI{_n}_WEB_BASE_PATH"),
            "verify_ssl": _env_bool(f"XUI{_n}_VERIFY_SSL", "true"),
            "inbound_ids": _env(f"XUI{_n}_INBOUND_IDS", "all"),
            "sub_base_ok": bool(_sub),
        },
    ))


def api_mode() -> bool:
    return isinstance(xui, XUIApi)


def active_extras() -> list:
    """Подключённые дополнительные серверы (нужен API на основном)."""
    return [p for p in extra_panels if p.api is not None] if api_mode() else []


def configured_extras() -> list:
    """Доп. серверы из настроек, подключены они сейчас или нет. Удаление и
    сверка идут по этому списку: сервер, недоступный в момент запуска бота,
    не должен выпадать из учёта."""
    return [p for p in extra_panels if p.env.get("token") and p.env.get("sub_base_ok")
            and _norm_url(p.env.get("base_url")) != _norm_url(XUI_BASE_URL)]


def serving_extras() -> list:
    """Доп. серверы, на которых создаются клиенты и которые попадают в подписки
    (выводимые - XUIn_RETIRED=true - только для удаления)."""
    return [p for p in configured_extras() if not p.retired]


def per_server_mode() -> bool:
    """Ссылка на каждый сервер, в каждой все страны (нужен API-токен)."""
    return SUB_PER_SERVER and api_mode()


def links_signature() -> str:
    """Какой набор ссылок выдан человеку: сменился - бот один раз пришлёт новые."""
    return (NEXUS_LINK_BASE if bot_mode() else "") + ("|per-server" if per_server_mode() else "")


def bot_mode() -> bool:
    """Подписку выдаёт бот (нужны BOT_SUBSCRIPTION=true, NEXUS_LINK_BASE и API-токен)."""
    return BOT_SUBSCRIPTION and bool(NEXUS_LINK_BASE) and api_mode()


def _norm_url(url) -> str:
    return (url or "").strip().rstrip("/").lower()


def duplicate_extras() -> list:
    """Доп. серверы с тем же адресом панели, что у основного - их бот не использует."""
    return [p.name for p in extra_panels if p.env.get("token")
            and _norm_url(p.env.get("base_url")) == _norm_url(XUI_BASE_URL)]


link_server: LinkServer | None = None
device_linker: DeviceLinker | None = None


class VPNBot(discord.Client):
    async def setup_hook(self):
        await _setup()

    async def close(self):
        await admin_log.drain()
        if link_server is not None:
            await link_server.stop()
        if xui is not None:
            await xui.close()
        await super().close()


intents = discord.Intents.default()
intents.members = True  # обязателен для on_member_update (реакция на роли от Boosty)
client = VPNBot(intents=intents)
tree = app_commands.CommandTree(client)


# ---------- вспомогательное ----------

def sub_link(sub_id: str) -> str:
    base = f"{XUI_SUB_BASE}/{sub_id}"
    if HAPP_PROVIDER_ID:
        # Happ: TCP-пинг (без отключения туннеля) + привязка к happ-proxy.com.
        base += f"#?providerid={HAPP_PROVIDER_ID}&ping-type=tcp"
    return base


def plain_sub_url(sub_id: str) -> str:
    """Ссылка подписки без параметров Happ - для Nexus."""
    return f"{XUI_SUB_BASE}/{sub_id}"


def link_id(sub: dict) -> str:
    """То, что стоит в конце ссылки: токен бота или subId основного сервера."""
    return db.get_token(sub["discord_id"]) if (bot_mode() or per_server_mode()) else sub["sub_id"]


def all_links(sub: dict) -> list:
    """[(название, ссылка)] - все ссылки человека, первая - основная."""
    token = db.get_token(sub["discord_id"])
    out = []
    if bot_mode():
        out.append((SUB_TITLE, f"{NEXUS_LINK_BASE}/sub/{token}"))
    if per_server_mode():
        out += [(p.name, f"{p.sub_base}/{token}") for p in [primary] + serving_extras()]
    if not out:
        out.append((primary.name, plain_sub_url(sub["sub_id"])))
    return out


def plain_user_url(sub: dict) -> str:
    return all_links(sub)[0][1]


def extra_links_text(link: str) -> str:
    """Запасные ссылки к сообщению с основной ссылкой (режим SUB_PER_SERVER)."""
    if not per_server_mode() or not link:
        return ""
    token = link.split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    sub = db.get_subscription_by_token(token)
    if sub is None:
        return ""
    rest = all_links(sub)[1:]
    if not rest:
        return ""
    return ("\n\n**Запасные ссылки** - в каждой все серверы. Если основная перестала обновляться, "
            "добавьте в приложение любую из них:\n" + "\n".join(f"• {name}: {url}" for name, url in rest))


def user_link(sub: dict) -> str:
    """Ссылка подписки для человека (с параметрами Happ, если заданы)."""
    base = plain_user_url(sub)
    if HAPP_PROVIDER_ID:
        base += f"#?providerid={HAPP_PROVIDER_ID}&ping-type=tcp"
    return base


def _sub_id_from_link(link: str) -> str:
    return link.split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def nexus_button(sub_id: str) -> discord.ui.Button | None:
    """Кнопка-ссылка «Добавить в Nexus» (через https-переходник)."""
    if not NEXUS_LINK_BASE or not sub_id or link_server is None:
        return None
    return discord.ui.Button(style=discord.ButtonStyle.link, label="Добавить в Nexus", emoji="⚡",
                             url=f"{NEXUS_LINK_BASE}/add/{sub_id}")


def nexus_view(link: str | None) -> discord.ui.View | None:
    button = nexus_button(_sub_id_from_link(link)) if link else None
    if button is None:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(button)
    return view


def make_qr_file(link: str, filename: str = "subscription_qr.png") -> discord.File:
    """Генерирует QR-код ссылки подписки как discord.File."""
    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(link)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return discord.File(buf, filename=filename)


PAID_KINDS = {"boosty", "gift"}
WATCHED_KINDS = PAID_KINDS | {"trial"}
_ROLE_RULES = (
    ("admin", ADMIN_ROLE_IDS, {ADMIN_ROLE_NAME}),
    ("boosty", VPN_ROLE_IDS, {VPN_ROLE_NAME}),
    ("gift", VPN_GIFT_ROLE_IDS, VPN_GIFT_ROLES),
    ("trial", TRIAL_ROLE_IDS, {TRIAL_ROLE_NAME}),
)


def role_kinds(role) -> set:
    """Что означает роль для бота: 'admin', 'boosty', 'gift', 'trial'.
    Если для вида роли задан ID, сверяется ID, иначе название."""
    out = set()
    for kind, ids, names in _ROLE_RULES:
        if (getattr(role, "id", None) in ids) if ids else (role.name in names):
            out.add(kind)
    return out


def home_guild_id() -> int | None:
    """ID сервера, на котором действуют роли. None - определить нельзя
    (GUILD_ID не задан, а бот состоит в нескольких серверах): в этом случае
    роли не признаются нигде."""
    if GUILD_ID:
        return GUILD_ID
    guilds = client.guilds
    return guilds[0].id if len(guilds) == 1 else None


def home_guild():
    gid = home_guild_id()
    for g in client.guilds:
        if g.id == gid:
            return g
    return None


def _is_home(guild) -> bool:
    gid = home_guild_id()
    return guild is not None and gid is not None and getattr(guild, "id", None) == gid


def _guild_ready() -> bool:
    g = home_guild()
    return g is not None and not getattr(g, "unavailable", False)


def access(member) -> set:
    """Виды ролей участника. Роли чужих серверов не считаются."""
    guild = getattr(member, "guild", None)
    if guild is not None and not _is_home(guild):
        return set()
    out = set()
    for r in getattr(member, "roles", []):
        out |= role_kinds(r)
    return out


def role_title(member, kind: str) -> str:
    """Название роли участника данного вида - для текста сообщений."""
    for r in getattr(member, "roles", []):
        if kind in role_kinds(r):
            return r.name
    return VPN_ROLE_NAME


def is_admin(interaction: discord.Interaction) -> bool:
    if not _is_home(interaction.guild):
        return False
    return "admin" in access(interaction.user)


def can_view_status(interaction: discord.Interaction) -> bool:
    if not _is_home(interaction.guild):
        return False
    return bool(access(interaction.user) & (WATCHED_KINDS | {"admin"}))


def find_member(user_id: int):
    """Участник своего сервера (нужно, когда команда пришла из ЛС)."""
    g = home_guild()
    return g.get_member(user_id) if g is not None else None


EXTRA_LINKS_MARK = "**Запасные ссылки**"


def _split_extra(text: str, link: str | None):
    """(основной текст, запасные ссылки отдельным сообщением или "").
    Блок запасных ссылок добавляется один раз, даже если он уже есть в тексте;
    если вместе не влезают в лимит Discord (2000), запасные уходят отдельно."""
    extra = ""
    if EXTRA_LINKS_MARK in text:
        text, sep, rest = text.partition("\n\n" + EXTRA_LINKS_MARK)
        extra = (EXTRA_LINKS_MARK + rest) if sep else ""
    elif link:
        extra = extra_links_text(link).lstrip("\n")
    if extra and len(text) + len(extra) + 2 <= 1900:
        return text + "\n\n" + extra, ""
    return text, extra


async def send_dm(user, text: str, link: str | None = None):
    """Пишет пользователю в ЛС (с QR-кодом, если передана ссылка). Закрытые
    ЛС не считаются ошибкой."""
    text, extra = _split_extra(text, link)
    try:
        if link:
            view = nexus_view(link)
            if view is not None:
                await user.send(text, file=make_qr_file(link), view=view)
            else:
                await user.send(text, file=make_qr_file(link))
        else:
            await user.send(text)
        for i in range(0, len(extra), 1900):
            await user.send(extra[i:i + 1900])
        return True
    except (discord.Forbidden, discord.HTTPException):
        log.info("Не удалось написать в ЛС пользователю %s", getattr(user, "id", user))
        return False


admin_log = AdminLog(ADMIN_LOG_WEBHOOK_URL, mode=ADMIN_LOG_MODE, dm_ids=ADMIN_DM_IDS)
admin_log.client = client


async def notify_admin(text: str, key: str | None = None, cooldown: int = 6 * 3600, *,
                       title: str | None = None, level: str | None = None, fields=None, who=None):
    """Карточка администраторам: в личку и/или в канал (ADMIN_LOG_MODE), см. admin_log.py.
    Одинаковые оповещения (по key) - не чаще, чем раз в cooldown секунд;
    однотипные за несколько секунд склеиваются в одну карточку.
    level: error / warn / ok / info / support (иначе - по эмодзи в начале текста).
    who: Discord ID участников, которых касается сообщение."""
    if admin_log.post(text, key=key, cooldown=cooldown, title=title, level=level, fields=fields, who=who):
        log.warning("ADMIN: %s%s", f"{title}: " if title else "", text)


_member_locks: dict = {}


def _member_lock(discord_id: str) -> asyncio.Lock:
    """Одна операция над подпиской конкретного человека за раз (событие роли,
    сверка и /myvpn не должны одновременно создавать/удалять одного клиента)."""
    lock = _member_locks.get(discord_id)
    if lock is None:
        lock = _member_locks[discord_id] = asyncio.Lock()
    return lock


# ---------- выдача / удаление ----------

def _email(discord_id: str) -> str:
    return f"discord_{discord_id}"


def _need_panel():
    """Основная панель подключается в фоне; пока её нет, операции откладываются."""
    if xui is None:
        raise XUIError("основная панель 3x-ui сейчас недоступна, бот повторит попытку")


def _all_apis() -> list:
    return ([xui] if xui is not None else []) + [p.api for p in active_extras()]


async def _link_extras(email: str, sub_id: str, extra_subs: dict, preserve: list | None = None):
    """Прописывает подписки доп. серверов как внешние у основного клиента."""
    if not api_mode() or not (extra_subs or preserve):
        return
    await xui.set_external_subscriptions(
        email, sub_id, extra_subs, [p.sub_base for p in configured_extras()] + OLD_SUB_BASES, preserve=preserve,
    )


async def _create_on_extras(email: str, expiry_time: int, comment: str, sub_id: str | None = None):
    """Создаёт клиента на всех доп. серверах. Возвращает ({название: url подписки},
    [серверы, где не получилось]). Ошибка на одном сервере не мешает выдаче:
    сверка досоздаст клиента позже (см. ensure_extras)."""
    subs, failed = {}, []
    for panel in serving_extras():
        if panel.api is None:
            failed.append(panel.name)
            continue
        try:
            created = await panel.api.add_client(
                0, email, 0, ip_limit=DEVICE_LIMIT, expiry_time=expiry_time, comment=comment, sub_id=sub_id,
            )
            subs[panel.name] = f"{panel.sub_base}/{created['subId']}"
        except XUIError as e:
            failed.append(panel.name)
            await notify_admin(f"Причина: {e}", key=f"extra:{panel.name}:{email}", level="warn",
                               title=f"Клиент не создан на сервере «{panel.name}»", who=[email[8:]])
    return subs, failed


async def _create_sub(discord_id: str, kind: str, *, member=None, source: str = "") -> str:
    """Создаёт клиента на всех серверах и запись в БД. Возвращает ссылку подписки."""
    _need_panel()
    email = _email(discord_id)
    comment = f"discord: {member}" if member is not None else ""
    failed = []
    if api_mode():
        expiry_time = -TRIAL_DAYS * 86_400_000 if kind == "trial" else 0
        fixed = db.get_token(discord_id) if per_server_mode() else None
        created = await xui.add_client(0, email, 0, ip_limit=DEVICE_LIMIT,
                                       expiry_time=expiry_time, comment=comment, sub_id=fixed)
        extra_subs, failed = await _create_on_extras(email, expiry_time, comment, sub_id=fixed)
        if not (bot_mode() or per_server_mode()):   # подписку собирает бот / зеркала - внешние подписки не нужны
            try:
                await _link_extras(email, created["subId"], extra_subs)
            except XUIError as e:
                failed.append("внешние ссылки")
                await notify_admin(f"Причина: {e}", key=f"links:{email}", level="warn",
                                   title="Доп. серверы не добавлены в подписку", who=[email[8:]])
    else:
        days = TRIAL_DAYS if kind == "trial" else 0
        created = await xui.add_client(XUI_INBOUND_ID, email, days, ip_limit=DEVICE_LIMIT)
        await _verify_browser_client(email, kind)
    db.create_subscription(
        discord_id, email, created["uuid"], created["subId"],
        XUI_INBOUND_ID, created["expiryMs"], kind=kind, source=source or kind,
    )
    # Проверенной подписка считается, только если всё создалось на всех серверах.
    if failed:
        _checked.pop(discord_id, None)
    else:
        _checked[discord_id] = time.time()
    log.info("Выдана подписка %s пользователю %s", kind, discord_id)
    if per_server_mode():
        try:
            await sync_mirrors(db.get_subscription(discord_id))
        except XUIError as e:
            _checked.pop(discord_id, None)   # сверка допропишет конфиги
            log.warning("Конфиги других серверов для %s не прописаны: %s", email, e)
    if bot_mode() or per_server_mode():
        db.mark_link_sent(discord_id, base=links_signature())   # ссылки человек получит в этом же сообщении
        sub_cache_forget(discord_id)
        return user_link(db.get_subscription(discord_id))
    return sub_link(created["subId"])


async def _verify_browser_client(email: str, kind: str):
    """Режим браузера заполняет форму «на ощупь»: если срок или лимит устройств
    не применились, клиент всё равно создаётся. Сверяем результат и сообщаем
    админам о расхождении."""
    try:
        found = await xui.find_client(email)
    except XUIError:
        return
    if not isinstance(found, dict):
        return
    problems = []
    if kind == "trial" and not found.get("expiryTime"):
        problems.append("срок не установлен")
    if DEVICE_LIMIT and "limitIp" in found and int(found.get("limitIp") or 0) != DEVICE_LIMIT:
        problems.append(f"лимит устройств {found.get('limitIp')} вместо {DEVICE_LIMIT}")
    if problems:
        await notify_admin(", ".join(problems).capitalize() + ". Проверьте клиента в панели.",
                           key=f"browser:{email}", level="warn", title="Клиент создан с отклонениями",
                           who=[email[8:]])


def _sub_source(sub: dict) -> str:
    if sub.get("source"):
        return sub["source"]
    return "trial" if sub.get("kind") == "trial" else "unknown"


async def _delete_sub(sub: dict, reason: str = ""):
    """Удаляет клиента со ВСЕХ серверов из настроек. Недоступный сервер не
    мешает удалению на остальных, но запись в БД остаётся, пока клиент не
    удалён везде, - удаление повторится при следующей сверке.
    reason - причина для статистики (пусто - не считается окончанием,
    например при замене trial на платную)."""
    _need_panel()
    errors = []
    if api_mode():
        for panel in configured_extras():
            if panel.api is None:
                errors.append(f"«{panel.name}» не подключён")
                continue
            try:
                await panel.api.delete_client(0, "", email=sub["email"])
            except XUIError as e:
                errors.append(str(e))
    try:
        await xui.delete_client(sub["inbound_id"], sub["client_uuid"], email=sub["email"])
    except XUIError as e:
        errors.append(str(e))
    if errors:
        raise XUIError("удаление не завершено: " + "; ".join(errors))
    sub_cache_forget(sub["discord_id"], sub["email"])
    db.delete_subscription(sub["discord_id"])
    if reason:
        db.log_event(sub["discord_id"], "end", source=_sub_source(sub), detail=reason)
    _checked.pop(sub["discord_id"], None)
    log.info("Удалена подписка %s пользователя %s (%s)", sub.get("kind"), sub["discord_id"], reason or "замена")


async def _lookup(api, email: str):
    """Клиент на панели: объект, None (точно нет) или XUIError (панель не ответила)."""
    if isinstance(api, XUIApi):
        return await api.find_client(email)
    traffic = await api.get_client_traffic(email)   # режим браузера: None и при ошибке
    if traffic:
        return traffic
    return await api.find_client(email)


async def _panel_expiry_state(sub: dict):
    """Срок пробной подписки по панелям:
    ('started', ms)      - срок идёт, ms - самый ранний конец;
    ('not_started', None) - клиент есть, ещё не подключался;
    ('absent', None)      - все панели ответили: клиента нет или срок не задан;
    ('unknown', None)     - хотя бы одна панель не ответила и срок не известен.
    По 'unknown' ничего удалять и перевыпускать нельзя."""
    started, seen_negative, errors = [], False, False
    if xui is None:
        errors = True
    if api_mode() and any(p.api is None for p in configured_extras()):
        errors = True
    for client_api in _all_apis():
        try:
            found = await _lookup(client_api, sub["email"])
        except XUIError:
            errors = True
            continue
        exp = found.get("expiryTime") if isinstance(found, dict) else None
        if isinstance(exp, (int, float)):
            if exp > 0:
                started.append(int(exp))
            elif exp < 0:
                seen_negative = True
    if started:
        return "started", min(started)
    if seen_negative:
        return "not_started", None
    if errors:
        return "unknown", None
    return "absent", None


# Когда подписку последний раз сверяли с панелями (discord_id -> время).
_checked: dict = {}
CHECK_TTL = 6 * 3600


async def ensure_extras(sub: dict):
    """Доп. серверы для существующей подписки: создаёт клиента, если его там
    нет, и прописывает внешнюю подписку. Клиент, который есть на доп. сервере,
    но не привязан к подписке основного, считается устаревшим (например,
    остался от неудачного перевыпуска) и пересоздаётся с новыми ключами."""
    panels = serving_extras() if api_mode() else []
    if not panels:
        return
    email = sub["email"]
    expiry_time = 0
    if sub["kind"] == "trial":
        state, ms = await _panel_expiry_state(sub)
        if state == "unknown":
            raise XUIError("срок пробной подписки пока не известен (панель не отвечает)")
        expiry_time = ms if state == "started" else -TRIAL_DAYS * 86_400_000
    linked = {str(link.get("value") or "") for link in await xui.get_external_links(email, sub["sub_id"])}
    wanted, missing = {}, []
    for panel in panels:
        if panel.api is None:
            missing.append(panel.name)
            continue
        found = await panel.api.find_client(email)
        url = f"{panel.sub_base}/{found.get('subId')}" if found else None
        if url is None or url not in linked:
            created = await panel.api.add_client(0, email, 0, ip_limit=DEVICE_LIMIT,
                                                 expiry_time=expiry_time)
            url = f"{panel.sub_base}/{created['subId']}"
            log.info("Клиент %s на сервере «%s» создан заново при сверке", email, panel.name)
        wanted[panel.name] = url
    stale = any(url.startswith(old + "/") for url in linked for old in OLD_SUB_BASES)
    if set(wanted.values()) - linked or stale:
        await _link_extras(email, sub["sub_id"], wanted)
    if missing:
        raise ExtrasOffline("не подключены серверы: " + ", ".join(missing))


class ExtrasOffline(XUIError):
    """Часть доп. серверов не подключена - проверка отложена до подключения."""


async def _expiry_for_new_client(sub: dict) -> int:
    """Срок для клиента, которого досоздаём на сервере: платный - бессрочно,
    пробный - тот же, что на остальных серверах (не новый полный срок)."""
    if sub["kind"] != "trial":
        return 0
    state, ms = await _panel_expiry_state(sub)
    if state == "started":
        return ms
    if state == "not_started":
        return -TRIAL_DAYS * 86_400_000
    if state == "absent" and sub.get("expiry_ms", 0) > 0:
        return sub["expiry_ms"]
    if state == "absent":
        return -TRIAL_DAYS * 86_400_000
    raise XUIError("срок пробной подписки пока не известен (панель не отвечает)")


async def ensure_all_servers(sub: dict):
    """Режим подписки от бота: клиент человека должен быть на каждом сервере
    (основной - такой же, как остальные). Чего нет - создаётся."""
    did, email = sub["discord_id"], sub["email"]
    expiry_time, missing, created_any = None, [], False
    want = db.get_token(did) if per_server_mode() else None   # одинаковый subId = постоянные ссылки
    for panel in [primary] + serving_extras():
        api = xui if panel is primary else panel.api
        if api is None:
            missing.append(panel.name)
            continue
        found = await _lookup(api, email)
        if found is None or (want and isinstance(found, dict) and found.get("subId") != want):
            if expiry_time is None:
                expiry_time = await _expiry_for_new_client(sub)
            why = "нет на сервере" if found is None else "переход на постоянные ссылки"
            found = await api.add_client(0, email, 0, ip_limit=DEVICE_LIMIT, expiry_time=expiry_time,
                                         sub_id=want)
            created_any = True
            log.info("Клиент %s создан на сервере «%s» при сверке (%s)", email, panel.name, why)
        if panel is primary and isinstance(found, dict):
            sid, uid = found.get("subId"), found.get("uuid") or found.get("id")
            if sid and sid != sub["sub_id"]:
                db.update_client_ids(did, str(uid or sub["client_uuid"]), sid)
    if created_any:
        sub_cache_forget(did)
    if missing:
        raise ExtrasOffline("не подключены серверы: " + ", ".join(missing))


# ---------- подписка от бота ----------

async def _sub_sources(sub: dict) -> list:
    """[(название сервера, адрес подписки человека на нём или None, проверять сертификат)]"""
    out = []
    for panel in [primary] + serving_extras():
        api = xui if panel is primary else panel.api
        verify = XUI_VERIFY_SSL if panel is primary else panel.env.get("verify_ssl", True)
        url = None
        if api is not None and per_server_mode():
            # Подписка сервера отдаёт и конфиги остальных - берём только его собственные.
            url = (lambda a=api: a.client_links(sub["email"]))
        elif api is not None:
            try:
                found = await _lookup(api, sub["email"])
                if isinstance(found, dict) and found.get("subId"):
                    url = f"{panel.sub_base}/{found['subId']}"
            except XUIError as e:
                log.warning("Подписка: сервер «%s» не ответил: %s", panel.name, e)
        out.append((panel.name, url, verify))
    return out


sub_aggregator = SubAggregator(_sub_sources, title=SUB_TITLE, rename_configs=SUB_RENAME_CONFIGS,
                               update_hours=SUB_UPDATE_HOURS)


async def serve_subscription(token: str):
    """Для переходника: (тело, заголовки), None - нет такой подписки, "unavailable" - сервера молчат."""
    sub = db.get_subscription_by_token(token)
    if sub is None or xui is None:
        return None if sub is None else "unavailable"
    result = await sub_aggregator.build(token, sub)
    return result if result is not None else "unavailable"


def sub_cache_forget(discord_id: str, email: str = None):
    token = db.get_token(discord_id, create=False)
    sub_aggregator.forget(token=token, email=email)


_mirrors_ok: set = set()   # у кого конфиги всех серверов прописаны во все панели


async def sync_mirrors(sub: dict):
    """Режим SUB_PER_SERVER: в каждую панель прописывает клиенту готовые конфиги
    остальных серверов, чтобы ссылка любого сервера отдавала все страны.
    Если какой-то сервер не ответил - ничего не трогаем (иначе его страна
    пропала бы из ссылок остальных)."""
    did, email = sub["discord_id"], sub["email"]
    token = db.get_token(did)
    panels = [(primary, xui)] + [(p, p.api) for p in serving_extras()]
    offline = [p.name for p, api in panels if api is None]
    if offline:
        raise ExtrasOffline("не подключены серверы: " + ", ".join(offline))
    own = {}
    for p, api in panels:
        own[p.name] = await api.client_links(email)
    drop = [p.sub_base for p, _ in panels] + OLD_SUB_BASES
    changed = False
    for p, api in panels:
        configs = []
        for q, _ in panels:
            if q is p:
                continue
            links = own[q.name]
            for i, uri in enumerate(links, 1):
                name = q.name if len(links) == 1 else f"{q.name} {i}"
                configs.append((name, sub_rename(uri, name)))
        changed |= await api.set_mirror_configs(email, token, configs, drop_prefixes=drop)
    _mirrors_ok.add(did)
    if changed:
        log.info("Конфиги всех серверов прописаны в подписки %s", email)


async def send_new_links(limit: int = 20) -> int:
    """Переход на новые ссылки (от бота или на каждый сервер): один раз присылает
    их тем, кто ещё не получал (старая ссылка работает, пока жив её сервер)."""
    if not (bot_mode() or per_server_mode()):
        return 0
    sent, sig = 0, links_signature()
    for sub in db.list_unsent_links(sig)[:limit]:
        if sub.get("revoke_at"):
            continue
        if per_server_mode() and sub["discord_id"] not in _mirrors_ok:
            continue   # сначала клиенты на всех серверах и конфиги, потом сообщение
        member = find_member(int(sub["discord_id"]))
        if member is None:
            continue
        link = user_link(sub)
        if per_server_mode():
            text = ("🔄 **Ссылки на NEXUS VPN**\n"
                    "Теперь у вашей подписки несколько ссылок, и в каждой - все серверы. Если какую-то "
                    "заблокируют, остальные продолжат работать. Добавьте в приложение основную:\n" + link)
        elif sub.get("had_link"):
            text = ("🔄 **Адрес подписки NEXUS VPN изменился**\n"
                    "Прошлая ссылка больше не работает. Удалите её в приложении и добавьте эту:\n" + link)
        else:
            text = ("🔄 **Новая ссылка на NEXUS VPN**\n"
                    "Теперь все серверы - в одной подписке, и эта ссылка больше не изменится, "
                    "даже когда мы добавим новые страны.\n"
                    "Удалите старую подписку в приложении и добавьте эту:\n" + link)
        ok = await send_dm(member, text, link)
        db.mark_link_sent(sub["discord_id"], base=sig)
        sent += 1 if ok else 0
        await asyncio.sleep(1)
    if sent:
        await notify_admin(f"Новые ссылки отправлены {sent} подписчикам.", title="Переход на новые ссылки")
    return sent


# Проверка, та ли панель указана основной (XUI_BASE_URL). None - ещё не
# проверяли, True - похоже, не та: бот ничего не восстанавливает и не меняет
# в базе, иначе всем подписчикам ушли бы новые ссылки.
_primary_suspect = None
_restore_log: deque = deque()


async def check_primary_panel() -> bool:
    """Сравнивает случайные подписки из базы с основной панелью: у настоящей
    основной панели клиенты есть и subId совпадают. True - всё в порядке."""
    global _primary_suspect
    if bot_mode() or per_server_mode():
        _primary_suspect = False   # ссылки не зависят от основной панели
        return True
    subs = db.list_subscriptions()
    if xui is None or not api_mode() or len(subs) < 3:
        _primary_suspect = False if xui is not None else _primary_suspect
        return xui is not None
    sample = random.sample(subs, min(10, len(subs)))
    match = 0
    for s in sample:
        found = await _lookup(xui, s["email"])     # XUIError - решим в следующий раз
        if isinstance(found, dict) and found.get("subId") == s["sub_id"]:
            match += 1
    ok = match * 2 >= len(sample)
    if not ok and _primary_suspect is not True:
        await notify_admin(
            f"На панели «{primary.name}» нет большинства подписок из базы бота - похоже, в XUI_BASE_URL "
            f"указана не та панель. Пока это так, бот не восстанавливает «пропавших» клиентов и не "
            f"меняет ссылки. Укажите в блоке XUI_… панель, где созданы подписки, и перезапустите бота.",
            title="Основная панель не та", level="error",
            fields=[("Совпало подписок", f"{match} из {len(sample)}"),
                    ("Адрес", _norm_url(XUI_BASE_URL).split("//")[-1].split("/")[0], True)])
    elif ok and _primary_suspect:
        await notify_admin("Подписки из базы найдены на основной панели, сверка работает как обычно.",
                           title="Основная панель в порядке", level="ok")
    _primary_suspect = not ok
    return ok


def _restore_allowed() -> bool:
    """Не больше max(2, 20% подписок) восстановлений за час."""
    now = time.time()
    while _restore_log and now - _restore_log[0] > 3600:
        _restore_log.popleft()
    limit = max(2, math.ceil(sum(db.count_subscriptions().values()) * 0.2))
    return len(_restore_log) < limit


async def ensure_consistent(member, sub: dict, *, force: bool = False) -> bool:
    """Сверяет запись в БД с панелями (не чаще раза в CHECK_TTL на человека).
    Клиент платной подписки пропал с основного сервера - создаётся заново и
    человеку уходит новая ссылка. Возвращает True, если клиента восстановили."""
    did = sub["discord_id"]
    if xui is None or (not force and time.time() - _checked.get(did, 0) < CHECK_TTL):
        return False
    if bot_mode() or per_server_mode():
        # Ссылки у человека от серверов не зависят (токен бота / одинаковый subId):
        # недостающих клиентов просто создаём, без новых ссылок и сообщений.
        await ensure_all_servers(sub)
        if per_server_mode():
            await sync_mirrors(db.get_subscription(did) or sub)
        _checked[did] = time.time()
        return False
    if _primary_suspect is not False and api_mode():
        return False   # основная панель не проверена или похожа на чужую
    found = await _lookup(xui, sub["email"])
    if found is None:
        if sub["kind"] != "paid":
            # Пробную не пересоздаём (это был бы новый срок): её уберёт check_expired.
            await notify_admin("Пробного клиента нет в панели, а в базе бота он есть.", level="warn",
                               title="Расхождение с панелью", key=f"drift:{did}", cooldown=24 * 3600,
                               who=[did])
            _checked[did] = time.time()
            return False
        if not _restore_allowed():
            await notify_admin(
                "За час пропало слишком много клиентов, остальных бот не пересоздаёт - проверьте основную "
                "панель. Восстановление продолжится через час или после `/sync confirm:True`.",
                title="Восстановление приостановлено", level="error", key="restore_hold", cooldown=3600)
            return False
        _restore_log.append(time.time())
        link = await _create_sub(did, "paid", member=member, source=_sub_source(sub))
        await notify_admin("Клиент пропал из панели и создан заново, человеку отправлена новая ссылка.",
                           level="ok", title="Подписка восстановлена", who=[did])
        if member is not None:
            await send_dm(member, "Ваша VPN-подписка была восстановлена после сбоя. Старая ссылка больше не "
                                  f"работает, добавьте новую:\n{link}", link)
        return True
    panel_sub = found.get("subId") if isinstance(found, dict) else None
    if panel_sub and panel_sub != sub["sub_id"]:
        # В панели другой subId (например, базу бота восстановили из бэкапа).
        db.update_client_ids(did, str(found.get("uuid") or found.get("id") or sub["client_uuid"]), panel_sub)
        sub = db.get_subscription(did) or sub
        log.info("subId пользователя %s обновлён по данным панели", did)
    await ensure_extras(sub)
    _checked[did] = time.time()
    return False


async def _ensure_quiet(member, sub: dict, actions: list):
    try:
        if await ensure_consistent(member, sub):
            actions.append("restored")
    except ExtrasOffline:
        # Об отключённом сервере сообщает watchdog - одной карточкой, а не по каждому человеку.
        pass
    except XUIError as e:
        await notify_admin(f"{e}", key=f"ensure:{sub['discord_id']}", level="warn",
                           title="Сверка с панелью", who=[sub["discord_id"]])


async def reissue_link(discord_id: str):
    """Новая ссылка и новые ключи: старые конфиги перестают работать. Тип
    подписки и уже идущий срок сохраняются. Возвращает (ссылка, [серверы, где
    ключи заменятся позже])."""
    sub = db.get_subscription(discord_id)
    if not sub:
        raise XUIError("подписки нет")
    if not api_mode():
        raise XUIError("перевыпуск доступен только при работе бота через API-токен")
    email = sub["email"]
    expiry_time = 0
    if sub["kind"] == "trial":
        state, ms = await _panel_expiry_state(sub)
        if state == "unknown":
            raise XUIError("панель сейчас не отвечает, попробуйте через несколько минут")
        if state == "started":
            if ms <= int(time.time() * 1000):
                raise XUIError("пробный период уже закончился")
            expiry_time = ms
        else:
            expiry_time = -TRIAL_DAYS * 86_400_000
    # Внешние ссылки, добавленные админом вручную, удаляются вместе со старым
    # клиентом - запоминаем их и возвращаем новому.
    old_links = await xui.get_external_links(email, sub["sub_id"])
    # add_client сам удаляет старого клиента с тем же email и создаёт нового.
    # Между удалением и созданием панель может сбойнуть - повторяем.
    # Ссылки на каждый сервер: новый токен = новый subId на всех серверах.
    fixed = None
    if per_server_mode():
        sub_cache_forget(discord_id)
        fixed = db.rotate_token(discord_id)
    created, last = None, None
    for attempt in range(3):
        try:
            created = await xui.add_client(0, email, 0, ip_limit=DEVICE_LIMIT, expiry_time=expiry_time,
                                           sub_id=fixed)
            break
        except XUIError as e:
            last = e
            await asyncio.sleep(1 + attempt)
    if created is None:
        _checked.pop(discord_id, None)   # ближайшая сверка восстановит клиента
        raise last
    db.update_client_ids(discord_id, created["uuid"], created["subId"])
    extra_subs, failed = await _create_on_extras(email, expiry_time, "", sub_id=fixed)
    if per_server_mode():
        try:
            await sync_mirrors(db.get_subscription(discord_id))
        except XUIError as e:
            log.warning("Перевыпуск %s: конфиги других серверов пропишет сверка: %s", email, e)
            _checked.pop(discord_id, None)
        db.mark_link_sent(discord_id, base=links_signature())
    elif bot_mode():
        sub_cache_forget(discord_id)
        db.rotate_token(discord_id)     # старая ссылка бота перестаёт работать
        db.mark_link_sent(discord_id, base=links_signature())   # новую человек получит в ответе
    else:
        try:
            await _link_extras(email, created["subId"], extra_subs, preserve=old_links)
        except XUIError as e:
            failed.append("внешние ссылки")
            await notify_admin(f"Причина: {e}", level="warn", title="Перевыпуск: доп. серверы не добавлены",
                               who=[email[8:]])
    # Сервер, где ключи не заменились, остаётся непроверенным: сверка пересоздаст
    # там клиента, потому что он не привязан к новой подписке.
    if failed:
        _checked.pop(discord_id, None)
    else:
        _checked[discord_id] = time.time()
    log.info("Перевыпущена ссылка пользователя %s", discord_id)
    if bot_mode() or per_server_mode():
        return user_link(db.get_subscription(discord_id)), failed
    return sub_link(created["subId"]), [f for f in failed if f != "внешние ссылки"]


# ---------- отзыв доступа: отсрочка и ограничение числа удалений ----------

_revoke_log: deque = deque()      # время недавних удалений из-за потери роли
_revoke_hold = False              # лимит превышен: удаления ждут подтверждения админа
_revoke_approved_until = 0.0      # до этого момента лимит снят командой /sync confirm


def _revoke_limit() -> int:
    if REVOKE_LIMIT_PER_HOUR > 0:
        return REVOKE_LIMIT_PER_HOUR
    total = sum(db.count_subscriptions().values()) + len(_revoke_log)
    return max(2, math.ceil(total * 0.2))


def _revoke_allowed() -> bool:
    global _revoke_hold
    now = time.time()
    if now < _revoke_approved_until:
        return True
    if _revoke_hold:
        return False
    while _revoke_log and now - _revoke_log[0] > 3600:
        _revoke_log.popleft()
    if len(_revoke_log) >= _revoke_limit():
        _revoke_hold = True
        return False
    return True


async def _revoke(sub: dict, reason: str, user=None, dm_text: str = "") -> str:
    """Отзыв доступа из-за потери роли или выхода с сервера.
    'scheduled' - удаление отложено на REVOKE_GRACE_MINUTES (роль может вернуться);
    'held'      - за час слишком много удалений, ждём подтверждения админа;
    'deleted'   - клиент удалён."""
    did = sub["discord_id"]
    now = time.time()
    if REVOKE_GRACE_MINUTES > 0 and not sub.get("revoke_at"):
        db.set_revoke(did, now + REVOKE_GRACE_MINUTES * 60, reason)
        log.info("Доступ %s будет отозван через %s мин. (%s)", did, REVOKE_GRACE_MINUTES, reason)
        return "scheduled"
    if (sub.get("revoke_at") or 0) > now:
        return "scheduled"
    if not _revoke_allowed():
        if not sub.get("revoke_at"):
            db.set_revoke(did, now, reason)
        pending = len(db.list_pending_revokes(due_before=now))
        await notify_admin(
            "Удалений больше обычного - остальные ждут вашей проверки.\n"
            "• Роли сняты по ошибке - верните их, удаление отменится само.\n"
            "• Всё верно - выполните `/sync confirm:True`.",
            title="Удаления приостановлены", level="error", key="revoke_hold", cooldown=3600,
            fields=[("Отозвано за час", len(_revoke_log)), ("Лимит", _revoke_limit()), ("Ждут", pending)],
        )
        return "held"
    try:
        await _delete_sub(sub, reason=reason)
    except XUIError:
        # Не удалось удалить везде: запись остаётся с отметкой «пора удалить»,
        # revoke_loop повторит попытку через минуту.
        if not sub.get("revoke_at"):
            db.set_revoke(did, now, reason)
        raise
    _revoke_log.append(now)
    if user is not None and dm_text:
        await send_dm(user, dm_text)
    return "deleted"


async def process_due_revokes() -> Counter:
    """Удаляет тех, у кого истекла отсрочка и роль не вернулась."""
    global _revoke_hold
    stats = Counter()
    if xui is None or not _guild_ready():
        return stats
    for sub in db.list_pending_revokes(due_before=time.time()):
        did = sub["discord_id"]
        member = find_member(int(did))
        try:
            if member is not None:
                for action in await sync_member(member, quiet=True):
                    stats[action] += 1
                continue
            async with _member_lock(did):
                sub = db.get_subscription(did)
                if not sub or not sub.get("revoke_at"):
                    continue
                result = await _revoke(sub, sub.get("revoke_reason") or "left")
                stats["revoked" if result == "deleted" else result] += 1
        except XUIError as e:
            stats["errors"] += 1
            await notify_admin(f"{e}. Бот повторит попытку.", key=f"revoke:{did}", level="warn",
                               title="Доступ пока не отозван", who=[did])
        except Exception as e:
            stats["errors"] += 1
            log.exception("Ошибка отзыва доступа %s", did)
            await notify_admin(f"{e!r}", key=f"revoke:{did}", level="error", title="Ошибка отзыва доступа",
                               who=[did])
    if _revoke_hold and not db.list_pending_revokes(due_before=time.time()):
        _revoke_hold = False   # ждать больше нечего: роли вернули или всё удалено
    return stats


async def sync_member(member, *, trial_just_added: bool = False, quiet: bool = False) -> list:
    """Приводит подписку участника в соответствие с его ролями.

    trial_just_added - роль Trial только что выдали (для пояснений в ЛС);
    quiet            - не слать пояснительные сообщения без изменений
                       (используется периодической сверкой).
    Возвращает список действий: 'granted', 'upgraded', 'trial', 'revoked',
    'scheduled' (удаление отложено), 'held' (ждёт подтверждения), 'restored'.
    Бросает XUIError, если панель не дала выполнить операцию.
    """
    discord_id = str(member.id)
    actions = []
    async with _member_lock(discord_id):
        kinds = access(member)
        has_vpn = bool(kinds & PAID_KINDS)
        has_trial = "trial" in kinds
        sub = db.get_subscription(discord_id)

        # 1. Платная роль - главный приоритет.
        if has_vpn:
            if sub and sub["kind"] == "paid":
                if sub.get("revoke_at"):
                    db.clear_revoke(discord_id)   # роль вернулась до конца отсрочки
                    log.info("Роль вернулась, отзыв доступа %s отменён", discord_id)
                if trial_just_added and not quiet:
                    await send_dm(member, "У вас уже есть платная подписка, пробный период не нужен. "
                                          "Ссылка - в `/myvpn`.")
                await _ensure_quiet(member, sub, actions)
                return actions
            upgraded = sub is not None
            if sub:
                # Был trial: пересоздаём клиента уже бессрочным.
                await _delete_sub(sub)
            boosty = "boosty" in kinds
            source = "boosty" if boosty else "gift"
            link = await _create_sub(discord_id, "paid", member=member, source=source)
            db.log_event(discord_id, "trial_to_paid" if upgraded else "paid_start", source=source)
            actions.append("upgraded" if upgraded else "granted")
            role = role_title(member, "boosty" if boosty else "gift")
            if boosty:
                head = "Оплата на Boosty получена, спасибо! ✅"
            else:
                head = "Вам выдан доступ к NEXUS VPN 🎉"
            if upgraded:
                head += (" Пробный доступ заменён на постоянный.\n"
                         "Старая ссылка больше не работает, добавьте новую:")
            text = (
                f"{head}\n"
                f"VPN активен, пока у вас есть роль «{role}». "
                f"Можно подключить до {DEVICE_LIMIT} устройств.\nСсылка: {link}"
            )
            await send_dm(member, text, link)
            return actions

        # 2. Платной роли нет, а платная подписка осталась - отзываем (с отсрочкой).
        if sub and sub["kind"] == "paid":
            result = await _revoke(
                sub, "role_removed", member,
                "Роль доступа к NEXUS VPN снята, VPN отключён.\n"
                "Если это ошибка или вы продолжаете оплачивать подписку на Boosty, напишите в /support.")
            if result != "deleted":
                actions.append(result)
                return actions
            sub = None
            actions.append("revoked")

        # 3. Пробный период.
        if has_trial:
            if sub:  # trial уже идёт
                if sub.get("revoke_at"):
                    db.clear_revoke(discord_id)
                await _ensure_quiet(member, sub, actions)
                return actions
            if db.has_used_trial(discord_id):
                if trial_just_added and not quiet:
                    await send_dm(member, "Пробный период уже был использован и доступен только один раз. "
                                          "Оформите подписку на Boosty, чтобы получить постоянный доступ.")
                return actions
            age_days = _account_age_days(member)
            if TRIAL_MIN_ACCOUNT_AGE_DAYS > 0 and age_days is not None and age_days < TRIAL_MIN_ACCOUNT_AGE_DAYS:
                if trial_just_added and not quiet:
                    await send_dm(member, f"Пробный период доступен аккаунтам Discord старше "
                                          f"{TRIAL_MIN_ACCOUNT_AGE_DAYS} {_plural_days(TRIAL_MIN_ACCOUNT_AGE_DAYS)}. "
                                          f"Напишите в /support, если это ошибка.")
                    await notify_admin(f"Аккаунту Discord {age_days} дн., нужно не меньше "
                                       f"{TRIAL_MIN_ACCOUNT_AGE_DAYS}.", title="Пробный период не выдан",
                                       key=f"age:{member.id}", cooldown=24 * 3600, who=[member.id])
                return actions
            link = await _create_sub(discord_id, "trial", member=member, source="trial")
            # Помечаем использованным только после успешной выдачи.
            db.mark_trial_used(discord_id)
            db.log_event(discord_id, "trial_start", source="trial")
            actions.append("trial")
            await send_dm(
                member,
                f"Пробный доступ на {TRIAL_DAYS} {_plural_days(TRIAL_DAYS)} активирован!\n"
                f"Срок пойдёт с первого подключения. Устройств: до {DEVICE_LIMIT}.\n"
                f"Ссылка: {link}\n"
                f"Повторно бесплатно получить его будет нельзя - после окончания "
                f"оформите подписку на Boosty.",
                link,
            )
            return actions

        # 4. Ролей нет, а trial-подписка осталась (роль Trial сняли вручную).
        if sub:
            result = await _revoke(sub, "trial_role_removed", member,
                                   "Роль пробного периода снята, доступ к VPN отозван.")
            actions.append("revoked" if result == "deleted" else result)
        return actions


def _account_age_days(member):
    created = getattr(member, "created_at", None)
    if created is None:
        return None
    return (datetime.now(timezone.utc) - created).days


async def _safe_sync(member, **kwargs):
    """sync_member с обработкой ошибок: человеку - понятное сообщение,
    админам - подробности."""
    try:
        return await sync_member(member, **kwargs)
    except XUIError as e:
        await notify_admin(f"{e}", key=f"sync:{member.id}", level="warn",
                           title="VPN не синхронизирован с ролью", who=[member.id])
        if not kwargs.get("quiet"):
            await send_dm(member, "Не получилось обновить ваш VPN-доступ из-за ошибки панели. "
                                  "Бот повторит попытку автоматически, администратор уже уведомлён.")
    except Exception as e:
        log.exception("Ошибка sync_member для %s", member.id)
        await notify_admin(f"{e!r}", key=f"sync:{member.id}", level="error", title="Ошибка обработки ролей",
                           who=[member.id])
    return []


# ---------- команды ----------

HAPP_SITE = "https://www.happ.su/main/ru"
HAPP_APPSTORE = "https://apps.apple.com/app/id6504287215"

_GUIDE_STEPS = (
    "2. Откройте `/myvpn` и нажмите на ссылку подписки, чтобы скопировать её.\n"
    "3. В Happ нажмите **«+»** → **«Вставить из буфера»** (или отсканируйте QR-код).\n"
    "4. Выберите сервер и нажмите кнопку подключения, разрешите создание VPN.\n"
)

GUIDES = {
    "android": ("Android", f"1. Установите **Happ** из Google Play или с сайта: {HAPP_SITE}\n" + _GUIDE_STEPS),
    "ios": ("iPhone / iPad", f"1. Установите **Happ** из App Store: {HAPP_APPSTORE}\n" + _GUIDE_STEPS),
    "windows": ("Windows", f"1. Скачайте **Happ** для Windows с сайта: {HAPP_SITE} и установите.\n" + _GUIDE_STEPS),
    "macos": ("macOS", f"1. Установите **Happ** из App Store: {HAPP_APPSTORE}\n" + _GUIDE_STEPS),
}


def guide_text(key: str) -> str:
    title, body = GUIDES[key]
    return (f"**Подключение на {title}**\n{body}"
            f"\nМожно подключить до {DEVICE_LIMIT} устройств. "
            f"Не получается? Напишите в `/support`.")


class GuideSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="📖 Инструкция по подключению",
            options=[discord.SelectOption(label=title, value=key) for key, (title, _) in GUIDES.items()],
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(guide_text(self.values[0]), ephemeral=True,
                                                suppress_embeds=True)


_reissue_times: dict = {}


class ConfirmReissueView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=120)
        self.owner_id = owner_id

    @discord.ui.button(label="Да, перевыпустить", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Это не ваша подписка.", ephemeral=True)
            return
        now = time.time()
        last = _reissue_times.get(self.owner_id, 0)
        if now - last < REISSUE_COOLDOWN_SEC:
            wait = int((REISSUE_COOLDOWN_SEC - (now - last)) // 60) + 1
            await interaction.response.edit_message(
                content=f"Ссылку недавно перевыпускали. Повторить можно через {wait} мин.", view=None)
            return
        await interaction.response.edit_message(content="Перевыпускаю ссылку…", view=None)
        discord_id = str(self.owner_id)
        try:
            async with _member_lock(discord_id):
                link, failed = await reissue_link(discord_id)
        except XUIError as e:
            await interaction.followup.send(f"Не получилось перевыпустить ссылку: {e}", ephemeral=True)
            return
        _reissue_times[self.owner_id] = now
        text = ("Ссылка перевыпущена ✅ Старая и все добавленные по ней конфиги больше не работают.\n"
                f"Добавьте новую подписку в приложение заново:\n{link}") + extra_links_text(link)
        if db.list_devices(discord_id):
            text += "\n\nВ Nexus, подключённом через /nexus, новая ссылка появится сама."

        if failed:
            text += ("\n\n⚠️ Серверы " + ", ".join(failed) + " сейчас недоступны - они появятся в подписке "
                     "автоматически, когда снова заработают (обновите подписку в приложении позже).")
            await notify_admin("Ключи заменятся автоматически, когда серверы снова будут доступны: "
                               + ", ".join(failed), key=f"reissue:{discord_id}", level="warn",
                               title="Перевыпуск: не все серверы", who=[discord_id])
        shown, extra = _split_extra(text, link)
        view = nexus_view(link)
        if view is not None:
            await interaction.followup.send(shown, file=make_qr_file(link), view=view, ephemeral=True)
        else:
            await interaction.followup.send(shown, file=make_qr_file(link), ephemeral=True)
        if extra:
            await interaction.followup.send(extra[:1990], ephemeral=True)
        await send_dm(interaction.user, text, link)
        db.log_event(discord_id, "reissue")
        now = time.time()
        day, month = db.count_events(discord_id, "reissue", now - 86400), \
            db.count_events(discord_id, "reissue", now - 30 * 86400)
        await notify_admin(
            f"<@{discord_id}> сам нажал «Перевыпустить ссылку» в `/myvpn`. Перестала работать только "
            f"его старая ссылка, у остальных подписчиков ничего не изменилось.",
            title="Пользователь сменил свою ссылку", level="warn" if day >= 3 else "info",
            fields=[("За сутки", day), ("За 30 дней", month)])

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Перевыпуск отменён.", view=None)


class MyVPNView(discord.ui.View):
    def __init__(self, owner_id: int, can_reissue: bool, sub_id: str = ""):
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.add_item(GuideSelect())
        button = nexus_button(sub_id)
        if button is not None:
            button.row = 1
            self.add_item(button)
        if not can_reissue:
            self.reissue.disabled = True

    @discord.ui.button(label="Перевыпустить ссылку", emoji="🔁", style=discord.ButtonStyle.secondary, row=1)
    async def reissue(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Перевыпустить ссылку? Старая ссылка и все устройства, подключённые по ней, "
            "перестанут работать - подписку нужно будет добавить в приложение заново. "
            "Делайте это, если ссылка попала к посторонним.",
            view=ConfirmReissueView(self.owner_id), ephemeral=True,
        )


async def _traffic_total(email: str):
    """Суммарный трафик по всем серверам: (up, down) в байтах или None."""
    up = down = 0
    found = False
    for client_api in _all_apis():
        t = await client_api.get_client_traffic(email)
        if t:
            found = True
            up += t.get("up") or 0
            down += t.get("down") or 0
    return (up, down) if found else None


@tree.command(name="myvpn", description="Показать вашу подписку, ссылку, QR-код и инструкцию")
async def myvpn(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    discord_id = str(interaction.user.id)

    sub = db.get_subscription(discord_id)
    if not sub:
        # Самовосстановление: роль есть, а подписки нет (например, бот был
        # выключен в момент выдачи роли) - выдаём прямо сейчас.
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        member = member or find_member(interaction.user.id)
        if member and access(member) & WATCHED_KINDS:
            await _safe_sync(member, quiet=True)
            sub = db.get_subscription(discord_id)

    if not sub:
        text = "У вас пока нет подписки. Оформите доступ через Boosty."
        if BOOSTY_URL:
            text += f"\n{BOOSTY_URL}"
        await interaction.followup.send(text, ephemeral=True, suppress_embeds=True)
        return

    kind = "Пробная" if sub["kind"] == "trial" else "Платная"
    expiry = "бессрочно (пока есть роль)"
    if sub["kind"] == "trial":
        state, ms = await _panel_expiry_state(sub)
        if state == "started":
            expiry = f"<t:{ms // 1000}:F> (<t:{ms // 1000}:R>)"
        elif state == "not_started":
            expiry = f"начнётся с первого подключения ({TRIAL_DAYS} {_plural_days(TRIAL_DAYS)})"
        else:
            expiry = f"<t:{sub['expiry_ms'] // 1000}:F>"

    lines = [f"Подписка: {kind}", f"Срок действия: {expiry}", f"Устройств: до {DEVICE_LIMIT}"]
    servers = [primary.name] + [p.name for p in active_extras() if not p.retired]
    if len(servers) > 1:
        lines.append("Серверы: " + ", ".join(servers))
    traffic = await _traffic_total(sub["email"])
    if traffic:
        lines.append(f"Использовано: ↑{traffic[0] / 1024 ** 3:.2f} ГБ / ↓{traffic[1] / 1024 ** 3:.2f} ГБ")

    link = user_link(sub)
    lines.append(f"Ссылка: {link}")
    shown, extra = _split_extra("\n".join(lines), link)
    await interaction.followup.send(
        shown,
        file=make_qr_file(link),
        view=MyVPNView(interaction.user.id, can_reissue=api_mode(), sub_id=link_id(sub)),
        ephemeral=True,
    )
    if extra:
        await interaction.followup.send(extra[:1990], ephemeral=True)


class ConfirmLinkView(discord.ui.View):
    """«Подключить устройство?» после /nexus <код>."""

    def __init__(self, owner_id: int, code: str, device: str):
        super().__init__(timeout=300)
        self.owner_id, self.code, self.device = owner_id, code, device

    @discord.ui.button(label="Подключить", emoji="🔗", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Это не ваш код.", ephemeral=True)
            return
        ok = device_linker is not None and device_linker.confirm(
            self.code, str(self.owner_id), account=interaction.user.name)
        await interaction.response.edit_message(
            content=(f"Готово ✅ «{self.device}» подключён - подписка появится в Nexus через пару секунд.\n"
                     "Когда ссылка изменится, Nexus обновит её сам. Отключить устройства - команда /nexus."
                     if ok else "Код истёк или уже использован. Получите новый в Nexus."),
            view=None)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Отменено - устройство не подключено.", view=None)


class UnlinkDevicesView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=300)
        self.owner_id = owner_id

    @discord.ui.button(label="Отключить все устройства", style=discord.ButtonStyle.danger)
    async def unlink(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Это не ваши устройства.", ephemeral=True)
            return
        n = db.delete_devices(str(self.owner_id))
        await interaction.response.edit_message(
            content=f"Отключено устройств: {n}. Подписка в них останется, но обновлять ссылку сами они не будут.",
            view=None)


@tree.command(name="nexus", description="Подключить приложение Nexus: введите код из приложения")
@app_commands.describe(code="6 цифр из окна «Войти через Discord» в Nexus")
async def nexus_cmd(interaction: discord.Interaction, code: str | None = None):
    await interaction.response.defer(ephemeral=True)
    discord_id = str(interaction.user.id)
    if device_linker is None:
        await interaction.followup.send("Подключение приложения сейчас недоступно.", ephemeral=True)
        return
    if not code:
        devices = db.list_devices(discord_id)
        if not devices:
            await interaction.followup.send(
                "В Nexus нажмите «Добавить» → «Войти через Discord» и отправьте сюда `/nexus <код>`.",
                ephemeral=True)
            return
        lines = ["Подключённые устройства Nexus:"]
        for d in devices:
            seen = f" · был в сети <t:{d['last_seen']}:R>" if d["last_seen"] else ""
            lines.append(f"• {d['name'] or 'Nexus'} - с <t:{d['created_at']}:d>{seen}")
        await interaction.followup.send("\n".join(lines), view=UnlinkDevicesView(interaction.user.id),
                                        ephemeral=True)
        return
    code = re.sub(r"[\s-]", "", code)
    if not re.fullmatch(r"\d{6}", code):
        await interaction.followup.send("Код - это 6 цифр из окна Nexus.", ephemeral=True)
        return
    if device_linker.rate_code.hit(discord_id):
        await interaction.followup.send("Слишком много попыток. Подождите 10 минут.", ephemeral=True)
        return
    device = device_linker.pending(code)
    if device is None:
        await interaction.followup.send("Код не найден или истёк. Получите новый в Nexus.", ephemeral=True)
        return
    sub = db.get_subscription(discord_id)
    if not sub:
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        member = member or find_member(interaction.user.id)
        if member and access(member) & WATCHED_KINDS:
            await _safe_sync(member, quiet=True)
            sub = db.get_subscription(discord_id)
    if not sub:
        text = "У вас пока нет подписки - подключать нечего. Оформите доступ через Boosty."
        if BOOSTY_URL:
            text += f"\n{BOOSTY_URL}"
        await interaction.followup.send(text, ephemeral=True, suppress_embeds=True)
        return
    await interaction.followup.send(
        f"Подключить устройство «{device}» к вашей подписке?\n"
        "Подтверждайте, только если код показан в вашем Nexus: устройство получит вашу ссылку.",
        view=ConfirmLinkView(interaction.user.id, code, device), ephemeral=True)


def _fmt_speed(bytes_per_sec: float) -> str:
    mbps = bytes_per_sec * 8 / 1_000_000
    return f"{mbps:.2f} Мбит/с"


def _find_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _draw_gradient_bar(img: Image.Image, x: int, y: int, w: int, h: int,
                        percent: float, color_start: tuple, color_end: tuple):
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([x, y, x + w, y + h], radius=h // 2, fill=(42, 44, 51))

    fill_w = int(w * max(0, min(percent, 100)) / 100)
    if fill_w <= 0:
        return
    fill_w = max(fill_w, h)
    fill_w = min(fill_w, w)

    grad = Image.new("RGB", (fill_w, h))
    grad_draw = ImageDraw.Draw(grad)
    for i in range(fill_w):
        t = i / max(fill_w - 1, 1)
        r = int(color_start[0] + (color_end[0] - color_start[0]) * t)
        g = int(color_start[1] + (color_end[1] - color_start[1]) * t)
        b = int(color_start[2] + (color_end[2] - color_start[2]) * t)
        grad_draw.line([(i, 0), (i, h)], fill=(r, g, b))

    mask = Image.new("L", (fill_w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, fill_w, h], radius=h // 2, fill=255)
    img.paste(grad, (x, y), mask)


def _draw_icon_box(draw: ImageDraw.ImageDraw, x: int, y: int, size: int,
                    kind: str, icon_color: tuple, box_fill: tuple):
    draw.rounded_rectangle([x, y, x + size, y + size], radius=size // 4, fill=box_fill)
    cx, cy = x + size / 2, y + size / 2
    s = size * 0.28  # половина размера самой иконки внутри квадрата

    if kind == "cpu":
        draw.rounded_rectangle([cx - s, cy - s, cx + s, cy + s], radius=3, outline=icon_color, width=2)
        draw.rectangle([cx - s * 0.4, cy - s * 0.4, cx + s * 0.4, cy + s * 0.4], outline=icon_color, width=2)
        for dx in (-s, s):
            draw.line([(cx + dx, cy - s * 0.4), (cx + dx * 1.3, cy - s * 0.4)], fill=icon_color, width=2)
            draw.line([(cx + dx, cy + s * 0.4), (cx + dx * 1.3, cy + s * 0.4)], fill=icon_color, width=2)
        for dy in (-s, s):
            draw.line([(cx - s * 0.4, cy + dy), (cx - s * 0.4, cy + dy * 1.3)], fill=icon_color, width=2)
            draw.line([(cx + s * 0.4, cy + dy), (cx + s * 0.4, cy + dy * 1.3)], fill=icon_color, width=2)

    elif kind == "memory":
        draw.rounded_rectangle([cx - s * 1.1, cy - s * 0.7, cx + s * 1.1, cy + s * 0.7], radius=3,
                                outline=icon_color, width=2)
        for i in range(-1, 2):
            lx = cx + i * s * 0.6
            draw.line([(lx, cy - s * 0.7), (lx, cy + s * 0.7)], fill=icon_color, width=2)

    elif kind == "traffic":
        ax = cx - s * 0.5
        draw.line([(ax, cy + s), (ax, cy - s)], fill=icon_color, width=2)
        draw.polygon([(ax, cy - s * 1.3), (ax - s * 0.5, cy - s * 0.5), (ax + s * 0.5, cy - s * 0.5)],
                     fill=icon_color)
        bx = cx + s * 0.5
        draw.line([(bx, cy - s), (bx, cy + s)], fill=icon_color, width=2)
        draw.polygon([(bx, cy + s * 1.3), (bx - s * 0.5, cy + s * 0.5), (bx + s * 0.5, cy + s * 0.5)],
                     fill=icon_color)

    elif kind == "pulse":
        pts = [
            (cx - s * 1.3, cy), (cx - s * 0.6, cy),
            (cx - s * 0.3, cy - s * 1.1), (cx, cy + s * 1.1),
            (cx + s * 0.3, cy), (cx + s * 1.3, cy),
        ]
        draw.line(pts, fill=icon_color, width=2, joint="curve")


GREEN, YELLOW, RED, GRAY = (87, 242, 135), (250, 204, 21), (237, 66, 69), (130, 133, 145)
MSK = timezone(timedelta(hours=3))


def _paste_round_avatar(img: Image.Image, data: bytes, cx: int, cy: int, r: int) -> bool:
    """Вклеивает картинку в круг радиуса r со сглаженным краем. False - не вышло."""
    try:
        av = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return False
    # Квадрат по центру с небольшим приближением (у логотипа широкие поля).
    side = int(min(av.size) * 0.86)
    left, top = (av.width - side) // 2, (av.height - side) // 2
    av = av.crop((left, top, left + side, top + side)).resize((2 * r, 2 * r), Image.LANCZOS)
    scale = 4  # маска в 4 раза больше и уменьшается - край круга без «лесенки»
    mask = Image.new("L", (2 * r * scale, 2 * r * scale), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, 2 * r * scale - 1, 2 * r * scale - 1], fill=255)
    mask = mask.resize((2 * r, 2 * r), Image.LANCZOS)
    img.paste(av, (cx - r, cy - r), mask)
    return True


def _mix(color: tuple, bg: tuple, k: float) -> tuple:
    return tuple(int(bg[i] + (color[i] - bg[i]) * k) for i in range(3))


def _draw_status_icon(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, kind: str, color: tuple):
    """Круглый значок: ok - галочка, bad - крестик, warn - «!», unknown - «?»."""
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
    ink = (14, 15, 20)
    w = max(3, int(r / 3.2))
    if kind == "ok":
        draw.line([(cx - r * 0.45, cy + r * 0.02), (cx - r * 0.1, cy + r * 0.38), (cx + r * 0.5, cy - r * 0.35)],
                  fill=ink, width=w, joint="curve")
    elif kind == "bad":
        k = r * 0.38
        draw.line([(cx - k, cy - k), (cx + k, cy + k)], fill=ink, width=w)
        draw.line([(cx - k, cy + k), (cx + k, cy - k)], fill=ink, width=w)
    elif kind == "warn":
        draw.line([(cx, cy - r * 0.5), (cx, cy + r * 0.12)], fill=ink, width=w)
        draw.ellipse([cx - w / 2, cy + r * 0.32, cx + w / 2, cy + r * 0.32 + w], fill=ink)
    else:
        f = _find_font(int(r * 1.3), bold=True)
        tw = draw.textlength("?", font=f)
        draw.text((cx - tw / 2, cy - r * 0.78), "?", font=f, fill=ink)


def _draw_pill(draw, x: int, cy: int, text: str, kind: str, color: tuple, font, bg: tuple) -> int:
    """Плашка «значок + слово». Возвращает ширину."""
    h = 46
    tw = draw.textlength(text, font=font)
    w = int(tw + 70)
    draw.rounded_rectangle([x, cy - h // 2, x + w, cy + h // 2], radius=h // 2,
                           fill=_mix(color, bg, 0.16), outline=_mix(color, bg, 0.55), width=2)
    _draw_status_icon(draw, x + 24, cy, 13, kind, color)
    draw.text((x + 46, cy - 14), text, font=font, fill=color)
    return w


def _load_level(cpu: float | None, mem_pct: float | None):
    """Загрузка простыми словами по самому загруженному из процессора и памяти."""
    vals = [v for v in (cpu, mem_pct) if isinstance(v, (int, float))]
    if not vals:
        return None, "Не знаю", GRAY
    v = max(vals)
    if v < 60:
        return v, "Низкая", GREEN
    if v < 85:
        return v, "Средняя", YELLOW
    return v, "Высокая", RED


def card_summary(servers: list):
    """Итог для шапки карточки: (вид, заголовок, подсказка)."""
    broken = [sv["name"] for sv in servers if sv.get("xray") is False]
    blocked = [sv["name"] for sv in servers
               if sv.get("rf") is not None and sv["rf"].status in ("blocked", "partial")]
    fine = [sv["name"] for sv in servers
            if sv.get("xray") and (sv.get("rf") is None or sv["rf"].status == "ok")]
    q = lambda names: ", ".join(f"«{n}»" for n in names)
    if broken and not fine:
        return "bad", "VPN не работает", "Мы уже знаем о проблеме и чиним. Попробуйте чуть позже."
    if broken or blocked:
        parts = []
        if broken:
            parts.append(f"{q(broken)} сломался, мы уже чиним.")
        only_blocked = [n for n in blocked if n not in broken]
        if only_blocked:
            parts.append(f"{q(only_blocked)} сейчас не открывается из России.")
        if fine:
            parts.append(f"Подключайтесь к {q(fine)}: там всё хорошо.")
        return "warn", "Работает, но не везде", " ".join(parts)
    if any(sv.get("xray") is None for sv in servers):
        return "warn", "Почти всё работает", "Про некоторые серверы пока нет данных."
    return "ok", "Всё работает", "Можно спокойно подключаться к любому серверу."


def _render_status_card(servers: list, requested_by: str, avatar: bytes | None = None,
                         checked_at: datetime | None = None) -> bytes:
    """PNG-карточка статуса простыми словами (Pillow, вызывается через to_thread).
    servers: [{"name", "xray": True|False|None, "rf": RFResult|None,
               "cpu": %, "mem": %, "down": байт/с, "up": байт/с}]"""
    servers = servers or [{"name": "Сервер", "xray": None, "rf": None}]
    W = 1300
    row_h, row_gap = 84, 14
    rows_y = 302
    H = rows_y + len(servers) * (row_h + row_gap) + 70
    bg = (15, 16, 20)
    panel = (24, 25, 32)
    text_dim = (150, 153, 163)
    white = (255, 255, 255)
    blue = (122, 162, 255)

    img = Image.new("RGB", (W, H), (13, 14, 18))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([1, 1, W - 2, H - 2], radius=28, outline=(40, 42, 50), width=2, fill=bg)

    title_font = _find_font(40, bold=True)
    sub_font = _find_font(21)
    head_font = _find_font(19, bold=True)
    name_font = _find_font(28, bold=True)
    pill_font = _find_font(22, bold=True)
    big_font = _find_font(30, bold=True)
    hint_font = _find_font(23)
    small_font = _find_font(17)

    # Аватарка и название
    acx, acy, ar = 118, 112, 62
    if avatar and _paste_round_avatar(img, avatar, acx, acy, ar):
        draw = ImageDraw.Draw(img)
        draw.ellipse([acx - ar, acy - ar, acx + ar, acy + ar], outline=(60, 63, 72), width=2)
    else:
        draw.ellipse([acx - ar, acy - ar, acx + ar, acy + ar], outline=(60, 63, 72), width=2, fill=(20, 21, 27))
        n_font = _find_font(58, bold=True)
        draw.text((acx - draw.textlength("N", font=n_font) / 2, acy - 38), "N", font=n_font, fill=(235, 236, 240))
    draw.text((206, 62), "NEXUS VPN", font=title_font, fill=white)
    draw.text((208, 118), "Как дела у серверов", font=sub_font, fill=text_dim)

    # Главный итог - большой плашкой справа
    kind, title, hint = card_summary(servers)
    color = {"ok": GREEN, "warn": YELLOW, "bad": RED}[kind]
    tw = draw.textlength(title, font=big_font)
    pw, ph = int(tw + 96), 72
    px, py = W - 60 - pw, 76
    draw.rounded_rectangle([px, py, px + pw, py + ph], radius=ph // 2,
                           fill=_mix(color, bg, 0.16), outline=_mix(color, bg, 0.6), width=2)
    _draw_status_icon(draw, px + 38, py + ph / 2, 19, kind, color)
    draw.text((px + 70, py + ph / 2 - 19), title, font=big_font, fill=color)

    # Подсказка, что делать (до двух строк)
    lines, cur = [], ""
    for word in hint.split():
        test = f"{cur} {word}".strip()
        if draw.textlength(test, font=hint_font) <= W - 140:
            cur = test
        else:
            lines.append(cur)
            cur = word
    lines.append(cur)
    if len(lines) > 2:
        lines = lines[:2]
        lines[1] = lines[1][:-1] + "…"
    for n, line in enumerate(lines):
        draw.text((70, 184 + n * 32), line, font=hint_font, fill=(214, 216, 226))

    # Заголовки колонок
    cols = {"name": 70, "vpn": 330, "rf": 580, "load": 870, "speed": 1080}
    hy = 262
    for key, label in (("name", "СЕРВЕР"), ("vpn", "VPN"), ("rf", "ИЗ РОССИИ"),
                       ("load", "ЗАГРУЗКА"), ("speed", "СКОРОСТЬ")):
        draw.text((cols[key], hy), label, font=head_font, fill=(110, 113, 125))

    for i, sv in enumerate(servers):
        top = rows_y + i * (row_h + row_gap)
        cy = top + row_h // 2
        draw.rounded_rectangle([50, top, W - 50, top + row_h], radius=18, fill=panel)

        name = str(sv.get("name") or "Сервер")
        while draw.textlength(name, font=name_font) > cols["vpn"] - cols["name"] - 20 and len(name) > 4:
            name = name[:-2] + "…"
        draw.text((cols["name"], cy - 18), name, font=name_font, fill=white)

        xray = sv.get("xray")
        if xray:
            _draw_pill(draw, cols["vpn"], cy, "Работает", "ok", GREEN, pill_font, panel)
        elif xray is False:
            _draw_pill(draw, cols["vpn"], cy, "Не работает", "bad", RED, pill_font, panel)
        else:
            _draw_pill(draw, cols["vpn"], cy, "Нет связи", "unknown", GRAY, pill_font, panel)

        rf = sv.get("rf")
        status = rf.status if rf is not None else "none"
        text, k, c = {
            "ok": ("Открывается", "ok", GREEN),
            "partial": ("Не у всех", "warn", YELLOW),
            "blocked": ("Не открывается", "bad", RED),
            "unknown": ("Не проверено", "unknown", GRAY),
            "none": ("Не проверено", "unknown", GRAY),
        }[status]
        _draw_pill(draw, cols["rf"], cy, text, k, c, pill_font, panel)

        value, word, lc = _load_level(sv.get("cpu"), sv.get("mem"))
        draw.text((cols["load"], cy - 24), word, font=pill_font, fill=lc)
        bar_w = 160
        draw.rounded_rectangle([cols["load"], cy + 10, cols["load"] + bar_w, cy + 20], radius=5, fill=(42, 44, 51))
        if value is not None:
            fill_w = max(10, int(bar_w * min(value, 100) / 100))
            draw.rounded_rectangle([cols["load"], cy + 10, cols["load"] + fill_w, cy + 20], radius=5, fill=lc)

        down, up = sv.get("down"), sv.get("up")
        if isinstance(down, (int, float)) and isinstance(up, (int, float)):
            draw.text((cols["speed"], cy - 26), f"↓ {down * 8 / 1e6:.1f} Мбит/с", font=small_font, fill=blue)
            draw.text((cols["speed"], cy + 4), f"↑ {up * 8 / 1e6:.1f} Мбит/с", font=small_font, fill=blue)
        else:
            draw.text((cols["speed"], cy - 10), "—", font=pill_font, fill=GRAY)

    when = (checked_at or datetime.now(MSK)).astimezone(MSK).strftime("%H:%M")
    draw.text((70, H - 48), f"Проверено в {when} по Москве · запросил {requested_by}",
              font=small_font, fill=(95, 98, 108))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _is_xray_process(name: str, cmdline: list) -> bool:
    if name.lower().startswith("xray"):
        return True
    if cmdline:
        return os.path.basename(cmdline[0]).lower().startswith("xray")
    return False


def _sample_system_stats():
    """Блокирующий сбор метрик (~1 секунда) - вызывается через asyncio.to_thread.
    CPU и сеть меряются за одну и ту же секунду."""
    psutil.cpu_percent(interval=None)  # первый вызов только запускает замер
    net_before = psutil.net_io_counters()
    time.sleep(1)
    cpu_percent = psutil.cpu_percent(interval=None)
    net_after = psutil.net_io_counters()
    mem = psutil.virtual_memory()
    sent_speed = net_after.bytes_sent - net_before.bytes_sent
    recv_speed = net_after.bytes_recv - net_before.bytes_recv

    xray_running = False
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if _is_xray_process(proc.info.get("name") or "", proc.info.get("cmdline") or []):
                xray_running = True
                break
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    return cpu_percent, mem, sent_speed, recv_speed, xray_running


_status_cooldowns: dict = {}
_avatar_cache: dict = {}
AVATAR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "avatar.png")


async def _bot_avatar() -> bytes | None:
    """Текущая аватарка бота из Discord (кэш на час), иначе assets/avatar.png."""
    cached = _avatar_cache.get("data")
    if cached and time.time() - _avatar_cache.get("ts", 0) < 3600:
        return cached
    data = None
    try:
        if client.user is not None and client.user.avatar is not None:
            data = await client.user.display_avatar.replace(size=256, static_format="png").read()
    except Exception as e:
        log.warning("Не удалось скачать аватарку бота: %s", e)
    if not data:
        try:
            with open(AVATAR_FILE, "rb") as f:
                data = f.read()
        except OSError:
            data = None
    if data:
        _avatar_cache.update(data=data, ts=time.time())
    return data


async def _check_target(panel) -> str:
    """Что проверять из РФ: адрес из .env, а если его нет - порт VPN-подключения
    из панели (порт подписок может быть открыт, когда сам VPN заблокирован)."""
    if panel.check_explicit or not isinstance(panel.api, XUIApi):
        return panel.check_target
    host = (panel.check_target or "").rsplit(":", 1)[0]
    try:
        port = await panel.api.tcp_port()
    except XUIError as e:
        log.warning("Порт VPN сервера «%s»: %s", panel.name, e)
        port = None
    return f"{host}:{port}" if host and port else panel.check_target


async def _panel_row(panel, api) -> dict:
    """Строка сервера для карточки по данным его панели (API /server/status)."""
    row = {"name": panel.name, "xray": None, "rf": None, "target": await _check_target(panel)}
    if not isinstance(api, XUIApi):
        return row
    try:
        st = await api.server_status()
        row["xray"] = str((st.get("xray") or {}).get("state", "")).lower() == "running"
        mem = st.get("mem") or {}
        if mem.get("total"):
            row["mem"] = 100 * (mem.get("current") or 0) / mem["total"]
        if st.get("cpu") is not None:
            row["cpu"] = float(st["cpu"])
        net = st.get("netIO") or {}
        if net.get("down") is not None and net.get("up") is not None:
            row["down"], row["up"] = float(net["down"]), float(net["up"])
    except XUIError as e:
        log.warning("Статус сервера «%s»: %s", panel.name, e)
    return row


async def _collect_servers() -> list:
    """Строки серверов для карточки. Каждый сервер - включая основной - по
    данным своей панели: бот может стоять на отдельной машине, и её Xray и
    загрузка к VPN-серверам отношения не имеют. Плюс доступность из РФ."""
    panels = [(primary, xui)] + [(p, p.api) for p in active_extras() if not p.retired]
    servers = list(await asyncio.gather(*(_panel_row(p, api) for p, api in panels)))
    if RF_CHECK:
        targets = {sv["name"]: sv["target"] for sv in servers if sv["target"]}
        results = await rf_check.check_targets(targets) if targets else {}
        for sv in servers:
            sv["rf"] = results.get(sv["name"])
    return servers


@tree.command(name="status_server", description="Статус сервера и VPN (публикуется в канал статуса)")
async def status_server_cmd(interaction: discord.Interaction):
    if not can_view_status(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    if not STATUS_WEBHOOK_URL:
        await interaction.response.send_message(
            "`STATUS_WEBHOOK_URL` не настроен на сервере - обратитесь к администратору.",
            ephemeral=True,
        )
        return

    now = time.time()
    last = _status_cooldowns.get(interaction.user.id, 0)
    if not is_admin(interaction) and now - last < STATUS_COOLDOWN_SEC:
        wait = int(STATUS_COOLDOWN_SEC - (now - last)) + 1
        await interaction.response.send_message(f"Подождите {wait} сек. перед повторным запросом.",
                                                ephemeral=True)
        return
    _status_cooldowns[interaction.user.id] = now

    await interaction.response.defer(ephemeral=True)

    if api_mode():
        servers = await _collect_servers()
    else:
        # Резервный режим через браузер: статуса панели по API нет, поэтому
        # основной сервер меряем на месте - бот должен стоять на нём же.
        (cpu_percent, mem, sent_speed, recv_speed, xray_running), servers = await asyncio.gather(
            asyncio.to_thread(_sample_system_stats), _collect_servers(),
        )
        servers[0].update(xray=xray_running, cpu=cpu_percent, mem=mem.percent,
                          down=recv_speed, up=sent_speed)

    png_bytes = await asyncio.to_thread(
        _render_status_card, servers, interaction.user.display_name, await _bot_avatar(),
    )

    try:
        webhook = discord.Webhook.from_url(STATUS_WEBHOOK_URL, client=client)
        await webhook.send(
            file=discord.File(io.BytesIO(png_bytes), filename="status.png"),
            username="NEXUS_VPN Status",
        )
        await interaction.followup.send("Статус отправлен ✅", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"Не удалось отправить через вебхук: `{e}`", ephemeral=True)

    for sv in servers:
        if sv["xray"] is False:
            await notify_admin("VPN на этом сервере не работает, проверьте панель.", level="error",
                               title=f"Xray не запущен: {sv['name']}", key=f"xray_down:{sv['name']}",
                               cooldown=600)
        rf = sv.get("rf")
        if rf is not None and rf.status == "blocked":
            await notify_admin(f"Ни один из {rf.total} узлов check-host.net в России не подключился.",
                               level="error", title=f"Недоступен из РФ: {sv['name']}",
                               key=f"rf_blocked:{sv['name']}", cooldown=3600)


@tree.command(name="revoke", description="[Админ] Отозвать подписку пользователя")
@app_commands.describe(
    member="Пользователь, чью подписку нужно отозвать",
    remove_roles="Снять роли VPN/Trial (иначе при следующей сверке доступ выдастся снова)",
)
async def revoke(interaction: discord.Interaction, member: discord.Member, remove_roles: bool = True):
    if not is_admin(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    discord_id = str(member.id)
    async with _member_lock(discord_id):
        sub = db.get_subscription(discord_id)
        if sub:
            try:
                await _delete_sub(sub, reason="admin")
            except XUIError as e:
                await interaction.followup.send(f"Ошибка при удалении в 3x-ui: `{e}`", ephemeral=True)
                return

        roles_note = ""
        if remove_roles:
            to_remove = [r for r in member.roles if role_kinds(r) & WATCHED_KINDS]
            if to_remove:
                try:
                    await member.remove_roles(*to_remove, reason=f"/revoke от {interaction.user}")
                    roles_note = "\nРоли сняты: " + ", ".join(r.name for r in to_remove)
                except discord.HTTPException as e:
                    roles_note = (f"\n⚠️ Не удалось снять роли ({e}). Пока роль у пользователя есть, "
                                  f"доступ выдастся снова при следующей сверке.")

    if not sub:
        await interaction.followup.send(f"У {member.mention} не было подписки.{roles_note}", ephemeral=True)
        return
    await interaction.followup.send(f"Подписка пользователя {member.mention} отозвана.{roles_note}",
                                    ephemeral=True)


@tree.command(name="sync", description="[Админ] Сверить роли участников с VPN-подписками")
@app_commands.describe(confirm="Подтвердить массовое удаление, которое бот приостановил")
async def sync_cmd(interaction: discord.Interaction, confirm: bool = False):
    global _revoke_hold, _revoke_approved_until
    if not is_admin(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    if confirm:
        # Админ подтвердил: следующие 10 минут удаления идут без лимита.
        _revoke_hold = False
        _revoke_approved_until = time.time() + 600
        _restore_log.clear()
        await notify_admin("Отложенные удаления выполняются.", level="ok", title="Удаления подтверждены",
                           who=[interaction.user.id])
    stats = await reconcile(force_check=True)
    await interaction.followup.send(_format_stats(stats), ephemeral=True)


@tree.command(name="reset_trial", description="[Админ] Разрешить пользователю пробный период ещё раз")
@app_commands.describe(member="Пользователь")
async def reset_trial_cmd(interaction: discord.Interaction, member: discord.Member):
    if not is_admin(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return
    existed = db.reset_trial(str(member.id))
    note = ("Теперь можно снова выдать роль «" + TRIAL_ROLE_NAME + "» (если она уже стоит - снимите и выдайте заново).")
    await interaction.response.send_message(
        (f"Пробный период для {member.mention} сброшен. " if existed else
         f"{member.mention} ещё не использовал пробный период. ") + note,
        ephemeral=True,
    )


def _pct(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "—"


def stats_text() -> str:
    counts = db.count_subscriptions()
    by_src = db.paid_by_source()
    boosty = by_src.get("boosty", 0) + by_src.get("unknown", 0) + by_src.get("", 0) + by_src.get("paid", 0)
    gift = by_src.get("gift", 0)
    m = db.conversion_stats(int(time.time()) - 30 * 86400)
    a = db.conversion_stats(0)
    lines = [
        "📊 **Статистика NEXUS VPN**",
        "",
        "**Сейчас**",
        f"Платных: {counts.get('paid', 0)} (Boosty {boosty}, розыгрыши {gift})",
        f"Пробных: {counts.get('trial', 0)}",
        "",
        "**За 30 дней**",
        f"Начали пробный: {m['trials']}",
        f"Купили после пробного: {m['converted']} ({_pct(m['converted'], m['trials'])})",
        f"Пробный закончился без покупки: {m['trial_lost']}",
        f"Новых на Boosty всего: {m['new_boosty']}",
        f"Получили доступ за розыгрыш: {m['new_gift']}",
        f"Ушли с Boosty: {m['churn']}",
        "",
        "**За всё время**",
        f"Пробных: {a['trials']}, купили после пробного: {a['converted']} ({_pct(a['converted'], a['trials'])})",
    ]
    survey = db.survey_counts()
    total = sum(survey.values())
    if total:
        lines += ["", f"**Почему не купили после пробного** (ответов: {total})"]
        for key, label in SURVEY_REASONS.items():
            if survey.get(key):
                lines.append(f"{label}: {survey[key]} ({_pct(survey[key], total)})")
        comments = db.survey_comments(3)
        if comments:
            lines.append("Последние комментарии: " + " / ".join(f"«{c[:120]}»" for c in comments))
    lines += [
        "",
        f"Открытых обращений: {db.count_open_tickets()}. Панель: {'API' if api_mode() else 'браузер'}, "
        "серверы: " + ", ".join([primary.name] + [p.name for p in active_extras()]),
    ]
    return "\n".join(lines)[:1990]


@tree.command(name="audit", description="[Админ] Состояние панелей, фоновых задач и подписок")
@app_commands.describe(delete_orphans="Удалить из панелей клиентов бота, которых нет в базе")
async def audit_cmd(interaction: discord.Interaction, delete_orphans: bool = False):
    if not is_admin(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    lines = [f"**Основная панель «{primary.name}»:** " + ("✅ подключена" if xui is not None else "🔴 не подключена")]
    kinds = []
    if bot_mode():
        kinds.append("от бота (одна постоянная ссылка)")
    if per_server_mode():
        kinds.append("ссылка на каждый сервер, в каждой все страны")
    lines.append("**Подписка:** " + (" + ".join(kinds) or "от основного сервера (доп. серверы - внешними ссылками)"))
    if per_server_mode():
        waiting = len(db.list_subscriptions()) - len(_mirrors_ok)
        if waiting > 0:
            lines.append(f"Конфиги всех серверов ещё не прописаны у {waiting} подписчиков (сделает сверка)")
    if sub_guard is not None:
        st = sub_guard.last
        state = {"ok": "✅ открывается из РФ", "partial": "🟠 частично из РФ", "blocked": "🔴 заблокирован в РФ"}.get(
            st.get("status"), "проверка ещё не проводилась")
        mode = ("переключение автоматическое" if sub_guard.can_switch
                else "переключать некуда - задайте SUB_RELAYS и DUCKDNS_TOKEN")
        lines.append(f"**Адрес подписки:** {sub_guard.host} → {st.get('ip', '?')}, {state}; запасных точек: "
                     f"{len(sub_guard.relays)}, {mode}")
    unsent = len(db.list_unsent_links(links_signature())) if (bot_mode() or per_server_mode()) else 0
    if unsent:
        lines.append(f"Ждут постоянную ссылку: {unsent} (бот пришлёт при сверке)")
    if _primary_suspect:
        lines.append("🔴 На основной панели нет большинства подписок из базы - похоже, указана не та панель. "
                     "Восстановление клиентов и смена ссылок остановлены.")
    for name in duplicate_extras():
        lines.append(f"🔴 **{name}:** тот же адрес, что у основной панели - не используется")
    for p in extra_panels:
        if p not in configured_extras():
            state = "⚪ не настроен (нужны токен и адрес подписок)"
        else:
            state = "✅ подключён" if p.api is not None else "🔴 не подключён"
        lines.append(f"**{p.name}:** {state}")
    if xui is not None and not api_mode():
        lines.append("⚠️ Резервный режим через браузер: если обновится интерфейс панели, выдача может "
                     "сломаться. Надёжнее перейти на `XUI_API_TOKEN`.")
    loops = ", ".join(f"{n} {'✅' if l.is_running() else '🔴'}" for n, l in BACKGROUND_LOOPS.items())
    lines.append(f"**Фоновые задачи:** {loops or 'ещё не запущены'}")
    gid = home_guild_id()
    lines.append(f"**Свой сервер Discord:** {gid or 'не определён (задайте GUILD_ID)'}")
    foreign = [g for g in client.guilds if g.id != gid]
    if foreign:
        lines.append("🚨 **Посторонние серверы:** " + ", ".join(f"{g.name} ({g.id})" for g in foreign[:10]))
    counts = db.count_subscriptions()
    lines.append("**Подписки:** " + (", ".join(f"{k}: {v}" for k, v in counts.items()) or "нет"))
    pending = db.list_pending_revokes()
    if pending:
        now = time.time()
        lines.append(f"**Ждут удаления ({len(pending)}):** " + ", ".join(
            f"<@{r['discord_id']}> ({'сейчас' if (r['revoke_at'] or 0) <= now else f'через {int(((r['revoke_at'] or 0) - now) // 60) + 1} мин.'})"
            for r in pending[:15]))
    if _revoke_hold:
        lines.append("🛑 Удаления приостановлены (лимит за час). Подтвердить: `/sync confirm:True`.")
    if api_mode():
        try:
            orphans = await find_orphans()
        except XUIError as e:
            orphans = {}
            lines.append(f"⚠️ Не удалось проверить клиентов панелей: {e}")
        total = sum(len(v) for v in orphans.values())
        if total:
            lines.append(f"**Клиенты без записи в базе ({total}):** " + "; ".join(
                f"{k}: {', '.join(v[:10])}" for k, v in orphans.items()))
            if delete_orphans:
                apis = {primary.name: xui, **{p.name: p.api for p in active_extras()}}
                removed, errors = 0, []
                for name, emails in orphans.items():
                    for email in emails:
                        if db.get_subscription(email.removeprefix("discord_")):
                            continue   # запись появилась, пока шла проверка
                        try:
                            await apis[name].delete_client(0, "", email)
                            removed += 1
                        except XUIError as e:
                            errors.append(f"{name}/{email}: {e}")
                lines.append(f"🗑 Удалено клиентов без записи: {removed}" +
                             (f". Ошибки: {'; '.join(errors[:5])}" if errors else ""))
                await notify_admin(f"Удалено клиентов без записи в базе: {removed}.", title="Очистка панелей",
                                   who=[interaction.user.id])
            else:
                lines.append("Удалить их: `/audit delete_orphans:True`.")
        else:
            lines.append("**Клиенты без записи в базе:** нет")
    text = "\n".join(lines)
    await interaction.followup.send(text[:1990], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@tree.command(name="vpn_stats", description="[Админ] Подписки, конверсия пробного периода и опрос")
async def vpn_stats_cmd(interaction: discord.Interaction):
    if not is_admin(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return
    await interaction.response.send_message(stats_text(), ephemeral=True)


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    original = getattr(error, "original", error)
    log.error("Ошибка команды /%s: %r", interaction.command.name if interaction.command else "?",
              original, exc_info=original)
    await notify_admin(f"{original!r}", level="error", who=[interaction.user.id],
                       title=f"Ошибка в команде /{interaction.command.name if interaction.command else '?'}")
    text = "Произошла ошибка, администратор уведомлён. Попробуйте позже."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


# ---------- опрос после пробного периода ----------

SURVEY_REASONS = {
    "price": "Дорого",
    "slow": "Медленно или нестабильно",
    "connect": "Не получилось подключить",
    "notneeded": "Пока не нужен",
    "other": "Другое",
}


async def _save_survey(interaction: discord.Interaction, reason: str, comment: str = ""):
    db.save_survey(str(interaction.user.id), reason, comment)
    text = f"**{SURVEY_REASONS[reason]}**"
    if comment:
        text += f"\n«{comment[:500]}»"
    await notify_admin(text, title="Ответ на опрос после пробного периода", who=[interaction.user.id])
    log.info("Ответ на опрос от %s: %s", interaction.user.id, reason)


def _survey_answered_text(message: discord.Message | None, reason: str) -> str:
    base = message.content if message is not None else ""
    reply = f"\n\nВаш ответ: {SURVEY_REASONS[reason]}. Спасибо!"
    if reason == "connect":
        reply += (" Если захотите разобраться, напишите в /support на сервере: "
                  "администратор поможет подключиться.")
    return (base + reply)[:2000]


class SurveyOtherModal(discord.ui.Modal, title="Почему не продолжили?"):
    comment = discord.ui.TextInput(label="Пара слов", style=discord.TextStyle.paragraph,
                                   max_length=500, required=False)

    async def on_submit(self, interaction: discord.Interaction):
        await _save_survey(interaction, "other", self.comment.value.strip())
        await interaction.response.edit_message(
            content=_survey_answered_text(interaction.message, "other"), view=None)


class SurveyView(discord.ui.View):
    """Кнопки опроса. Постоянные (timeout=None, custom_id) - работают и через
    несколько дней, и после перезапуска бота."""

    def __init__(self):
        super().__init__(timeout=None)
        for key, label in SURVEY_REASONS.items():
            button = discord.ui.Button(label=label, custom_id=f"nexus:survey:{key}",
                                       style=discord.ButtonStyle.secondary)
            button.callback = self._make_callback(key)
            self.add_item(button)

    @staticmethod
    def _make_callback(key: str):
        async def callback(interaction: discord.Interaction):
            if key == "other":
                await interaction.response.send_modal(SurveyOtherModal())
                return
            await _save_survey(interaction, key)
            await interaction.response.edit_message(
                content=_survey_answered_text(interaction.message, key), view=None)
        return callback


# ---------- поддержка ----------

TICKET_CLOSE_ID = "nexus:ticket_close"


class TicketCloseView(discord.ui.View):
    """Кнопка в первом сообщении обращения. Постоянная (timeout=None и
    custom_id) - работает и после перезапуска бота."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Закрыть обращение", emoji="✅", style=discord.ButtonStyle.success,
                       custom_id=TICKET_CLOSE_ID)
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        thread = interaction.channel
        ticket = db.get_ticket_by_thread(getattr(thread, "id", 0))
        if ticket is None or not isinstance(thread, discord.Thread):
            await interaction.response.send_message("Это не ветка обращения.", ephemeral=True)
            return
        if str(interaction.user.id) != ticket["discord_id"] and not is_admin(interaction):
            await interaction.response.send_message("Закрыть обращение может автор или администратор.",
                                                    ephemeral=True)
            return
        db.close_ticket(thread.id)
        await interaction.response.send_message(f"Обращение закрыто ({interaction.user.mention}). "
                                                f"Если вопрос вернётся - откройте новое через `/support`.")
        try:
            await thread.edit(archived=True, locked=True)
        except discord.HTTPException as e:
            log.warning("Не удалось архивировать ветку %s: %s", thread.id, e)


async def _support_channel():
    if not SUPPORT_CHANNEL_ID:
        return None
    channel = client.get_channel(int(SUPPORT_CHANNEL_ID))
    if channel is None:
        try:
            channel = await client.fetch_channel(int(SUPPORT_CHANNEL_ID))
        except discord.HTTPException:
            return None
    return channel if isinstance(channel, discord.TextChannel) else None


def _sub_summary(discord_id: str) -> str:
    sub = db.get_subscription(discord_id)
    if not sub:
        used = " (пробный уже использован)" if db.has_used_trial(discord_id) else ""
        return f"Подписки нет{used}."
    kind = "платная" if sub["kind"] == "paid" else "пробная"
    return f"Подписка: {kind}, клиент `{sub['email']}`."


@tree.command(name="support", description="Написать в поддержку - откроется приватная ветка с админами")
@app_commands.describe(topic="Коротко: что случилось")
async def support_cmd(interaction: discord.Interaction, topic: str = ""):
    channel = await _support_channel()
    if channel is None:
        await interaction.response.send_message(
            "Поддержка через бота не настроена. Напишите администратору напрямую.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    discord_id = str(interaction.user.id)

    existing = db.get_open_ticket(discord_id)
    if existing:
        thread = channel.guild.get_thread(int(existing["thread_id"]))
        if thread is None:
            try:
                thread = await client.fetch_channel(int(existing["thread_id"]))
            except discord.HTTPException:
                thread = None
        if isinstance(thread, discord.Thread) and not thread.archived:
            await interaction.followup.send(f"У вас уже есть открытое обращение: {thread.mention}",
                                            ephemeral=True)
            return
        db.close_ticket(existing["thread_id"])

    topic = (topic or "").strip()[:200]
    try:
        thread = await channel.create_thread(
            name=f"Поддержка · {interaction.user.display_name}"[:90],
            type=discord.ChannelType.private_thread,
            invitable=False,
            reason=f"/support от {interaction.user}",
        )
        await thread.add_user(interaction.user)
        admin_role = next((r for r in channel.guild.roles if "admin" in role_kinds(r)), None)
        if admin_role is not None:
            for admin in admin_role.members[:10]:
                try:
                    await thread.add_user(admin)
                except discord.HTTPException:
                    pass
        await thread.send(
            f"{interaction.user.mention}{' ' + admin_role.mention if admin_role else ''}\n"
            f"**Обращение:** {topic or 'без темы'}\n{_sub_summary(discord_id)}\n\n"
            f"Опишите проблему: на каком устройстве и в каком приложении, что именно не работает. "
            f"Скриншоты помогут. Когда вопрос решён - нажмите кнопку ниже.",
            view=TicketCloseView(),
            allowed_mentions=discord.AllowedMentions(everyone=False, users=[interaction.user],
                                                     roles=[admin_role] if admin_role else False),
        )
    except discord.HTTPException as e:
        log.error("Не удалось создать ветку поддержки: %s", e)
        await interaction.followup.send(
            "Не получилось открыть обращение (у бота нет прав на приватные ветки?). "
            "Напишите администратору напрямую.", ephemeral=True)
        await notify_admin(f"{e}", level="error", title="Поддержка: ветка не создана", who=[interaction.user.id])
        return

    db.create_ticket(discord_id, thread.id, topic)
    await interaction.followup.send(f"Обращение открыто: {thread.mention}", ephemeral=True)
    await notify_admin(f"{topic or 'Без темы'}\n{thread.mention}", level="support", title="Новое обращение",
                       who=[discord_id])


# ---------- рассылка ----------

AUDIENCES = {"all": "всем подписчикам", "paid": "платным подписчикам", "trial": "пробным подписчикам"}


class AnnounceConfirmView(discord.ui.View):
    def __init__(self, author_id: int, text: str, recipients: list):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.text = text
        self.recipients = recipients
        self.send.label = f"Отправить ({len(recipients)})"

    @discord.ui.button(label="Отправить", style=discord.ButtonStyle.primary)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Подтвердить может только автор рассылки.", ephemeral=True)
            return
        await interaction.response.edit_message(content=f"Отправляю {len(self.recipients)} пользователям…",
                                                view=None)
        sent = failed = 0
        message = f"📢 **NEXUS VPN**\n\n{self.text}"
        for discord_id in self.recipients:
            user = find_member(int(discord_id))
            if user is None:
                try:
                    user = await client.fetch_user(int(discord_id))
                except discord.HTTPException:
                    failed += 1
                    continue
            try:
                await user.send(message)
                sent += 1
            except discord.HTTPException:
                failed += 1
            await asyncio.sleep(1)  # бережём лимиты Discord
        result = f"Рассылка завершена: доставлено {sent}, не доставлено {failed} (закрытые ЛС и т.п.)."
        try:
            await interaction.followup.send(result, ephemeral=True)
        except discord.HTTPException:
            pass
        await notify_admin(f"{result}", title="Рассылка", who=[interaction.user.id])

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Рассылка отменена.", view=None)


class AnnounceModal(discord.ui.Modal, title="Рассылка подписчикам"):
    text = discord.ui.TextInput(label="Текст сообщения", style=discord.TextStyle.paragraph,
                                max_length=1800, placeholder="Например: плановые работы сегодня с 3:00 до 3:30 МСК")

    def __init__(self, audience: str):
        super().__init__()
        self.audience = audience

    async def on_submit(self, interaction: discord.Interaction):
        kind = None if self.audience == "all" else self.audience
        recipients = [sub["discord_id"] for sub in db.list_by_kind(kind)]
        if not recipients:
            await interaction.response.send_message("Получателей нет.", ephemeral=True)
            return
        preview = (f"Предпросмотр - получат **{len(recipients)}** ({AUDIENCES[self.audience]}):\n"
                   f"────────\n📢 **NEXUS VPN**\n\n{self.text.value}\n────────")
        await interaction.response.send_message(
            preview[:1990], view=AnnounceConfirmView(interaction.user.id, self.text.value, recipients),
            ephemeral=True,
        )


@tree.command(name="announce", description="[Админ] Рассылка подписчикам в личные сообщения")
@app_commands.describe(audience="Кому отправить")
@app_commands.choices(audience=[
    app_commands.Choice(name="Всем подписчикам", value="all"),
    app_commands.Choice(name="Только платным", value="paid"),
    app_commands.Choice(name="Только пробным", value="trial"),
])
async def announce_cmd(interaction: discord.Interaction, audience: app_commands.Choice[str] | None = None):
    if not is_admin(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return
    await interaction.response.send_modal(AnnounceModal(audience.value if audience else "all"))


# ---------- IP-адреса и контроль «шаринга» ----------

async def _client_ips(email: str) -> list:
    entries = []
    for client_api in _all_apis():
        try:
            entries += await client_api.get_client_ips(email)
        except XUIError as e:
            log.warning("IP клиента %s: %s", email, e)
    return entries


@tree.command(name="ips", description="[Админ] IP-адреса, с которых подключался пользователь")
@app_commands.describe(member="Пользователь")
async def ips_cmd(interaction: discord.Interaction, member: discord.Member):
    if not is_admin(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return
    if not api_mode():
        await interaction.response.send_message("Доступно только при работе через API-токен (XUI_API_TOKEN).",
                                                ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    sub = db.get_subscription(str(member.id))
    if not sub:
        await interaction.followup.send("У пользователя нет подписки.", ephemeral=True)
        return
    entries = await _client_ips(sub["email"])
    recent = recent_ips(entries)
    if not entries:
        await interaction.followup.send(
            f"{member.mention}: записей об IP нет (в панели должен быть включён журнал IP / IP Limit).",
            ephemeral=True)
        return
    body = "\n".join(f"`{e}`" for e in entries[:40])
    await interaction.followup.send(
        f"{member.mention}: разных IP за сутки - **{len(recent)}** (лимит устройств {DEVICE_LIMIT}).\n{body}",
        ephemeral=True,
    )


@tasks.loop(hours=1)
async def check_sharing():
    """Если по одной подписке за сутки подключались с подозрительно большого
    числа разных IP - сообщаем админам (сами ничего не блокируем: смена
    Wi-Fi/мобильной сети тоже даёт новый IP)."""
    if not api_mode() or not SHARING_CHECK:
        return
    for sub in db.list_subscriptions():
        try:
            recent = recent_ips(await _client_ips(sub["email"]))
        except Exception as e:
            log.warning("Проверка шаринга %s: %s", sub["email"], e)
            continue
        if len(recent) > SHARING_IP_THRESHOLD:
            ips = ", ".join(sorted(recent)[:15])
            await notify_admin(
                "Подробнее: `/ips`. Смена Wi-Fi и мобильной сети тоже даёт новые IP.",
                title="Возможная передача подписки", level="warn", who=[sub["discord_id"]],
                key=f"sharing:{sub['discord_id']}", cooldown=24 * 3600,
                fields=[("IP за сутки", f"{len(recent)} (порог {SHARING_IP_THRESHOLD})"),
                        ("Лимит устройств", DEVICE_LIMIT), ("Адреса", ips, False)],
            )
        await asyncio.sleep(0.2)


@check_sharing.error
async def _check_sharing_error(error):
    log.exception("Ошибка в check_sharing", exc_info=error)


# ---------- реакция на роли ----------

@client.event
async def on_member_update(before: discord.Member, after: discord.Member):
    """Boosty выдаёт роль при оплате и снимает при отмене/просрочке - бот
    замечает это и приводит VPN-доступ в соответствие. События с других
    серверов игнорируются."""
    if not _is_home(getattr(after, "guild", None)) and getattr(after, "guild", None) is not None:
        return
    before_kinds = access(before) & WATCHED_KINDS
    after_kinds = access(after) & WATCHED_KINDS
    if before_kinds != after_kinds:
        trial_just_added = "trial" in after_kinds and "trial" not in before_kinds
        await _safe_sync(after, trial_just_added=trial_just_added)


@client.event
async def on_member_remove(member: discord.Member):
    """Человек вышел с сервера - роли пропали, а on_member_update не придёт."""
    if getattr(member, "guild", None) is not None and not _is_home(member.guild):
        return
    discord_id = str(member.id)
    async with _member_lock(discord_id):
        sub = db.get_subscription(discord_id)
        if not sub:
            return
        try:
            await _revoke(sub, "left", member, "Вы покинули сервер, поэтому доступ к VPN отозван.")
        except XUIError as e:
            await notify_admin(f"{e}. Бот повторит попытку.", key=f"leave:{member.id}", level="warn",
                               title="Вышел с сервера, VPN пока не удалён", who=[member.id])


@client.event
async def on_guild_join(guild: discord.Guild):
    if not _is_home(guild):
        await notify_admin(
            f"«{guild.name}» (`{guild.id}`). Роли и команды там не действуют. Если это не вы - удалите "
            f"бота оттуда и выключите «Public Bot» в Developer Portal → Bot.",
            title="Бота добавили на чужой сервер", level="error")


# ---------- сверка ролей и подписок ----------

_reconcile_lock = asyncio.Lock()
_last_orphan_check = 0.0


def _format_stats(stats: Counter) -> str:
    if stats.get("skipped"):
        return f"Сверка пропущена: {stats.get('reason', 'см. лог')}"
    parts = [
        f"Проверено участников: {stats.get('checked', 0)}",
        f"Выдано: {stats.get('granted', 0)}",
        f"Trial → платная: {stats.get('upgraded', 0)}",
        f"Выдано пробных: {stats.get('trial', 0)}",
        f"Отозвано: {stats.get('revoked', 0)}",
    ]
    if stats.get("restored"):
        parts.append(f"Восстановлено пропавших клиентов: {stats['restored']}")
    if stats.get("scheduled"):
        parts.append(f"Ждут конца отсрочки ({REVOKE_GRACE_MINUTES} мин.): {stats['scheduled']}")
    if stats.get("held"):
        parts.append(f"🛑 Не удалено, ждут подтверждения (`/sync confirm:True`): {stats['held']}")
    if stats.get("orphans"):
        parts.append(f"Клиентов в панели без записи в базе: {stats['orphans']} (см. `/audit`)")
    if stats.get("errors"):
        parts.append(f"Ошибок: {stats['errors']} (подробности в оповещениях и bot.log)")
    return "\n".join(parts)


_STAT_LABELS = (("granted", "Выдано"), ("upgraded", "Trial → платная"), ("trial", "Пробных"),
                ("revoked", "Отозвано"), ("restored", "Восстановлено"), ("scheduled", "Ждут отсрочки"),
                ("held", "Ждут подтверждения"), ("orphans", "Без записи в базе"), ("errors", "Ошибок"))


def _stats_fields(stats: Counter) -> list:
    """Ненулевые итоги сверки - полями карточки."""
    return [(label, stats[k]) for k, label in _STAT_LABELS if stats.get(k)]


def _skip(stats: Counter, reason: str) -> Counter:
    stats.update(skipped=1)
    stats["reason"] = reason
    return stats


async def find_orphans() -> dict:
    """Клиенты discord_<id> в панелях, которых нет в базе бота: {сервер: [email]}.
    Такие клиенты работают, но бот ими не управляет."""
    known = {s["email"] for s in db.list_subscriptions()}
    out = {}
    panels = [(primary.name, xui)] + [(p.name, p.api) for p in active_extras()]
    for name, api in panels:
        if not isinstance(api, XUIApi):
            continue
        emails = await api.list_emails()
        lost = sorted(e for e in emails if re.fullmatch(r"discord_\d+", e) and e not in known)
        if lost:
            out[name] = lost
    return out


async def reconcile(force_check: bool = False) -> Counter:
    """Догоняет изменения ролей, которые бот пропустил (был выключен,
    перезапускался, панель была недоступна), и сверяет базу с панелями."""
    global _last_orphan_check
    stats = Counter()
    if xui is None:
        return _skip(stats, "нет подключения к панели")
    guild = home_guild()
    if guild is None:
        if len(client.guilds) > 1:
            await notify_admin("⚠️ Бот состоит в нескольких серверах, а GUILD_ID в .env не задан. Роли не "
                               "обрабатываются, пока не указан свой сервер.", key="no_guild")
            return _skip(stats, "не задан GUILD_ID, а серверов несколько")
        return _skip(stats, "бот не видит свой сервер Discord")
    if getattr(guild, "unavailable", False):
        return _skip(stats, "сервер Discord временно недоступен")

    async with _reconcile_lock:
        all_chunked = True
        if not guild.chunked:
            try:
                await guild.chunk()
            except Exception as e:
                log.warning("Не удалось загрузить участников сервера %s: %s", guild.id, e)
                all_chunked = False
        if not any(role_kinds(r) & WATCHED_KINDS for r in guild.roles):
            # Роль переименовали/удалили - не трогаем подписки, иначе удалили бы всех.
            names = ", ".join(f"«{r}»" for r in sorted(PAID_ROLES | {TRIAL_ROLE_NAME}))
            await notify_admin(f"⚠️ Сверка пропущена: на сервере нет ни одной из ролей {names}. "
                               f"Проверьте названия или ID ролей в .env.", key="no_roles")
            return _skip(stats, "на сервере нет VPN-ролей")

        members = {str(m.id): m for m in guild.members if not m.bot}
        subs = {s["discord_id"]: s for s in db.list_subscriptions()}
        if force_check:
            _checked.clear()

        # Кому нужно что-то сделать: у кого есть роль, и у кого есть подписка.
        if api_mode():
            try:
                await check_primary_panel()
            except XUIError as e:
                log.warning("Проверка основной панели: %s", e)
        to_check = {did for did, m in members.items() if access(m) & WATCHED_KINDS}
        to_check |= {did for did in subs if did in members}
        for did in to_check:
            stats["checked"] += 1
            try:
                for action in await sync_member(members[did], quiet=True):
                    stats[action] += 1
            except Exception as e:
                stats["errors"] += 1
                await notify_admin(f"{e}", key=f"sync:{did}", level="warn", title="Сверка: ошибка", who=[did])

        # Участника нет на сервере. Только если список участников загружен полностью.
        if all_chunked:
            for did, sub in subs.items():
                if did in members:
                    continue
                async with _member_lock(did):
                    sub = db.get_subscription(did)
                    if sub is None:
                        continue
                    try:
                        result = await _revoke(sub, "left")
                        stats["revoked" if result == "deleted" else result] += 1
                    except Exception as e:
                        stats["errors"] += 1
                        await notify_admin(f"{e}. Бот повторит попытку.", key=f"sync:{did}", level="warn",
                                           title="Ушедший: VPN пока не удалён", who=[did])

        if api_mode() and (force_check or time.time() - _last_orphan_check > CHECK_TTL):
            try:
                orphans = await find_orphans()
                _last_orphan_check = time.time()
                total = sum(len(v) for v in orphans.values())
                if total:
                    stats["orphans"] = total
                    await notify_admin(
                        "Эти клиенты работают, но бот ими не управляет. Посмотреть и удалить: `/audit`.",
                        title="Клиенты без записи в базе", level="warn", key="orphans", cooldown=24 * 3600,
                        fields=[(k, f"{len(v)} шт.") for k, v in orphans.items()])
            except XUIError as e:
                log.warning("Поиск клиентов без записи в базе: %s", e)

    if bot_mode() or per_server_mode():
        try:
            await send_new_links()
        except Exception:
            log.exception("Рассылка постоянных ссылок")
    due = await process_due_revokes()
    for key in ("revoked", "errors"):
        stats[key] += due.get(key, 0)
    if _revoke_hold:
        stats["held"] = len(db.list_pending_revokes(due_before=time.time()))
    stats["scheduled"] = len(db.list_pending_revokes()) - stats.get("held", 0)
    if stats["scheduled"] <= 0:
        del stats["scheduled"]

    changed = sum(stats.get(k, 0) for k in ("granted", "upgraded", "trial", "revoked", "restored"))
    log.info("Сверка завершена: %s", dict(stats))
    if changed or stats.get("errors"):
        await notify_admin(f"Проверено участников: {stats.get('checked', 0)}", title="Сверка ролей",
                           level="warn" if stats.get("errors") else "info", fields=_stats_fields(stats))
    return stats


@tasks.loop(minutes=max(SYNC_INTERVAL_MINUTES, 1))
async def reconcile_loop():
    try:
        await reconcile()
    except Exception:
        log.exception("Ошибка периодической сверки")


@tasks.loop(minutes=1)
async def revoke_loop():
    """Раз в минуту удаляет тех, у кого закончилась отсрочка."""
    try:
        await process_due_revokes()
    except Exception:
        log.exception("Ошибка в revoke_loop")


# ---------- фоновая проверка истёкших пробных подписок ----------

def _boosty_hint() -> str:
    return f"\nОформить подписку: {BOOSTY_URL}" if BOOSTY_URL else "\nОформите подписку на Boosty."


async def _remind_trial(discord_id: str, exp_ms: int, days: int):
    user = find_member(int(discord_id))
    if user is None:
        try:
            user = await client.fetch_user(int(discord_id))
        except discord.HTTPException:
            return
    when = f"<t:{exp_ms // 1000}:R> (<t:{exp_ms // 1000}:f>)"
    await send_dm(user, f"⏳ Пробный доступ к NEXUS VPN закончится {when}.\n"
                        f"Чтобы VPN работал без перерыва, оформите подписку заранее - "
                        f"бот сразу пришлёт постоянную ссылку." + _boosty_hint())
    log.info("Напоминание о конце trial (%s дн.) отправлено %s", days, discord_id)


async def _expire_one(discord_id: str, now_ms: int):
    """Одна пробная подписка: напоминание или удаление по окончании срока."""
    member = None
    async with _member_lock(discord_id):
        sub = db.get_subscription(discord_id)
        if not sub or not sub["expiry_ms"]:
            return

        state, panel_ms = await _panel_expiry_state(sub)
        if state in ("not_started", "unknown"):
            # Не подключался - срок не начался. Панель не ответила - ничего не
            # решаем вслепую, проверим через час.
            return
        if state == "started":
            if panel_ms != sub["expiry_ms"]:
                db.update_expiry(discord_id, panel_ms)
            exp = panel_ms
        else:
            exp = sub["expiry_ms"]  # клиента в панелях нет - чистим по данным бота

        left = exp - now_ms
        if left > 0:
            flags = sub.get("reminders") or 0
            if state == "started" and left <= 86_400_000 and not flags & db.REMIND_1D:
                db.add_reminder_flag(discord_id, db.REMIND_1D | db.REMIND_2D)
                await _remind_trial(discord_id, exp, 1)
            elif state == "started" and left <= 2 * 86_400_000 and not flags & db.REMIND_2D:
                db.add_reminder_flag(discord_id, db.REMIND_2D)
                await _remind_trial(discord_id, exp, 2)
            return

        try:
            await _delete_sub(sub, reason="trial_expired")
        except XUIError as e:
            await notify_admin(f"{e}. Бот повторит попытку через час.", key=f"expire:{discord_id}",
                               level="warn", title="Пробный период: клиент не удалён", who=[discord_id])
            return

        member = find_member(int(discord_id))
        if REMOVE_TRIAL_ROLE_ON_EXPIRY and member is not None:
            roles = [r for r in member.roles if "trial" in role_kinds(r)]
            if roles:
                try:
                    await member.remove_roles(*roles, reason="Пробный период закончился")
                except discord.HTTPException as e:
                    log.warning("Не удалось снять роль Trial у %s: %s", discord_id, e)

    target = member
    if target is None:
        try:
            target = await client.fetch_user(int(discord_id))
        except discord.HTTPException:
            target = None
    if target is not None:
        try:
            await target.send(
                "Пробный период NEXUS VPN закончился, доступ отключён." + _boosty_hint() +
                "\n\nПочему вы не стали продолжать? Нажмите вариант, это займёт секунду "
                "и поможет нам сделать VPN лучше.",
                view=SurveyView(),
            )
        except discord.HTTPException:
            log.info("Не удалось написать в ЛС пользователю %s", discord_id)


@tasks.loop(hours=1)
async def check_expired():
    """Пробные подписки: напоминания за 2 дня и за 1 день, удаление по окончании.
    Срок берётся с панелей: при «Start After First Use» он идёт с первого
    подключения (на любом из серверов). Ошибка на одной подписке не должна
    останавливать задачу: tasks.loop после исключения больше не запускается."""
    try:
        if xui is None:
            return
        now_ms = int(time.time() * 1000)
        for sub in db.list_expiring():
            try:
                await _expire_one(sub["discord_id"], now_ms)
            except Exception as e:
                log.exception("Ошибка проверки срока подписки %s", sub["discord_id"])
                await notify_admin(f"{e!r}", key=f"expire_err:{sub['discord_id']}", level="error",
                                   title="Ошибка проверки срока", who=[sub["discord_id"]])
    except Exception:
        log.exception("Ошибка в check_expired")


# ---------- защита адреса подписки ----------

sub_guard = None


async def _public_ip() -> str:
    if BOT_PUBLIC_IP:
        return BOT_PUBLIC_IP
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            ip = (await http.get("https://api.ipify.org")).text.strip()
        return ip if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip) else ""
    except httpx.HTTPError as e:
        log.warning("Не удалось узнать свой IP: %s", e)
        return ""


def relay_hosts(sub_host: str) -> list:
    """Запасные точки: из SUB_RELAYS, а слово auto - адреса всех серверов из .env."""
    out = []
    for item in SUB_RELAYS_RAW:
        if item.lower() == "auto":
            for panel in [primary] + extra_panels:
                url = XUI_BASE_URL if panel is primary else panel.env.get("base_url", "")
                host = urlparse(url or "").hostname
                if host and host != sub_host and host not in out:
                    out.append(host)
        elif item != sub_host and item not in out:
            out.append(item)
    return out


async def make_sub_guard():
    """Включается в режиме подписки от бота, если включена проверка из РФ."""
    if not (bot_mode() and RF_CHECK and SUB_GUARD_MINUTES > 0):
        return None
    u = urlparse(NEXUS_LINK_BASE)
    if not u.hostname:
        return None
    port = u.port or (443 if u.scheme == "https" else 80)
    guard = SubGuard(u.hostname, port, own_ip=await _public_ip(), relays=relay_hosts(u.hostname),
                     duckdns_token=DUCKDNS_TOKEN, rf_check=rf_check.check_targets, notify=notify_admin,
                     trusted=SUB_RELAY_IPS,
                     fallback_note=("Подписчики могут пользоваться запасными ссылками серверов (SUB_PER_SERVER): "
                                    "они открываются с самих серверов и продолжают обновляться."
                                    if per_server_mode() else ""))
    if not BOT_PUBLIC_IP:
        guard.own_ip_fn = _public_ip   # IP сервера бота мог смениться - узнаём при каждой проверке
    await guard.relay_ips()
    if DUCKDNS_TOKEN and not guard.duckdns_domain:
        log.warning("DUCKDNS_TOKEN задан, но %s - не домен duckdns.org: переключать адрес бот не будет.",
                    u.hostname)
    return guard


@tasks.loop(minutes=max(SUB_GUARD_MINUTES, 1))
async def sub_guard_loop():
    try:
        if sub_guard is not None:
            await sub_guard.check()
    except Exception:
        log.exception("Ошибка проверки адреса подписки")


# ---------- копия базы вне сервера ----------

@tasks.loop(hours=24)
async def db_backup_loop():
    """Раз в сутки отправляет копию базы в закрытый канал Discord: если диск
    сервера погибнет, локальные бэкапы погибнут вместе с ним."""
    if not DB_BACKUP_WEBHOOK_URL:
        return
    tmp = db.DB_PATH + ".upload"
    try:
        await asyncio.to_thread(db.backup_to, tmp)
        with open(tmp, "rb") as f:
            data = f.read()
        name = time.strftime("subscriptions_%Y%m%d.db")
        webhook = discord.Webhook.from_url(DB_BACKUP_WEBHOOK_URL, client=client)
        await webhook.send("Копия базы бота", file=discord.File(io.BytesIO(data), filename=name),
                           username="NEXUS_VPN Backup", allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        log.exception("Не удалось отправить копию базы")
        await notify_admin(f"{e!r}", key="db_backup", level="warn", title="Копия базы не отправлена")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ---------- подключение к панелям ----------

async def _connect_primary() -> bool:
    global xui
    try:
        if XUI_API_TOKEN:
            api = await XUIApi.create(
                XUI_BASE_URL, XUI_API_TOKEN, verify_ssl=XUI_VERIFY_SSL,
                web_base_path=XUI_WEB_BASE_PATH, name=primary.name, inbound_ids=XUI_INBOUND_IDS,
            )
        else:
            api = await XUIClient.create(
                XUI_BASE_URL, XUI_USERNAME, XUI_PASSWORD,
                verify_ssl=XUI_VERIFY_SSL, web_base_path=XUI_WEB_BASE_PATH,
                static_csrf_token=XUI_STATIC_CSRF_TOKEN,
            )
    except XUIError as e:
        log.error("Не удалось подключиться к основной панели 3x-ui: %s", e)
        _last_error[primary.name] = str(e)
        return False
    xui = api
    primary.api = api
    global _primary_suspect
    _primary_suspect = None   # новая панель - проверить заново
    log.info("Подключение к 3x-ui успешно (%s).", api.login_debug_info)
    return True


_extras_lock = asyncio.Lock()


async def _connect_extras() -> list:
    """Подключает доп. серверы из настроек, которые ещё не подключены - все
    одновременно, чтобы недоступный сервер не задерживал остальные.
    Возвращает названия подключённых в этот раз."""
    if not XUI_API_TOKEN or _extras_lock.locked():
        return []
    async with _extras_lock:
        async def one(panel):
            try:
                api = await XUIApi.create(
                    panel.env["base_url"], panel.env["token"], verify_ssl=panel.env["verify_ssl"],
                    web_base_path=panel.env["web_base_path"], name=panel.name,
                    inbound_ids=panel.env["inbound_ids"],
                )
            except XUIError as e:
                log.error("Доп. сервер «%s» недоступен: %s", panel.name, e)
                _last_error[panel.name] = str(e)
                return None
            panel.api = api
            log.info("Доп. сервер «%s» подключён (%s).", panel.name, api.login_debug_info)
            return panel.name

        todo = [p for p in configured_extras() if p.api is None]
        return [n for n in await asyncio.gather(*(one(p) for p in todo)) if n]


BACKGROUND_LOOPS = {}


_down_since: dict = {}     # сервер -> когда перестал отвечать
_down_reminded: dict = {}  # сервер -> когда последний раз напоминали
_last_error: dict = {}     # сервер -> текст последней ошибки подключения
DOWN_REMIND_SEC = 6 * 3600


def _ago(seconds: float) -> str:
    m = int(seconds // 60)
    if m < 60:
        return f"{max(m, 1)} мин."
    h, m = divmod(m, 60)
    return f"{h} ч {m} мин." if h < 24 else f"{h // 24} дн. {h % 24} ч"


async def _panel_state(name: str, ok: bool, what: str):
    """Сообщает о сервере только при смене состояния (и напоминает раз в 6 часов)."""
    now = time.time()
    if ok:
        since = _down_since.pop(name, None)
        _down_reminded.pop(name, None)
        if since is not None:
            await notify_admin(f"Не был доступен {_ago(now - since)}. Отложенные действия выполняются.",
                               title=f"Сервер снова работает: {name}", level="ok")
        return
    if name not in _down_since:
        _down_since[name] = now
    elif now - _down_reminded.get(name, 0) < DOWN_REMIND_SEC:
        return
    first = name not in _down_reminded
    _down_reminded[name] = now
    reason = _last_error.get(name) or "нет ответа"
    text = what if first else f"Всё ещё не подключён ({_ago(now - _down_since[name])})."
    await notify_admin(f"{text}\nБот пробует подключиться каждую минуту.",
                       title=f"Сервер не подключён: {name}", level="error",
                       fields=[("Причина", _short_err(reason), False)])


def _short_err(text: str) -> str:
    return text if len(text) <= 300 else text[:299] + "…"


@tasks.loop(minutes=1)
async def watchdog():
    """Раз в минуту: переподключает панели, которые не удалось подключить, и
    перезапускает остановившиеся фоновые задачи."""
    try:
        if xui is None:
            ok = await _connect_primary()
            if ok:
                _checked.clear()
            await _panel_state(primary.name, ok, "Основная панель недоступна: выдача и отзыв VPN не работают.")
        else:
            await _panel_state(primary.name, True, "")
        if XUI_API_TOKEN and xui is not None:
            if any(p.api is None for p in configured_extras()):
                if await _connect_extras():
                    _checked.clear()   # досоздать клиентов и довести отложенные удаления
            for p in configured_extras():
                await _panel_state(p.name, p.api is not None,
                                   "Новые подписки создаются без этого сервера, отзыв доступа на нём "
                                   "откладывается до подключения.")
        for name, loop in BACKGROUND_LOOPS.items():
            if not loop.is_running():
                log.error("Фоновая задача %s остановилась - перезапускаю", name)
                await notify_admin(f"Задача `{name}` остановилась из-за ошибки и запущена снова.", level="warn",
                                   title="Фоновая задача перезапущена", key=f"loop:{name}")
                loop.start()
    except Exception:
        log.exception("Ошибка в watchdog")


def _harden_files():
    """Права 600 на файлы с секретами: .env, базу, лог."""
    base = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(base, ".env"), db.DB_PATH, db.DB_PATH + "-wal", db.DB_PATH + "-shm",
                 os.path.join(base, LOG_FILE) if not os.path.isabs(LOG_FILE) else LOG_FILE):
        try:
            if os.path.isfile(path):
                os.chmod(path, 0o600)
        except OSError as e:
            log.warning("Не удалось ограничить права на %s: %s", path, e)


# ---------- запуск ----------

async def _setup():
    _harden_files()
    if XUI_API_TOKEN:
        log.info("Подключаюсь к панели 3x-ui «%s» через API-токен...", primary.name)
    else:
        log.info("Подключаюсь к панели 3x-ui (headless-браузер, может занять 10-20 секунд)...")
    if await _connect_primary():
        # Доп. серверы подключаются в фоне (watchdog, сразу после запуска): если
        # какой-то из них не отвечает, бот не должен из-за этого долго стартовать.
        pass
    else:
        # Бот запускается и без панели: поддержка, рассылка и статистика работают,
        # а подключение повторяется в фоне (watchdog).
        log.error("Бот запущен без панели. Для диагностики: `python test_connection.py`.")
    for panel in extra_panels:
        if panel not in configured_extras():
            log.warning("Сервер «%s» пропущен: нужны API-токен и адрес подписок этого сервера.", panel.name)
        elif not XUI_API_TOKEN:
            log.warning("Сервер «%s» пропущен: доп. серверы работают, только если и основной "
                        "подключён через XUI_API_TOKEN.", panel.name)
    if BOT_SUBSCRIPTION and not NEXUS_LINK_BASE:
        log.error("BOT_SUBSCRIPTION=true, но NEXUS_LINK_BASE не задан: ссылки выдаются по-старому.")
        await notify_admin("Для подписки от бота нужен адрес бота `NEXUS_LINK_BASE` (как для кнопки «Добавить "
                           "в Nexus»). Пока его нет, ссылки выдаются по-старому.",
                           title="Подписка от бота не включена", level="error")
    if not XUI_VERIFY_SSL:
        log.warning("XUI_VERIFY_SSL=false: сертификат панели не проверяется, соединение можно перехватить.")

    client.add_view(TicketCloseView())  # кнопки «Закрыть обращение» после перезапуска
    client.add_view(SurveyView())       # кнопки опроса после пробного периода

    if NEXUS_LINK_BASE:
        global link_server

        def _device_linker():
            # «Войти через Discord» в Nexus (device_link.py).
            global device_linker

            def _account(discord_id):
                sub = db.get_subscription(str(discord_id))
                return (plain_user_url(sub) if sub else None), ""

            device_linker = DeviceLinker(_account, lambda: NEXUS_LINK_BASE, title=SUB_TITLE,
                                         open_url=NEXUS_LINK_OPEN_URL, trusted_ips=SUB_RELAY_IPS)
            return device_linker

        def _sub_url_for(sub_id: str):
            # Страница открывается для любой подписки из базы. Срок здесь не
            # проверяется: у неначатого пробного периода он ещё не известен, а
            # истёкшую подписку бот удаляет из базы сам. Старые кнопки (со subId)
            # в режиме бота ведут на постоянную ссылку.
            sub = db.get_subscription_by_token(sub_id) or db.get_subscription_by_sub_id(sub_id)
            return plain_user_url(sub) if sub else None

        link_server = LinkServer(_sub_url_for, host=NEXUS_LINK_HOST, port=NEXUS_LINK_PORT,
                                 cert=NEXUS_LINK_CERT, key=NEXUS_LINK_KEY,
                                 download_url=NEXUS_DOWNLOAD_URL, logo_path=AVATAR_FILE,
                                 sub_content=serve_subscription if BOT_SUBSCRIPTION else None,
                                 trusted_ips=SUB_RELAY_IPS,
                                 extra_routes=_device_linker().add_routes)
        try:
            await link_server.start()
        except Exception as e:
            # Без переходника бот работает дальше, просто кнопки не будет.
            log.error("Не удалось запустить переходник «Добавить в Nexus» на порту %s: %s",
                      NEXUS_LINK_PORT, e)
            await notify_admin(f"{e}", level="error", title="Кнопка «Добавить в Nexus» не работает")
            link_server = None

    if TEST_GUILD_ID:
        # Команды регистрируются только на этот сервер (мгновенно). Порядок
        # важен: сначала копируем в гильдию и синхронизируем, потом чистим
        # глобальный список, чтобы не было дублей.
        guild = discord.Object(id=int(TEST_GUILD_ID))
        tree.copy_global_to(guild=guild)
        await tree.sync(guild=guild)
        tree.clear_commands(guild=None)
        await tree.sync()
        log.info("Команды синхронизированы только на сервер %s (мгновенно).", TEST_GUILD_ID)
    else:
        await tree.sync()
        log.info("Команды синхронизированы глобально (применение может занять до часа).")


_started = False
READY_MARKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ready")


def _write_ready_marker():
    """Отметка «бот успешно запустился» - по ней deploy.sh понимает, что
    обновление прошло нормально."""
    try:
        with open(READY_MARKER, "w") as f:
            f.write(str(int(time.time())))
    except OSError as e:
        log.warning("Не удалось записать %s: %s", READY_MARKER, e)


@client.event
async def on_ready():
    global _started
    log.info("Бот запущен как %s", client.user)
    if _started:
        return  # on_ready повторяется после переподключений
    _started = True
    _write_ready_marker()
    if xui is not None:
        # Доп. серверы - после отметки о запуске: deploy.sh уже видит, что бот
        # работает, а сверка начнётся, когда серверы подключены (или не ответили).
        await _connect_extras()

    gid = home_guild_id()
    foreign = [g for g in client.guilds if g.id != gid]
    if gid is None:
        log.error("GUILD_ID не задан, а бот состоит в %s серверах: роли не обрабатываются.", len(client.guilds))
    elif foreign:
        await notify_admin(
            ", ".join(f"«{g.name}» (`{g.id}`)" for g in foreign[:10])
            + ". Роли и команды там не действуют. Удалите бота оттуда и выключите «Public Bot» в "
              "Developer Portal → Bot.", title="Бот на чужих серверах", level="error",
            key="foreign_guilds", cooldown=24 * 3600)

    dup = duplicate_extras()
    if dup:
        await notify_admin("Адрес панели у них тот же, что у основного сервера (XUI_BASE_URL), поэтому бот их "
                           "не использует. Проверьте блоки XUI_… и XUIn_… в .env.",
                           title="Серверы совпадают с основным: " + ", ".join(dup), level="error")

    BACKGROUND_LOOPS.update({"check_expired": check_expired, "check_sharing": check_sharing,
                             "revoke_loop": revoke_loop})
    if SYNC_INTERVAL_MINUTES > 0:
        BACKGROUND_LOOPS["reconcile_loop"] = reconcile_loop   # первый проход - сразу после запуска
    else:
        asyncio.create_task(reconcile())  # хотя бы один раз при старте
    if DB_BACKUP_WEBHOOK_URL:
        BACKGROUND_LOOPS["db_backup_loop"] = db_backup_loop
    global sub_guard
    sub_guard = await make_sub_guard()
    if sub_guard is not None:
        BACKGROUND_LOOPS["sub_guard_loop"] = sub_guard_loop
    for loop in BACKGROUND_LOOPS.values():
        if not loop.is_running():
            loop.start()
    if not watchdog.is_running():
        watchdog.start()


def _log_handler() -> logging.Handler:
    """bot.log с автоматической ротацией: файл не растёт бесконечно."""
    path = LOG_FILE if os.path.isabs(LOG_FILE) else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), LOG_FILE)
    return RotatingFileHandler(path, maxBytes=max(LOG_MAX_MB, 1) * 1024 * 1024,
                               backupCount=max(LOG_BACKUPS, 1), encoding="utf-8")


def quiet_library_logs():
    """httpx на уровне INFO пишет полный адрес каждого запроса - с секретным
    путём панели и subId подписок. В лог идут только предупреждения."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


if __name__ == "__main__":
    os.umask(0o077)   # лог, база и служебные файлы создаются доступными только владельцу
    quiet_library_logs()
    client.run(
        DISCORD_TOKEN,
        log_handler=_log_handler(),
        log_formatter=logging.Formatter("[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s",
                                        "%Y-%m-%d %H:%M:%S"),
        root_logger=True,
    )
