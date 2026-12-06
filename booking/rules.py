import csv
import io
import re
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta

from booking.config import (
    BOOKING_RULES_FALLBACK,
    BOOKING_RULES_RAW,
    BOOKING_SHEET_URL,
)
from booking.days import DAY_MAP, PL_DAY_BY_WEEKDAY
from booking.utils import log, norm


@dataclass
class BookingRule:
    class_name: str
    day_name: str | None = None
    time_text: str | None = None
    allow_waitlist: bool = False


def normalize_day_name(value: str | None):
    if not value:
        return None
    key = norm(value)
    return DAY_MAP.get(key, key)


def normalize_class_text(value: str) -> str:
    value = norm(value)
    value = re.sub(r"[.,:;!?]+$", "", value).strip()
    return value


def _normalize_header(name: str) -> str:
    replacements = str.maketrans("ĄĆĘŁŃÓŚŹŻ", "ACELNOSZZ")
    return norm(name).translate(replacements)


def _is_truthy(value: str) -> bool:
    return norm(value) in {"TRUE", "TAK", "1", "YES", "Y", "X", "OK"}


def _clean_time(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})", text)
    if not m:
        return text
    return f"{int(m.group(1))}:{m.group(2)}"


def _parse_text_rules(raw_text: str):
    rules = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        parts = [p.strip() for p in line.split("|")]
        parts = [p for p in parts if p]

        if len(parts) == 1:
            rules.append(BookingRule(class_name=parts[0]))
        elif len(parts) == 2:
            rules.append(
                BookingRule(
                    class_name=parts[0],
                    day_name=normalize_day_name(parts[1]),
                )
            )
        elif len(parts) == 3:
            rules.append(
                BookingRule(
                    class_name=parts[0],
                    day_name=normalize_day_name(parts[1]),
                    time_text=_clean_time(parts[2]),
                )
            )
        else:
            rules.append(
                BookingRule(
                    class_name=parts[0],
                    day_name=normalize_day_name(parts[1]),
                    time_text=_clean_time(parts[2]),
                    allow_waitlist=_is_truthy(parts[3]),
                )
            )
    return rules


def _load_rules_from_sheet(sheet_url: str):
    log("Loading rules from Google Sheet CSV...")
    req = urllib.request.Request(
        sheet_url,
        headers={"User-Agent": "auto-booking-efitness/1.0"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw_bytes = resp.read()

    content = raw_bytes.decode("utf-8-sig", errors="replace")
    stripped = content.lstrip()
    if stripped.lower().startswith("<!doctype html") or stripped.lower().startswith("<html"):
        raise RuntimeError(
            "BOOKING_SHEET_URL zwraca stronę HTML zamiast CSV. "
            "Upewnij się, że wkleiłeś link z opcji Plik -> Udostępnij -> Opublikuj w internecie (format .csv)."
        )

    rows = list(csv.reader(io.StringIO(content)))
    if not rows:
        log("Google Sheet CSV is empty.")
        return []

    headers = [_normalize_header(h) for h in rows[0]]

    def find_col(names, default_idx):
        for idx, h in enumerate(headers):
            if h in names:
                return idx
        return default_idx

    idx_active = find_col({"AKTYWNE", "ACTIVE", "WLACZONE"}, 0)
    idx_class = find_col({"ZAJECIA", "NAZWA", "CLASS", "TRENING"}, 1)
    idx_day = find_col({"DZIEN", "DAY"}, 2)
    idx_time = find_col({"GODZINA", "TIME", "CZAS"}, 3)
    idx_waitlist = find_col({"REZERWOWA", "LISTA REZERWOWA", "WAITLIST"}, None)

    rules = []
    for row_num, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue

        active_val = row[idx_active].strip() if idx_active < len(row) else ""
        if not _is_truthy(active_val):
            continue

        class_val = row[idx_class].strip() if idx_class < len(row) else ""
        if not class_val:
            log(f"Skipping sheet row {row_num}: active checkbox checked, but class name is empty.")
            continue

        day_val = row[idx_day].strip() if idx_day < len(row) else ""
        time_val = row[idx_time].strip() if idx_time < len(row) else ""
        waitlist_val = (
            row[idx_waitlist].strip()
            if idx_waitlist is not None and idx_waitlist < len(row)
            else ""
        )

        rules.append(
            BookingRule(
                class_name=class_val,
                day_name=normalize_day_name(day_val) if day_val else None,
                time_text=_clean_time(time_val),
                allow_waitlist=_is_truthy(waitlist_val),
            )
        )

    log(f"Loaded {len(rules)} active rule(s) from Google Sheet.")
    return rules


def parse_rules():
    if BOOKING_RULES_RAW.strip():
        log("Loading rules from manual BOOKING_RULES input.")
        return _parse_text_rules(BOOKING_RULES_RAW)

    if BOOKING_SHEET_URL:
        return _load_rules_from_sheet(BOOKING_SHEET_URL)

    if BOOKING_RULES_FALLBACK.strip():
        log("Loading rules from fallback BOOKING_RULES variable.")
        return _parse_text_rules(BOOKING_RULES_FALLBACK)

    log("No booking rules configured.")
    return []


def date_matches_rule(target_date: date, rule: BookingRule):
    if not rule.day_name:
        return True
    return PL_DAY_BY_WEEKDAY[target_date.weekday()] == norm(rule.day_name)


def weekday_number_from_rule(rule: BookingRule):
    if not rule.day_name:
        return None

    normalized = normalize_day_name(rule.day_name)

    for number, day in PL_DAY_BY_WEEKDAY.items():
        if day == normalized:
            return number

    return None


def target_date_for_rule(today: date, rule: BookingRule):
    weekday_num = weekday_number_from_rule(rule)

    if weekday_num is None:
        return today + timedelta(days=7)

    days_until = (weekday_num - today.weekday()) % 7
    if days_until == 0:
        days_until = 7

    return today + timedelta(days=days_until)


def next_matching_dates(start: date, rule: BookingRule, days_ahead: int):
    end = start + timedelta(days=days_ahead)
    current = start

    while current <= end:
        if date_matches_rule(current, rule):
            yield current
        current += timedelta(days=1)