import logging
import os

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
    MenuButtonWebApp,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

# ============ НАСТРОЙКИ ============
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "knot-secret-2026")
PORT = int(os.getenv("PORT", 3000))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в переменных окружения")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

# ============ БОТ И ДИСПЕТЧЕР ============
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()


# ============ КЛАВИАТУРА ============
def open_app_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="⚡️ Открыть Knot",
            web_app=WebAppInfo(url=WEBAPP_URL),
        )
    ]])


# ============ ХЭНДЛЕРЫ ============
@dp.message(CommandStart())
async def cmd_start(msg: Message):
    name = msg.from_user.first_name or "друг"
    text = (
        f"Привет, <b>{name}</b>! 👋\n\n"
        f"<b>⚡️ Knot</b> — твоя соцсеть прямо в Telegram.\n"
        f"Лента, посты, лайки, подписки — всё здесь.\n\n"
        f"<i>Tie your world together</i>\n\n"
        f"Жми кнопку ниже 👇"
    )
    await msg.answer(text, reply_markup=open_app_kb())


@dp.message(Command("help"))
async def cmd_help(msg: Message):
    await msg.answer(
        "<b>Что умеет Knot:</b>\n\n"
        "• /start — открыть приложение\n"
        "• /help — эта справка\n"
        "• /about — о проекте\n\n"
        "Внутри Mini App: лента, посты, лайки, подписки."
    )


@dp.message(Command("about"))
async def cmd_about(msg: Message):
    await msg.answer(
        "⚡️ <b>Knot</b>\n"
        "<i>Tie your world together</i>\n\n"
        "Соцсеть нового формата — без установки и регистрации. "
        "Открывается в один клик прямо в Telegram."
    )


@dp.message(F.web_app_data)
async def on_webapp_data(msg: Message):
    data = msg.web_app_data.data
    logging.info(f"WebApp data from {msg.from_user.id}: {data}")
    await msg.answer(
        f"📩 <b>Получено из приложения:</b>\n"
        f"<code>{data}</code>"
    )


# ============ WEBHOOK ============
async def on_startup(app: web.Application):
    if not WEBAPP_URL:
        logging.warning("WEBAPP_URL пустой — webhook не установлен")
        return

    webhook_url = f"{WEBAPP_URL.rstrip('/')}{WEBHOOK_PATH}"
    await bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        drop_pending_updates=True,
    )

    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Открыть Knot",
                web_app=WebAppInfo(url=WEBAPP_URL),
            )
        )
    except Exception as e:
        logging.warning(f"Не удалось установить menu button: {e}")

    me = await bot.get_me()
    logging.info(f"✅ Webhook установлен: {webhook_url}")
    logging.info(f"✅ Бот запущен: @{me.username}")


async def on_shutdown(app: web.Application):
    await bot.delete_webhook()
    await bot.session.close()
    logging.info("🛑 Бот остановлен")


# ============ ПРИЛОЖЕНИЕ ============
def create_app() -> web.Application:
    app = web.Application()

    # --- webhook ---
    handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
    )
    handler.register(app, path=WEBHOOK_PATH)

    setup_application(app, dp, bot=bot)

    # --- раздача Mini App из папки public/ ---
    base_dir = os.path.dirname(os.path.abspath(__file__))
    public_dir = os.path.join(base_dir, "public")
    index_file = os.path.join(public_dir, "index.html")

    async def index(request):
        if not os.path.exists(index_file):
            return web.Response(
                text="index.html не найден в папке public/",
                status=404,
            )
        return web.FileResponse(index_file)

    async def favicon(request):
        ico = os.path.join(public_dir, "favicon.ico")
        if os.path.exists(ico):
            return web.FileResponse(ico)
        return web.Response(status=204)

    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", favicon)

    if os.path.isdir(public_dir):
        app.router.add_static("/static/", path=public_dir, name="static")

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)

    return app


if __name__ == "__main__":
    app = create_app()
    logging.info(f"Запуск на 0.0.0.0:{PORT}")
    web.run_app(app, host="0.0.0.0", port=PORT)
