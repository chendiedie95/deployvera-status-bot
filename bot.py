"""DeployVera 状态机器人：Telegram 里发 /status，查主人的网站、订阅和节点是不是在线。

只做公开检查，不登服务器、不放任何服务器密钥（订阅链接例外：SUB_URL
是用户自己的订阅链接，只放环境变量里，不进仓库）。
BOT_TOKEN、ALLOWED_USER_ID、SUB_URL 从环境变量读。
同时在 $PORT 上跑一个健康检查端点（GET / -> ok），满足 DeployVera 要求容器监听端口。

快捷按键：
- 底部常驻按键“📊 查状态”（回复键盘），一点就查
- 状态结果下面有“🔄 重新检查”（内联按钮）和“🌐 打开主页”（链接按钮）

定时巡查：每 5 分钟自动查一轮，某项连续 2 次不通就推一条“挂了”，
恢复了再推一条“恢复了”，平时不打扰。
"""

import asyncio
import os
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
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

# （名字，地址）：SUB_URL 设了就用带鉴权的订阅链接直查，否则只探 Worker 根路径
SITES = [
    ("主页", "https://jccio.com/"),
    ("电视站", "https://tv.jccio.com/"),
    ("小说站", "https://novel.jccio.com/"),
    ("音乐站", "https://music.jccio.com/"),
    ("游戏中心", "https://game.jccio.com/"),
    ("简历", "https://chenjian.cv/"),
]
# 节点端口直连（TCP 层，不用任何密钥）
NODES = [
    ("东京", "tokyo.jccio.com", 443),
    ("云悠", "yunyoo.jccio.com", 443),
    ("圣何塞", "sanjose.jccio.com", 443),
]

# 底部常驻快捷按键
MAIN_KEYBOARD = ReplyKeyboardMarkup([["📊 查状态"]], resize_keyboard=True)


def status_keyboard():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔄 重新检查", callback_data="refresh")],
            [InlineKeyboardButton("🌐 打开主页", url="https://jccio.com/")],
        ]
    )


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
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        days, rem = divmod(int(up), 86400)
        hours, rem = divmod(rem, 3600)
        up_str = f"{days} 天 {hours} 小时" if days else f"{hours} 小时 {rem // 60} 分"
        if mem_total and mem_avail is not None:
            mem_str = f"{(mem_total - mem_avail) / 1024:.1f}G/{mem_total / 1024:.1f}G"
        else:
            mem_str = "?"
        return (f"负载 {load:.2f} · 内存 {mem_str} · "
                f"磁盘 {du.used // (1024 ** 3)}G/{du.total // (1024 ** 3)}G · 运行 {up_str}")
    except Exception:
        return None


def format_status(sites, nodes, local=None):
    now = time.strftime("%m-%d %H:%M", time.localtime())
    all_ok = all(r["ok"] for r in sites + nodes)
    lines = [("✅ 全部在线 " if all_ok else "⚠️ 有服务异常 ") + now]
    for r in sites:
        if r["ok"]:
            extra = "（需鉴权）" if r["code"] in (401, 403) else ""
            icon = "✅" if r["code"] < 400 else "🟡"
            detail = f" · {r['detail']}" if r["detail"] else ""
            lines.append(f"{icon} {r['name']} — {r['code']}{extra} · {r['ms']}ms{detail}")
        else:
            lines.append(f"❌ {r['name']} — 不通 · {r['detail']}")
    lines.append("— 节点端口 —")
    for r in nodes:
        if r["ok"]:
            lines.append(f"✅ {r['name']} 443 — 通 · {r['ms']}ms")
        else:
            lines.append(f"❌ {r['name']} 443 — 不通 · {r['detail']}")
    if local:
        lines.append("— 本机 —")
        lines.append(local)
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
    msg = await message.reply_text("正在查…")
    sites, nodes = await asyncio.to_thread(run_all_checks)
    await msg.edit_text(format_status(sites, nodes, local_status()),
                        reply_markup=status_keyboard())


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    await update.message.reply_text(
        "我是你的状态机器人。点下面的“📊 查状态”或者发 /status，"
        "查网站、订阅和节点端口是不是在线，还能看本机负载和内存。"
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
    if update.message.text == "📊 查状态":
        await _send_status(update.message)


async def on_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _allowed(update):
        await query.answer("这个机器人是私用的")
        return
    await query.answer()
    await query.edit_message_text("正在查…")
    sites, nodes = await asyncio.to_thread(run_all_checks)
    await query.edit_message_text(format_status(sites, nodes, local_status()),
                                  reply_markup=status_keyboard())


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
    app.add_handler(CallbackQueryHandler(on_refresh, pattern="^refresh$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_button))
    print("机器人启动", flush=True)
    app.run_polling()


if __name__ == "__main__":
    main()
