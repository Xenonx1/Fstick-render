import asyncio
import logging
import os
import re
import secrets
import tempfile
from pathlib import Path

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from telegram import (
    Update, InputSticker, InputMediaPhoto, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand,
    BotCommandScopeDefault, BotCommandScopeAllPrivateChats, BotCommandScopeAllGroupChats,
    BotCommandScopeAllChatAdministrators, BotCommandScopeChat, MenuButtonCommands, MenuButtonDefault,
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)
from telegram.error import TelegramError
from app import shapes
from psycopg_pool import ConnectionPool
from psycopg.rows import dict_row

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for noisy in ("httpx", "httpcore"):
    logging.getLogger(noisy).setLevel(logging.WARNING)  # their INFO lines contain the bot token
log = logging.getLogger("fstik-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
DATABASE_URL = os.environ["DATABASE_URL"]
# Empty PUBLIC_URL => long-polling mode (local Docker). Set => webhook mode (Render).
PUBLIC_URL = (os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL") or "").rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET") or secrets.token_urlsafe(32)
BOT_NAME = os.environ.get("BOT_NAME", "FSticker")
BOT_DESCRIPTION = os.environ.get("BOT_DESCRIPTION",
    "Turn GIFs and videos into animated Telegram stickers.\n\n"
    "Create a pack, pick a shape (circle, heart, star, hexagon and more), "
    "then send a clip and I will convert and add it for you.")
BOT_SHORT_DESCRIPTION = os.environ.get("BOT_SHORT_DESCRIPTION", "GIFs & videos to animated stickers")
SYNC_PROFILE = os.environ.get("SYNC_PROFILE", "1") != "0"
BOT_MENU = os.environ.get("BOT_MENU", "1") != "0"  # 0 = no command list, no Menu button
BOT_COMMANDS = [
    BotCommand("start", "Open the control panel"),
    BotCommand("help", "How to use the bot"),
    BotCommand("cancel", "Cancel the current action"),
    BotCommand("done", "Stop adding to the active pack"),
]
# Language-specific names/descriptions/commands left behind by older bots override the
# defaults; clearing them for these codes makes the defaults above show everywhere.
PROFILE_LANGS = ("ar az be bg bn ca cs da de el en es et fa fi fr he hi hr hu hy id it ja ka kk ko "
                 "lt lv mk ms nl no pl pt ro ru sk sl sq sr sv th tr uk uz vi zh").split()
MAX_STICKER_BYTES = 256 * 1024
MAX_INPUT_BYTES = 20 * 1024 * 1024  # Telegram cloud Bot API download ceiling
TMP_DIR = Path("/tmp/fstik")
TMP_DIR.mkdir(parents=True, exist_ok=True)

pool = ConnectionPool(conninfo=DATABASE_URL, min_size=1, max_size=4,
                      kwargs={"row_factory": dict_row, "keepalives": 1, "keepalives_idle": 30,
                              "keepalives_interval": 10, "keepalives_count": 3},
                      check=ConnectionPool.check_connection, max_idle=120, max_lifetime=900, open=False)
app = FastAPI(title="Private Telegram Animated Sticker Bot")
tg_app: Application | None = None
bot_username = ""

# Short-lived conversation state; durable pack data stays in PostgreSQL.
WAIT_TITLE = "wait_title"
WAIT_EMOJI = "wait_emoji"
WAIT_RENAME = "wait_rename"
WAIT_MEDIA = "wait_media"
WAIT_SHAPE = "wait_shape"
# Shapes, modes and the ffmpeg filter live in app/shapes.py.
WAIT_CROP = "wait_crop"


def init_db():
    with pool.connection() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            telegram_user_id BIGINT PRIMARY KEY, draft_pack_title TEXT,
            active_pack_id BIGINT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.execute("""CREATE TABLE IF NOT EXISTS packs (
            id BIGSERIAL PRIMARY KEY, owner_id BIGINT NOT NULL, title TEXT NOT NULL,
            short_name TEXT NOT NULL UNIQUE, sticker_count INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sticker_items (
            id BIGSERIAL PRIMARY KEY,
            pack_id BIGINT NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
            telegram_file_id TEXT NOT NULL, source_type TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        # Additive migrations only: preserve existing users, packs and records.
        conn.execute("ALTER TABLE packs ADD COLUMN IF NOT EXISTS emoji TEXT NOT NULL DEFAULT '✨'")
        conn.execute("ALTER TABLE packs ADD COLUMN IF NOT EXISTS shape TEXT NOT NULL DEFAULT 'square'")
        conn.execute("ALTER TABLE sticker_items ADD COLUMN IF NOT EXISTS file_unique_id TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS sticker_items_pack_idx ON sticker_items(pack_id)")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS sticker_items_unique_idx
            ON sticker_items(pack_id, file_unique_id) WHERE file_unique_id IS NOT NULL""")
        conn.commit()


def ensure_user(uid):
    with pool.connection() as c:
        c.execute("INSERT INTO users (telegram_user_id) VALUES (%s) ON CONFLICT DO NOTHING", (uid,))
        c.commit()


def get_user(uid):
    ensure_user(uid)
    with pool.connection() as c:
        return c.execute("SELECT * FROM users WHERE telegram_user_id=%s", (uid,)).fetchone()


def update_user(uid, **fields):
    ensure_user(uid)
    allowed = {"draft_pack_title", "active_pack_id"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    sql = ", ".join(f"{k}=%s" for k in fields) + ", updated_at=NOW()"
    with pool.connection() as c:
        c.execute(f"UPDATE users SET {sql} WHERE telegram_user_id=%s", (*fields.values(), uid))
        c.commit()


def create_pack(uid, title, short_name, emoji, shape="square"):
    with pool.connection() as c:
        row = c.execute("""INSERT INTO packs(owner_id,title,short_name,emoji,shape)
            VALUES(%s,%s,%s,%s,%s) RETURNING id""", (uid, title, short_name, emoji, shape)).fetchone()
        c.commit()
        return row["id"]


def get_pack(pack_id, uid):
    if not pack_id:
        return None
    with pool.connection() as c:
        return c.execute("SELECT * FROM packs WHERE id=%s AND owner_id=%s", (pack_id, uid)).fetchone()


def list_packs(uid):
    with pool.connection() as c:
        return c.execute("SELECT * FROM packs WHERE owner_id=%s ORDER BY created_at DESC", (uid,)).fetchall()


def list_stickers(pack_id):
    with pool.connection() as c:
        return c.execute("SELECT * FROM sticker_items WHERE pack_id=%s ORDER BY id", (pack_id,)).fetchall()


def save_sticker(pack_id, sticker, source_type):
    with pool.connection() as c:
        c.execute("""INSERT INTO sticker_items(pack_id,telegram_file_id,source_type,file_unique_id)
            VALUES(%s,%s,%s,%s) ON CONFLICT (pack_id,file_unique_id)
            WHERE file_unique_id IS NOT NULL DO NOTHING""",
            (pack_id, sticker.file_id, source_type, sticker.file_unique_id))
        c.execute("UPDATE packs SET sticker_count=(SELECT count(*) FROM sticker_items WHERE pack_id=%s) WHERE id=%s",
                  (pack_id, pack_id))
        c.commit()


def remove_sticker_record(item_id, pack_id):
    with pool.connection() as c:
        c.execute("DELETE FROM sticker_items WHERE id=%s AND pack_id=%s", (item_id, pack_id))
        c.execute("UPDATE packs SET sticker_count=(SELECT count(*) FROM sticker_items WHERE pack_id=%s) WHERE id=%s",
                  (pack_id, pack_id))
        c.commit()


def delete_pack_record(pack_id, uid):
    with pool.connection() as c:
        c.execute("DELETE FROM packs WHERE id=%s AND owner_id=%s", (pack_id, uid))
        c.execute("UPDATE users SET active_pack_id=NULL WHERE telegram_user_id=%s AND active_pack_id=%s",
                  (uid, pack_id))
        c.commit()


def set_pack_shape(pack_id, uid, shape):
    if not shapes.normalize(shape):
        return
    with pool.connection() as c:
        c.execute("UPDATE packs SET shape=%s WHERE id=%s AND owner_id=%s", (shape, pack_id, uid))
        c.commit()

def rename_pack_record(pack_id, uid, title):
    with pool.connection() as c:
        c.execute("UPDATE packs SET title=%s WHERE id=%s AND owner_id=%s", (title, pack_id, uid))
        c.commit()


def safe_slug(title):
    slug = re.sub(r"[^a-zA-Z0-9_]+", "_", title.strip().lower())
    slug = re.sub(r"_+", "_", slug).strip("_")
    if not slug or not slug[0].isalpha():
        slug = "pack_" + slug
    return slug[:18]


def is_owner(update):
    u, ch = update.effective_user, update.effective_chat
    return bool(u and ch and u.id == OWNER_ID and ch.type == "private")


async def deny(update):
    if update.effective_message:
        await update.effective_message.reply_text("🔒 This bot is private and restricted to its owner.")


def main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Create Pack", callback_data="create"),
         InlineKeyboardButton("📚 My Packs", callback_data="packs")],
        [InlineKeyboardButton("🎯 Select Active Pack", callback_data="select"),
         InlineKeyboardButton("⚙️ Help", callback_data="help")],
    ])


async def show_menu(message, text="🎬 *FSticker Control Panel*\nChoose an action:"):
    await message.reply_text(text, parse_mode="Markdown", reply_markup=main_keyboard())


async def start(update, context):
    if not is_owner(update):
        return await deny(update)
    context.user_data.pop("flow", None)
    await show_menu(update.effective_message,
        "👋 *Welcome to FSticker*\nSend a GIF/video after selecting or creating a pack.\n\nChoose an action:")


async def help_cmd(update, context):
    if not is_owner(update):
        return await deny(update)
    await update.effective_message.reply_text(
        "Create a pack, choose its emoji once, then send GIFs/videos. "
        "Each conversion is added automatically and the finished sticker is sent back here.\n"
        "Videos are trimmed to their first 3 seconds. Use the buttons to manage packs and stickers.\n\n"
        "✂️ Crop one clip into a shape: send it with the caption `crop` (pick a shape with buttons), "
        "or name it, e.g. `crop heart`. You then move and zoom a red box over a preview to choose the exact area, "
        "and tap Crop it.\n"
        "Extras: `crop heart now` (centre, no picker) · `crop heart fit` (whole clip kept, transparent outside) · "
        "`crop circle right top zoom2` or `x70 y30` to preset the area.\n"
        "Shapes: " + ", ".join(shapes.SHAPES) + ".",
        reply_markup=main_keyboard())


async def refresh_pack_stickers(bot, pack):
    """Reconcile DB with Telegram's authoritative sticker-set contents."""
    sticker_set = await bot.get_sticker_set(pack["short_name"])
    actual = {s.file_unique_id: s for s in sticker_set.stickers}
    with pool.connection() as c:
        known = c.execute("SELECT file_unique_id FROM sticker_items WHERE pack_id=%s AND file_unique_id IS NOT NULL",
                          (pack["id"],)).fetchall()
        known_ids = {r["file_unique_id"] for r in known}
        # Remove stale records (e.g. stickers deleted outside this bot).
        c.execute("DELETE FROM sticker_items WHERE pack_id=%s AND file_unique_id IS NOT NULL AND file_unique_id <> ALL(%s)",
                  (pack["id"], list(actual.keys()) or [""]))
        for unique_id, sticker in actual.items():
            if unique_id not in known_ids:
                c.execute("""INSERT INTO sticker_items(pack_id,telegram_file_id,source_type,file_unique_id)
                    VALUES(%s,%s,%s,%s)""", (pack["id"], sticker.file_id, "existing/synced", unique_id))
            else:
                c.execute("UPDATE sticker_items SET telegram_file_id=%s WHERE pack_id=%s AND file_unique_id=%s",
                          (sticker.file_id, pack["id"], unique_id))
        # Old versions stored placeholder strings instead of real Telegram sticker IDs.
        c.execute("DELETE FROM sticker_items WHERE pack_id=%s AND file_unique_id IS NULL", (pack["id"],))
        c.execute("UPDATE packs SET sticker_count=%s WHERE id=%s", (len(actual), pack["id"]))
        c.commit()
    return sticker_set


async def show_packs(query, uid, mode="manage"):
    packs = list_packs(uid)
    if not packs:
        await query.edit_message_text("You have no packs yet. Press Create Pack.", reply_markup=main_keyboard())
        return
    rows = []
    for p in packs:
        label = f"{p['title']} ({p['sticker_count']})"
        action = "choose" if mode == "select" else "open"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"{action}:{p['id']}")])
    rows.append([InlineKeyboardButton("⬅️ Main Menu", callback_data="home")])
    await query.edit_message_text("📚 *Your sticker packs*\nChoose a pack:", parse_mode="Markdown",
                                  reply_markup=InlineKeyboardMarkup(rows))


async def show_pack_detail(query, pack):
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎯 Set Active", callback_data=f"active:{pack['id']}")],
        [InlineKeyboardButton("🖊 Edit Title", callback_data=f"rename:{pack['id']}"),
         InlineKeyboardButton("✂️ Shape", callback_data=f"shapeedit:{pack['id']}")],
        [InlineKeyboardButton("🗑 Delete Stickers", callback_data=f"stickers:{pack['id']}")],
        [InlineKeyboardButton("❌ Delete Entire Pack", callback_data=f"delpack:{pack['id']}")],
        [InlineKeyboardButton("⬅️ My Packs", callback_data="packs")],
    ])
    await query.edit_message_text(
        f"📦 *{pack['title']}*\nEmoji: {pack['emoji']}\nShape: {shapes.label(pack.get('shape', 'square'))}\nStickers recorded: {pack['sticker_count']}\n"
        f"[Open pack](https://t.me/addstickers/{pack['short_name']})",
        parse_mode="Markdown", reply_markup=kb, disable_web_page_preview=True)


def shape_keyboard(target, cancel_data=None):
    """Step 1: pick a shape (3 per row)."""
    items = [InlineKeyboardButton(info[0], callback_data=f"setshape:{target}:{base}")
             for base, info in shapes.SHAPES.items()]
    rows = [items[i:i + 3] for i in range(0, len(items), 3)]
    cancel = cancel_data or ("home" if target == "new" else f"open:{target}")
    rows.append([InlineKeyboardButton("Cancel", callback_data=cancel)])
    return InlineKeyboardMarkup(rows)


def mode_keyboard(target, base, back_data):
    """Step 2: pick Fill or Transparent."""
    rows = [[InlineKeyboardButton(text, callback_data=f"setmode:{target}:{base}:{mode}")]
            for mode, text in shapes.MODES.items()]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=back_data)])
    return InlineKeyboardMarkup(rows)


def crop_shape_keyboard():
    items = [InlineKeyboardButton(info[0], callback_data=f"cropshape:{base}")
             for base, info in shapes.SHAPES.items()]
    rows = [items[i:i + 3] for i in range(0, len(items), 3)]
    rows.append([InlineKeyboardButton("Cancel", callback_data="cropcancel")])
    return InlineKeyboardMarkup(rows)


def crop_mode_keyboard(base):
    rows = [[InlineKeyboardButton("🎯 Fill – I choose the area", callback_data=f"cropmode:{base}:fill")],
            [InlineKeyboardButton("🫥 Transparent (keep whole clip)", callback_data=f"cropmode:{base}:fit")],
            [InlineKeyboardButton("⬅️ Back", callback_data="cropback")]]
    return InlineKeyboardMarkup(rows)


def adjust_keyboard():
    b = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [b("⬆️", callback_data="cropadj:up")],
        [b("⬅️", callback_data="cropadj:left"), b("🎯", callback_data="cropadj:center"), b("➡️", callback_data="cropadj:right")],
        [b("⬇️", callback_data="cropadj:down")],
        [b("➖ Zoom out", callback_data="cropadj:zout"), b("➕ Zoom in", callback_data="cropadj:zin")],
        [b("✅ Crop it", callback_data="cropadj:ok"), b("❌ Cancel", callback_data="cropadj:cancel")],
    ])


PAN_STEP = 0.10
ZOOM_STEP = 1.25


def discard_crop(context):
    """Forget a pending crop and delete its downloaded clip."""
    pending = context.user_data.pop("pending_crop", None)
    if pending and pending.get("tmp"):
        pending["tmp"].cleanup()


async def run_ffmpeg(*args):
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
    if proc.returncode != 0:
        raise ValueError(err.decode("utf-8", "ignore")[-300:])
    return out


async def probe_size(source):
    out = await run_ffmpeg("ffprobe", "-v", "error", "-select_streams", "v:0",
                           "-show_entries", "stream=width,height", "-of", "csv=p=0", str(source))
    w, h = out.decode().strip().split("\n")[0].split(",")[:2]
    return int(w), int(h)


async def render_crop_preview(pending):
    """JPEG of the clip with everything outside the crop window dimmed and the window outlined."""
    sw, sh = pending["sw"], pending["sh"]
    f = min(1.0, 960 / sw)
    pw, ph = max(2, round(sw * f)), max(2, round(sh * f))
    left, top, ww, wh = shapes.window_geometry(sw, sh, pending["base"], pending["fx"], pending["fy"], pending["zoom"])
    l, t, w, h = round(left * f), round(top * f), max(2, round(ww * f)), max(2, round(wh * f))
    dim = "black@0.6"
    boxes = []  # drawbox treats a size of 0 as "whole frame", so skip empty strips
    for bx, by, bw, bh in ((0, 0, pw, t), (0, t + h, pw, ph - t - h), (0, t, l, h), (l + w, t, pw - l - w, h)):
        if bw > 0 and bh > 0:
            boxes.append(f"drawbox=x={bx}:y={by}:w={bw}:h={bh}:color={dim}:t=fill")
    vf = ",".join([f"scale={pw}:{ph}"] + boxes + [f"drawbox=x={l}:y={t}:w={w}:h={h}:color=red:t=3"])
    out = Path(pending["tmp"].name) / "preview.jpg"
    await run_ffmpeg("ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "0.5", "-i", str(pending["source"]),
                     "-frames:v", "1", "-vf", vf, "-q:v", "3", str(out))
    if not out.exists():  # clip shorter than 0.5 s
        await run_ffmpeg("ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(pending["source"]),
                         "-frames:v", "1", "-vf", vf, "-q:v", "3", str(out))
    return out.read_bytes()


def crop_caption(pending):
    return (f"✂️ *{shapes.label(shapes.make(pending['base'], 'fill'))}* – choose the area\n"
            f"Move the red box with the arrows, zoom in or out, then tap ✅ Crop it.\n"
            f"Position {round(pending['fx'] * 100)}% / {round(pending['fy'] * 100)}% · zoom {pending['zoom']:.2f}×")


async def download_source(msg, context, dest):
    media, _ = get_media(msg)
    size = getattr(media, "file_size", None)
    if size and size > MAX_INPUT_BYTES:
        raise ValueError("This file is larger than 20 MB. Please send a smaller GIF/video.")
    tg_file = await context.bot.get_file(media.file_id, read_timeout=120, write_timeout=120, connect_timeout=30, pool_timeout=30)
    await tg_file.download_to_drive(custom_path=str(dest), read_timeout=120, write_timeout=120, connect_timeout=30, pool_timeout=30)
    if dest.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("This file is larger than the 20 MB input limit.")


async def start_crop_session(msg, context, base, fx=None, fy=None, zoom=None):
    """Download the clip once and show the area picker with a preview."""
    discard_crop(context)
    tmp = tempfile.TemporaryDirectory(dir=TMP_DIR)
    status = await msg.reply_text("⏳ Preparing preview…")
    try:
        source = Path(tmp.name) / "input"
        await download_source(msg, context, source)
        sw, sh = await probe_size(source)
        pending = {"msg": msg, "base": base, "mode": "fill", "tmp": tmp, "source": source, "sw": sw, "sh": sh,
                   "fx": 0.5 if fx is None else fx, "fy": 0.5 if fy is None else fy, "zoom": zoom or 1.0}
        context.user_data["pending_crop"] = pending
        photo = await render_crop_preview(pending)
        await msg.reply_photo(photo=photo, caption=crop_caption(pending), parse_mode="Markdown", reply_markup=adjust_keyboard())
        await status.delete()
    except Exception as exc:
        tmp.cleanup()
        context.user_data.pop("pending_crop", None)
        log.exception("Crop preview failed")
        await status.edit_text("❌ " + (str(exc)[:850] or "Could not prepare the preview."))


async def finish_mode_choice(q, context, base, mode):
    """After a shape (and mode) is picked in the crop flow."""
    pending = context.user_data.get("pending_crop")
    msg = pending["msg"]
    if mode == "fit":
        context.user_data.pop("pending_crop", None)
        await q.edit_message_text(f"✂️ Cropping to *{shapes.label(shapes.make(base, 'fit'))}*…", parse_mode="Markdown")
        context.application.create_task(process_media(msg, context, shapes.make(base, "fit")))
    else:
        await q.message.delete()
        context.application.create_task(start_crop_session(msg, context, base, pending.get("fx"), pending.get("fy"), pending.get("zoom")))


async def run_pending_crop(pending, context):
    try:
        window = (pending["fx"], pending["fy"], pending["zoom"])
        await process_media(pending["msg"], context, shapes.make(pending["base"], "fill"),
                            window=window, source_path=pending["source"])
    finally:
        pending["tmp"].cleanup()


async def crop_adjust(q, context, action):
    pending = context.user_data.get("pending_crop")
    if not pending or "source" not in pending:
        await q.message.reply_text("That crop request expired. Send the clip again.")
        return
    if action == "cancel":
        discard_crop(context)
        await q.message.delete()
        return
    if action == "ok":
        context.user_data.pop("pending_crop", None)
        try:
            await q.edit_message_caption(caption="✂️ Cropping…")
        except TelegramError:
            pass
        context.application.create_task(run_pending_crop(pending, context))
        return
    if action == "left":
        pending["fx"] = max(0.0, pending["fx"] - PAN_STEP)
    elif action == "right":
        pending["fx"] = min(1.0, pending["fx"] + PAN_STEP)
    elif action == "up":
        pending["fy"] = max(0.0, pending["fy"] - PAN_STEP)
    elif action == "down":
        pending["fy"] = min(1.0, pending["fy"] + PAN_STEP)
    elif action == "center":
        pending["fx"] = pending["fy"] = 0.5
    elif action == "zin":
        pending["zoom"] = min(shapes.MAX_ZOOM, pending["zoom"] * ZOOM_STEP)
    elif action == "zout":
        pending["zoom"] = max(1.0, pending["zoom"] / ZOOM_STEP)
    photo = await render_crop_preview(pending)
    try:
        await q.edit_message_media(media=InputMediaPhoto(media=photo, caption=crop_caption(pending), parse_mode="Markdown"),
                                   reply_markup=adjust_keyboard())
    except TelegramError as exc:
        if "not modified" not in str(exc).lower():
            raise


async def callback_handler(update, context):
    q = update.callback_query
    if not is_owner(update):
        await q.answer("Not authorised", show_alert=True)
        return
    await q.answer()
    data = q.data
    if data == "home":
        context.user_data.pop("flow", None)
        await q.edit_message_text("🎬 *FSticker Control Panel*\nChoose an action:", parse_mode="Markdown", reply_markup=main_keyboard())
    elif data == "create":
        context.user_data["flow"] = WAIT_TITLE
        await q.message.reply_text("Send the new sticker pack title (up to 64 characters).")
    elif data == "packs":
        await show_packs(q, OWNER_ID)
    elif data == "select":
        await show_packs(q, OWNER_ID, "select")
    elif data == "help":
        await q.message.reply_text("Create a pack, select it as active, then send GIFs/videos. Converted stickers are added automatically and sent back to you.", reply_markup=main_keyboard())
    elif data == "shape_new":
        await q.edit_message_text("Choose the default shape for this new pack:", reply_markup=shape_keyboard("new"))
    elif data.startswith("shapeedit:"):
        pack_id = int(data.split(":", 1)[1])
        pack = get_pack(pack_id, OWNER_ID)
        if pack:
            await q.edit_message_text(f"Choose the shape for *{pack['title']}*. This applies to stickers added from now on.", parse_mode="Markdown", reply_markup=shape_keyboard(str(pack_id)))
    elif data.startswith("setshape:"):
        _, target, base = data.split(":", 2)
        if base not in shapes.SHAPES:
            return
        back = "shape_new" if target == "new" else f"shapeedit:{target}"
        await q.edit_message_text(f"*{shapes.SHAPES[base][0]}* – choose how the clip fills it:\n\n{shapes.MODE_HELP}",
            parse_mode="Markdown", reply_markup=mode_keyboard(target, base, back))
    elif data.startswith("setmode:"):
        _, target, base, mode = data.split(":", 3)
        shape = shapes.make(base, mode)
        if not shapes.normalize(shape):
            return
        if target == "new":
            context.user_data["pack_shape"] = shape
            context.user_data["flow"] = WAIT_MEDIA
            await q.edit_message_text(f"✅ Default shape: *{shapes.label(shape)}*. Now send the first GIF or video to create the pack.", parse_mode="Markdown")
        else:
            pack_id = int(target)
            pack = get_pack(pack_id, OWNER_ID)
            if pack:
                set_pack_shape(pack_id, OWNER_ID, shape)
                await q.edit_message_text(f"✅ Shape changed to *{shapes.label(shape)}*. It will apply to new stickers.", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back to pack", callback_data=f"open:{pack_id}")]]))
    elif data == "cropcancel":
        discard_crop(context)
        await q.edit_message_text("Crop cancelled.")
    elif data == "cropback":
        if context.user_data.get("pending_crop"):
            await q.edit_message_text("✂️ Pick a shape to crop this clip into:", reply_markup=crop_shape_keyboard())
    elif data.startswith("cropshape:"):
        base = data.split(":", 1)[1]
        pending = context.user_data.get("pending_crop")
        if base not in shapes.SHAPES or not pending:
            await q.edit_message_text("That crop request expired. Send the clip again.")
            return
        pending["base"] = base
        if pending.get("mode"):
            await finish_mode_choice(q, context, base, pending["mode"])
        else:
            await q.edit_message_text(f"*{shapes.SHAPES[base][0]}* – choose how the clip fills it:\n\n{shapes.MODE_HELP}",
                parse_mode="Markdown", reply_markup=crop_mode_keyboard(base))
    elif data.startswith("cropmode:"):
        _, base, mode = data.split(":", 2)
        pending = context.user_data.get("pending_crop")
        if not pending or base not in shapes.SHAPES or mode not in shapes.MODES:
            await q.edit_message_text("That crop request expired. Send the clip again.")
            return
        await finish_mode_choice(q, context, base, mode)
    elif data.startswith("cropadj:"):
        await crop_adjust(q, context, data.split(":", 1)[1])
    elif data.startswith("delsticker:"):
        _, p_id, item_id = data.split(":")
        pack_id, item_id = int(p_id), int(item_id)
        pack = get_pack(pack_id, OWNER_ID)
        if not pack:
            await q.edit_message_text("Pack not found.")
            return
        with pool.connection() as c:
            item = c.execute("SELECT * FROM sticker_items WHERE id=%s AND pack_id=%s", (item_id, pack_id)).fetchone()
        if not item or not item["file_unique_id"]:
            await q.edit_message_text("I couldn't identify that sticker safely. Reopen Manage Stickers to sync the pack.")
            return
        try:
            await context.bot.delete_sticker_from_set(item["telegram_file_id"])
        except TelegramError as exc:
            await q.edit_message_text(f"Telegram couldn't delete the sticker: {exc}")
            return
        remove_sticker_record(item_id, pack_id)
        await q.edit_message_text("✅ Sticker deleted.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Manage remaining stickers", callback_data=f"stickers:{pack_id}")],
            [InlineKeyboardButton("Back to pack", callback_data=f"open:{pack_id}")]]))
    elif ":" in data:
        action, raw_id = data.split(":", 1)
        try:
            pack_id = int(raw_id)
        except ValueError:
            return
        pack = get_pack(pack_id, OWNER_ID)
        if not pack:
            await q.edit_message_text("That pack no longer exists.", reply_markup=main_keyboard())
            return
        if action in ("open", "choose"):
            if action == "choose":
                update_user(OWNER_ID, active_pack_id=pack_id, draft_pack_title=None)
                await q.edit_message_text(f"✅ Active pack: *{pack['title']}*\nNow send a GIF or video.", parse_mode="Markdown",
                                          reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Main Menu", callback_data="home")]]))
            else:
                await show_pack_detail(q, pack)
        elif action == "active":
            update_user(OWNER_ID, active_pack_id=pack_id, draft_pack_title=None)
            await q.edit_message_text(f"✅ *{pack['title']}* is now your active pack. Send a GIF or video to add stickers.",
                                      parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Main Menu", callback_data="home")]]))
        elif action == "rename":
            context.user_data["flow"] = WAIT_RENAME
            context.user_data["rename_pack_id"] = pack_id
            await q.message.reply_text(f"Send the new title for *{pack['title']}*.", parse_mode="Markdown")
        elif action == "stickers":
            try:
                await refresh_pack_stickers(context.bot, pack)
            except TelegramError as exc:
                await q.edit_message_text(f"Telegram couldn't load this pack: {exc}")
                return
            items = list_stickers(pack_id)
            if not items:
                await q.edit_message_text("This pack has no stickers.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data=f"open:{pack_id}")]]))
                return
            rows = [[InlineKeyboardButton(f"🗑 Delete sticker {i+1}", callback_data=f"delsticker:{pack_id}:{it['id']}")] for i, it in enumerate(items)]
            rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"open:{pack_id}")])
            await q.edit_message_text("Choose the sticker to delete:", reply_markup=InlineKeyboardMarkup(rows))
        elif action == "delpack":
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("Yes, delete pack", callback_data=f"confirmdel:{pack_id}"),
                                        InlineKeyboardButton("Cancel", callback_data=f"open:{pack_id}")]])
            await q.edit_message_text(f"⚠️ Delete *{pack['title']}* and all its stickers? This cannot be undone.", parse_mode="Markdown", reply_markup=kb)
        elif action == "confirmdel":
            try:
                await context.bot.delete_sticker_set(pack["short_name"])
            except TelegramError as exc:
                await q.edit_message_text(f"Telegram did not delete the pack: {exc}\nYour database record was kept.")
                return
            delete_pack_record(pack_id, OWNER_ID)
            await q.edit_message_text("✅ Sticker pack deleted.", reply_markup=main_keyboard())
    elif data.startswith("confirmdel:"):
        # handled in the colon branch above
        pass


def get_media(message):
    if message.animation:
        return message.animation, "animation"
    if message.video:
        return message.video, "video"
    if message.document:
        mime = (message.document.mime_type or "").lower()
        name = (message.document.file_name or "").lower()
        if mime == "image/gif" or name.endswith(".gif"):
            return message.document, "GIF"
        if mime.startswith("video/") or name.endswith((".mp4", ".mov", ".mkv", ".webm")):
            return message.document, "video"
    return None, None


async def convert_to_webm(source: Path, output: Path, shape="square", window=None):
    """Encode the first three seconds to a transparent 512x512 VP9 sticker."""
    vf = shapes.build_video_filter(shape, window)
    last_error = ""
    for bitrate in ("450k", "320k", "230k", "160k", "110k", "75k"):
        filt = ["-filter_complex", vf, "-map", "[out]"] if shapes.is_complex(vf) else ["-vf", vf]
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(source),
               "-t", "3", "-an", *filt, "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
               "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "600k", "-deadline", "good",
               "-cpu-used", "5", "-auto-alt-ref", "0", "-metadata:s:v:0", "alpha_mode=1",
               "-f", "webm", str(output)]
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(proc.communicate(), timeout=180)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            # A lower bitrate would not be faster; stop instead of waiting 100 s per attempt.
            raise ValueError("Encoding took too long on this server. Try a shorter or smaller clip, or a simpler shape.")
        if proc.returncode == 0 and output.exists():
            size = output.stat().st_size
            if size <= MAX_STICKER_BYTES:
                return
            last_error = f"Compressed output was {size // 1024} KB."
        else:
            last_error = err.decode("utf-8", "ignore")[-500:]
    raise ValueError("Could not encode this clip under Telegram's 256 KB sticker limit. Try a simpler clip. " + last_error)


async def handle_text(update, context):
    if not is_owner(update):
        return
    flow = context.user_data.get("flow")
    text = (update.effective_message.text or "").strip()
    if not flow or text.startswith("/"):
        return
    if flow == WAIT_TITLE:
        if not text or len(text) > 64:
            await update.effective_message.reply_text("Please send a title between 1 and 64 characters.")
            return
        context.user_data["draft_title"] = text
        context.user_data["flow"] = WAIT_EMOJI
        await update.effective_message.reply_text("Now send ONE emoji to use for every sticker in this pack (for example 😂).")
    elif flow == WAIT_EMOJI:
        # Accept one visible emoji grapheme; Telegram validates association when creating sticker.
        emoji = text
        if len(emoji) > 16 or not any(ord(ch) > 127 for ch in emoji):
            await update.effective_message.reply_text("Please send one emoji, such as 😂 or ❤️.")
            return
        context.user_data["pack_emoji"] = emoji
        context.user_data["flow"] = WAIT_SHAPE
        await update.effective_message.reply_text(
            f"📦 Emoji saved: {emoji}. Choose the default sticker shape:", reply_markup=shape_keyboard("new"))
    elif flow == WAIT_RENAME:
        if len(text) > 64:
            await update.effective_message.reply_text("Title must be 64 characters or fewer.")
            return
        pack_id = context.user_data.get("rename_pack_id")
        pack = get_pack(pack_id, OWNER_ID)
        if not pack:
            context.user_data.pop("flow", None)
            await update.effective_message.reply_text("Pack not found.", reply_markup=main_keyboard())
            return
        try:
            await context.bot.set_sticker_set_title(pack["short_name"], text)
            rename_pack_record(pack_id, OWNER_ID, text)
            await update.effective_message.reply_text("✅ Pack title updated.", reply_markup=main_keyboard())
        except TelegramError as exc:
            await update.effective_message.reply_text(f"Telegram couldn't change the title: {exc}")
        context.user_data.pop("flow", None)


async def handle_media(update, context):
    if not is_owner(update):
        return await deny(update)
    msg = update.effective_message
    media, _ = get_media(msg)
    if not media:
        return
    state = get_user(OWNER_ID)
    has_pack = bool(state["active_pack_id"] and get_pack(state["active_pack_id"], OWNER_ID))
    creating = context.user_data.get("flow") == WAIT_MEDIA and context.user_data.get("draft_title")
    if not creating and not has_pack:
        await msg.reply_text("First choose Create Pack or select an Active Pack from the menu.", reply_markup=main_keyboard())
        return
    # A caption starting with "crop" cuts this one clip into a shape, whatever the pack's default is:
    #   crop                    -> pick the shape, then the area, with buttons
    #   crop heart              -> pick the area for a heart (fill)
    #   crop heart fit          -> keep the whole clip, heart cut-out, transparent outside
    #   crop heart now          -> heart from the centre straight away
    #   crop circle x70 y30 zoom2 / crop circle right top -> preset area (add "now" to skip the picker)
    crop = shapes.parse_crop_caption(msg.caption)
    if crop is None:
        return await process_media(msg, context)
    base, mode = crop["base"], crop["mode"]
    window = None
    if crop["fx"] is not None or crop["fy"] is not None or crop["zoom"] is not None:
        window = (0.5 if crop["fx"] is None else crop["fx"], 0.5 if crop["fy"] is None else crop["fy"], crop["zoom"] or 1.0)
    if base and mode == "fit":
        return await process_media(msg, context, shapes.make(base, "fit"))
    if base and crop["now"]:
        return await process_media(msg, context, shapes.make(base, "fill"), window=window)
    if base:
        return await start_crop_session(msg, context, base, *(window or (None, None, None)))
    discard_crop(context)
    context.user_data["pending_crop"] = {"msg": msg, "mode": mode,
        "fx": crop["fx"], "fy": crop["fy"], "zoom": crop["zoom"]}
    await msg.reply_text("✂️ Pick a shape to crop this clip into:", reply_markup=crop_shape_keyboard())


async def process_media(msg, context, shape_override=None, window=None, source_path=None):
    media, source_type = get_media(msg)
    if not media:
        return
    state = get_user(OWNER_ID)
    pack = get_pack(state["active_pack_id"], OWNER_ID) if state["active_pack_id"] else None
    creating = context.user_data.get("flow") == WAIT_MEDIA and context.user_data.get("draft_title")
    if not creating and not pack:
        await msg.reply_text("First choose Create Pack or select an Active Pack from the menu.", reply_markup=main_keyboard())
        return
    file_size = getattr(media, "file_size", None)
    if file_size and file_size > MAX_INPUT_BYTES:
        await msg.reply_text("❌ This file is larger than 20 MB. Please send a smaller GIF/video.")
        return
    status = await msg.reply_text("⏳ Downloading and converting your video into an animated sticker…"
                                  if not source_path else "⏳ Converting your cropped video into an animated sticker…")
    with tempfile.TemporaryDirectory(dir=TMP_DIR) as td:
        source, output = Path(td) / "input", Path(td) / "sticker.webm"
        try:
            if source_path:
                source = Path(source_path)
            else:
                await download_source(msg, context, source)
            shape = shape_override or (context.user_data.get("pack_shape", "square") if creating else pack.get("shape", "square"))
            await convert_to_webm(source, output, shape, window)
            if creating:
                title = context.user_data["draft_title"]
                emoji = context.user_data["pack_emoji"]
                base = safe_slug(title)
                short_name = f"{base}_by_{bot_username.lower()}"
                sticker = InputSticker(sticker=output.read_bytes(), format="video", emoji_list=[emoji])
                for attempt in range(6):
                    try:
                        await context.bot.create_new_sticker_set(user_id=OWNER_ID, name=short_name,
                            title=title, stickers=[sticker])
                        break
                    except TelegramError as exc:
                        if "OCCUPIED" in str(exc).upper() or "ALREADY OCCUPIED" in str(exc).upper():
                            short_name = f"{base}_{secrets.token_hex(2)}_by_{bot_username.lower()}"
                            continue
                        raise
                else:
                    raise RuntimeError("Couldn't find an available sticker pack name.")
                pack_id = create_pack(OWNER_ID, title, short_name, emoji, context.user_data.get("pack_shape", "square"))
                update_user(OWNER_ID, active_pack_id=pack_id, draft_pack_title=None)
                context.user_data.pop("flow", None)
                context.user_data.pop("draft_title", None)
                context.user_data.pop("pack_emoji", None)
                context.user_data.pop("pack_shape", None)
                pack = get_pack(pack_id, OWNER_ID)
            else:
                sticker = InputSticker(sticker=output.read_bytes(), format="video", emoji_list=[pack["emoji"]])
                await context.bot.add_sticker_to_set(user_id=OWNER_ID, name=pack["short_name"], sticker=sticker)
            # Telegram is the source of truth for file IDs; sync and send the exact new sticker.
            sticker_set = await context.bot.get_sticker_set(pack["short_name"])
            known = {x["file_unique_id"] for x in list_stickers(pack["id"]) if x["file_unique_id"]}
            new_stickers = [s for s in sticker_set.stickers if s.file_unique_id not in known]
            if new_stickers:
                new_sticker = new_stickers[-1]
            else:
                # For first sticker, DB is empty; otherwise Telegram may deduplicate identical media.
                new_sticker = sticker_set.stickers[-1]
            save_sticker(pack["id"], new_sticker, source_type)
            await status.edit_text(f"✅ Added to *{pack['title']}*.", parse_mode="Markdown")
            await context.bot.send_sticker(chat_id=OWNER_ID, sticker=new_sticker.file_id)
            await context.bot.send_message(chat_id=OWNER_ID,
                text=f"Sticker uploaded successfully.\nPack: {pack['title']}\nhttps://t.me/addstickers/{pack['short_name']}")
        except Exception as exc:
            log.exception("Sticker processing failed")
            await status.edit_text("❌ " + (str(exc)[:850] or "Sticker processing failed."))


async def cancel_cmd(update, context):
    if not is_owner(update):
        return await deny(update)
    context.user_data.pop("flow", None)
    context.user_data.pop("draft_title", None)
    context.user_data.pop("pack_emoji", None)
    context.user_data.pop("pack_shape", None)
    discard_crop(context)
    await update.effective_message.reply_text("Cancelled.", reply_markup=main_keyboard())


async def done_cmd(update, context):
    if not is_owner(update):
        return await deny(update)
    update_user(OWNER_ID, active_pack_id=None, draft_pack_title=None)
    context.user_data.pop("flow", None)
    await update.effective_message.reply_text("No active pack selected.", reply_markup=main_keyboard())


async def sync_bot_profile(bot):
    """Set name, descriptions and the command menu; drop stale ones. Safe to re-run."""
    async def attempt(label, coro):
        try:
            return await coro
        except TelegramError as e:
            log.warning("profile sync (%s) skipped: %s", label, e)
    # Default (no language) values.
    cur = await attempt("get name", bot.get_my_name())
    if cur is None or cur.name != BOT_NAME:
        await attempt("name", bot.set_my_name(name=BOT_NAME))
    cur = await attempt("get description", bot.get_my_description())
    if cur is None or cur.description != BOT_DESCRIPTION:
        await attempt("description", bot.set_my_description(description=BOT_DESCRIPTION))
    cur = await attempt("get short description", bot.get_my_short_description())
    if cur is None or cur.short_description != BOT_SHORT_DESCRIPTION:
        await attempt("short description", bot.set_my_short_description(short_description=BOT_SHORT_DESCRIPTION))
    # Commands: real list for the default scope, nothing for the other scopes.
    # Telegram shows the most specific command list: chat > all_private_chats > default,
    # each with a per-language variant first. Sweep every scope and language.
    scopes = [BotCommandScopeAllPrivateChats(), BotCommandScopeAllGroupChats(),
              BotCommandScopeAllChatAdministrators(), BotCommandScopeChat(chat_id=OWNER_ID),
              BotCommandScopeDefault()]
    for scope in scopes:
        for lc in [None] + PROFILE_LANGS:
            await attempt("clear commands", bot.delete_my_commands(scope=scope, language_code=lc))
    if BOT_MENU:
        await attempt("commands", bot.set_my_commands(BOT_COMMANDS, scope=BotCommandScopeDefault()))
    await attempt("menu button", bot.set_chat_menu_button(
        menu_button=MenuButtonCommands() if BOT_MENU else MenuButtonDefault()))
    await attempt("menu button (owner chat)", bot.set_chat_menu_button(
        chat_id=OWNER_ID, menu_button=MenuButtonCommands() if BOT_MENU else MenuButtonDefault()))
    # Per-language leftovers.
    for lc in PROFILE_LANGS:
        n = await attempt("get lang name", bot.get_my_name(language_code=lc))
        if n and n.name and n.name != BOT_NAME:
            await attempt("clear lang name", bot.set_my_name(name="", language_code=lc))
        d = await attempt("get lang description", bot.get_my_description(language_code=lc))
        if d and d.description and d.description != BOT_DESCRIPTION:
            await attempt("clear lang description", bot.set_my_description(description="", language_code=lc))
        sd = await attempt("get lang short", bot.get_my_short_description(language_code=lc))
        if sd and sd.short_description and sd.short_description != BOT_SHORT_DESCRIPTION:
            await attempt("clear lang short", bot.set_my_short_description(short_description="", language_code=lc))
    log.info("Bot profile synced (name=%r)", BOT_NAME)


async def on_error(update, context):
    log.error("Unhandled error", exc_info=context.error)
    try:
        if isinstance(update, Update):
            if update.callback_query:
                await update.callback_query.message.reply_text("⚠️ Something went wrong. Please try again.")
            elif update.effective_message:
                await update.effective_message.reply_text("⚠️ Something went wrong. Please try again.")
    except TelegramError:
        pass


async def on_startup():
    global tg_app, bot_username
    pool.open(wait=True)
    init_db()
    from telegram.request import HTTPXRequest
    request = HTTPXRequest(connection_pool_size=16, connect_timeout=30, read_timeout=120, write_timeout=120, pool_timeout=30)
    tg_app = Application.builder().token(BOT_TOKEN).request(request).get_updates_request(request).build()
    await tg_app.initialize()
    me = await tg_app.bot.get_me()
    bot_username = me.username or ""
    if not bot_username:
        raise RuntimeError("Could not determine bot username.")
    tg_app.add_error_handler(on_error)
    tg_app.add_handler(CommandHandler("start", start))
    tg_app.add_handler(CommandHandler("help", help_cmd))
    tg_app.add_handler(CommandHandler("cancel", cancel_cmd))
    tg_app.add_handler(CommandHandler("done", done_cmd))
    tg_app.add_handler(CallbackQueryHandler(callback_handler))
    tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    tg_app.add_handler(MessageHandler(filters.VIDEO | filters.ANIMATION | filters.Document.ALL, handle_media))
    await tg_app.start()
    if SYNC_PROFILE:
        tg_app.create_task(sync_bot_profile(tg_app.bot), update=None)
    if PUBLIC_URL:
        await tg_app.bot.set_webhook(url=f"{PUBLIC_URL}/telegram/{WEBHOOK_SECRET}",
            secret_token=WEBHOOK_SECRET, allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
        log.info("Bot @%s webhook configured", bot_username)
    else:
        await tg_app.bot.delete_webhook(drop_pending_updates=True)
        await tg_app.updater.start_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
        log.info("Bot @%s running in long-polling mode", bot_username)


@app.on_event("startup")
async def startup_event():
    await on_startup()


@app.on_event("shutdown")
async def shutdown_event():
    if tg_app:
        if PUBLIC_URL:
            await tg_app.bot.delete_webhook()
        elif tg_app.updater and tg_app.updater.running:
            await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()
    pool.close()


@app.get("/")
async def health():
    return {"ok": True, "service": "private-animated-sticker-bot"}


@app.post("/telegram/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if not secrets.compare_digest(secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=404)
    header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secrets.compare_digest(header_secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=403)
    data = await request.json()
    update = Update.de_json(data, tg_app.bot)
    message = update.effective_message
    is_media = bool(message and (message.animation or message.video or message.document))
    if is_media:
        # Do not keep Telegram's webhook request open while downloading/encoding media.
        tg_app.create_task(tg_app.process_update(update), update=f"media update {update.update_id}")
    else:
        await tg_app.process_update(update)
    return JSONResponse({"ok": True})
