import os
import io
import random
import string
import logging
from datetime import datetime
from pathlib import Path

# Aiogram 3.x Imports
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.storage.redis import RedisStorage, DefaultKeyBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from dotenv import load_dotenv
import aiohttp
import redis.asyncio as aioredis

# Load environment variables
load_dotenv()

# Configuration
BOT_TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("API_KEY")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
API_BASE_URL = os.getenv("API_BASE_URL", "https://api.notrack.ai/api/v1/photos/undress")
WEBHOOK_URL = os.getenv("WEBHOOK_URL")
REDIS_URL = os.getenv("REDIS_URL", "")

# Setup Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

if not REDIS_URL.startswith(("redis://", "rediss://")):
    raise SystemExit(
        "REDIS_URL is missing or invalid. Set it to the Upstash Redis "
        "connection string (rediss://...), not the REST URL."
    )

# Initialize Redis Client
redis_client = aioredis.from_url(
    REDIS_URL,
    decode_responses=True,
)

# --- API Helper ---

async def call_undress_api(photo_bytes: bytes, age=None, breast_size=None, body_type=None, butt_size=None, cloth=None, post_gen=None):
    url = f"{API_BASE_URL}"
    
    data = aiohttp.FormData()
    data.add_field('photo', photo_bytes, filename='input.jpg', content_type='image/jpeg')
    
    if age: data.add_field('age', str(age))
    if breast_size: data.add_field('breast_size', str(breast_size))
    if body_type: data.add_field('body_type', str(body_type))
    if butt_size: data.add_field('butt_size', str(butt_size))
    if cloth: data.add_field('cloth', str(cloth))
    if post_gen: data.add_field('post_gen', str(post_gen))

    headers = {
        "Authorization": f"Bearer {API_KEY}",
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=data, headers=headers, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                if resp.status == 200:
                    return await resp.read()
                else:
                    error_text = await resp.text()
                    raise Exception(f"API Error {resp.status}: {error_text}")
    except Exception as e:
        logger.error(f"API Call Failed: {e}")
        raise e

# --- Database Helpers (Redis) ---

def get_user_key(user_id):
    return f"user:{user_id}"

def get_activation_code_key(code):
    return f"code:{code}"

async def init_db():
    try:
        await redis_client.ping()
        logger.info("Connected to Upstash Redis")
    except Exception as e:
        logger.error(f"Failed to connect to Redis: {e}")
        raise e

async def create_user(user_id, username):
    user_key = get_user_key(user_id)
    if not await redis_client.exists(user_key):
        now = datetime.now().isoformat()
        await redis_client.hset(user_key, mapping={
            "username": username,
            "credits": 0,
            "activation_code": "",
            "registered_at": now
        })
        await redis_client.sadd("all_users", user_id)

async def get_user(user_id):
    user_key = get_user_key(user_id)
    user_data = await redis_client.hgetall(user_key)
    if not user_data:
        return None
    user_data['credits'] = int(user_data.get('credits', 0))
    return user_data

async def update_credits(user_id, amount):
    user_key = get_user_key(user_id)
    await redis_client.hincrby(user_key, 'credits', amount)

async def generate_activation_code(credits, generated_by):
    while True:
        suffix = ''.join(random.choices(string.ascii_uppercase + string.digits, k=11))
        code = f"MVP-{suffix}"
        code_key = get_activation_code_key(code)
        if not await redis_client.exists(code_key):
            await redis_client.hset(code_key, mapping={
                "credits": credits,
                "used_by": "",
                "used_at": "",
                "generated_by": generated_by,
                "generated_at": datetime.now().isoformat()
            })
            await redis_client.sadd("all_codes", code)
            return code
    return None

async def redeem_code(user_id, code):
    code_key = get_activation_code_key(code)
    code_data = await redis_client.hgetall(code_key)

    if not code_data:
        return False, "Code not found"

    if code_data.get('used_by'):
        return False, "Code already used"

    credits_to_add = int(code_data.get('credits', 0))
    await update_credits(user_id, credits_to_add)

    await redis_client.hset(code_key, mapping={
        "used_by": user_id,
        "used_at": datetime.now().isoformat()
    })

    await redis_client.incr("stats:used_codes")
    return True, f"Added {credits_to_add} credits"

async def check_code_status(code):
    code_key = get_activation_code_key(code)
    code_data = await redis_client.hgetall(code_key)
    if not code_data:
        return None
    code_data['credits'] = int(code_data.get('credits', 0))
    return code_data

# --- FSM States ---

class RedeemState(StatesGroup):
    waiting_for_code = State()

class GenCreditState(StatesGroup):
    waiting_for_credits = State()

class CheckCodeState(StatesGroup):
    waiting_for_code = State()

# --- Handlers ---

dp = Dispatcher()
router = Router()
dp.include_router(router)

def get_main_menu_keyboard(user_credits):
    builder = InlineKeyboardBuilder()
    builder.button(text="📸 Undress Photo", callback_data="start_undress")
    builder.button(text="💎 Recharge Credits", callback_data="recharge")
    builder.button(text="👤 My Profile", callback_data="profile")
    builder.button(text="⚙️ Settings", callback_data="settings")
    builder.adjust(1, 2)
    return builder.as_markup()

def get_admin_panel_keyboard():
    builder = InlineKeyboardBuilder()
    builder.button(text="📊 Total Users", callback_data="admin_stats")
    builder.button(text="➕ Generate Code", callback_data="gen_code_start")
    builder.button(text="🔍 Check Code", callback_data="check_code_start")
    builder.button(text="📈 Credit Usage", callback_data="admin_usage")
    builder.button(text="🔙 Back to Menu", callback_data="back_to_menu")
    builder.adjust(1, 2)
    return builder.as_markup()

@router.message(Command("start"))
async def cmd_start(message: Message):
    user_id = message.from_user.id
    username = message.from_user.username or "Unknown"

    await create_user(user_id, username)
    user = await get_user(user_id)
    credits = user['credits'] if user else 0

    welcome_text = (
        f"👋 Welcome to the Ultimate Undress Bot!\n\n"
        f"Your Credits: **{credits}**\n\n"
        f"Send me a photo and type 'undress' to start, or use the menu below."
    )

    await message.answer(welcome_text, parse_mode="Markdown", reply_markup=get_main_menu_keyboard(credits))

@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("❌ Access Denied.")
        return

    await message.answer("🛠️ Admin Panel", reply_markup=get_admin_panel_keyboard())

@router.callback_query(F.data == "back_to_menu")
async def back_to_menu(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = await get_user(user_id)
    credits = user['credits'] if user else 0
    await callback.message.edit_text("🏠 Main Menu", reply_markup=get_main_menu_keyboard(credits))
    await callback.answer()

@router.callback_query(F.data == "profile")
async def cmd_profile(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = await get_user(user_id)
    if not user:
        await callback.answer("User not found.")
        return
        
    reg_date = user['registered_at'][:19] if user.get('registered_at') else "N/A"
    
    profile_text = (
        f"👤 **Profile Information**\n\n"
        f"ID: `{user_id}`\n"
        f"Credits: **{user['credits']}**\n"
        f"Registered: {reg_date}\n"
        f"Activation Code: `{user.get('activation_code', 'None')}`"
    )
    await callback.message.edit_text(profile_text, parse_mode="Markdown", reply_markup=get_main_menu_keyboard(user['credits']))
    await callback.answer()

@router.callback_query(F.data == "start_undress")
async def prompt_send_photo(callback: CallbackQuery):
    # For simplicity, we'll just tell the user to send a photo.
    # The generic photo handler below will catch it.
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Cancel", callback_data="cancel_undress")
    
    await callback.message.edit_text(
        "📸 Please send me the photo you want to undress.\n\n"
        "You can also add customization options:\n"
        "- /age [number]\n"
        "- /breast [size]\n"
        "- etc.\n\n"
        "Or just send the photo directly.",
        reply_markup=keyboard.as_markup()
    )
    await callback.answer()

@router.callback_query(F.data == "cancel_undress")
async def cancel_undress(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = await get_user(user_id)
    credits = user['credits'] if user else 0
    await callback.message.edit_text("Cancelled.", reply_markup=get_main_menu_keyboard(credits))
    await callback.answer()

@router.message(F.photo)
async def process_photo(message: Message):
    user_id = message.from_user.id
    
    user = await get_user(user_id)
    if not user:
        await message.answer("Please start with /start first.")
        return
        
    if user['credits'] < 2:
        await message.answer("❌ Not enough credits! Please recharge.")
        return

    new_credits = user['credits'] - 2
    await update_credits(user_id, -2)
    
    file = await message.photo[-1].get_file()
    photo_bytes = await file.download_as_bytearray()
    
    try:
        await message.answer("⏳ Processing... This may take up to 60 seconds.")
        
        result_image = await call_undress_api(photo_bytes)
        
        document = types.InputFile(io.BytesIO(result_image))
        await message.answer_document(document=document, caption="✅ Here is your result!")
        
    except Exception as e:
        logger.error(f"Error processing photo: {e}")
        await message.answer(f"❌ Error: {str(e)}")
        # Refund credits on error? Optional.
        # await update_credits(user_id, 2)

@router.callback_query(F.data == "recharge")
async def prompt_recharge(callback: CallbackQuery):
    builder = InlineKeyboardBuilder()
    builder.button(text="💰 Buy Credits", callback_data="buy_credits")
    builder.button(text="🔑 Redeem Code", callback_data="redeem_code_start")
    builder.button(text="🔙 Back", callback_data="back_to_menu")
    builder.adjust(1, 2)
    
    await callback.message.edit_text(
        "💎 Recharge Center\n\n"
        "You can buy credits using an Activation Code.\n"
        "Contact admin for codes or buy them from the marketplace.",
        reply_markup=builder.as_markup()
    )
    await callback.answer()

@router.callback_query(F.data == "buy_credits")
async def show_buy_info(callback: CallbackQuery):
    await callback.message.edit_text(
        "💰 **How to Buy:**\n\n"
        "1. Contact the admin.\n"
        "2. Receive an Activation Code (e.g., MVP-123456789AB).\n"
        "3. Click 'Redeem Code' below.\n\n"
        "**Pricing:**\n"
        "- Basic Generation: 2 Credits\n"
        "- Custom Parameters: 3 Credits",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardBuilder().button(text="🔙 Back", callback_data="recharge").as_markup()
    )
    await callback.answer()

@router.callback_query(F.data == "redeem_code_start")
async def prompt_redeem(callback: CallbackQuery):
    await callback.message.edit_text(
        "🔑 Enter your Activation Code:\n\n"
        "Format: MVP-XXXXXXXXXXX (14 chars)\n\n"
        "Reply with the code.",
        reply_markup=InlineKeyboardBuilder().button(text="Cancel", callback_data="back_to_menu").as_markup()
    )
    await callback.answer()
    # Use FSM to store state
    await callback.from_user.set_state(RedeemState.waiting_for_code)

@router.message(RedeemState.waiting_for_code)
async def process_redeem(message: Message, state: FSMContext):
    user_id = message.from_user.id
    code = message.text.strip()
    
    if not code.startswith("MVP-") or len(code) != 14:
        await message.answer("❌ Invalid Code Format. Must be MVP- followed by 11 characters.")
        await state.clear()
        return
            
    success, msg = await redeem_code(user_id, code)
    
    if success:
        await message.answer(f"✅ Success! {msg}", parse_mode="Markdown")
    else:
        await message.answer(f"❌ {msg}")
        
    await state.clear()
    
    user = await get_user(user_id)
    await message.answer(reply_markup=get_main_menu_keyboard(user['credits']))

@router.callback_query(F.data == "admin_stats")
async def admin_stats(callback: CallbackQuery):
    total_users = await redis_client.scard("all_users")
    total_codes = await redis_client.scard("all_codes")
    used_codes = await redis_client.get("stats:used_codes") or 0
    
    stats = (
        f"📊 **Admin Statistics**\n\n"
        f"Total Users: {total_users}\n"
        f"Total Codes Generated: {total_codes}\n"
        f"Codes Used: {used_codes}\n"
        f"Remaining Codes: {total_codes - used_codes}"
    )
    await callback.message.edit_text(stats, parse_mode="Markdown", reply_markup=get_admin_panel_keyboard())
    await callback.answer()

@router.callback_query(F.data == "gen_code_start")
async def gen_code_start(callback: CallbackQuery):
    await callback.message.edit_text(
        "➕ **Generate Activation Code**\n\n"
        "Enter amount of credits this code will give:",
        reply_markup=InlineKeyboardBuilder().button(text="Cancel", callback_data="back_to_menu").as_markup()
    )
    await callback.from_user.set_state(GenCreditState.waiting_for_credits)
    await callback.answer()

@router.message(GenCreditState.waiting_for_credits)
async def process_gen_code(message: Message, state: FSMContext):
    user_id = message.from_user.id
    
    try:
        credits = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Please enter a valid number.")
        return
        
    code = await generate_activation_code(credits, user_id)
    
    await message.answer(f"✅ Code Generated:\n\n**{code}**\nCredits: {credits}\n\nSave this code securely!")
    await state.clear()

@router.callback_query(F.data == "check_code_start")
async def check_code_start(callback: CallbackQuery):
    await callback.message.edit_text(
        "🔍 **Check Activation Code**\n\n"
        "Enter the code to check its status:",
        reply_markup=InlineKeyboardBuilder().button(text="Cancel", callback_data="back_to_menu").as_markup()
    )
    await callback.from_user.set_state(CheckCodeState.waiting_for_code)
    await callback.answer()

@router.message(CheckCodeState.waiting_for_code)
async def process_check_code(message: Message, state: FSMContext):
    code = message.text.strip()
    record = await check_code_status(code)
    
    if not record:
        await message.answer("❌ Code not found.")
    elif record.get('used_by'):
        user = await get_user(record['used_by'])
        uname = user['username'] if user else 'Unknown'
        await message.answer(
            f"✅ Code Found!\n\n"
            f"Code: `{code}`\n"
            f"Credits: {record['credits']}\n"
            f"Used By: @{uname}\n"
            f"Used At: {record.get('used_at', 'N/A')[:19]}"
        )
    else:
        await message.answer(
            f"✅ Code Found!\n\n"
            f"Code: `{code}`\n"
            f"Credits: {record['credits']}\n"
            f"Status: **Unused**"
        )
    await state.clear()

@router.callback_query(F.data == "settings")
async def settings(callback: CallbackQuery):
    await callback.message.edit_text(
        "⚙️ **Settings**\n\n"
        "Coming Soon...\n"
        "- Change Notification Preferences\n"
        "- History",
        reply_markup=get_main_menu_keyboard(0)
    )
    await callback.answer()

# --- Startup & Shutdown Logic ---

async def on_startup(bot: Bot):
    await init_db()
    logger.info("Bot started successfully!")

async def on_shutdown(bot: Bot):
    await redis_client.close()
    logger.info("Bot shut down gracefully.")

async def main():
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    
    # Register handlers
    dp.include_router(router)
    
    # Set up FSM storage
    dp.storage = RedisStorage(redis_client, key_builder=DefaultKeyBuilder(with_bot_id=True))
    
    # Register startup/shutdown events
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    
    # Start Bot
    if WEBHOOK_URL:
        # Webhook mode
        await bot.delete_webhook(drop_pending_updates=True)
        await bot.set_webhook(url=WEBHOOK_URL)
        await dp.start_polling(bot) # Or use webhooks dispatcher if preferred
    else:
        # Polling mode
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
