import os
import signal
import sys
import time
from datetime import datetime

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from gui.bot_runner import BotRunner

def on_log(message: str, level: str = "info") -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [{level.upper()}] {message}", flush=True)

def on_status(status: str) -> None:
    print(f"[STATUS] Bot is now: {status}", flush=True)

def main() -> None:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    json_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    sheet_name = os.getenv("GOOGLE_SHEET_NAME", "").strip()

    if not token or not json_path or not sheet_name:
        print("ERROR: Missing required values in .env file!", flush=True)
        sys.exit(1)

    runner = BotRunner(log_callback=on_log, status_callback=on_status)

    def handle_exit(signum, frame):
        print("Shutting down bot cleanly...", flush=True)
        runner.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_exit)
    signal.signal(signal.SIGTERM, handle_exit)

    print("Starting Discord Dice Bot in headless mode...", flush=True)
    runner.start(token, json_path, sheet_name)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        handle_exit(None, None)

if __name__ == "__main__":
    main()
