import os
import sys

from bot import dp, setup as setup_bot


async def main():
    # Load environment variables from .env file (not in container)
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("CHAT_ID")

    if not bot_token or not chat_id:
        print("ERROR: Set TELEGRAM_BOT_TOKEN and CHAT_ID environment variables")
        sys.exit(1)

    # Initialize database
    from storage import Database
    db = Database()
    await db.initialize()

    # Setup bot with token and chat ID
    setup_bot(bot_token, chat_id)
    dp["db"] = db

    # Start scheduler
    from scheduler import CycleScheduler
    sched = CycleScheduler()
    await sched.start()

    # Log startup info
    schedule = await db.get_schedule()
    if schedule:
        print(f"Bot starting... Schedule: join={schedule['join_start']}, pairs={schedule['pairs_time']}")
    else:
        print("Bot starting... No schedule found. Waiting for admin to configure.")

    # Start polling
    print("Starting long poll...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    import asyncio
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Bot stopped by user.")
    except Exception as e:
        print(f"Fatal error: {e}")
        sys.exit(1)
