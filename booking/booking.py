import re
from datetime import date
from urllib.parse import urljoin

from booking.config import BASE_URL
from booking.utils import log, norm
from booking.rules import BookingRule, normalize_class_text

MAX_TIME_DIFF_MINUTES = 15


def goto_day_schedule(page, target_date: date):
    url = urljoin(BASE_URL, f"kalendarz-zajec?day={target_date.isoformat()}&view=DayByHour")
    log(f"Opening day schedule: {url}")
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(2500)


def overlay_visible(page):
    selectors = [
        "#OverlayEventContent",
        ".popupwindow",
        ".modal",
        ".ui-dialog",
        ".overlay",
    ]

    for sel in selectors:
        loc = page.locator(sel)
        try:
            if loc.count() > 0 and loc.first.is_visible():
                return True
        except Exception:
            pass
    return False


def overlay_text(page):
    selectors = [
        "#OverlayEventContent",
        ".popupwindow",
        ".ui-dialog",
        ".modal",
    ]
    for sel in selectors:
        loc = page.locator(sel)
        try:
            if loc.count() > 0 and loc.first.is_visible():
                return norm(loc.first.inner_text(timeout=3000))
        except Exception:
            pass
    return ""


def close_overlay_if_possible(page):
    candidates = [
        page.get_by_role("button", name=re.compile(r"zamknij|close", re.I)),
        page.locator(".ui-dialog-titlebar-close"),
        page.locator(".popupwindow .close"),
        page.locator(".modal .close"),
    ]

    for loc in candidates:
        try:
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=2000, force=True)
                page.wait_for_timeout(1000)
                return
        except Exception:
            pass

    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(800)
    except Exception:
        pass


def try_click_locator(page, loc):
    try:
        loc.scroll_into_view_if_needed()
    except Exception:
        pass

    try:
        loc.click(timeout=4000)
        page.wait_for_timeout(1200)
        if overlay_visible(page):
            return True
    except Exception:
        pass

    try:
        loc.click(timeout=4000, force=True)
        page.wait_for_timeout(1200)
        if overlay_visible(page):
            return True
    except Exception:
        pass

    try:
        box = loc.bounding_box()
        if box:
            page.mouse.click(
                box["x"] + box["width"] / 2,
                box["y"] + box["height"] / 2,
            )
            page.wait_for_timeout(1200)
            if overlay_visible(page):
                return True
    except Exception:
        pass

    return False


def parse_hhmm_to_minutes(value: str | None):
    if not value:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})", value)
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def format_minutes(minutes: int | None) -> str:
    if minutes is None:
        return "None"
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def time_matches_text(time_text: str | None, text: str) -> bool:
    target_minutes = parse_hhmm_to_minutes(time_text)
    if target_minutes is None:
        return False

    cleaned = re.sub(r"(\d{1,2}:\d{2})\s*[-–—]\s*\d{1,2}:\d{2}", r"\1", text)
    for h, m in re.findall(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", cleaned):
        if int(h) * 60 + int(m) == target_minutes:
            return True
    return False


def _has_conflicting_crossfit_variant(needle: str, candidate_text: str) -> bool:
    if needle == "CROSSFIT" and "CROSSFIT ATHLETE" in candidate_text:
        return True
    if needle == "CROSSFIT ATHLETE" and "EMOM" in candidate_text:
        return True
    return False


def _class_matches(rule_class_name: str, raw_text: str) -> tuple[bool, bool]:
    needle = normalize_class_text(rule_class_name)
    candidate_text = normalize_class_text(raw_text)

    if _has_conflicting_crossfit_variant(needle, candidate_text):
        return False, False

    lines = [normalize_class_text(ln) for ln in raw_text.splitlines() if ln.strip()]
    if needle in lines:
        return True, True

    if needle in candidate_text:
        return True, False

    tokens = [token for token in needle.split() if len(token) >= 4]
    if tokens and all(token in candidate_text for token in tokens):
        return True, False

    return False, False


def nearest_hour_label_minutes(page, event_locator):
    try:
        handle = event_locator.element_handle()
        if not handle:
            return None

        result = handle.evaluate("""
        (el) => {
            function textOf(node) {
                return (node && node.innerText ? node.innerText : '').replace(/\\s+/g, ' ').trim();
            }

            function isVisible(rect) {
                return rect.width > 0 && rect.height > 0;
            }

            const eventRect = el.getBoundingClientRect();

            const row = el.closest('tr');
            if (row) {
                const found = new Set();
                for (const node of Array.from(row.querySelectorAll('*'))) {
                    if (node.closest('.event')) continue;
                    const txt = textOf(node);
                    if (/^\\d{1,2}:\\d{2}$/.test(txt)) {
                        found.add(txt);
                    }
                }
                if (found.size === 1) {
                    return Array.from(found)[0];
                }
            }

            const all = Array.from(document.querySelectorAll('body *'));
            let best = null;

            for (const node of all) {
                if (node.closest('.event')) continue;
                const txt = textOf(node);
                if (!/^\\d{1,2}:\\d{2}$/.test(txt)) continue;

                const r = node.getBoundingClientRect();
                if (!isVisible(r)) continue;
                if (r.left > eventRect.left + 20) continue;

                const dyCenter = Math.abs((r.top + r.height / 2) - (eventRect.top + eventRect.height / 2));
                const dyTop = Math.abs(r.top - eventRect.top);
                const dy = Math.min(dyCenter, dyTop);

                if (dy > 80) continue;

                const dx = Math.max(0, eventRect.left - r.right);
                const score = dy * 20 + dx * 0.1;

                if (!best || score < best.score) {
                    best = { text: txt, score: score };
                }
            }

            return best ? best.text : null;
        }
        """)
        return parse_hhmm_to_minutes(result)
    except Exception:
        return None


def choose_candidates_by_time(page, decorated, target_time_text):
    target_minutes = parse_hhmm_to_minutes(target_time_text)
    if target_minutes is None or not decorated:
        return decorated

    scored = []
    any_label_found = False

    for item in decorated:
        y, box, text = item
        label_minutes = nearest_hour_label_minutes(page, box)
        if label_minutes is not None:
            any_label_found = True
        diff = abs(label_minutes - target_minutes) if label_minutes is not None else 999999
        scored.append((diff, 999999 if y is None else y, item, label_minutes, text))

    scored.sort(key=lambda x: (x[0], x[1]))

    for diff, y, _, label_minutes, text in scored:
        text_clean = re.sub(r"\s+", " ", text).strip()[:200]
        log(
            f"Time score diff={diff} y={y} "
            f"label_time={format_minutes(label_minutes)} text={text_clean}"
        )

    if any_label_found:
        valid = [x[2] for x in scored if x[0] <= MAX_TIME_DIFF_MINUTES]
        if not valid:
            log(f"No candidate within {MAX_TIME_DIFF_MINUTES} min of {target_time_text}.")
        return valid

    return decorated


def event_candidates_for_rule(page, rule: BookingRule):
    event_boxes = page.locator(".event")
    exact_matched = []
    partial_matched = []

    total = event_boxes.count()
    for i in range(total):
        box = event_boxes.nth(i)
        try:
            raw_text = box.inner_text(timeout=1000)
        except Exception:
            continue

        matched, is_exact = _class_matches(rule.class_name, raw_text)
        if not matched:
            continue

        if is_exact:
            exact_matched.append((box, raw_text))
        else:
            partial_matched.append((box, raw_text))

    chosen_boxes = exact_matched if exact_matched else partial_matched

    decorated = []
    for box, text in chosen_boxes:
        try:
            bb = box.bounding_box()
            y = round(bb["y"], 1) if bb else None
        except Exception:
            y = None

        decorated.append((y, box, text))

    decorated.sort(key=lambda x: (999999 if x[0] is None else x[0]))

    log(f"Matched event boxes for {rule.class_name}: {len(decorated)}")
    for idx, (y, _, text) in enumerate(decorated, start=1):
        preview = re.sub(r"\s+", " ", text).strip()[:250]
        log(f"Candidate {idx} y={y} text={preview}")

    if rule.time_text:
        if normalize_class_text(rule.class_name) == "HYBRID RACE" and rule.time_text == "10:00":
            any_time = any(nearest_hour_label_minutes(page, box) is not None for _, box, _ in decorated)
            if any_time:
                return choose_candidates_by_time(page, decorated, rule.time_text)

            if len(decorated) >= 2:
                return [decorated[-1]]
            if decorated:
                return [decorated[0]]

        return choose_candidates_by_time(page, decorated, rule.time_text)

    return decorated


def overlay_matches_rule(ov_text: str, rule: BookingRule, time_verified: bool = False):
    matched, _ = _class_matches(rule.class_name, ov_text)
    if not matched:
        return False

    if rule.time_text:
        if time_matches_text(rule.time_text, ov_text):
            return True

        if not rule.allow_waitlist and ("BRAK WOLNYCH MIEJSC" in ov_text or "LISTĘ REZERWOWĄ" in ov_text):
            return False

        if time_verified:
            if (
                "ZAPISZ SIĘ" in ov_text
                or "JESTEŚ JUŻ ZAPISANY" in ov_text
                or "ODWOŁAJ REZERWACJ" in ov_text
                or "LIŚCIE REZERWOWEJ" in ov_text
                or "WYPISZ SIĘ" in ov_text
                or "ZREZYGNUJ" in ov_text
                or "USUŃ Z LISTY" in ov_text
            ):
                return True

        if normalize_class_text(rule.class_name).startswith("HYBRID RACE"):
            if "ZAPISZ SIĘ" in ov_text:
                return True

        return False

    return True


def open_class_details_matching_rule(page, rule: BookingRule):
    candidates = event_candidates_for_rule(page, rule)
    target_minutes = parse_hhmm_to_minutes(rule.time_text) if rule.time_text else None

    for idx, (_, candidate, preview_text) in enumerate(candidates, start=1):
        preview_clean = re.sub(r"\s+", " ", preview_text).strip()[:200]
        log(f"Trying candidate {idx}: {preview_clean}")

        time_verified = False
        if target_minutes is not None:
            label_min = nearest_hour_label_minutes(page, candidate)
            if label_min is not None and abs(label_min - target_minutes) <= MAX_TIME_DIFF_MINUTES:
                time_verified = True

        close_overlay_if_possible(page)
        page.wait_for_timeout(500)

        if not try_click_locator(page, candidate):
            continue

        ov_text = overlay_text(page)
        log(f"Overlay text after candidate {idx}: {ov_text[:500]}")

        if overlay_matches_rule(ov_text, rule, time_verified=time_verified):
            log(f"Overlay accepted from candidate {idx}")
            return True

        log(f"Candidate {idx} rejected.")
        close_overlay_if_possible(page)
        page.wait_for_timeout(500)

    return False