"""DeployVera 状态机器人：Telegram 里发 /status，查主人的网站和订阅是不是在线。

只做公开 HTTP 检查，不登服务器、不放任何服务器密钥。
BOT_TOKEN、ALLOWED_USER_ID、SUB_URL 从环境变量读。
同时在 $PORT 上跑一个健康检查端点（GET / -> ok），满足 DeployVera 要求容器监听端口。
"""

import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0") or 0)
PORT = int(os.environ.get("PORT", "8080") or 8080)
SUB_URL = os.environ.get("SUB_URL", "")

# （名字，地址）：SUB_URL 设了就用带鉴权的订阅链接直查，否则只探 Worker 根路径
SITES = [
    ("主页", "https://jccio.com/"),
    ("电视站", "https://tv.jccio.com/"),
    ("小说站", "https://novel.jccio.com/"),
    ("音乐站", "https://music.jccio.com/"),
    ("游戏中心", "https://game.jccio.com/"),
    ("简历", "https://chenjian.cv/"),
    ("订阅", SUB_URL if SUB_URL else "https://sub-cf.jccio.com/"),
]


def check_one(name, url):
    """返回 (名字, 地址, 是否通, 状态码, 耗时毫秒, 错误信息)。"""
    t0 = time.time()
    req = urllib.request.Request(
        url, method="GET", headers={"User-Agent": "status-bot/1.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return (name, url, True, r.status, int((time.time() - t0) * 1000), "")
    except urllib.error.HTTPError as e:
        # 拿到 HTTP 响应 = 服务在线（401/403 是鉴权墙，不是挂了）
        return (name, url, True, e.code, int((time.time() - t0) * 1000), "")
    except Exception as e:
        return (name, url, False, 0, int((time.time() - t0) * 1000), str(e)[:60])


def format_status(results):
    now = time.strftime("%m-%d %H:%M", time.localtime())
    all_ok = all(r[2] for r in results)
    lines = [("✅ 全部在线 " if all_ok else "⚠️ 有服务异常 ") + now]
    for name, _url, ok, code, ms, err in results:
        if ok:
            extra = "（需鉴权）" if code in (401, 403) else ""
            icon = "✅" if code < 400 else "🟡"
            lines.append(f"{icon} {name} — {code}{extra} · {ms}ms")
        else:
            lines.append(f"❌ {name} — 不通 · {err}")
    return "\n".join(lines)


def _allowed(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if ALLOWED_USER_ID and user.id != ALLOWED_USER_ID:
        return False
    return True


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    await update.message.reply_text(
        "我是你的状态机器人。发 /status 查主页、订阅、电视站、小说站、音乐站、"
        "游戏中心是不是在线。"
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    msg = await update.message.reply_text("正在查…")
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda s: check_one(*s), SITES))
    await msg.edit_text(format_status(results))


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
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    print("机器人启动", flush=True)
    app.run_polling()


if __name__ == "__main__":
    main()
