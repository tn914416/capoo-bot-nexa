# Discord + Gemini AI 聊天機器人 v2
# 功能：
# - AI 聊天：私訊直接回；頻道裡 @提及才回；!reset 清除該頻道記憶
# - 定時提醒：!提醒 30分鐘後 喝水 / !提醒 15:30 開會 / !提醒 每天08:00 吃藥
#             !提醒清單 / !取消提醒 編號
# - 網站監測：!監測 https://example.com（每 5 分鐘檢查，掛掉/恢復時通知）
#             !監測清單 / !取消監測 編號
# - !help 查看說明
# 設定方式：環境變數或同目錄的 .env 檔案
#   DISCORD_TOKEN   Discord bot 的 token（必填）
#   GEMINI_API_KEY  Google AI Studio 的免費 API key（必填）
#   GEMINI_MODEL    模型名稱（選填，預設 gemini-3.5-flash-lite）
#   BOT_SYSTEM_PROMPT  自訂人設（選填）
#   BOT_ROLE        primary（預設，正常登入 Discord）或 standby
#                   （只跑 /health 保活、不登入 Discord，避免和主機
#                    同 token 雙開造成重複回覆；要接手時改回 primary）
#   PORT            /health 監聽埠（Render 會自動給；預設 10000）
#   DATABASE_URL    選填。設定後提醒/監測資料存外部 Postgres
#                   （如 Neon 免費版），Render 重啟也不會消失；
#                   未設定則存本機 JSON（Render 上重啟會消失）

import asyncio
import json
import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from aiohttp import web
import discord
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
SYSTEM_PROMPT = os.getenv(
    "BOT_SYSTEM_PROMPT",
    "你是一個友善、樂於助人的 AI 助手。請用繁體中文回答，語氣自然親切；"
    "回答以簡潔清楚為主，除非使用者要求詳細說明。",
).strip()

MAX_HISTORY_MESSAGES = 24          # 每頻道保留的訊息數（user+model），避免 context 膨脹
MONITOR_INTERVAL_MINUTES = 5       # 網站監測檢查間隔
MAX_REMINDERS_PER_USER = 50
MAX_MONITORS = 20
TZ = timezone(timedelta(hours=8))  # Asia/Taipei（無夏令時間）

BOT_ROLE = os.getenv("BOT_ROLE", "primary").strip().lower()
PORT = int(os.getenv("PORT", "10000"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if BOT_ROLE not in ("primary", "standby"):
    raise SystemExit("BOT_ROLE 只能是 primary 或 standby。")
if BOT_ROLE == "primary" and (not DISCORD_TOKEN or not GEMINI_API_KEY):
    raise SystemExit(
        "缺少設定：請先設定 DISCORD_TOKEN 和 GEMINI_API_KEY"
        "（放在 .env 檔案，或主機面板的 Startup / 環境變數裡）。"
    )

BASE_DIR = Path(__file__).resolve().parent
REMINDERS_FILE = BASE_DIR / "reminders.json"
MONITORS_FILE = BASE_DIR / "monitors.json"


def _db_load(key, default):
    import psycopg
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS capoo_kv "
            "(k TEXT PRIMARY KEY, v JSONB NOT NULL)")
        row = conn.execute(
            "SELECT v FROM capoo_kv WHERE k = %s", (key,)).fetchone()
        conn.commit()
    return row[0] if row else default


def _db_save(key, data):
    import psycopg
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS capoo_kv "
            "(k TEXT PRIMARY KEY, v JSONB NOT NULL)")
        conn.execute(
            "INSERT INTO capoo_kv (k, v) VALUES (%s, %s::jsonb) "
            "ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
            (key, json.dumps(data, ensure_ascii=False)))
        conn.commit()


def load_json(path, default):
    if DATABASE_URL:
        try:
            return _db_load(path.name, default)
        except Exception as e:
            print(f"外部資料庫讀取失敗，改用本機檔案：{e.__class__.__name__}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    if DATABASE_URL:
        try:
            _db_save(path.name, data)
            return
        except Exception as e:
            print(f"外部資料庫寫入失敗，改存本機檔案：{e.__class__.__name__}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


reminders = load_json(REMINDERS_FILE, [])  # [{id,user_id,channel_id,text,fire_at,daily}]
monitors = load_json(MONITORS_FILE, [])    # [{id,url,channel_id,added_by,state,down_since}]

intents = discord.Intents.default()
intents.message_content = True  # 記得也要在 Discord Developer Portal 裡開啟這個 intent
client = discord.Client(intents=intents)
histories = defaultdict(lambda: deque(maxlen=MAX_HISTORY_MESSAGES))

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

HELP_TEXT = (
    "我是咖波小幫手，可以這樣用我：\n"
    "💬 **聊天**：私訊我，或在頻道 @我\n"
    "⏰ **提醒**：`!提醒 30分鐘後 喝水`、`!提醒 15:30 開會`、`!提醒 每天08:00 吃藥`\n"
    "　　`!提醒清單` 看你的提醒，`!取消提醒 編號` 取消\n"
    "🌐 **網站監測**：`!監測 https://example.com`（每 5 分鐘檢查，掛掉/恢復會通知）\n"
    "　　`!監測清單`、`!取消監測 編號`\n"
    "🧹 `!reset` 清除這個頻道的聊天記憶"
)


# ---------------- AI 聊天 ----------------

class GeminiError(Exception):
    pass


async def ask_gemini(channel_id: int, user_text: str) -> str:
    history = histories[channel_id]
    contents = list(history) + [{"role": "user", "parts": [{"text": user_text}]}]
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {"maxOutputTokens": 1024, "temperature": 0.7},
    }
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            GEMINI_URL.format(model=GEMINI_MODEL), json=payload, headers=headers
        ) as resp:
            data = await resp.json(content_type=None)
            if resp.status == 429:
                raise GeminiError("免費額度目前忙碌中（429），等一兩分鐘再試一次。")
            if resp.status != 200:
                msg = (
                    data.get("error", {}).get("message", "")
                    if isinstance(data, dict)
                    else ""
                )
                raise GeminiError(f"Gemini 回傳錯誤（{resp.status}）：{msg[:200]}")

    candidates = data.get("candidates") or []
    text = ""
    if candidates:
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        return "（這次 Gemini 沒有產生回覆，可能是內容被安全過濾擋下了，換個說法再試試。）"

    history.append({"role": "user", "parts": [{"text": user_text}]})
    history.append({"role": "model", "parts": [{"text": text}]})
    return text


def split_message(text: str, limit: int = 1900):
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


# ---------------- 定時提醒 ----------------

RELATIVE_RE = re.compile(r"^(\d+)\s*(分鐘|分|小時|時|天)後\s*(.+)$", re.S)
DAILY_RE = re.compile(r"^每天\s*(\d{1,2})[:：](\d{2})\s*(.+)$", re.S)
CLOCK_RE = re.compile(r"^(\d{1,2})[:：](\d{2})\s*(.+)$", re.S)
UNIT_SECONDS = {"分鐘": 60, "分": 60, "小時": 3600, "時": 3600, "天": 86400}


def next_daily_epoch(hh: int, mm: int, now: datetime = None) -> float:
    now = now or datetime.now(TZ)
    candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate.timestamp()


def parse_reminder(arg: str):
    """解析提醒指令參數。成功回傳 dict（text, fire_at, daily），失敗回傳 None。"""
    arg = arg.strip()
    m = DAILY_RE.match(arg)
    if m:
        hh, mm, text = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        if hh > 23 or mm > 59 or not text:
            return None
        return {"text": text, "daily": f"{hh:02d}:{mm:02d}",
                "fire_at": next_daily_epoch(hh, mm)}
    m = RELATIVE_RE.match(arg)
    if m:
        amount, unit, text = int(m.group(1)), m.group(2), m.group(3).strip()
        if amount <= 0 or not text:
            return None
        return {"text": text, "daily": None,
                "fire_at": time.time() + amount * UNIT_SECONDS[unit]}
    m = CLOCK_RE.match(arg)
    if m:
        hh, mm, text = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        if hh > 23 or mm > 59 or not text:
            return None
        return {"text": text, "daily": None, "fire_at": next_daily_epoch(hh, mm)}
    return None


def fmt_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, TZ).strftime("%m/%d %H:%M")


async def deliver_reminder(r: dict):
    text = f"<@{r['user_id']}> ⏰ 提醒：{r['text']}"
    channel = client.get_channel(r["channel_id"])
    try:
        if channel is not None:
            await channel.send(text)
            return
        raise RuntimeError("channel not found")
    except Exception:
        try:
            user = await client.fetch_user(r["user_id"])
            await user.send(f"⏰ 提醒：{r['text']}")
        except Exception:
            pass


@tasks.loop(seconds=20)
async def reminder_loop():
    now = time.time()
    changed = False
    for r in list(reminders):
        if r.get("fire_at") and now >= r["fire_at"]:
            await deliver_reminder(r)
            if r.get("daily"):
                hh, mm = map(int, r["daily"].split(":"))
                r["fire_at"] = next_daily_epoch(hh, mm)
            else:
                reminders.remove(r)
            changed = True
    if changed:
        save_json(REMINDERS_FILE, reminders)


# ---------------- 網站監測 ----------------

async def check_site(url: str):
    headers = {"User-Agent": "Mozilla/5.0 (compatible; CapooBot/2.0)"}
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(
                timeout=timeout, headers=headers, trust_env=True) as s:
            async with s.get(url, allow_redirects=True) as resp:
                return resp.status < 500, f"HTTP {resp.status}"
    except Exception as e:
        return False, e.__class__.__name__


async def notify_channel(monitor: dict, text: str):
    channel = client.get_channel(monitor["channel_id"])
    if channel is not None:
        try:
            await channel.send(text)
        except Exception:
            pass


@tasks.loop(minutes=MONITOR_INTERVAL_MINUTES)
async def monitor_loop():
    changed = False
    for m in monitors:
        ok, detail = await check_site(m["url"])
        new_state = "up" if ok else "down"
        old_state = m.get("state")
        if old_state is None:
            m["state"] = new_state
            m["down_since"] = None if ok else time.time()
            changed = True
        elif new_state != old_state:
            m["state"] = new_state
            changed = True
            if new_state == "down":
                m["down_since"] = time.time()
                await notify_channel(m, f"🔴 網站掛了：{m['url']}（{detail}）")
            else:
                mins = int((time.time() - (m.get("down_since") or time.time())) / 60)
                m["down_since"] = None
                await notify_channel(
                    m, f"🟢 網站恢復了：{m['url']}（停機約 {mins} 分鐘）")
    if changed:
        save_json(MONITORS_FILE, monitors)


# ---------------- 指令處理 ----------------

COMMANDS = {
    "!help", "!說明", "!指令", "!reset", "重置對話",
    "!提醒", "!提醒清單", "!取消提醒",
    "!監測", "!監測清單", "!取消監測",
}


def next_id(items) -> int:
    return max((i["id"] for i in items), default=0) + 1


async def handle_command(message: discord.Message, cmd: str, arg: str) -> bool:
    """處理指令；回傳 True 表示已處理。"""
    if cmd in ("!help", "!說明", "!指令"):
        await message.reply(HELP_TEXT)
        return True

    if cmd in ("!reset", "重置對話"):
        histories.pop(message.channel.id, None)
        await message.reply("好，這個頻道的對話記憶已清除，我們重新開始。")
        return True

    if cmd == "!提醒":
        mine = [r for r in reminders if r["user_id"] == message.author.id]
        if len(mine) >= MAX_REMINDERS_PER_USER:
            await message.reply(f"你的提醒已經有 {MAX_REMINDERS_PER_USER} 個了，先取消一些吧。")
            return True
        parsed = parse_reminder(arg)
        if not parsed:
            await message.reply(
                "格式看不懂，試試：`!提醒 30分鐘後 喝水`、`!提醒 15:30 開會`、"
                "或 `!提醒 每天08:00 吃藥`")
            return True
        r = {"id": next_id(reminders), "user_id": message.author.id,
             "channel_id": message.channel.id, **parsed}
        reminders.append(r)
        save_json(REMINDERS_FILE, reminders)
        if r["daily"]:
            await message.reply(f"好，每天 {r['daily']} 提醒你：{r['text']}（編號 {r['id']}）")
        else:
            await message.reply(f"好，{fmt_time(r['fire_at'])} 提醒你：{r['text']}（編號 {r['id']}）")
        return True

    if cmd == "!提醒清單":
        mine = [r for r in reminders if r["user_id"] == message.author.id]
        if not mine:
            await message.reply("你目前沒有任何提醒。用 `!提醒 30分鐘後 喝水` 新增一個吧。")
        else:
            lines = []
            for r in mine:
                when = f"每天 {r['daily']}" if r.get("daily") else fmt_time(r["fire_at"])
                lines.append(f"#{r['id']}　{when}　{r['text']}")
            await message.reply("你的提醒：\n" + "\n".join(lines))
        return True

    if cmd == "!取消提醒":
        try:
            rid = int(arg)
        except ValueError:
            await message.reply("用法：`!取消提醒 編號`（編號用 `!提醒清單` 查）")
            return True
        target = next((r for r in reminders
                       if r["id"] == rid and r["user_id"] == message.author.id), None)
        if not target:
            await message.reply(f"找不到編號 {rid} 的提醒（或那不是你的）。")
        else:
            reminders.remove(target)
            save_json(REMINDERS_FILE, reminders)
            await message.reply(f"已取消提醒 #{rid}：{target['text']}")
        return True

    if cmd == "!監測":
        url = arg.strip()
        if not url:
            await message.reply("用法：`!監測 https://example.com`")
            return True
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        if len(monitors) >= MAX_MONITORS:
            await message.reply(f"監測清單已滿（{MAX_MONITORS} 個），先取消一些吧。")
            return True
        if any(m["url"] == url and m["channel_id"] == message.channel.id
               for m in monitors):
            await message.reply(f"這個頻道已經在監測 {url} 了。")
            return True
        async with message.channel.typing():
            ok, detail = await check_site(url)
        m = {"id": next_id(monitors), "url": url,
             "channel_id": message.channel.id, "added_by": message.author.id,
             "state": "up" if ok else "down",
             "down_since": None if ok else time.time()}
        monitors.append(m)
        save_json(MONITORS_FILE, monitors)
        status = "🟢 正常" if ok else "🔴 連不上"
        await message.reply(
            f"開始監測 {url}（編號 {m['id']}），目前狀態：{status}（{detail}）。"
            f"每 {MONITOR_INTERVAL_MINUTES} 分鐘檢查一次，掛掉或恢復時會在這裡通知。")
        return True

    if cmd == "!監測清單":
        here = [m for m in monitors if m["channel_id"] == message.channel.id]
        if not here:
            await message.reply("這個頻道目前沒有監測任何網站。用 `!監測 https://example.com` 新增。")
        else:
            lines = []
            for m in here:
                icon = "🟢" if m.get("state") == "up" else "🔴"
                lines.append(f"#{m['id']}　{icon}　{m['url']}")
            await message.reply("這個頻道監測中的網站：\n" + "\n".join(lines))
        return True

    if cmd == "!取消監測":
        try:
            mid = int(arg)
        except ValueError:
            await message.reply("用法：`!取消監測 編號`（編號用 `!監測清單` 查）")
            return True
        target = next((m for m in monitors if m["id"] == mid and (
            m["channel_id"] == message.channel.id
            or m["added_by"] == message.author.id)), None)
        if not target:
            await message.reply(f"找不到編號 {mid} 的監測。")
        else:
            monitors.remove(target)
            save_json(MONITORS_FILE, monitors)
            await message.reply(f"已取消監測 #{mid}：{target['url']}")
        return True

    return False


@client.event
async def on_ready():
    print(f"已登入：{client.user}（模型：{GEMINI_MODEL}，v2：聊天＋提醒＋監測）")
    if not reminder_loop.is_running():
        reminder_loop.start()
    if not monitor_loop.is_running():
        monitor_loop.start()


@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    is_dm = isinstance(message.channel, discord.DMChannel)
    mentioned = client.user in message.mentions

    text = message.content
    for token in (f"<@{client.user.id}>", f"<@!{client.user.id}>"):
        text = text.replace(token, "")
    text = text.strip()

    parts = text.split(None, 1)
    cmd = parts[0] if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""

    if not is_dm and not mentioned and cmd not in COMMANDS:
        return

    if cmd in COMMANDS:
        if await handle_command(message, cmd, arg):
            return

    if not text:
        await message.reply("嗨，我在這裡。直接打字跟我聊，或輸入 !help 看我會什麼。")
        return

    try:
        async with message.channel.typing():
            reply = await ask_gemini(message.channel.id, text)
    except GeminiError as e:
        await message.reply(str(e))
        return
    except Exception as e:
        await message.reply(f"連線出了點問題：{e.__class__.__name__}，等一下再試試。")
        return

    chunks = split_message(reply)
    await message.reply(chunks[0])
    for chunk in chunks[1:]:
        await message.channel.send(chunk)


# ---------------- /health 保活（Render + UptimeRobot） ----------------

async def _health(request):
    return web.json_response({
        "ok": True,
        "role": BOT_ROLE,
        "discord_ready": client.is_ready(),
        "storage": "postgres" if DATABASE_URL else "local-json",
    })


async def start_health_server():
    app = web.Application()
    app.router.add_get("/health", _health)
    app.router.add_get("/", _health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"/health 已啟動：port {PORT}（role={BOT_ROLE}）")


async def run_primary():
    await start_health_server()
    async with client:
        await client.start(DISCORD_TOKEN)


async def run_standby():
    # 只保活、不登入 Discord：和 NobleHost 主機同 token 雙開會重複回覆。
    # NobleHost 掛掉時，把 BOT_ROLE 改成 primary 並重新部署即可接手。
    await start_health_server()
    print("standby 模式：等待接手（BOT_ROLE 改 primary 後重新部署）")
    await asyncio.Event().wait()


if __name__ == "__main__":
    if BOT_ROLE == "standby":
        asyncio.run(run_standby())
    else:
        asyncio.run(run_primary())
