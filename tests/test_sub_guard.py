"""Защита адреса подписки: при блокировке IP в РФ домен переключается на доступную точку."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from harness import check, run  # noqa: E402
from rf_check import RFResult  # noqa: E402
import sub_guard  # noqa: E402
from sub_guard import SubGuard  # noqa: E402

BOT, R1, R2 = "198.51.100.1", "203.0.113.10", "203.0.113.20"
OK, BLOCKED, PARTIAL = RFResult(5, 5), RFResult(0, 5), RFResult(2, 5)


class World:
    def __init__(self, dns=BOT, states=None, ddns_ok=True, names=None, dead=()):
        self.dns = dns
        self.names = names or {}
        self.dead = set(dead)       # IP без установленной точки входа
        self.states = states or {}
        self.ddns_ok = ddns_ok
        self.updates = []
        self.notes = []

    async def rf(self, targets):
        return {name: self.states.get(t.split(":")[0], OK) for name, t in targets.items()}

    async def resolve(self, host):
        return self.names.get(host, self.dns)

    async def probe(self, ip):
        return ip not in self.dead

    async def ddns(self, ip):
        if self.ddns_ok:
            self.updates.append(ip)
            self.dns = ip
        return self.ddns_ok

    async def notify(self, text, **kw):
        self.notes.append((kw.get("title"), kw.get("level"), text))


def guard(w, relays=(R1, R2), token="tok", host="nexusbot.duckdns.org", trusted=None):
    return SubGuard(host, 8444, own_ip=BOT, relays=relays, duckdns_token=token, rf_check=w.rf,
                    notify=w.notify, resolve=w.resolve, duckdns_update=w.ddns, probe=w.probe, trusted=trusted)


async def test_ok_does_nothing():
    w = World()
    g = guard(w)
    for _ in range(3):
        check(await g.check() == "ok", "")
    check(not w.updates and not w.notes, "лишние действия при доступном адресе")
    check(g.last["ip"] == BOT and g.last["status"] == "ok", g.last)


async def test_switch_after_two_blocked_checks():
    w = World(states={BOT: BLOCKED})
    g = guard(w)
    check(await g.check() == "unknown" and not w.updates, "переключил после одной проверки")
    check(await g.check() == "switched", "не переключил после второй")
    check(w.updates == [R1], f"переключил на {w.updates}")
    check(w.notes[-1][0] == "Адрес подписки переключён" and w.notes[-1][1] == "ok", w.notes)
    check(await g.check() == "ok", "после переключения новый адрес не проверен")


async def test_single_glitch_resets():
    w = World(states={BOT: BLOCKED})
    g = guard(w)
    await g.check()
    w.states = {}
    await g.check()
    w.states = {BOT: BLOCKED}
    check(await g.check() == "unknown" and not w.updates, "случайный сбой check-host вызвал переключение")


async def test_skips_blocked_relay_prefers_ok_over_partial():
    w = World(states={BOT: BLOCKED, R1: PARTIAL, R2: OK})
    g = guard(w)
    await g.check()
    await g.check()
    check(w.updates == [R2], f"выбран {w.updates}, ждали полностью доступный {R2}")


async def test_back_to_bot_when_relay_blocked():
    w = World(dns=R1, states={R1: BLOCKED})
    g = guard(w)
    await g.check()
    await g.check()
    check(w.updates == [BOT], f"не вернулся на сервер бота: {w.updates}")


async def test_all_blocked_alerts():
    w = World(states={BOT: BLOCKED, R1: BLOCKED, R2: BLOCKED})
    g = guard(w)
    await g.check()
    check(await g.check() == "stuck" and not w.updates, "")
    check(w.notes[-1][0] == "Адрес подписки: все точки заблокированы", w.notes)


async def test_without_token_only_alerts():
    w = World(states={BOT: BLOCKED})
    g = guard(w, token="")
    await g.check()
    check(await g.check() == "stuck" and not w.updates, "")
    check("SUB_RELAYS" in w.notes[-1][2], w.notes)


async def test_not_duckdns_only_alerts():
    w = World(states={BOT: BLOCKED})
    g = guard(w, host="sub.example.com")
    await g.check()
    check(await g.check() == "stuck" and not w.updates, "переключение для не-DuckDNS домена")


async def test_duckdns_refused():
    w = World(states={BOT: BLOCKED}, ddns_ok=False)
    g = guard(w)
    await g.check()
    check(await g.check() == "stuck", "")
    check(w.notes[-1][0] == "Адрес подписки не переключён", w.notes)


async def test_relays_by_domain():
    """В SUB_RELAYS можно писать домены (например, адреса панелей из .env)."""
    trusted = set()
    w = World(states={BOT: BLOCKED}, names={"nl.example.org": R1, "pl.example.org": R2})
    g = guard(w, relays=("nl.example.org", "pl.example.org"), trusted=trusted)
    await g.check()
    await g.check()
    check(w.updates == [R1], f"домен точки не разрешён: {w.updates}")
    check(trusted == {R1, R2}, f"IP точек не переданы переходнику: {trusted}")


async def test_server_without_relay_is_skipped():
    """Сервер есть в списке, но точка входа на нём не стоит - на него не переключаем."""
    w = World(states={BOT: BLOCKED}, dead={R1})
    g = guard(w)
    await g.check()
    await g.check()
    check(w.updates == [R2], f"переключил на сервер без точки входа: {w.updates}")


async def test_auto_relays_from_env():
    """SUB_RELAYS=auto - адреса всех серверов из блоков XUI_… (кроме домена подписки)."""
    from harness import load
    bot = load(extras=1, SUB_RELAYS="auto, 203.0.113.99", XUI_BASE_URL="https://fi.example.org:2053",
               XUI2_BASE_URL="https://nl.example.org:43558")[0]
    hosts = bot.relay_hosts("nexusbot.duckdns.org")
    check(hosts == ["fi.example.org", "nl.example.org", "203.0.113.99"], hosts)
    check(bot.relay_hosts("fi.example.org") == ["nl.example.org", "203.0.113.99"], "домен подписки в списке точек")


async def test_no_relay_installed_message():
    """Точка входа нигде не стоит - честное сообщение, а не «все заблокированы»."""
    w = World(states={BOT: BLOCKED}, dead={R1, R2})
    g = guard(w)
    await g.check()
    check(await g.check() == "stuck" and not w.updates, "")
    title, level, text = w.notes[-1]
    check(title == "Адрес подписки недоступен из РФ" and "не установлена ни на одном сервере" in text, w.notes[-1])
    check(level == "error", level)


async def test_fallback_makes_it_warning():
    w = World(states={BOT: BLOCKED}, dead={R1, R2})
    g = guard(w)
    g.fallback_note = "Есть запасные ссылки серверов."
    await g.check()
    await g.check()
    title, level, text = w.notes[-1]
    check(level == "warn" and "Есть запасные ссылки серверов." in text, w.notes[-1])


async def test_card_shows_domains():
    """В оповещении - домен сервера и IP, в который он сейчас разрешается."""
    w = World(states={BOT: BLOCKED}, names={"pl.example.org": R1, "nl.example.org": R2}, dead={R1, R2})
    g = guard(w, relays=("pl.example.org", "nl.example.org", "gone.example.org"))
    w.names["gone.example.org"] = ""
    await g.check()
    await g.check()
    note = w.notes[-1]
    check(note[0] == "Адрес подписки недоступен из РФ", note)
    w2 = World(states={BOT: BLOCKED}, names={"pl.example.org": R1}, dead={R1})
    fields = []

    async def capture(text, **kw):
        fields.extend(kw.get("fields") or [])
    g2 = guard(w2, relays=("pl.example.org",))
    g2.notify = capture
    await g2.check()
    await g2.check()
    check(fields and fields[0][0] == f"pl.example.org ({R1})", f"поля: {fields}")


async def test_new_ip_of_domain_is_used():
    """Сменили IP сервера (обновили домен) - следующая проверка берёт новый IP."""
    new_ip = "203.0.113.77"
    w = World(states={BOT: BLOCKED}, names={"pl.example.org": R1}, dead={R1})
    g = guard(w, relays=("pl.example.org",))
    await g.check()
    w.names["pl.example.org"] = new_ip          # IP сменили, домен обновили
    check(await g.check() == "switched" and w.updates == [new_ip], f"переключено на {w.updates}")


async def test_probe_reads_split_response():
    """Через интернет заголовки и тело ответа приходят отдельно - проверка должна дочитывать."""
    import asyncio
    import ssl
    import subprocess
    import tempfile
    d = tempfile.mkdtemp()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{d}/k.pem",
                    "-out", f"{d}/c.pem", "-days", "1", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(f"{d}/c.pem", f"{d}/k.pem")

    async def handle(reader, writer, body=b"ok"):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n")
        await writer.drain()
        await asyncio.sleep(0.3)            # тело - отдельным пакетом
        writer.write(body)
        await writer.drain()
        writer.close()

    async def bad(reader, writer):
        await handle(reader, writer, b"no")

    good_srv = await asyncio.start_server(handle, "127.0.0.1", 18631, ssl=sctx)
    bad_srv = await asyncio.start_server(bad, "127.0.0.2", 18631, ssl=sctx)
    orig = sub_guard.ssl.create_default_context
    sub_guard.ssl.create_default_context = lambda *a, **k: orig(*a, **k) if (a or k) else orig(cafile=f"{d}/c.pem")
    try:
        g = SubGuard("localhost", 18631)
        check(await g._probe("127.0.0.1") is True, f"рабочая точка не прошла: {g.probe_errors}")
        check(await g._probe("127.0.0.2") is False and "неожиданный ответ" in g.probe_errors["127.0.0.2"],
              g.probe_errors)
        check(await g._probe("127.0.0.3") is False and "127.0.0.3" in g.probe_errors, "нет причины")
    finally:
        sub_guard.ssl.create_default_context = orig
        good_srv.close()
        bad_srv.close()


async def test_relays_not_rate_limited():
    import aiohttp
    from link_server import LinkServer

    async def sub(token):
        return None
    srv = LinkServer(lambda x: None, host="127.0.0.1", port=18612, sub_content=sub, trusted_ips={"127.0.0.1"})
    await srv.start()
    try:
        async with aiohttp.ClientSession(trust_env=False) as http:
            codes = [(await http.get(f"http://127.0.0.1:18612/sub/{i:024d}")).status for i in range(40)]
    finally:
        await srv.stop()
    check(429 not in codes, "запросы через запасную точку упёрлись в лимит")


async def test_relay_script():
    import subprocess
    path = os.path.join(os.path.dirname(HERE), "deploy", "relay.sh")
    check(subprocess.run(["bash", "-n", path]).returncode == 0, "синтаксис relay.sh")
    text = open(path, encoding="utf-8").read()
    check("socat TCP-LISTEN:$PORT" in text and "DynamicUser=yes" in text, "")


sub_guard.CONFIRM_CHECKS = 2
run([test_ok_does_nothing, test_switch_after_two_blocked_checks, test_single_glitch_resets,
     test_skips_blocked_relay_prefers_ok_over_partial, test_back_to_bot_when_relay_blocked, test_all_blocked_alerts,
     test_without_token_only_alerts, test_not_duckdns_only_alerts, test_duckdns_refused, test_relays_by_domain,
     test_server_without_relay_is_skipped, test_auto_relays_from_env, test_no_relay_installed_message,
     test_fallback_makes_it_warning, test_card_shows_domains, test_new_ip_of_domain_is_used,
     test_probe_reads_split_response, test_relays_not_rate_limited,
     test_relay_script])
