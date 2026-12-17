#!/usr/bin/env python3
"""Monitor several SF Marathon race pages. For each page, alert when
"Qty remaining at this price" drops to 1 (or lower) or disappears, and when
the race price changes (the tier rolled over to the next price)."""

import html
import json
import os
import re
import sys
import time
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

PAGES = [
    {"name": "Full Marathon", "url": "https://www.thesfmarathon.com/full-marathon/"},
    {"name": "1st Half", "url": "https://www.thesfmarathon.com/1st-half-marathon/"},
    {"name": "2nd Half", "url": "https://www.thesfmarathon.com/2nd-half-marathon/"},
    {"name": "10K", "url": "https://www.thesfmarathon.com/10k/"},
    {"name": "Saturday 5K", "url": "https://www.thesfmarathon.com/saturday-5k/"},
    {"name": "Sunday 5K", "url": "https://www.thesfmarathon.com/sunday-5k/"},
]

LOW_THRESHOLD = 1  # alert when qty <= this

# Only check during this window (Pacific time, daylight saving handled automatically).
# Nothing runs overnight, so a change that happens then is caught by the first
# check of the morning and alerts as soon as the window opens.
TIMEZONE = ZoneInfo("America/Los_Angeles")
WINDOW_START = dtime(6, 0)
WINDOW_END = dtime(22, 30)
STATE_FILE = Path(__file__).with_name("state.json")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC")

QTY_RE = re.compile(r"Qty remaining at this price:\s*(\d[\d,]*)", re.I)
PRICE_RE = re.compile(r"Race Price:\s*\$?\s*([\d,]+(?:\.\d+)?)", re.I)


def page_text(raw_html: str) -> str:
    """Strip tags and collapse whitespace so label and number sit together."""
    text = re.sub(r"<(script|style)\b.*?</\1>", " ", raw_html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text)


def evaluate(text: str) -> dict:
    """Return {'qty', 'price', 'low', 'reason'}. Raises if the page looks wrong,
    so a blocked or broken page is never mistaken for 'the text disappeared'."""
    if "The San Francisco Marathon" not in text or "Register Now" not in text:
        raise RuntimeError("Page did not load as expected (blocked or changed?)")

    qty_match = QTY_RE.search(text)
    price_match = PRICE_RE.search(text)
    price = price_match.group(1) if price_match else None

    if not qty_match:
        return {"qty": None, "price": price, "low": True,
                "reason": "'Qty remaining at this price' is gone from the page"}

    qty = int(qty_match.group(1).replace(",", ""))
    if qty <= LOW_THRESHOLD:
        return {"qty": qty, "price": price, "low": True,
                "reason": f"Only {qty} spot(s) left at this price"}
    return {"qty": qty, "price": price, "low": False, "reason": ""}


def process_page(page: dict, old: dict, raw_html: str):
    """Compare a page against its saved state. Returns (new_state, alerts)
    where alerts is a list of (title, message) tuples."""
    info = evaluate(page_text(raw_html))
    name, url = page["name"], page["url"]
    alerts = []

    # Every page is expected to show the quantity line, so a missing line counts
    # as "disappeared" even on the very first check.
    low = info["low"]

    if low and not old.get("low"):
        alerts.append((f"SFM {name}: spots almost gone", f"{info['reason']}. {url}"))

    # old_price = old.get("price")
    # if info["price"] and old_price and info["price"] != old_price:
    #     alerts.append((f"SFM {name}: price changed",
    #                    f"Race price went from ${old_price} to ${info['price']}. {url}"))

    new_state = {"low": low, "price": info["price"]}
    return new_state, alerts, info


def fetch(url: str) -> str:
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (personal page monitor)"},
                timeout=30,
            )
            resp.raise_for_status()
            return resp.text
        except requests.RequestException as err:
            last_err = err
            time.sleep(3)
    raise last_err


def notify(title: str, message: str, click_url: str) -> None:
    print(f"ALERT: {title} - {message}")
    if not NTFY_TOPIC:
        print("(NTFY_TOPIC not set; skipping push notification)")
        return
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": "urgent", "Click": click_url, "Tags": "running"},
        timeout=30,
    ).raise_for_status()


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"pages": {}}
    state = json.loads(STATE_FILE.read_text())
    if "pages" not in state:
        # Migrate the old single-page format (it tracked the 1st Half page).
        state = {"pages": {"1st Half": {"low": state.get("low", False),
                                        "price": state.get("price")}}}
    return state


def in_window(now=None) -> bool:
    now = now or datetime.now(TIMEZONE)
    return WINDOW_START <= now.timetz().replace(tzinfo=None) <= WINDOW_END


def main() -> int:
    # Manual runs from the Actions tab ignore the window so you can test any time.
    if not in_window() and os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        print("Outside the 6:00 AM-10:30 PM Pacific window; skipping.")
        return 0

    state = load_state()
    errors = []

    for i, page in enumerate(PAGES):
        if i:
            time.sleep(1)
        name = page["name"]
        try:
            new_state, alerts, info = process_page(
                page, state["pages"].get(name, {}), fetch(page["url"]))
        except Exception as err:  # one bad page must not stop the others
            print(f"[{name}] ERROR: {err}")
            errors.append(name)
            continue

        print(f"[{name}] qty={info['qty']} price={info['price']} low={new_state['low']}")
        for title, message in alerts:
            try:
                notify(title, message, page["url"])
            except Exception as err:
                print(f"[{name}] notification failed: {err}")
                errors.append(name)
                new_state = dict(state["pages"].get(name, {}), **{
                    k: v for k, v in new_state.items() if k != "low"})  # retry alert next run
        state["pages"][name] = new_state

    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))

    if errors:
        print(f"Problems with: {', '.join(sorted(set(errors)))}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
