# --- Webhook Setup ---

async def on_startup(dispatcher: Dispatcher):
    await init_db()
    await bot.set_webhook(url=WEBHOOK_URL.lstrip('/'))
    logger.info(f"✅ Webhook registered at: {WEBHOOK_URL}")

async def on_shutdown(dispatcher: Dispatcher):
    await redis_client.close()
    await bot.delete_webhook()
    logger.info("🛑 Bot disconnected from webhook.")

if __name__ == "__main__":
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    bot = Bot(token=BOT_TOKEN)

    app = web.Application()
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    async def on_startup_app(app):
        await bot.set_webhook(url=WEBHOOK_URL)

    async def on_shutdown_app(app):
        await bot.delete_webhook()
        await bot.session.close()

    app.on_startup.append(on_startup_app)
    app.on_shutdown.append(on_shutdown_app)

    async def main():
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 10000)))
        await site.start()
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()

    if __name__ == "__main__":
        asyncio.run(main())
