"""Open the selected private browser profile for manual Kwork sign-in."""

import argparse
from pathlib import Path
import re

from playwright.sync_api import Error, sync_playwright
from agency.browser_profile import BROWSERS, browser_profile
from agency.main import single_worker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--login", action="store_true", help="Open the Kwork login page.")
    mode.add_argument("--check-session", action="store_true", help="Check only fixed account navigation labels.")
    parser.add_argument("--browser", choices=BROWSERS, help="Override the agency browser for this window.")
    args = parser.parse_args()
    if not (Path(__file__).resolve().parent / "state" / "stop.flag").is_file():
        parser.exit(2, "Остановите рабочий Kwork перед ручным входом.\n")
    profile = browser_profile(args.browser)
    url = "https://kwork.ru/login" if args.login else "https://kwork.ru/projects"

    with single_worker(), sync_playwright() as playwright:
        profile.path.mkdir(parents=True, exist_ok=True)
        context = profile.launch(playwright)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                print("KWORK_WINDOW_READY", flush=True)
            except Error:
                print("KWORK_WINDOW_OPEN_NAVIGATION_UNCONFIRMED", flush=True)
            if args.check_session:
                orders = page.get_by_role("link", name=re.compile(r"^Заказы(?:\s+\d+)?$")).first
                try:
                    orders.wait_for(state="visible", timeout=12_000)
                    print("KWORK_ACCOUNT_ORDERS_LINK_VISIBLE", flush=True)
                except Error:
                    print("KWORK_ACCOUNT_ORDERS_LINK_UNCONFIRMED", flush=True)
            print(f"KWORK_MANUAL_SIGN_IN {profile.name}. Close the browser normally to save the profile.", flush=True)
            context.wait_for_event("close", timeout=0)
        finally:
            context.close()


if __name__ == "__main__":
    main()
