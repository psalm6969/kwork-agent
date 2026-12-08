"""Browser selection and separate on-disk profiles for Kwork."""
from dataclasses import dataclass
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROFILE_HOME = Path(os.environ["LOCALAPPDATA"]) / "Kwork-AI-Agency"
CHROME_PROFILE = PROFILE_HOME / "stage0-chrome"
CHROMIUM_PROFILE = PROFILE_HOME / "playwright-chromium"
BROWSERS = ("chromium", "chrome")


@dataclass(frozen=True)
class BrowserProfile:
    name: str
    path: Path

    def launch(self, playwright, *, accept_downloads=False):
        options = {"channel": "chrome"} if self.name == "chrome" else {}
        if self.name == "chromium" and not Path(playwright.chromium.executable_path).is_file():
            raise FileNotFoundError("Chromium отсутствует. Выполните python -m playwright install chromium --no-shell")
        return playwright.chromium.launch_persistent_context(
            user_data_dir=self.path, headless=False, accept_downloads=accept_downloads, no_viewport=True, **options)


def browser_profile(browser=None, path=None, *, env_file=ROOT / ".env"):
    if browser is None:
        browser = os.environ.get("KWORK_BROWSER")
    if browser is None and env_file.is_file():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            key, delimiter, value = line.partition("=")
            if delimiter and key.strip() == "KWORK_BROWSER":
                browser = value.strip()
    selected = "chromium" if browser is None else browser.strip().strip('"\'').casefold()
    if selected not in BROWSERS:
        raise RuntimeError("KWORK_BROWSER должен быть chromium или chrome")
    default, other = (CHROME_PROFILE, CHROMIUM_PROFILE) if selected == "chrome" else (CHROMIUM_PROFILE, CHROME_PROFILE)
    profile = Path(path) if path is not None else default
    if profile.resolve() == other.resolve():
        raise RuntimeError("Нельзя открывать сохранённый профиль другим браузером")
    return BrowserProfile(selected, profile)
