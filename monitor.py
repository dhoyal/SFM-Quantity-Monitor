#!/usr/bin/env python3
"""Alert when "Qty remaining at this price" on the SF Marathon 1st Half page
drops to 1 (or lower) or disappears. Also alerts if the race price changes
(i.e. the tier rolled over to the next price)."""

import html
import json
import os
import re
import sys
from pathlib import Path

import requests

URL = "https://www.thesfmarathon.com/1st-half-marathon/"
LOW_THRESHOLD = 1  # alert when qty <= this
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
    if "1st Half Marathon" not in text or "Register Now" not in text:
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


def notify(title: str, message: str) -> None:
    print(f"ALERT: {title} - {message}")
    if not NTFY_TOPIC:
        print("(NTFY_TOPIC not set; skipping push notification)")
        return
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": "urgent", "Click": URL, "Tags": "running"},
        timeout=30,
    ).raise_for_status()


def main() -> int:
    resp = requests.get(
        URL,
        headers={"User-Agent": "Mozilla/5.0 (personal page monitor)"},
        timeout=30,
    )
    resp.raise_for_status()
    info = evaluate(page_text(resp.text))
    print(f"qty={info['qty']} price={info['price']} low={info['low']}")

    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}

    # Alert once when entering the low/missing condition, not on every check.
    if info["low"] and not state.get("low"):
        notify("SF Half Marathon: spots almost gone", f"{info['reason']}. {URL}")

    # Tier rollover: price changed since last check.
    old_price = state.get("price")
    if info["price"] and old_price and info["price"] != old_price:
        notify("SF Half Marathon: price changed",
               f"Race price went from ${old_price} to ${info['price']}. {URL}")

    STATE_FILE.write_text(json.dumps({"low": info["low"], "price": info["price"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
