import asyncio, json, logging, os, re, subprocess, tempfile, uuid
from pathlib import Path

import asyncpg, imageio_ffmpeg
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, KeyboardButton, Message,
                           InlineKeyboardButton as IB, InlineKeyboardMarkup as IM,
                           ReplyKeyboardMarkup)
import aiohttp
from aiohttp import web
from instagrapi import Client

logging.basicConfig(level=logging.INFO)
env = os.environ
OWNER = int(env["OWNER_ID"])
DIR = Path(tempfile.mkdtemp())

bot = Bot(env["BOT_TOKEN"])
dp = Dispatcher()
dp.message.filter(F.from_user.id == OWNER)
dp.callback_query.filter(F.from_user.id == OWNER)

db: asyncpg.Pool = None
clients: dict = {}
lock = asyncio.Lock()
LINK = re.compile(r"instagram\.com/(?:[\w.]+/)?(?:reels?|p|tv)/([\w-]+)")
KB = ReplyKeyboardMarkup(resize_keyboard=True,
                         keyboard=[[KeyboardButton(text="🖼 Oblojkani o'zgartirish")]])


class S(StatesGroup):
    tags = State()
    cover = State()
    new_cover = State()


async def login(prefix: str) -> Client:
    if prefix in clients:
        return clients[prefix]
    cl = Client()
    cl.delay_range = [0, 1]
    saved = await db.fetchval("SELECT data FROM sessions WHERE name=$1", prefix)
    if saved:
        cl.set_settings(json.loads(saved))
    seed = env.get(f"{prefix}_2FA_SEED", "").replace(" ", "")
    code = cl.totp_generate_code(seed) if seed else ""
    await asyncio.to_thread(cl.login, env[f"{prefix}_USERNAME"], env[f"{prefix}_PASSWORD"],
                            verification_code=code)
    await db.execute("INSERT INTO sessions VALUES($1,$2) ON CONFLICT(name) DO UPDATE SET data=$2",
                     prefix, json.dumps(cl.get_settings(), default=str))
    clients[prefix] = cl
    return cl


async def fetch(url: str, path: Path):
    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async with sess.get(url) as r:
            r.raise_for_status()
            with open(path, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 20):
                    f.write(chunk)


async def offer(m: Message, path: Path):
    vid = path.stem
    kb = IM(inline_keyboard=[[IB(text="🎵 MP3", callback_data=f"mp3:{vid}"),
                              IB(text="📤 Instagramga joylash", callback_data=f"post:{vid}")]])
    if path.stat().st_size < 49_000_000:
        await m.answer_video(FSInputFile(path), reply_markup=kb)
    else:
        await m.answer("Video tayyor.", reply_markup=kb)


@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Instagram Reels havolasini yoki video fayl yuboring.", reply_markup=KB)


@dp.message(F.text == "🖼 Oblojkani o'zgartirish")
async def change_cover(m: Message, state: FSMContext):
    await state.set_state(S.new_cover)
    await m.answer("Yangi oblojka rasmini yuboring.")


@dp.message(F.text.regexp(LINK, mode="search"))
async def by_link(m: Message, state: FSMContext):
    await state.clear()
    code = LINK.search(m.text).group(1)
    wait = await m.answer("⏳ Yuklanmoqda...")
    try:
        src = await login("SRC" if env.get("SRC_USERNAME") else "DST")
        pk = await asyncio.to_thread(src.media_pk_from_url, f"https://www.instagram.com/reel/{code}/")
        media = await asyncio.to_thread(src.media_info, pk)
        if media.media_type != 2:  # 2 = video
            await wait.edit_text("Bu havolada video yo'q (rasm yoki karusel).")
            return
        path = DIR / f"{uuid.uuid4().hex[:10]}.mp4"
        if media.video_url:
            await fetch(str(media.video_url), path)
        else:
            got = Path(await asyncio.to_thread(src.clip_download, int(pk), DIR))
            path = got.rename(path)
    except Exception as e:
        logging.exception("download")
        clients.clear()
        await wait.edit_text(f"Xato: {type(e).__name__}: {str(e)[:300]}")
        return
    await wait.delete()
    await offer(m, path)


@dp.message(F.video)
async def by_file(m: Message, state: FSMContext):
    await state.clear()
    if (m.video.file_size or 0) > 20_000_000:
        await m.answer("Telegram botlari 20 MB dan katta faylni yuklay olmaydi.")
        return
    path = DIR / f"{uuid.uuid4().hex[:10]}.mp4"
    await bot.download(m.video, destination=path)
    await offer(m, path)


def video_of(data: str):
    path = DIR / f"{data.split(':')[1]}.mp4"
    return path if path.exists() else None


@dp.callback_query(F.data.startswith("mp3:"))
async def to_mp3(c: CallbackQuery):
    await c.answer()
    path = video_of(c.data)
    if not path:
        return await c.message.answer("Video o'chib ketgan, qayta yuboring.")
    out = path.with_suffix(".mp3")
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-i", str(path), "-vn", "-b:a", "192k", str(out)]
    res = await asyncio.to_thread(subprocess.run, cmd, capture_output=True)
    if res.returncode:
        return await c.message.answer("Bu videoda ovoz topilmadi.")
    await c.message.answer_audio(FSInputFile(out, filename="musiqa.mp3"))


@dp.callback_query(F.data.startswith("post:"))
async def ask_tags(c: CallbackQuery, state: FSMContext):
    await c.answer()
    if not video_of(c.data):
        return await c.message.answer("Video o'chib ketgan, qayta yuboring.")
    await state.set_state(S.tags)
    await state.update_data(vid=c.data.split(":")[1])
    await c.message.answer("Caption va heshteglarni yozing.")


@dp.message(S.tags, F.text)
async def got_tags(m: Message, state: FSMContext):
    await state.update_data(caption=m.text)
    await state.set_state(S.cover)
    saved = await db.fetchval("SELECT image FROM cover WHERE id=1")
    if not saved:
        return await m.answer("Oblojka rasmini yuboring, saqlab qo'yaman.")
    kb = IM(inline_keyboard=[[IB(text="✅ Shu oblojka bilan joylash", callback_data="go")]])
    await m.answer_photo(BufferedInputFile(saved, "cover.jpg"), reply_markup=kb,
                         caption="Saqlangan oblojka. O'zgartirish uchun yangi rasm yuboring.")


async def save_cover(m: Message):
    buf = await bot.download(m.photo[-1])
    await db.execute("INSERT INTO cover VALUES(1,$1) ON CONFLICT(id) DO UPDATE SET image=$1",
                     buf.read())


@dp.message(S.new_cover, F.photo)
async def set_cover(m: Message, state: FSMContext):
    await save_cover(m)
    await state.clear()
    await m.answer("Oblojka saqlandi.")


@dp.message(S.cover, F.photo)
async def cover_then_post(m: Message, state: FSMContext):
    await save_cover(m)
    await publish(m, state)


@dp.callback_query(S.cover, F.data == "go")
async def use_saved(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await publish(c.message, state)


async def publish(m: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    path = DIR / f"{data['vid']}.mp4"
    cover = DIR / f"{data['vid']}.jpg"
    cover.write_bytes(await db.fetchval("SELECT image FROM cover WHERE id=1"))
    await m.answer("⏳ Joylanmoqda...")
    try:
        async with lock:
            dst = await login("DST")
            await asyncio.to_thread(dst.clip_upload, path, data["caption"], thumbnail=cover)
    except Exception as e:
        logging.exception("upload")
        clients.clear()
        return await m.answer(f"Xato: {type(e).__name__}: {str(e)[:300]}\n"
                              "Qayta urinishdan oldin Instagram ilovasini tekshiring.")
    await m.answer("✅ Reels joylandi.")


async def main():
    global db
    # Avval port ochiladi (Render shuni kutadi), keyin baza
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(env.get("PORT", 10000))).start()
    logging.info("Veb-port ochildi")

    db = await asyncpg.create_pool(env["DATABASE_URL"], timeout=60)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS sessions(name TEXT PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS cover(id INT PRIMARY KEY, image BYTEA);
    """)
    logging.info("Baza ulandi, bot ishga tushdi")
    await dp.start_polling(bot)


asyncio.run(main())
