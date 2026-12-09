"""Collect Telegram credentials locally and never echo the bot token."""
import getpass
import re
from pathlib import Path
import warnings

warnings.simplefilter("error", getpass.GetPassWarning)
target = Path(__file__).with_name(".env")
if target.exists():
    raise SystemExit(".env already exists. Edit it locally to change credentials.")
owner = input("Telegram numeric user ID: ").strip()
token = getpass.getpass("BotFather token (hidden): ").strip()
if not owner.isdecimal() or int(owner) <= 0 or not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
    raise SystemExit("Invalid user ID or bot token format.")
with target.open("x", encoding="utf-8") as file:
    file.write(f"TELEGRAM_OWNER_ID={owner}\nTELEGRAM_BOT_TOKEN={token}\n")
print("Telegram settings saved locally.")
