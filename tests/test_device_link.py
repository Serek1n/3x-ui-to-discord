"""Привязка приложения Nexus к аккаунту (device_link.py): код, подтверждение,
опрос, синхронизация, отвязка, ограничения перебора."""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(k, None)
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
import aiohttp  # noqa: E402
import db  # noqa: E402
from harness import check, run  # noqa: E402
from device_link import DeviceLinker  # noqa: E402
from link_server import LinkServer  # noqa: E402

PORT = 18631
BASE = f"http://127.0.0.1:{PORT}"
SUBS = {"42": "https://bot.example/sub/tokenA"}
srv = linker = None


def account(discord_id):
    return SUBS.get(str(discord_id)), "nick"


async def setup():
    global srv, linker
    if srv is not None:
        await srv.stop()
    db.init_db()
    linker = DeviceLinker(account, lambda: "https://bot.example:8444", title="NEXUS VPN")
    srv = LinkServer(lambda s: None, host="127.0.0.1", port=PORT, extra_routes=linker.add_routes)
    await srv.start()


async def post(http, path, data=None, token=None):
    h = {"Authorization": f"Bearer {token}"} if token else {}
    async with http.post(BASE + path, json=data or {}, headers=h) as r:
        return r.status, await r.json()


async def test_full_flow():
    async with aiohttp.ClientSession() as http:
        st, s = await post(http, "/api/link/start", {"device": "Pixel 8"})
        check(st == 200 and len(s["code"]) == 6 and s["code"].isdigit(), f"start {st} {s}")
        check(s["expires_in"] == 600 and s["kind"] == "discord", "поля start")
        st, p = await post(http, "/api/link/poll", {"poll": s["poll"]})
        check(st == 200 and p["status"] == "pending", f"до подтверждения {p}")
        check(linker.pending(s["code"]) == "Pixel 8", "название устройства")
        check(not linker.confirm("000000" if s["code"] != "000000" else "111111", "42"), "чужой код принят")
        check(linker.confirm(s["code"], "42", account="nick"), "подтверждение")
        check(not linker.confirm(s["code"], "42"), "код сработал дважды")
        st, p = await post(http, "/api/link/poll", {"poll": s["poll"]})
        check(st == 200 and p["status"] == "ok" and p["sub_url"] == SUBS["42"], f"результат {p}")
        check(p["api"] == "https://bot.example:8444" and p["account"] == "nick", "api/account")
        token = p["token"]
        st, p2 = await post(http, "/api/link/poll", {"poll": s["poll"]})
        check(st == 404, "результат отдан второй раз")
        # В базе нет самого токена.
        with db.get_conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM devices")]
        check(len(rows) == 1 and token not in str(rows), "токен лежит в базе открыто")

        st, y = await post(http, "/api/link/sync", token=token)
        check(st == 200 and y["active"] and y["sub_url"] == SUBS["42"], f"sync {y}")
        SUBS["42"] = "https://bot.example/sub/tokenB"   # перевыпуск ссылки
        st, y = await post(http, "/api/link/sync", token=token)
        check(y["sub_url"] == "https://bot.example/sub/tokenB", "новая ссылка не пришла")
        del SUBS["42"]                                   # подписка закончилась
        st, y = await post(http, "/api/link/sync", token=token)
        check(st == 200 and y["active"] is False and "sub_url" not in y, f"нет подписки {y}")
        SUBS["42"] = "https://bot.example/sub/tokenB"
        st, _ = await post(http, "/api/link/sync", token="wrong")
        check(st == 401, "чужой токен")
        st, _ = await post(http, "/api/link/sync")
        check(st == 401, "без токена")
        st, _ = await post(http, "/api/link/unlink", token=token)
        st, _ = await post(http, "/api/link/sync", token=token)
        check(st == 401, "после отвязки токен работает")


async def test_no_subscription_no_link():
    async with aiohttp.ClientSession() as http:
        st, s = await post(http, "/api/link/start", {"device": "x"})
        check(not linker.confirm(s["code"], "7"), "без подписки устройство привязано")


async def test_limits():
    async with aiohttp.ClientSession() as http:
        codes = 0
        for _ in range(35):
            st, _ = await post(http, "/api/link/start", {"device": "x"})
            codes += st == 200
        check(codes <= 30, f"кодов с одного IP: {codes}")
        polls = 0
        for _ in range(35):
            st, _ = await post(http, "/api/link/poll", {"poll": "p" * 40})
            polls += st != 429
        check(polls <= 30, f"опросов одного кода: {polls}")
    check(not any(linker.rate_code.hit("99") for _ in range(5)) and linker.rate_code.hit("99"),
          "ввод кода не ограничен")


async def test_bad_input():
    async with aiohttp.ClientSession() as http:
        async with http.post(BASE + "/api/link/poll", data=b"\xff\xfe") as r:
            check(r.status == 404, "мусор в теле")
        async with http.post(BASE + "/api/link/poll", data="x" * 10000) as r:
            check(r.status == 404, "большое тело")
    check(linker.pending("12 34-56") is None, "несуществующий код")


async def test_devices_db():
    t1 = db.add_device("5", "A")
    for i in range(12):
        db.add_device("5", f"D{i}")
    check(len(db.list_devices("5")) == db.MAX_DEVICES, "лимит устройств")
    check(db.device_by_token(t1) is None, "старое устройство не вытеснено")
    check(db.delete_devices("5") == db.MAX_DEVICES and not db.list_devices("5"), "отключить все")


run([test_full_flow, test_no_subscription_no_link, test_limits, test_bad_input, test_devices_db],
    setup=setup)
