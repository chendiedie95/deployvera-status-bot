"""DeployVera 状态机器人：Telegram 里发 /status，查主人的网站、订阅和节点是不是在线。

只做公开检查，不登服务器、不放任何服务器密钥（订阅链接例外：SUB_URL
是用户自己的订阅链接，只放环境变量里，不进仓库）。
BOT_TOKEN、ALLOWED_USER_ID、SUB_URL 从环境变量读。
同时在 $PORT 上跑一个健康检查端点（GET / -> ok），满足 DeployVera 要求容器监听端口。

快捷按键（底部常驻回复键盘）：
- “📊 查状态”：查全部
- “🎯 查单个”：点一个站/节点，只查它
- “📊 流量统计”：云悠流量（读 vnstat）：本周期（每月 18 号重置）+ 自这次开机以来
- “🔄 重启节点”：重启 sing-box，要点两次确认才执行
- “📋 查日志”：查 sing-box / Caddy / 机器人自己最近 6 小时的报错（journalctl）

定时巡查：每 5 分钟自动查一轮，某项连续 2 次不通就推一条“挂了”，
恢复了再推一条“恢复了”，平时不打扰。
"""

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0") or 0)
PORT = int(os.environ.get("PORT", "8080") or 8080)
SUB_URL = os.environ.get("SUB_URL", "")
WATCH_INTERVAL = int(os.environ.get("WATCH_INTERVAL", "300") or 300)

# 云悠每月流量额度（GB），只用来算“还剩多少”
YUNYOU_QUOTA_GB = 700

# （名字，地址）：SUB_URL 设了就用带鉴权的订阅链接直查，否则只探 Worker 根路径
SITES = [
    ("主页", "https://jccio.com/"),
    ("电视站", "https://tv.jccio.com/"),
    ("小说站", "https://novel.jccio.com/"),
    ("音乐站", "https://music.jccio.com/"),
    ("游戏中心", "https://game.jccio.com/"),
    ("简历", "https://chenjian.cv/"),
]
SITE_URLS = dict(SITES)
# 节点端口直连（TCP 层，不用任何密钥）
NODES = [
    ("东京", "tokyo.jccio.com", 443),
    ("云悠", "yunyoo.jccio.com", 443),
    ("圣何塞", "sanjose.jccio.com", 443),
]
NODE_ADDRS = {n: (h, p) for n, h, p in NODES}
# 关键到期日
KEY_DATES = [
    ("Hax", date(2027, 1, 6)),
    ("圣何塞", date(2027, 1, 13)),
    ("云悠", date(2027, 1, 18)),
]

# 底部常驻快捷按键
MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [["📊 查状态", "🎯 查单个"], ["📊 流量统计", "🔄 重启节点"], ["📋 查日志"]],
    resize_keyboard=True,
)


def status_keyboard():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔄 重新检查", callback_data="refresh")],
            [InlineKeyboardButton("🌐 打开主页", url="https://jccio.com/")],
        ]
    )


def pick_keyboard():
    rows = []
    items = [("site:" + n, n) for n, _ in SITES]
    items.append(("site:订阅", "订阅"))
    items += [("node:" + n, n + " 443") for n, _, _ in NODES]
    for i in range(0, len(items), 2):
        row = [InlineKeyboardButton(label, callback_data="one:" + key)
               for key, label in items[i:i + 2]]
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def one_keyboard(data):
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔄 再查这个", callback_data=data)],
            [InlineKeyboardButton("↩️ 查全部", callback_data="all")],
        ]
    )


def reboot_keyboard():
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ 确认重启", callback_data="reboot:yes"),
            InlineKeyboardButton("❌ 取消", callback_data="reboot:no"),
        ]]
    )


def logs_keyboard():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("sing-box", callback_data="logs:sing-box"),
             InlineKeyboardButton("Caddy", callback_data="logs:caddy")],
            [InlineKeyboardButton("机器人自己", callback_data="logs:status-bot")],
        ]
    )


def logs_result_keyboard(service):
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔄 再查这个", callback_data="logs:" + service)],
            [InlineKeyboardButton("↩️ 换一个", callback_data="logs:back")],
        ]
    )


LOG_SERVICES = {
    # 服务名：(systemd 单元, 关键字, 折叠关键字, 折叠说明)
    "sing-box": ("sing-box", ["ERROR", "FATAL"],
                 "processed invalid connection", "Reality 握手失败，都是探端口的无效连接"),
    "caddy": ("caddy", ['"level":"warn"', '"level":"error"'],
              "status-bot/1.0", "机器人自己的检查造成的断开"),
    "status-bot": ("status-bot", ["ERROR", "Traceback", "WARNING"], None, None),
}
LOG_LABELS = {"sing-box": "sing-box", "caddy": "Caddy", "status-bot": "机器人自己"}


def _strip_journal(ln):
    """去掉 journal 前缀，返回 (时间 "Jan 01 06:04:45", 内容)。"""
    m = re.match(r"^([A-Z][a-z]{2} \d{1,2} \d{2}:\d{2}:\d{2}) \S+ \S+: (.*)$", ln)
    if m:
        return m.group(1), m.group(2)
    return "", ln


def get_logs(service, hours=6, limit=15):
    """查某服务的报错日志。journalctl 的 -p 过滤对 sing-box/Caddy 没用
    （它们写 INFO 级日志，ERROR 只在文本里），所以按文本关键字筛。
    已知的自产噪音（机器人自己的端口检查、状态检查）单独计数折叠，不占条数。
    返回一段可直接发的文本。"""
    try:
        name, keywords, fold_key, fold_note = LOG_SERVICES[service]
        out = subprocess.run(
            ["journalctl", "-u", name, "--no-pager",
             "--since", f"{hours} hours ago", "-n", "300"],
            capture_output=True, text=True, timeout=15)
        raw = [ln for ln in out.stdout.splitlines()
               if ln.strip() and not ln.startswith("-- ")]
        hits = []
        folded = 0
        i = 0
        while i < len(raw):
            if fold_key and fold_key in raw[i]:
                folded += 1
                i += 1
                continue
            ts, msg = _strip_journal(raw[i])
            time_short = ts[7:] if len(ts) > 7 else ts  # "06:04:45"
            if service == "status-bot" and "Traceback (most recent call last):" in msg:
                # 收集整个 traceback 块，只取最后一行（异常本身）
                exc = ""
                j = i + 1
                while j < len(raw):
                    _, m2 = _strip_journal(raw[j])
                    if m2.startswith((" ", "\t", "File ")):
                        j += 1
                        continue
                    exc = m2
                    break
                hits.append(f"{time_short} Traceback: {exc or '（无详情）'}")
                i = j + 1 if exc else j
                continue
            if (service == "caddy" and msg.startswith("{")
                    and any(k in msg for k in keywords)):
                try:
                    d = json.loads(msg)
                    err = d.get("error", "")
                    line = f"{time_short} {d.get('logger', '')}: {d.get('msg', '')}"
                    if err:
                        line += f" — {err}"
                    hits.append(line[:200])
                    i += 1
                    continue
                except Exception:
                    pass
            if any(k in msg for k in keywords):
                hits.append(f"{time_short} {msg}"[:200])
            i += 1
        label = LOG_LABELS[service]
        if not hits:
            text = f"✅ {label} 最近 {hours} 小时没有报错"
        else:
            shown = hits[-limit:]
            text = (f"{label} 最近 {hours} 小时报错（{len(hits)} 条，最新 {len(shown)} 条）：\n"
                    + "\n".join(shown))
        if folded:
            text += f"\n（另有 {folded} 条 {fold_note}，已折叠）"
        return text[:3800]
    except Exception as e:
        return f"查日志失败：{e}"


def check_site(name, url):
    """返回 dict：key/name/ok/code/ms/detail。"""
    t0 = time.time()
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "status-bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return {"key": "site:" + name, "name": name, "ok": True,
                    "code": r.status, "ms": int((time.time() - t0) * 1000), "detail": ""}
    except urllib.error.HTTPError as e:
        # 拿到 HTTP 响应 = 服务在线（401/403 是鉴权墙，不是挂了）
        return {"key": "site:" + name, "name": name, "ok": True,
                "code": e.code, "ms": int((time.time() - t0) * 1000), "detail": ""}
    except Exception as e:
        return {"key": "site:" + name, "name": name, "ok": False,
                "code": 0, "ms": int((time.time() - t0) * 1000), "detail": str(e)[:60]}


def check_subscription():
    """订阅检查：有 SUB_URL 就拉文件数节点，否则只探 Worker 根路径。"""
    t0 = time.time()
    if SUB_URL:
        # urllib 处理不了带 user:pass@ 的 URL（会报 nonnumeric port），
        # 先把鉴权拆出来放 Authorization 头里，用干净的 URL 请求
        try:
            from urllib.parse import urlsplit
            import base64
            parts = urlsplit(SUB_URL)
            clean = parts._replace(netloc=parts.hostname + (f":{parts.port}" if parts.port else "")).geturl()
            headers = {"User-Agent": "status-bot/1.0"}
            if parts.username:
                creds = base64.b64encode(f"{parts.username}:{parts.password or ''}".encode()).decode()
                headers["Authorization"] = "Basic " + creds
        except Exception:
            clean, headers = SUB_URL, {"User-Agent": "status-bot/1.0"}
        req = urllib.request.Request(clean, method="GET", headers=headers)
        last_err = None
        for _attempt in range(2):  # 沙箱/网络偶尔半路断流，重试一次
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    text = r.read().decode("utf-8", "ignore")
                    n = text.count("type: vless") + text.count("type: hysteria2")
                    detail = f"{n} 个节点" if n else ""
                    return {"key": "site:订阅", "name": "订阅", "ok": True,
                            "code": r.status, "ms": int((time.time() - t0) * 1000), "detail": detail}
            except urllib.error.HTTPError as e:
                return {"key": "site:订阅", "name": "订阅", "ok": True,
                        "code": e.code, "ms": int((time.time() - t0) * 1000), "detail": ""}
            except Exception as e:
                last_err = e
        return {"key": "site:订阅", "name": "订阅", "ok": False,
                "code": 0, "ms": int((time.time() - t0) * 1000), "detail": str(last_err)[:60] if last_err else ""}
    return check_site("订阅", "https://sub-cf.jccio.com/")


def check_port(name, host, port):
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=5):
            return {"key": "node:" + name, "name": name, "ok": True,
                    "code": 0, "ms": int((time.time() - t0) * 1000), "detail": ""}
    except Exception as e:
        return {"key": "node:" + name, "name": name, "ok": False,
                "code": 0, "ms": int((time.time() - t0) * 1000), "detail": str(e)[:60]}


def check_one(kind, name):
    if kind == "site":
        if name == "订阅":
            return check_subscription()
        return check_site(name, SITE_URLS[name])
    host, port = NODE_ADDRS[name]
    return check_port(name, host, port)


def run_all_checks():
    with ThreadPoolExecutor(max_workers=10) as ex:
        site_futures = [ex.submit(check_site, n, u) for n, u in SITES]
        sub_future = ex.submit(check_subscription)
        node_futures = [ex.submit(check_port, n, h, p) for n, h, p in NODES]
        sites = [f.result() for f in site_futures] + [sub_future.result()]
        nodes = [f.result() for f in node_futures]
    return sites, nodes


def local_status():
    """本机状态（负载/内存/磁盘/运行时间），读不到就返回 None。"""
    try:
        load = os.getloadavg()[0]
        mem_total = mem_avail = None
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1]) // 1024
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1]) // 1024
        du = shutil.disk_usage("/")
        up = uptime_str()
        if mem_total and mem_avail is not None:
            mem_str = f"{(mem_total - mem_avail) / 1024:.1f}G/{mem_total / 1024:.1f}G"
        else:
            mem_str = "?"
        return (f"负载 {load:.2f} · 内存 {mem_str} · "
                f"磁盘 {du.used // (1024 ** 3)}G/{du.total // (1024 ** 3)}G · 运行 {up or '?'}")
    except Exception:
        return None


def _fmt_gb(nbytes):
    g = nbytes / (1024 ** 3)
    return f"{g:.1f}GB" if g < 100 else f"{g:.0f}GB"


def cycle_bounds(today):
    """流量周期：每月 18 号重置。返回 (周期开始, 周期结束)。"""
    if today.day >= 18:
        start = today.replace(day=18)
    else:
        if today.month == 1:
            start = today.replace(year=today.year - 1, month=12, day=18)
        else:
            start = today.replace(month=today.month - 1, day=18)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1, day=17)
    else:
        end = start.replace(month=start.month + 1, day=17)
    return start, end


def parse_traffic_cycle(json_text):
    """从 vnstat --json d 的日数据里算本周期（18 号起）流量。
    返回 (开始, 结束, 入站字节, 出站字节, 合计字节, 剩余字节)，算不出返回 None。"""
    try:
        data = json.loads(json_text)
        ifaces = data.get("interfaces") or []
        if not ifaces:
            return None

        def total(iface):
            t = iface.get("traffic", {}).get("total", {})
            return t.get("rx", 0) + t.get("tx", 0)

        iface = max(ifaces, key=total)
        today = date.today()
        start, end = cycle_bounds(today)
        rx = tx = 0
        for m in iface.get("traffic", {}).get("day", []):
            dd = m.get("date", {})
            try:
                day = date(dd["year"], dd["month"], dd["day"])
            except Exception:
                continue
            if start <= day <= today:
                rx += m.get("rx", 0)
                tx += m.get("tx", 0)
        used = rx + tx
        left = YUNYOU_QUOTA_GB * (1024 ** 3) - used
        return (start, end, rx, tx, used, left)
    except Exception:
        return None


def boot_traffic():
    """自这次开机以来的流量（/proc/net/dev 计数器），返回 (入站字节, 出站字节)。"""
    try:
        best = None
        with open("/proc/net/dev") as f:
            for line in f:
                if ":" not in line:
                    continue
                name, rest = line.split(":", 1)
                if name.strip() == "lo":
                    continue
                parts = rest.split()
                rx, tx = int(parts[0]), int(parts[8])
                if best is None or rx + tx > best[0] + best[1]:
                    best = (rx, tx)
        return best
    except Exception:
        return None


def uptime_str():
    try:
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        days, rem = divmod(int(up), 86400)
        hours, rem = divmod(rem, 3600)
        return f"{days} 天 {hours} 小时" if days else f"{hours} 小时 {rem // 60} 分"
    except Exception:
        return None


def traffic_status():
    """流量：两行——本周期（每月 18 号重置）+ 自这次开机以来。
    两部分各自独立算，vnstat 没有也不影响开机那行；都算不出才返回 None。"""
    lines = []
    try:
        vnstat = shutil.which("vnstat") or "/usr/bin/vnstat"
        out = subprocess.run([vnstat, "--json", "d"], capture_output=True,
                             text=True, timeout=10)
        parsed = parse_traffic_cycle(out.stdout)
        if parsed:
            start, end, rx, tx, used, left = parsed
            lines.append(f"本周期（{start.month}月{start.day}日–{end.month}月{end.day}日）"
                         f"已用 {_fmt_gb(used)}（入站 {_fmt_gb(rx)} / 出站 {_fmt_gb(tx)}）"
                         f"，剩约 {_fmt_gb(left)}（{YUNYOU_QUOTA_GB}GB/周期）")
    except Exception:
        pass
    try:
        boot = boot_traffic()
        up = uptime_str()
        if boot and up:
            lines.append(f"开机 {up}以来：{_fmt_gb(boot[0] + boot[1])}"
                         f"（入站 {_fmt_gb(boot[0])} / 出站 {_fmt_gb(boot[1])}）")
    except Exception:
        pass
    return "\n".join(lines) if lines else None


def dates_status():
    """关键到期日。"""
    today = date.today()
    lines = []
    for name, d in KEY_DATES:
        n = (d - today).days
        if n > 0:
            lines.append(f"{name}：{d.month}月{d.day}日（还剩 {n} 天）")
        elif n == 0:
            lines.append(f"{name}：{d.month}月{d.day}日（今天到期）")
        else:
            lines.append(f"{name}：{d.month}月{d.day}日（已过期 {-n} 天）")
    return lines


def do_restart():
    """重启 sing-box，返回 (成功与否, 说明)。"""
    try:
        subprocess.run(["systemctl", "restart", "sing-box"], capture_output=True,
                       text=True, timeout=30)
    except Exception as e:
        return False, f"重启命令没跑起来：{str(e)[:60]}"
    time.sleep(3)
    try:
        r = subprocess.run(["systemctl", "is-active", "sing-box"], capture_output=True,
                           text=True, timeout=10)
        state = r.stdout.strip()
    except Exception as e:
        return False, f"查不到状态：{str(e)[:60]}"
    if state != "active":
        return False, f"服务状态是 {state}，没起来"
    try:
        with socket.create_connection(("127.0.0.1", 443), timeout=5):
            pass
        return True, "状态 active，443 端口通"
    except Exception as e:
        return False, f"服务 active 但 443 不通：{str(e)[:60]}"


def gather_status():
    sites, nodes = run_all_checks()
    return sites, nodes, local_status(), traffic_status(), dates_status()


def _format_one_line(r):
    if r["key"].startswith("node:"):
        if r["ok"]:
            return f"✅ {r['name']} 443 — 通 · {r['ms']}ms"
        return f"❌ {r['name']} 443 — 不通 · {r['detail']}"
    if r["ok"]:
        extra = "（需鉴权）" if r["code"] in (401, 403) else ""
        icon = "✅" if r["code"] < 400 else "🟡"
        detail = f" · {r['detail']}" if r["detail"] else ""
        return f"{icon} {r['name']} — {r['code']}{extra} · {r['ms']}ms{detail}"
    return f"❌ {r['name']} — 不通 · {r['detail']}"


def format_status(sites, nodes, local=None, traffic=None, dates=None):
    now = time.strftime("%m-%d %H:%M", time.localtime())
    all_ok = all(r["ok"] for r in sites + nodes)
    lines = [("✅ 全部在线 " if all_ok else "⚠️ 有服务异常 ") + now]
    for r in sites:
        lines.append(_format_one_line(r))
    lines.append("— 节点端口 —")
    for r in nodes:
        lines.append(_format_one_line(r))
    if local:
        lines.append("— 本机 —")
        lines.append(local)
    if traffic:
        lines.append("— 流量 —")
        lines.extend(traffic.split("\n"))
    if dates:
        lines.append("— 到期 —")
        lines.extend(dates)
    return "\n".join(lines)


# ---- 定时巡查 ----
_watch_state = {}


def diff_alerts(results):
    """对照上轮状态，返回本轮要推的提醒（挂了：连续 2 次不通；恢复了：立即推）。"""
    alerts = []
    for r in results:
        st = _watch_state.get(r["key"], {"fails": 0, "alerted": False})
        if r["ok"]:
            if st["alerted"]:
                alerts.append(f"✅ {r['name']}恢复了")
                st["alerted"] = False
            st["fails"] = 0
        else:
            st["fails"] += 1
            if st["fails"] >= 2 and not st["alerted"]:
                alerts.append(f"⚠️ {r['name']}挂了（连续 {st['fails']} 次不通）")
                st["alerted"] = True
        _watch_state[r["key"]] = st
    return alerts


async def watch_loop(app):
    if not ALLOWED_USER_ID:
        return
    await asyncio.sleep(60)
    while True:
        try:
            sites, nodes = await asyncio.to_thread(run_all_checks)
            now = time.strftime("%m-%d %H:%M", time.localtime())
            for a in diff_alerts(sites + nodes):
                try:
                    await app.bot.send_message(chat_id=ALLOWED_USER_ID, text=a + " " + now)
                except Exception as e:
                    print("巡查推送失败:", e, flush=True)
        except Exception as e:
            print("巡查出错:", e, flush=True)
        await asyncio.sleep(WATCH_INTERVAL)


async def post_init(app):
    asyncio.create_task(watch_loop(app))


def _allowed(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if ALLOWED_USER_ID and user.id != ALLOWED_USER_ID:
        return False
    return True


async def _send_status(message):
    # Telegram 不让编辑带底部常驻按键（ReplyKeyboardMarkup）的消息，
    # 所以“正在查…”不带按键发；编辑失败就删了重发一条。
    msg = await message.reply_text("正在查…")
    sites, nodes, local, traffic, dates = await asyncio.to_thread(gather_status)
    text = format_status(sites, nodes, local, traffic, dates)
    try:
        await msg.edit_text(text, reply_markup=status_keyboard())
    except BadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        try:
            await msg.delete()
        except Exception:
            pass
        await message.reply_text(text, reply_markup=status_keyboard())


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    await update.message.reply_text(
        "我是你的状态机器人。底部按键：查状态（查全部）、查单个（点一个站只查它）、"
        "流量统计、重启节点（要点两次确认）、查日志。"
        "我每 5 分钟自动巡查一次，哪个挂了、恢复了会推你。",
        reply_markup=MAIN_KEYBOARD,
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    await _send_status(update.message)


async def on_text_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    t = update.message.text
    if t == "📊 查状态":
        await _send_status(update.message)
    elif t == "🎯 查单个":
        await update.message.reply_text("点一个，只查它：",
                                        reply_markup=pick_keyboard())
    elif t == "📊 流量统计":
        tr = await asyncio.to_thread(traffic_status)
        await update.message.reply_text(
            tr if tr else "查不到流量数据（这台机器上没有 vnstat）",
            reply_markup=MAIN_KEYBOARD)
    elif t == "🔄 重启节点":
        await update.message.reply_text(
            "重启 sing-box 会断开几秒，正在用的连接会掉一下，确定吗？",
            reply_markup=reboot_keyboard())
    elif t == "📋 查日志":
        await update.message.reply_text("查哪个的报错（最近 6 小时）：",
                                        reply_markup=logs_keyboard())


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _allowed(update):
        await query.answer("这个机器人是私用的")
        return
    data = query.data
    if data == "refresh":
        await query.answer()
        await query.edit_message_text("正在查…")
        sites, nodes, local, traffic, dates = await asyncio.to_thread(gather_status)
        await query.edit_message_text(format_status(sites, nodes, local, traffic, dates),
                                      reply_markup=status_keyboard())
    elif data == "all":
        await query.answer()
        await query.edit_message_text("正在查…")
        sites, nodes, local, traffic, dates = await asyncio.to_thread(gather_status)
        await query.edit_message_text(format_status(sites, nodes, local, traffic, dates),
                                      reply_markup=status_keyboard())
    elif data.startswith("one:"):
        await query.answer()
        _, kind, name = data.split(":", 2)
        await query.edit_message_text("正在查…")
        try:
            r = await asyncio.to_thread(check_one, kind, name)
        except Exception as e:
            r = {"key": kind + ":" + name, "name": name, "ok": False,
                 "code": 0, "ms": 0, "detail": str(e)[:60]}
        now = time.strftime("%m-%d %H:%M", time.localtime())
        await query.edit_message_text(_format_one_line(r) + "  " + now,
                                      reply_markup=one_keyboard(data))
    elif data == "reboot:yes":
        await query.answer()
        await query.edit_message_text("正在重启 sing-box…")
        ok, detail = await asyncio.to_thread(do_restart)
        if ok:
            await query.edit_message_text(f"✅ sing-box 已重启，{detail}")
        else:
            await query.edit_message_text(f"❌ 重启失败：{detail}")
    elif data == "reboot:no":
        await query.answer()
        await query.edit_message_text("已取消，没动。")
    elif data == "logs:back":
        await query.answer()
        await query.edit_message_text("查哪个的报错（最近 6 小时）：",
                                      reply_markup=logs_keyboard())
    elif data.startswith("logs:"):
        await query.answer()
        service = data.split(":", 1)[1]
        if service not in LOG_SERVICES:
            return
        await query.edit_message_text("正在查日志…")
        text = await asyncio.to_thread(get_logs, service)
        await query.edit_message_text(text, reply_markup=logs_result_keyboard(service))


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def serve_health():
    ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler).serve_forever()


def main():
    threading.Thread(target=serve_health, daemon=True).start()
    if not BOT_TOKEN:
        print("BOT_TOKEN 未设置，机器人不启动，只跑健康检查端口", flush=True)
        threading.Event().wait()
        return
    if not ALLOWED_USER_ID:
        print("警告：ALLOWED_USER_ID 未设置，任何人都能用这个机器人", flush=True)
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_button))
    print("机器人启动", flush=True)
    app.run_polling()


if __name__ == "__main__":
    main()
