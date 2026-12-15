"""Read Kwork through the existing Chrome profile, with no writes to Kwork."""
import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Error, sync_playwright

BASE = "https://kwork.ru"
PROFILE = Path(os.environ["LOCALAPPDATA"]) / "Kwork-AI-Agency" / "stage0-chrome"
KEYWORDS = (
    (8, r"google\s*sheet|гугл.?таблиц|excel|power\s*query|\bsql\b|mysql|postgres"),
    (5, r"аналитик|выгрузк|сводн|очистк|сверк|отч[её]т|дашборд|таблиц|автоматизац"),
    (4, r"python|pandas|\bcsv\b|xlsx|данны[ехм]"),
    (-12, r"captcha|капч|прокси|брут|массов\w+\s+рассыл"),
    (-7, r"wordpress|figma|amo.?crm|\b1с\b|telegram|телеграм|битрикс"),
)


class StopRead(Exception):
    """Navigation did not establish access to a page."""


def emit(operation, status, **details):
    record = {"operation": operation, "status": status, **details}
    print(json.dumps(record, ensure_ascii=True), flush=True)


def open_page(page, url):
    target = urlsplit(urljoin(BASE, url))
    if (target.scheme, target.netloc) != ("https", "kwork.ru"):
        raise StopRead("unexpected_external_destination")
    try:
        response = page.goto(target.geturl(), wait_until="domcontentloaded", timeout=25_000)
    except Error:
        raise StopRead("navigation_failed_or_timed_out") from None
    if response and response.status >= 400:
        raise StopRead(f"http_{response.status}")
    if response and response.headers.get("cf-mitigated") == "challenge":
        raise StopRead("browser_challenge")
    actual = urlsplit(page.url)
    if (actual.scheme, actual.netloc) != ("https", "kwork.ru"):
        raise StopRead("external_redirect")
    if actual.path in {"/login", "/signup"}:
        raise StopRead("sign_in_required")
    challenge = page.get_by_text(
        re.compile(r"^(Подтвердите, что вы не робот|Проверка браузера|Доступ запрещ[её]н)$", re.I)
    ).first
    if challenge.is_visible():
        raise StopRead("visible_access_challenge")


def visible_href(locator):
    for match in locator.all():
        if match.is_visible():
            href = match.get_attribute("href")
            if href:
                return href
    return None


def public_projects(page):
    links = page.locator('a[href*="/projects/"]')
    links.first.wait_for(state="visible", timeout=12_000)
    return links.evaluate_all(r"""
        links => {
            const projects = new Map();
            const pathPattern = /^\/projects\/\d+(?:\/view)?\/?$/;
            for (const link of links) {
                const url = new URL(link.href);
                const title = link.innerText.trim();
                if (url.origin !== location.origin || !pathPattern.test(url.pathname) || !title || !link.getClientRects().length) continue;
                const path = url.pathname.replace(/\/view\/?$|\/$/, '');
                let context = title;
                    let published = null, category = null;
                for (let card = link.parentElement; card && card !== document.body; card = card.parentElement) {
                    const current = card.innerText;
                    if (current.length > 4500) break;
                        if (/Осталось:/i.test(current)) {
                            context = current;
                            published = card.dataset.publishedAt ||
                                card.querySelector('time[itemprop="datePublished"][datetime]')?.dateTime || null;
                            category = card.dataset.categoryName || card.dataset.categoryId ||
                                card.querySelector('[itemprop="articleSection"]')?.innerText?.trim() || null;
                            break;
                        }
                }
                    projects.set(path, {title, path, context, published_at: published, category});
            }
            return [...projects.values()];
        }
    """)


def candidate_score(project):
    score = 0
    for weight, pattern in KEYWORDS:
        if re.search(pattern, project["title"], re.I):
            score += weight * 2
        elif re.search(pattern, project["context"], re.I):
            score += weight
    return score


def show_candidates(projects):
    choices = []
    for project in sorted(projects, key=candidate_score, reverse=True):
        score = candidate_score(project)
        if score <= 0 or len(choices) >= 7:
            break
        budget = re.search(r"Желаемый бюджет:[^\n]+", project["context"], re.I)
        choices.append({
            "title": project["title"], "url": BASE + project["path"], "score": score,
            "budget": budget[0].strip() if budget else None,
        })
    emit("projects", "ok" if projects else "empty", count=len(projects), candidates=choices)


def detail(page, path):
    open_page(page, path + "/view")
    page.get_by_text(re.compile(r"Желаемый бюджет|Допустимый|проект уже закрыт|Предложить услугу", re.I)).filter(visible=True).first.wait_for(
        state="visible", timeout=12_000,
    )
    card = page.locator("app-want-page").first
    value = card.inner_text() if card.is_visible() else page.locator("body").inner_text()
    if re.search(r"проект (закрыт|удал[её]н)|при[её]м предложений заверш[её]н", value, re.I):
        raise StopRead("project_closed")
    controls = page.locator('a, button, [role="button"], span, div').evaluate_all(r"""
        nodes => nodes.flatMap(node => {
            const label = node.innerText?.trim().replace(/\s+/g, ' ');
            if (label !== 'Предложить услугу' || !node.getClientRects().length || getComputedStyle(node).visibility !== 'visible') return [];
            const target = node.closest('a, button, [role="button"]') || node;
            return [{tag: target.tagName.toLowerCase(), disabled: target.matches(':disabled,[aria-disabled="true"]')}];
        }).slice(-5)
    """)
    title = page.title().removesuffix(" - Kwork")
    start = value.find(title)
    if start >= 0:
        value = value[start:]
    emit("public_project_detail", "ok", title=title, offer_controls=controls, public_card=value[:2400])


def assert_session(page):
    orders = page.get_by_role("link", name=re.compile(r"^Заказы(?:\s+\d+)?$"))
    try:
        orders.first.wait_for(state="visible", timeout=8_000)
    except Error:
        raise StopRead("authenticated_navigation_not_confirmed") from None
    return orders


def overview(context, page):
    open_page(page, "/projects")
    try:
        orders = assert_session(page)
    except StopRead:
        emit("session", "unconfirmed")
        raise
    emit("session", "ok", evidence="orders_navigation_visible")

    order_href = visible_href(orders)
    inbox_href = visible_href(page.locator('a[href="/inbox"],a[href="/inbox/"],a[href="https://kwork.ru/inbox"]'))
    history_links = page.get_by_role(
        "link", name=re.compile(r"^(Мои отклики|Мои предложения|История откликов)$", re.I),
    )
    history_href = visible_href(history_links)

    projects = {item["path"]: item for item in public_projects(page)}
    open_page(page, "/projects?c=41")
    projects.update({item["path"]: item for item in public_projects(page)})
    show_candidates(list(projects.values()))

    # A direct dialogue can mark messages read. Only navigate to the inbox list.
    for name, href, label in (
        ("active_orders_page", order_href, r"активн|в работе|нет заказов|у вас нет"),
        ("inbox_page", inbox_href, r"входящие|все сообщения|диалоги|нет сообщений"),
        ("offer_history_page", history_href, r"мои отклики|отклики|мои предложения|нет предложений"),
    ):
        if not href:
            emit(name, "unconfirmed", reason="menu_link_not_identified")
            continue
        secondary = context.new_page()
        try:
            open_page(secondary, href)
            marker = secondary.get_by_text(re.compile(label, re.I)).first
            marker.wait_for(state="visible", timeout=8_000)
            emit(name, "ok", evidence="visible_section_control")
        except StopRead as exc:
            emit(name, "stopped", reason=str(exc))
            if str(exc) in {"http_401", "http_403", "http_429", "visible_access_challenge", "browser_challenge", "sign_in_required"}:
                return
        except Error:
            emit(name, "unconfirmed", reason="section_control_not_recognized")
        finally:
            secondary.close()


def discover_exchange_filters(page):
    open_page(page, "/projects")
    public_projects(page)
    controls = page.locator('input, select, a, button').evaluate_all(r"""
        elements => elements.flatMap(el => {
            if (!el.getClientRects().length) return [];
            const label = (el.innerText || el.getAttribute('placeholder') || el.getAttribute('aria-label') || '').trim();
            if (!/поиск|найти|следующ|ещ[её]|рубрики|категории|разработка|бизнес|заказы|отклики|сообщения/i.test(label) || label.length > 65) return [];
            const url = el.tagName === 'A' ? new URL(el.href) : null;
            const path = url && url.origin === location.origin ? url.pathname : null;
            return [{tag: el.tagName.toLowerCase(), label, path}];
        }).slice(0, 40)
    """)
    emit("public_exchange_controls", "ok", controls=controls)


def check_account_sections(page):
    for operation, path, title_pattern, empty_pattern in (
        ("active_orders_page", "/manage_orders", r"заказ", r"нет заказов|заказов пока нет|заказов нет|нет активных заказов"),
        ("inbox_page", "/inbox", r"сообщен|переписк|диалог|чат", r"нет сообщений|нет диалогов"),
    ):
        open_page(page, path)
        try:
            page.wait_for_function(
                "pattern => new RegExp(pattern, 'i').test(document.title)", arg=title_pattern, timeout=8_000,
            )
        except Error:
            emit(operation, "unconfirmed", reason="section_title_not_recognized")
        else:
            empty = page.get_by_text(re.compile(empty_pattern, re.I)).filter(visible=True).first
            emit(operation, "ok", evidence="section_title_matches", empty_indicator_visible=empty.is_visible())


def inspect_offer_form(page, path):
    open_page(page, path + "/view")
    submit_control = page.locator("span").filter(
        has_text=re.compile(r"^\s*Предложить\s+услугу\s*$", re.I), visible=True,
    )
    try:
        submit_control.first.wait_for(state="visible", timeout=10_000)
    except Error:
        raise StopRead("offer_control_not_found") from None
    if submit_control.count() != 1:
        raise StopRead("offer_control_ambiguous")

    errors = []

    def note_access_error(response):
        if urlsplit(response.url).hostname == "kwork.ru" and response.status in {401, 403, 429}:
            if response.request.resource_type in {"document", "xhr", "fetch"}:
                errors.append(response.status)

    page.context.on("response", note_access_error)
    try:
        submit_control.click(timeout=8_000)
    except Error:
        raise StopRead("offer_control_not_actionable") from None
    emit("offer_control", "clicked")

    form_page = page.context.pages[-1]
    try:
        form_page.locator("textarea:visible, [contenteditable=true]:visible").first.wait_for(timeout=10_000)
    except Error:
        pass
    if errors:
        raise StopRead(f"http_{errors[0]}")

    destination = urlsplit(form_page.url)
    if (destination.scheme, destination.netloc) != ("https", "kwork.ru") or destination.path in {"/login", "/signup"}:
        raise StopRead("unexpected_destination_or_login_required")
    text_pattern = re.compile(
        r"коннект|доступ запрещ|подтвердите|captcha|регистрац|войти|отклик|предложени|стоимост|срок|платн|лимит",
        re.I,
    )
    labels = [line.strip() for line in form_page.locator("body").inner_text().splitlines()
              if len(line.strip()) < 165 and text_pattern.search(line)][:28]
    fields = form_page.locator('input:not([type="hidden"]), textarea, select, [contenteditable=true]').evaluate_all(r"""
        elements => elements.filter(el => el.getClientRects().length).slice(0, 28).map(el => ({
            tag: el.tagName.toLowerCase(), type: el.type, name: el.getAttribute('name'),
            placeholder: el.getAttribute('placeholder'), disabled: el.disabled,
        }))
    """)
    text_inputs = any(field["tag"] in {"textarea", "div"} for field in fields)
    duration = form_page.get_by_placeholder("Срок выполнения", exact=True)
    duration_shape = duration.evaluate_all(r"""
        nodes => nodes.map(node => {
            const result = [];
            for (let el = node, depth = 0; el && depth < 4; el = el.parentElement, depth++) {
                result.push({tag: el.tagName.toLowerCase(), className: el.className,
                             role: el.getAttribute('role'), tabIndex: el.tabIndex});
            }
            return result;
        })
    """)
    visible_controls = form_page.locator('button, a, [role="option"], label, li').evaluate_all(r"""
        nodes => nodes.flatMap(el => {
            const label = el.innerText?.trim();
            if (!el.getClientRects().length || !label || label.length > 140) return [];
            if (!/отправ|предлож|отклик|платн|купить|коннект|дн[яе]|продвижен|публикац/i.test(label)) return [];
            return [{tag: el.tagName.toLowerCase(), label, disabled: el.matches(':disabled,[aria-disabled="true"]')}];
        }).slice(-40)
    """)
    emit("offer_form", "ok" if text_inputs else "unconfirmed", fields=fields, labels=labels,
         controls=visible_controls, duration_shape=duration_shape,
         navigation=destination.path in {"/new_offer", "/new_offer/"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", help="Read one public project using its /projects/ID path.")
    parser.add_argument("--find-filters", action="store_true")
    parser.add_argument("--account-sections", action="store_true")
    parser.add_argument("--inspect-offer-form", action="store_true")
    args = parser.parse_args()
    if args.project and not re.fullmatch(r"/projects/\d+", args.project):
        parser.error("Expected /projects/ID")
    if args.inspect_offer_form and not args.project:
        parser.error("--inspect-offer-form requires --project")
    if not PROFILE.is_dir():
        emit("browser", "stopped", reason="existing_profile_not_found")
        return 2

    with sync_playwright() as playwright:
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=PROFILE, channel="chrome", headless=False,
                accept_downloads=False, no_viewport=True,
            )
        except Error:
            emit("browser", "stopped", reason="profile_busy_or_browser_failed_to_launch")
            return 2
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if args.find_filters:
                discover_exchange_filters(page)
            if args.inspect_offer_form:
                inspect_offer_form(page, args.project)
            elif args.project:
                detail(page, args.project)
            if args.account_sections:
                check_account_sections(page)
            elif not args.find_filters and not args.project:
                overview(context, page)
        except StopRead as exc:
            emit("browser_read", "stopped", reason=str(exc))
            return 2
        except Error:
            emit("browser_read", "unconfirmed", reason="page_controls_not_recognized")
            return 2
        finally:
            context.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
