import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

from booking.utils import log, norm, slug
from booking.rules import (
    BookingRule,
    date_matches_rule,
    normalize_class_text,
    parse_rules,
)
from booking.config import (
    LOGIN_URL,
    LOGIN,
    PASSWORD,
    DAYS_AHEAD,
    OUT,
)
from booking.days import PL_DAY_BY_WEEKDAY
from booking.debug import save_debug
from booking.login import login_user
from booking.booking import (
    goto_day_schedule,
    overlay_visible,
    overlay_text,
    close_overlay_if_possible,
    open_class_details_matching_rule,
)


def is_already_booked_or_waitlisted(text: str) -> bool:
    markers = [
        "JESTEŚ JUŻ ZAPISANY",
        "ODWOŁAJ REZERWACJ",
        "LIŚCIE REZERWOWEJ",
        "WYPISZ SIĘ Z LISTY",
        "USUŃ Z LISTY REZERWOWEJ",
        "ZREZYGNUJ Z LISTY REZERWOWEJ",
        "REZYGNUJ Z LISTY REZERWOWEJ",
    ]
    return any(marker in text for marker in markers)


def click_booking(page, allow_waitlist: bool = False):
    positive = re.compile(
        r"(ZAPISZ(\s+SIĘ)?|ZAREZERWUJ|REZERWUJ|DOŁĄCZ|BOOK|SIGN UP)",
        re.I,
    )
    if allow_waitlist:
        negative = re.compile(
            r"(ODWOŁAJ|ANULUJ|USUŃ|WYPISZ|ZREZYGNUJ|REGULAMIN)",
            re.I,
        )
    else:
        negative = re.compile(
            r"(ODWOŁAJ|ANULUJ|USUŃ|WYPISZ|ZREZYGNUJ|REZERWOW|REGULAMIN)",
            re.I,
        )

    scopes = [
        page.locator("#OverlayEventContent"),
        page.locator(".popupwindow"),
        page.locator(".ui-dialog"),
        page.locator(".modal"),
    ]

    def try_click_matching(locator):
        try:
            count = locator.count()
        except Exception:
            return False

        for i in range(count):
            el = locator.nth(i)
            try:
                txt = norm(el.inner_text(timeout=1000))
                if negative.search(txt):
                    continue
                if not el.is_visible() or not el.is_enabled():
                    continue
                el.click(timeout=4000)
                return True
            except Exception:
                pass
        return False

    for scope in scopes:
        try:
            if scope.count() == 0:
                continue
        except Exception:
            continue

        if try_click_matching(scope.get_by_role("button", name=positive)):
            return True
        if try_click_matching(scope.get_by_role("link", name=positive)):
            return True
        if try_click_matching(scope.locator(f"text=/{positive.pattern}/i")):
            return True

    return False


def booking_success_text_present(page, allow_waitlist: bool = False):
    if overlay_visible(page):
        text = overlay_text(page)
    else:
        text = norm(page.locator("body").inner_text(timeout=5000))

    if not allow_waitlist and "BRAK WOLNYCH MIEJSC" in text and "LISTĘ REZERWOWĄ" in text:
        return False

    success_markers = [
        "ODWOŁAJ REZERWACJ",
        "JESTEŚ JUŻ ZAPISANY",
        "ZOSTAŁEŚ ZAPISANY",
        "REZERWACJA ZOSTAŁA",
    ]
    if allow_waitlist:
        success_markers.extend(
            [
                "LIŚCIE REZERWOWEJ",
                "DO LISTY REZERWOWEJ",
                "WPISANY NA LISTĘ REZERWOWĄ",
                "ZAPISANY NA LISTĘ REZERWOWĄ",
                "ZAPISANO NA LISTĘ REZERWOWĄ",
                "DODANY DO LISTY REZERWOWEJ",
                "WYPISZ SIĘ Z LISTY",
                "USUŃ Z LISTY REZERWOWEJ",
                "ZREZYGNUJ Z LISTY REZERWOWEJ",
                "REZYGNUJ Z LISTY REZERWOWEJ",
            ]
        )

    return any(marker in text for marker in success_markers)


def page_contains_rule(page, rule: BookingRule):
    body = norm(page.locator("body").inner_text(timeout=5000))
    needle = normalize_class_text(rule.class_name)

    if needle in body:
        return True

    tokens = [token for token in needle.split() if len(token) >= 4]
    return any(token in body for token in tokens)


def try_book_rule_on_date(page, rule: BookingRule, target_date: date):
    close_overlay_if_possible(page)
    page.wait_for_timeout(700)

    rule_label = (
        f"{target_date.isoformat()} | {rule.class_name} | "
        f"{rule.day_name or '*'} | {rule.time_text or '*'} | "
        f"waitlist={'ON' if rule.allow_waitlist else 'OFF'}"
    )
    log(f"Checking rule: {rule_label}")

    goto_day_schedule(page, target_date)
    save_debug(page, f"day_{target_date.isoformat()}_{slug(rule.class_name)}_before")

    if not page_contains_rule(page, rule):
        log(f"Rule not present in day view: {rule_label}")
        return False

    opened = open_class_details_matching_rule(page, rule)
    log(f"Opened class details for rule {rule_label}: {opened}")
    save_debug(page, f"day_{target_date.isoformat()}_{slug(rule.class_name)}_open")

    if not opened:
        return False

    ov_text = overlay_text(page)
    log(f"Overlay text preview: {ov_text[:500]}")

    if is_already_booked_or_waitlisted(ov_text):
        log(f"Already booked or on waitlist in overlay for rule: {rule_label}")
        close_overlay_if_possible(page)
        return False

    is_waitlist_only = "BRAK WOLNYCH MIEJSC" in ov_text and "LISTĘ REZERWOWĄ" in ov_text
    if is_waitlist_only and not rule.allow_waitlist:
        log(f"No free spots (waitlist disabled) for rule: {rule_label}")
        close_overlay_if_possible(page)
        return False

    if is_waitlist_only and rule.allow_waitlist:
        log(f"No free spots — attempting waitlist signup for rule: {rule_label}")

    booked = click_booking(page, allow_waitlist=rule.allow_waitlist)
    log(f"Clicked booking control for rule {rule_label}: {booked}")
    page.wait_for_timeout(3000)
    save_debug(page, f"day_{target_date.isoformat()}_{slug(rule.class_name)}_after_click")

    after_text = overlay_text(page)
    if after_text:
        log(f"Overlay text after click: {after_text[:500]}")

    confirmed = booking_success_text_present(page, allow_waitlist=rule.allow_waitlist)
    log(f"Booking confirmed for rule {rule_label}: {confirmed}")
    save_debug(page, f"day_{target_date.isoformat()}_{slug(rule.class_name)}_after_check")

    close_overlay_if_possible(page)
    return confirmed


def main():
    event_name = os.getenv("GITHUB_EVENT_NAME", "")
    warsaw_now = datetime.now(ZoneInfo("Europe/Warsaw"))
    today = warsaw_now.date()
    target_date = today + timedelta(days=DAYS_AHEAD)

    log(f"Working dir: {Path.cwd()}")
    log(f"Output dir: {OUT.resolve()}")
    log(f"DAYS_AHEAD: {DAYS_AHEAD}")
    log(
        f"Event: {event_name or 'local'} | "
        f"Warsaw time: {warsaw_now.isoformat()} | "
        f"Today: {today.isoformat()} ({PL_DAY_BY_WEEKDAY[today.weekday()]}) | "
        f"Target date (+{DAYS_AHEAD}d): {target_date.isoformat()} "
        f"({PL_DAY_BY_WEEKDAY[target_date.weekday()]})"
    )

    if event_name == "schedule" and warsaw_now.hour == 23:
        log("Scheduled run started before midnight Warsaw time (23:xx, DST guard). Skipping.")
        return

    rules = parse_rules()
    log(f"All active booking rules: {rules}")

    if not rules:
        log("No active booking rules found. Exiting.")
        return

    matching_rules = [rule for rule in rules if date_matches_rule(target_date, rule)]
    log(
        f"Rules matching {target_date.isoformat()} "
        f"({PL_DAY_BY_WEEKDAY[target_date.weekday()]}): {matching_rules}"
    )

    if not matching_rules:
        log(
            f"No active rules for {target_date.isoformat()} "
            f"({PL_DAY_BY_WEEKDAY[target_date.weekday()]}). Exiting."
        )
        return

    if not LOGIN or not PASSWORD:
        raise RuntimeError("Missing EFITNESS_LOGIN or EFITNESS_PASSWORD secret.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 2200})

        try:
            page.goto(LOGIN_URL, wait_until="domcontentloaded")
            page.get_by_text("Zaloguj się", exact=False).first.click()
            page.wait_for_timeout(2000)

            login_user(page)
            save_debug(page, "05_after_login")

            booked_any = False
            errors = []
            for rule in matching_rules:
                try:
                    log(
                        f"Rule target date: {rule.class_name} | "
                        f"{rule.day_name or '*'} | {rule.time_text or '*'} | "
                        f"waitlist={'ON' if rule.allow_waitlist else 'OFF'} -> "
                        f"{target_date.isoformat()} ({PL_DAY_BY_WEEKDAY[target_date.weekday()]})"
                    )

                    result = try_book_rule_on_date(page, rule, target_date)
                    if result:
                        log(f"SUCCESS for date {target_date.isoformat()} and rule: {rule}")
                        booked_any = True
                except Exception as e:
                    log(f"Error while processing rule {rule}: {e}")
                    save_debug(page, f"99_error_{slug(rule.class_name)}")
                    errors.append((rule, e))

            if not booked_any:
                log("No rule was booked.")
                save_debug(page, "12_no_rule_booked")

            if errors:
                raise RuntimeError(f"Errors occurred in {len(errors)} rule(s): {errors[0][1]}")

        except PlaywrightTimeoutError as e:
            log(f"Timeout: {e}")
            save_debug(page, "99_timeout")
            raise
        except Exception as e:
            log(f"Error: {e}")
            save_debug(page, "99_error")
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()