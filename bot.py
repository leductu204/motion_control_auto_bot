"""
TST Motion Control Bot — Telegram bot for tramsangtao.com Motion Control API
Single file, aiogram 3.x, Python 3.10+
"""
import os
import re
import asyncio
import logging
from typing import Optional
from urllib.parse import urlparse
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, BufferedInputFile, ReplyKeyboardMarkup, KeyboardButton
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
import httpx
import aiosqlite

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("tst-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN")
TST_BASE = os.getenv("TST_BASE_URL", "https://api.tramsangtao.com/v1").rstrip("/")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db")

# ── Database ───────────────────────────────────────────────
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS users (
            uid        INTEGER PRIMARY KEY,
            api_key    TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            job_id     TEXT PRIMARY KEY,
            uid        INTEGER NOT NULL,
            model      TEXT,
            resolution TEXT,
            status     TEXT NOT NULL DEFAULT 'pending',
            output_url TEXT,
            error_msg  TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_uid ON jobs(uid, status)")
        await db.commit()
    log.info(f"DB initialized: {DB_PATH}")

async def load_users_from_db():
    """Load saved api_keys into memory on startup"""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async for row in await db.execute("SELECT uid, api_key FROM users"):
            users[row["uid"]] = {"api_key": row["api_key"]}
    log.info(f"Loaded {len(users)} users from DB")

async def save_user_key(uid: int, api_key: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO users (uid, api_key) VALUES (?, ?) ON CONFLICT(uid) DO UPDATE SET api_key=?, updated_at=datetime('now')",
            (uid, api_key, api_key)
        )
        await db.commit()

async def delete_user_key(uid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM users WHERE uid=?", (uid,))
        await db.commit()

async def db_insert_job(job_id: str, uid: int, model: str, resolution: str, status: str = "pending"):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO jobs (job_id, uid, model, resolution, status) VALUES (?, ?, ?, ?, ?)",
            (job_id, uid, model, resolution, status)
        )
        await db.commit()

async def db_update_job(job_id: str, status: str, output_url: str = None, error_msg: str = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE jobs SET status=?, output_url=?, error_msg=?, updated_at=datetime('now') WHERE job_id=?",
            (status, output_url, error_msg, job_id)
        )
        await db.commit()

async def db_get_user_jobs(uid: int, limit: int = 10) -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM jobs WHERE uid=? ORDER BY created_at DESC LIMIT ?",
            (uid, limit)
        )
        return await cursor.fetchall()

async def db_get_pending_jobs() -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM jobs WHERE status IN ('pending', 'processing')"
        )
        return await cursor.fetchall()

# ── FSM States ──────────────────────────────────────────────
class MotionFlow(StatesGroup):
    waiting_auth = State()
    waiting_character = State()
    waiting_video_source = State()
    waiting_video = State()
    waiting_tiktok_url = State()
    waiting_tiktok_confirm = State()
    waiting_model = State()
    waiting_resolution = State()
    waiting_confirm = State()

# ── In-memory user sessions & job tracking ─────────────────
users: dict[int, dict] = {}
# {uid: {job_id: {"status_msg": Message, "confirm_msg": Message, "task": Task, ...}}}
active_jobs: dict[int, dict] = {}

def get_user(uid: int) -> dict:
    if uid not in users:
        users[uid] = {"api_key": None}
    return users[uid]

def headers(uid: int) -> dict:
    return {"Authorization": f"Bearer {get_user(uid)['api_key']}"}

def get_jobs(uid: int) -> dict:
    if uid not in active_jobs:
        active_jobs[uid] = {}
    return active_jobs[uid]

# ── TST API helpers ─────────────────────────────────────────
async def api_get(uid: int, path: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(f"{TST_BASE}{path}", headers=headers(uid))
        r.raise_for_status()
        return r.json()

async def api_post(uid: int, path: str, json: dict = None, files: dict = None, timeout: int = 60) -> dict:
    async with httpx.AsyncClient(timeout=timeout) as c:
        if files:
            r = await c.post(f"{TST_BASE}{path}", headers=headers(uid), files=files)
        else:
            r = await c.post(f"{TST_BASE}{path}", headers=headers(uid), json=json)
        r.raise_for_status()
        return r.json()

async def upload_file(uid: int, file_bytes: bytes, filename: str, content_type: str, file_type: str) -> dict:
    endpoint = f"/files/upload/{file_type}"
    files = {"file": (filename, file_bytes, content_type)}
    return await api_post(uid, endpoint, files=files, timeout=180)

async def check_balance(uid: int) -> dict:
    return await api_get(uid, "/balance")

async def check_limits(uid: int) -> dict:
    return await api_get(uid, "/limits")

async def generate_motion(uid: int, payload: dict) -> dict:
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(
            f"{TST_BASE}/motion/generate",
            headers=headers(uid),
            json=payload,
        )
        r.raise_for_status()
        return r.json()

async def get_job(uid: int, job_id: str) -> dict:
    return await api_get(uid, f"/jobs/{job_id}")

# ── Background job polling ─────────────────────────────────
POLL_SPINNER = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

async def poll_job_background(uid: int, job_id: str, status_msg: Message):
    """Poll job in background, reply to confirm_msg when done"""
    elapsed = 0
    tick = 0
    interval = 45
    max_wait = 7200
    jobs = get_jobs(uid)

    while elapsed < max_wait:
        await asyncio.sleep(interval)
        elapsed += interval
        tick += 1
        spinner = POLL_SPINNER[tick % len(POLL_SPINNER)]

        try:
            data = await get_job(uid, job_id)
        except Exception as e:
            log.warning(f"Poll error job {job_id}: {e}")
            try:
                await status_msg.edit_text(
                    f"{spinner} Job `{job_id[:12]}...`\n"
                    f"Trạng thái: **kết nối lại...**\n"
                    f"Đã chờ: {elapsed // 60}m {elapsed % 60}s",
                    parse_mode="Markdown"
                )
            except:
                pass
            continue

        status = data.get("status", "unknown")

        try:
            await status_msg.edit_text(
                f"{spinner} Job `{job_id[:12]}...`\n"
                f"Trạng thái: **{status}**\n"
                f"Đã chờ: {elapsed // 60}m {elapsed % 60}s",
                parse_mode="Markdown"
            )
        except:
            pass

        if status in ("completed", "done", "finished"):
            output_url = data.get("result") or data.get("output_url") or data.get("result_url") or data.get("url")
            await db_update_job(job_id, "completed", output_url=output_url)
            if output_url:
                await status_msg.edit_text(f"✅ Job `{job_id[:12]}...` hoàn thành!", parse_mode="Markdown")
                dl_kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="⬇️ Tải video", url=output_url)]
                ])
                try:
                    async with httpx.AsyncClient(timeout=120) as c:
                        vid = await c.get(output_url)
                        vid.raise_for_status()
                        video_file = BufferedInputFile(vid.content, filename="motion_result.mp4")
                        await status_msg.answer_video(
                            video=video_file,
                            caption=f"✅ Motion Control done!\nJob: `{job_id[:12]}...`",
                            parse_mode="Markdown",
                            reply_markup=dl_kb,
                        )
                except Exception as e:
                    await status_msg.answer(f"✅ Done! Nhưng không gửi được video.\n\n🔗 URL: {output_url}", reply_markup=dl_kb)
            else:
                await status_msg.edit_text(f"✅ Job xong nhưng không có URL output.\n\nRaw: {data}")
            jobs.pop(job_id, None)
            return

        elif status in ("failed", "error", "cancelled"):
            error_msg = data.get("error") or data.get("error_message") or "Unknown"
            await db_update_job(job_id, "failed", error_msg=error_msg)
            await status_msg.edit_text(f"❌ Job `{job_id[:12]}...` failed: {error_msg}", parse_mode="Markdown")
            jobs.pop(job_id, None)
            return

    await db_update_job(job_id, "timeout")
    await status_msg.edit_text(f"⚠️ Job `{job_id[:12]}...` timeout sau {max_wait // 60} phút", parse_mode="Markdown")
    jobs.pop(job_id, None)

async def poll_job_resume(bot: Bot, uid: int, job_id: str, model: str, resolution: str):
    """Resume polling a job after bot restart. Sends new message on completion."""
    elapsed = 0
    interval = 45
    max_wait = 7200
    jobs = get_jobs(uid)

    while elapsed < max_wait:
        await asyncio.sleep(interval)
        elapsed += interval
        try:
            data = await get_job(uid, job_id)
        except Exception:
            continue

        status = data.get("status", "unknown")

        if status in ("completed", "done", "finished"):
            output_url = data.get("result") or data.get("output_url") or data.get("result_url") or data.get("url")
            await db_update_job(job_id, "completed", output_url=output_url)
            if output_url:
                dl_kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="⬇️ Tải video", url=output_url)]
                ])
                try:
                    async with httpx.AsyncClient(timeout=120) as c:
                        vid = await c.get(output_url)
                        vid.raise_for_status()
                        video_file = BufferedInputFile(vid.content, filename="motion_result.mp4")
                        await bot.send_video(
                            uid, video=video_file,
                            caption=f"✅ [Resumed] Job `{job_id[:12]}...` done!\nModel: `{model}` | Res: `{resolution}`",
                            parse_mode="Markdown",
                            reply_markup=dl_kb,
                        )
                except Exception:
                    await bot.send_message(uid, f"✅ [Resumed] Job done!\n🔗 URL: {output_url}", reply_markup=dl_kb)
            else:
                await bot.send_message(uid, f"✅ [Resumed] Job `{job_id[:12]}...` xong nhưng không có URL.", parse_mode="Markdown")
            jobs.pop(job_id, None)
            return

        elif status in ("failed", "error", "cancelled"):
            error_msg = data.get("error") or data.get("error_message") or "Unknown"
            await db_update_job(job_id, "failed", error_msg=error_msg)
            await bot.send_message(uid, f"❌ [Resumed] Job `{job_id[:12]}...` failed: {error_msg}", parse_mode="Markdown")
            jobs.pop(job_id, None)
            return

    await db_update_job(job_id, "timeout")
    await bot.send_message(uid, f"⚠️ [Resumed] Job `{job_id[:12]}...` timeout", parse_mode="Markdown")
    jobs.pop(job_id, None)

async def resume_pending_jobs(bot: Bot):
    """On startup, resume polling for any pending/processing jobs"""
    pending = await db_get_pending_jobs()
    if not pending:
        log.info("No pending jobs to resume")
        return

    for row in pending:
        uid = row["uid"]
        job_id = row["job_id"]
        model = row["model"] or "?"
        resolution = row["resolution"] or "?"

        if not get_user(uid).get("api_key"):
            await db_update_job(job_id, "abandoned", error_msg="User not authenticated on restart")
            continue

        jobs = get_jobs(uid)
        task = asyncio.create_task(poll_job_resume(bot, uid, job_id, model, resolution))
        jobs[job_id] = {"model": model, "resolution": resolution, "task": task}

    log.info(f"Resumed {len(pending)} pending jobs")

# ── Main menu keyboard ─────────────────────────────────────
main_menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🎬 Motion Control"), KeyboardButton(text="💰 Balance")],
        [KeyboardButton(text="📊 Limits"), KeyboardButton(text="📋 Jobs")],
        [KeyboardButton(text="🎵 TikTok Download"), KeyboardButton(text="🔑 Auth")],
        [KeyboardButton(text="👋 Logout")],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

# ── Router ──────────────────────────────────────────────────
router = Router()

# /start
@router.message(CommandStart())
async def cmd_start(msg: Message):
    await msg.answer(
        "🎬 **TST Motion Control Bot**\n\n"
        "Tự động tạo video Motion Control qua API tramsangtao.com\n\n"
        "📖 **Hướng dẫn sử dụng:**\n\n"
        "**Bước 1** — Lấy API Key tại tramsangtao.com/docs\n"
        "**Bước 2** — Bấm 🔑 Auth hoặc gõ /auth để nhập key\n"
        "**Bước 3** — Bấm 🎬 Motion Control để bắt đầu tạo video\n"
        "  ↳ Gửi ảnh nhân vật\n"
        "  ↳ Upload video hoặc dán link TikTok\n"
        "  ↳ Chọn model & resolution\n"
        "  ↳ Xác nhận → Bot tự xử lý & gửi kết quả!\n\n"
        "💡 **Mẹo:** Bạn có thể tạo nhiều job cùng lúc.\n"
        "Dán link TikTok trực tiếp để tải video không watermark.",
        parse_mode="Markdown",
        reply_markup=main_menu,
    )

# /auth <key>
@router.message(Command("auth"))
async def cmd_auth(msg: Message, state: FSMContext):
    parts = msg.text.split(maxsplit=1)
    if len(parts) < 2:
        await state.set_state(MotionFlow.waiting_auth)
        await msg.answer("🔑 Gửi API key của bạn:")
        return

    key = parts[1].strip()
    uid = msg.from_user.id
    get_user(uid)["api_key"] = key
    try:
        bal = await check_balance(uid)
        credits = bal.get("balance", bal.get("credits", "?"))
        await save_user_key(uid, key)
        await msg.answer(f"✅ Đăng nhập thành công!\n💰 Credits: **{credits}**", parse_mode="Markdown")
        await msg.delete()
    except Exception as e:
        get_user(uid)["api_key"] = None
        await msg.answer(f"❌ Key không hợp lệ: {e}")

@router.message(MotionFlow.waiting_auth, F.text)
async def handle_auth_input(msg: Message, state: FSMContext):
    # Skip nếu user gõ command thay vì gửi key
    if msg.text.startswith("/"):
        await state.clear()
        await msg.answer("🔑 Auth đã huỷ.")
        return
    key = msg.text.strip()
    uid = msg.from_user.id
    get_user(uid)["api_key"] = key
    try:
        bal = await check_balance(uid)
        credits = bal.get("balance", bal.get("credits", "?"))
        await save_user_key(uid, key)
        await msg.answer(f"✅ Đăng nhập thành công!\n💰 Credits: **{credits}**", parse_mode="Markdown")
        await msg.delete()
    except Exception as e:
        get_user(uid)["api_key"] = None
        await msg.answer(f"❌ Key không hợp lệ: {e}")
    await state.clear()

# /balance
@router.message(Command("balance"))
async def cmd_balance(msg: Message):
    uid = msg.from_user.id
    if not get_user(uid).get("api_key"):
        await msg.answer("⚠️ Chưa auth. Dùng /auth <api_key>")
        return
    try:
        bal = await check_balance(uid)
        credits = bal.get("balance", bal.get("credits", "?"))
        await msg.answer(f"💰 Credits: **{credits}**", parse_mode="Markdown")
    except Exception as e:
        await msg.answer(f"❌ Lỗi: {e}")

# /limits
@router.message(Command("limits"))
async def cmd_limits(msg: Message):
    uid = msg.from_user.id
    if not get_user(uid).get("api_key"):
        await msg.answer("⚠️ Chưa auth. Dùng /auth <api_key>")
        return
    try:
        data = await check_limits(uid)
        limits = data.get("limits", {})
        active = data.get("active", {})
        avail = data.get("available", {})

        text = (
            "📊 **Giới hạn đồng thời**\n\n"
            f"**Limits:**\n"
            f"  Total: {limits.get('total_concurrent', '?')}\n"
            f"  Image: {limits.get('image_concurrent', '?')}\n"
            f"  Video: {limits.get('video_concurrent', '?')}\n"
            f"  Queue: {limits.get('queue', '?')}\n\n"
            f"**Đang chạy:**\n"
            f"  Total: {active.get('total', 0)} | Image: {active.get('image', 0)} | Video: {active.get('video', 0)}\n"
            f"  Queued: {active.get('queued', 0)}\n\n"
            f"**Còn trống:**\n"
            f"  Image slots: {avail.get('image_slots', '?')}\n"
            f"  Video slots: {avail.get('video_slots', '?')}\n"
            f"  Queue slots: {avail.get('queue_slots', '?')}"
        )
        await msg.answer(text, parse_mode="Markdown")
    except Exception as e:
        await msg.answer(f"❌ Lỗi: {e}")

# /cancel
@router.message(Command("cancel"))
async def cmd_cancel(msg: Message, state: FSMContext):
    await state.clear()
    u = get_user(msg.from_user.id)
    u.pop("character_url", None)
    u.pop("video_url", None)
    u.pop("model", None)
    u.pop("resolution", None)
    u.pop("tiktok_video_bytes", None)
    await msg.answer("🚫 Đã huỷ flow.")

# /logout
@router.message(Command("logout"))
async def cmd_logout(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    await state.clear()
    get_user(uid)["api_key"] = None
    await delete_user_key(uid)
    await msg.answer("👋 Đã đăng xuất. API key đã được xoá.\nDùng /auth để đăng nhập lại.")

# /jobs — xem danh sách job (active + history)
@router.message(Command("jobs"))
async def cmd_jobs(msg: Message):
    uid = msg.from_user.id
    rows = await db_get_user_jobs(uid, limit=10)

    if not rows:
        await msg.answer("📭 Chưa có job nào.")
        return

    STATUS_ICON = {
        "pending": "⏳", "processing": "⏳",
        "completed": "✅", "done": "✅", "finished": "✅",
        "failed": "❌", "error": "❌", "cancelled": "🚫",
        "timeout": "⏱", "abandoned": "💤",
    }

    # Mark which jobs are actively being polled
    live_jobs = get_jobs(uid)

    lines = ["📋 **Jobs gần đây:**\n"]
    for r in rows:
        jid = r["job_id"][:12]
        icon = STATUS_ICON.get(r["status"], "❓")
        live = " 🔴LIVE" if r["job_id"] in live_jobs else ""
        lines.append(f"{icon} `{jid}...` {r['model']} / {r['resolution']} — **{r['status']}**{live}")

    await msg.answer("\n".join(lines), parse_mode="Markdown")

# ── Text button handlers ──────────────────────────────────
@router.message(F.text == "🎬 Motion Control")
async def btn_motion(msg: Message, state: FSMContext):
    await cmd_motion(msg, state)

@router.message(F.text == "💰 Balance")
async def btn_balance(msg: Message):
    await cmd_balance(msg)

@router.message(F.text == "📊 Limits")
async def btn_limits(msg: Message):
    await cmd_limits(msg)

@router.message(F.text == "🔑 Auth")
async def btn_auth(msg: Message, state: FSMContext):
    await state.set_state(MotionFlow.waiting_auth)
    await msg.answer("🔑 Gửi API key của bạn:")

@router.message(F.text == "📋 Jobs")
async def btn_jobs(msg: Message):
    await cmd_jobs(msg)

@router.message(F.text == "🎵 TikTok Download")
async def btn_tiktok(msg: Message):
    await msg.answer("📎 Gửi link TikTok để tải video:\nVí dụ: /tiktok https://vt.tiktok.com/xxx", parse_mode="Markdown")

@router.message(F.text == "👋 Logout")
async def btn_logout(msg: Message, state: FSMContext):
    await cmd_logout(msg, state)

# ── TikTok download ───────────────────────────────────────
TIKTOK_URL_RE = re.compile(r"https?://(?:www\.|vm\.|vt\.)?tiktok\.com/\S+")

async def extract_tiktok(url: str) -> dict:
    api = "https://www.tikwm.com/api/"
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
        r = await c.post(api, data={"url": url, "hd": 1})
        r.raise_for_status()
        return r.json()

def get_tiktok_video_url(data: dict) -> Optional[str]:
    video_data = data.get("data", {})
    return video_data.get("hdplay") or video_data.get("play")

def get_tiktok_info(data: dict) -> dict:
    video_data = data.get("data", {})
    return {
        "author": video_data.get("author", {}).get("nickname", "Unknown"),
        "title": (video_data.get("title") or "")[:200],
        "duration": video_data.get("duration", 0),
    }

async def download_tiktok_video(url: str) -> tuple[Optional[bytes], Optional[dict], Optional[str]]:
    try:
        data = await extract_tiktok(url)
        if data.get("code") != 0:
            return None, None, data.get("msg", "Unknown error")

        video_url = get_tiktok_video_url(data)
        if not video_url:
            return None, None, "Không tìm thấy URL video"

        info = get_tiktok_info(data)

        async with httpx.AsyncClient(timeout=120, follow_redirects=True) as c:
            vid = await c.get(video_url)
            vid.raise_for_status()
            return vid.content, info, None

    except Exception as e:
        return None, None, str(e)

@router.message(Command("tiktok"))
async def cmd_tiktok(msg: Message):
    parts = msg.text.split(maxsplit=1)
    if len(parts) < 2:
        await msg.answer("📎 Dùng: /tiktok `<url>`\nVí dụ: /tiktok https://vt.tiktok.com/xxx", parse_mode="Markdown")
        return

    url = parts[1].strip()
    if not TIKTOK_URL_RE.match(url):
        await msg.answer("❌ URL không hợp lệ. Hãy gửi link TikTok.")
        return

    status_msg = await msg.answer("⏳ Đợi một chút...")

    video_bytes, info, error = await download_tiktok_video(url)
    if error:
        await status_msg.edit_text(f"❌ Không lấy được video: {error}")
        return

    await status_msg.edit_text("⬇️ Đang gửi video...")

    video_file = BufferedInputFile(video_bytes, filename="tiktok_video.mp4")
    caption = f"🎵 **TikTok Video**\n👤 {info['author']}\n📝 {info['title']}"
    if info["duration"]:
        caption += f"\n⏱ {info['duration']}s"

    await msg.answer_video(video=video_file, caption=caption, parse_mode="Markdown")
    await status_msg.delete()

# ── Motion flow ───────────────────────────────────────────

# /motion — start flow
@router.message(Command("motion"))
async def cmd_motion(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    if not get_user(uid).get("api_key"):
        await msg.answer("⚠️ Chưa auth. Dùng /auth <api_key>")
        return

    try:
        data = await check_limits(uid)
        avail = data.get("available", {})
        video_slots = avail.get("video_slots", 0)
        queue_slots = avail.get("queue_slots", 0)
        if video_slots <= 0 and queue_slots <= 0:
            active = data.get("active", {})
            await msg.answer(
                f"⚠️ Hết slot!\n"
                f"Đang chạy: {active.get('total', '?')} jobs\n"
                f"Queue: {active.get('queued', '?')}\n\n"
                f"Đợi job xong rồi thử lại."
            )
            return
    except Exception as e:
        log.warning(f"Limits check failed: {e}, proceeding anyway")

    await state.set_state(MotionFlow.waiting_character)
    await msg.answer("🖼 **Bước 1/4** — Gửi ảnh character (nhân vật):", parse_mode="Markdown")

# Step 1: Nhận ảnh character
@router.message(MotionFlow.waiting_character, F.photo | F.document)
async def handle_character(msg: Message, state: FSMContext, bot: Bot):
    uid = msg.from_user.id
    status_msg = await msg.answer("⬆️ Đang upload ảnh character...")

    try:
        if msg.photo:
            file_id = msg.photo[-1].file_id
            filename = "character.jpg"
            content_type = "image/jpeg"
        else:
            file_id = msg.document.file_id
            filename = msg.document.file_name or "character.jpg"
            content_type = msg.document.mime_type or "image/jpeg"

        file = await bot.get_file(file_id)
        file_bytes = await bot.download_file(file.file_path)
        raw = file_bytes.read()

        result = await upload_file(uid, raw, filename, content_type, "image")
        url = result.get("url")
        if not url:
            await status_msg.edit_text(f"❌ Upload failed: {result}")
            return

        get_user(uid)["character_url"] = url

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📤 Upload video", callback_data="vsrc:upload")],
            [InlineKeyboardButton(text="🎵 Dán link TikTok", callback_data="vsrc:tiktok")],
        ])
        await status_msg.edit_text(
            "✅ Ảnh character uploaded!\n\n"
            "🎬 **Bước 2/4** — Chọn nguồn video motion:",
            reply_markup=kb, parse_mode="Markdown"
        )
        await state.set_state(MotionFlow.waiting_video_source)

    except Exception as e:
        await status_msg.edit_text(f"❌ Upload lỗi: {e}")

# Step 2a: Chọn nguồn video
@router.callback_query(MotionFlow.waiting_video_source, F.data.startswith("vsrc:"))
async def handle_video_source(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    choice = cb.data.split(":", 1)[1]

    if choice == "upload":
        await cb.message.answer("📤 Gửi video motion (điệu nhảy/chuyển động):")
        await state.set_state(MotionFlow.waiting_video)
    else:
        await cb.message.answer("🎵 Dán link TikTok video motion:")
        await state.set_state(MotionFlow.waiting_tiktok_url)

# Step 2b: Nhận link TikTok → extract, preview, hỏi confirm
@router.message(MotionFlow.waiting_tiktok_url, F.text)
async def handle_tiktok_motion(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    url = msg.text.strip()

    if not TIKTOK_URL_RE.match(url):
        await msg.answer("❌ Link không hợp lệ. Gửi link TikTok (vd: https://vt.tiktok.com/xxx):")
        return

    status_msg = await msg.answer("⏳ Đợi một chút...")

    video_bytes, info, error = await download_tiktok_video(url)
    if error:
        await status_msg.edit_text(f"❌ Không lấy được video: {error}")
        return

    get_user(uid)["tiktok_video_bytes"] = video_bytes

    await status_msg.edit_text("⬇️ Đang gửi preview...")

    video_file = BufferedInputFile(video_bytes, filename="tiktok_preview.mp4")
    caption = f"🎵 **Preview TikTok**\n👤 {info['author']}\n📝 {info['title']}"
    if info["duration"]:
        caption += f"\n⏱ {info['duration']}s"

    await msg.answer_video(video=video_file, caption=caption, parse_mode="Markdown")
    await status_msg.delete()

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Dùng video này", callback_data="tiktok_confirm:yes"),
            InlineKeyboardButton(text="🔄 Gửi link khác", callback_data="tiktok_confirm:retry"),
        ],
        [InlineKeyboardButton(text="❌ Huỷ", callback_data="tiktok_confirm:cancel")],
    ])
    await msg.answer("Dùng video này làm motion không?", reply_markup=kb)
    await state.set_state(MotionFlow.waiting_tiktok_confirm)

# Step 2b-confirm: Xác nhận video TikTok → upload lên TST
@router.callback_query(MotionFlow.waiting_tiktok_confirm, F.data.startswith("tiktok_confirm:"))
async def handle_tiktok_confirm(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    choice = cb.data.split(":", 1)[1]
    await cb.answer()

    if choice == "cancel":
        get_user(uid).pop("tiktok_video_bytes", None)
        await state.clear()
        await cb.message.answer("🚫 Đã huỷ flow.")
        return

    if choice == "retry":
        get_user(uid).pop("tiktok_video_bytes", None)
        await state.set_state(MotionFlow.waiting_tiktok_url)
        await cb.message.answer("🎵 Dán link TikTok khác:")
        return

    raw = get_user(uid).pop("tiktok_video_bytes", None)
    if not raw:
        await cb.message.answer("❌ Video đã hết hạn. Gửi lại link TikTok:")
        await state.set_state(MotionFlow.waiting_tiktok_url)
        return

    status_msg = await cb.message.answer("⬆️ Đang upload video lên server...")

    try:
        result = await upload_file(uid, raw, "tiktok_motion.mp4", "video/mp4", "video")
        uploaded_url = result.get("url")
        if not uploaded_url:
            await status_msg.edit_text(f"❌ Upload failed: {result}")
            return

        get_user(uid)["video_url"] = uploaded_url
        await status_msg.edit_text("✅ Video TikTok uploaded!")
        await _show_model_selection(cb.message, state)

    except Exception as e:
        await status_msg.edit_text(f"❌ Upload lỗi: {e}")

# Step 2c: Nhận video upload trực tiếp
@router.message(MotionFlow.waiting_video, F.video | F.document | F.animation)
async def handle_video(msg: Message, state: FSMContext, bot: Bot):
    uid = msg.from_user.id
    status_msg = await msg.answer("⬆️ Đang upload video motion...")

    try:
        if msg.video:
            file_id = msg.video.file_id
            filename = msg.video.file_name or "motion.mp4"
            content_type = msg.video.mime_type or "video/mp4"
        elif msg.animation:
            file_id = msg.animation.file_id
            filename = "motion.mp4"
            content_type = "video/mp4"
        else:
            file_id = msg.document.file_id
            filename = msg.document.file_name or "motion.mp4"
            content_type = msg.document.mime_type or "video/mp4"

        file = await bot.get_file(file_id)
        file_bytes = await bot.download_file(file.file_path)
        raw = file_bytes.read()

        result = await upload_file(uid, raw, filename, content_type, "video")
        url = result.get("url")
        if not url:
            await status_msg.edit_text(f"❌ Upload failed: {result}")
            return

        get_user(uid)["video_url"] = url
        await status_msg.edit_text("✅ Video motion uploaded!")
        await _show_model_selection(msg, state)

    except Exception as e:
        await status_msg.edit_text(f"❌ Upload lỗi: {e}")

# Helper: hiện chọn model
async def _show_model_selection(msg: Message, state: FSMContext):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Motion Control 3.0", callback_data="model:motion-control-3.0")],
        [InlineKeyboardButton(text="Motion Control 2.6", callback_data="model:motion-control-2.6")],
    ])
    await msg.answer("🤖 **Bước 3/4** — Chọn model:", reply_markup=kb, parse_mode="Markdown")
    await state.set_state(MotionFlow.waiting_model)

# Step 3: Chọn model → chọn resolution
@router.callback_query(MotionFlow.waiting_model, F.data.startswith("model:"))
async def handle_model(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    model = cb.data.split(":", 1)[1]
    get_user(uid)["model"] = model
    await cb.answer()

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="1080p (HD)", callback_data="res:1080p"),
            InlineKeyboardButton(text="720p", callback_data="res:720p"),
        ]
    ])
    await cb.message.answer("📐 **Bước 4/4** — Chọn resolution:", reply_markup=kb, parse_mode="Markdown")
    await state.set_state(MotionFlow.waiting_resolution)

# Step 4: Chọn resolution → confirm
@router.callback_query(MotionFlow.waiting_resolution, F.data.startswith("res:"))
async def handle_resolution(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    resolution = cb.data.split(":", 1)[1]
    get_user(uid)["resolution"] = resolution
    await cb.answer()

    u = get_user(uid)
    model = u.get("model", "motion-control-3.0")
    char_url = u.get("character_url", "?")
    vid_url = u.get("video_url", "?")

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Ship!", callback_data="confirm:yes"),
            InlineKeyboardButton(text="❌ Huỷ", callback_data="confirm:no"),
        ]
    ])
    await cb.message.answer(
        f"📋 **Xác nhận generate:**\n\n"
        f"Model: `{model}`\n"
        f"Resolution: `{resolution}`\n"
        f"Mode: `std`\n"
        f"Server: `vip2`\n"
        f"Character: `...{char_url[-30:]}`\n"
        f"Video: `...{vid_url[-30:]}`",
        reply_markup=kb,
        parse_mode="Markdown"
    )
    await state.set_state(MotionFlow.waiting_confirm)

# Confirm → generate (background poll)
@router.callback_query(MotionFlow.waiting_confirm, F.data.startswith("confirm:"))
async def handle_confirm(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    await cb.answer()

    if cb.data == "confirm:no":
        await state.clear()
        await cb.message.answer("🚫 Đã huỷ.")
        return

    u = get_user(uid)
    model = u.get("model", "motion-control-3.0")
    resolution = u.get("resolution", "1080p")
    char_url = u.get("character_url")
    vid_url = u.get("video_url")

    if not char_url or not vid_url:
        await cb.message.answer("❌ Thiếu ảnh hoặc video. Dùng /motion để bắt đầu lại.")
        await state.clear()
        return

    payload = {
        "character_image_url": char_url,
        "motion_video_url": vid_url,
        "mode": "std",
        "model": model,
        "server_id": "vip2",
        "resolution": resolution,
    }

    log.info(f"Motion payload: {payload}")

    # Clear FSM ngay → user có thể /motion tiếp
    await state.clear()
    u.pop("character_url", None)
    u.pop("video_url", None)
    u.pop("model", None)
    u.pop("resolution", None)
    u.pop("tiktok_video_bytes", None)

    status_msg = await cb.message.answer("🚀 Đang gửi request...")

    try:
        result = await generate_motion(uid, payload)
        job_id = result.get("job_id")
        if not job_id:
            await status_msg.edit_text(f"❌ Không nhận được job_id: {result}")
            return

        await db_insert_job(job_id, uid, model, resolution, status="pending")

        await status_msg.edit_text(
            f"⏳ Job `{job_id[:12]}...` đang xử lý...\n"
            f"Model: `{model}` | Res: `{resolution}`\n\n"
            f"Bot đang theo dõi — bạn có thể /motion tiếp!",
            parse_mode="Markdown"
        )

        # Track job & start background poll
        jobs = get_jobs(uid)
        task = asyncio.create_task(
            poll_job_background(uid, job_id, status_msg)
        )
        jobs[job_id] = {"model": model, "resolution": resolution, "task": task}

    except httpx.HTTPStatusError as e:
        body = e.response.text[:500]
        await status_msg.edit_text(f"❌ API error ({e.response.status_code}):\n```\n{body}\n```", parse_mode="Markdown")
    except Exception as e:
        await status_msg.edit_text(f"❌ Lỗi: {e}")

# ── Catch-all: detect TikTok URLs sent as plain text ───────
@router.message()
async def handle_fallback(msg: Message):
    if not msg.text or "tiktok.com" not in msg.text:
        return
    match = TIKTOK_URL_RE.search(msg.text)
    if not match:
        return
    url = match.group(0)

    status_msg = await msg.answer("⏳ Đợi một chút...")

    video_bytes, info, error = await download_tiktok_video(url)
    if error:
        await status_msg.edit_text(f"❌ Không lấy được video: {error}")
        return

    await status_msg.edit_text("⬇️ Đang gửi video...")

    video_file = BufferedInputFile(video_bytes, filename="tiktok_video.mp4")
    caption = f"🎵 **TikTok Video**\n👤 {info['author']}\n📝 {info['title']}"
    if info["duration"]:
        caption += f"\n⏱ {info['duration']}s"

    await msg.answer_video(video=video_file, caption=caption, parse_mode="Markdown")
    await status_msg.delete()

# ── Main ────────────────────────────────────────────────────
async def main():
    if not BOT_TOKEN:
        print("❌ Set BOT_TOKEN in .env")
        return

    await init_db()
    await load_users_from_db()

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await resume_pending_jobs(bot)

    log.info("🤖 Bot starting...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
