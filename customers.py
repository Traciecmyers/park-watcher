"""
SageVia customer alerts: the same campsite checks as watcher.py, but for
customers, each alerted on Telegram through the SageVia bot.

How it works (one run, called by GitHub Actions every few minutes):
1. Read the customer watch list from a Google Sheet published as CSV
   (CUSTOMER_WATCHES_CSV_URL secret). The sheet holds NO emails or names,
   only a sign-up code per customer plus what to watch.
2. Link Telegram: a customer taps t.me/<bot>?start=<CODE> and presses Start.
   This run reads those messages and remembers CODE -> chat id.
   /stop in the bot turns their alerts off.
3. Check each watch whose customer has linked Telegram, and message that
   customer about newly opened sites (no repeats, same rules as watcher.py).

Privacy: the repo and its logs are public, so this prints counts only.
Chat ids and alert memory are stored encrypted (STATE_KEY secret), so even
the Actions cache holds nothing readable.

Sheet columns (header row, any order, case-insensitive):
  code, name, provider, campground_ids, search, state, must_contain,
  start, end, min_nights, rv_length, book_url, status
  - provider: recgov | california | florida | arizona | goingtocamp
  - campground_ids / must_contain: separate several with ; or ,
  - status: leave blank (active), or paused / booked / cancelled to stop it
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import hashlib
import html
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import requests

from watcher import FAILURE_ALERT_AFTER, _date, build_alert, log, resolve, search, telegram

BOT_TOKEN = os.environ.get("SAGEVIA_BOT_TOKEN", "")
SHEET_URL = os.environ.get("CUSTOMER_WATCHES_CSV_URL", "")
STATE_KEY = os.environ.get("STATE_KEY", "")
OWNER_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")  # Tracie, for ⚠️ warnings only
STATE_PATH = Path(os.environ.get("CUSTOMER_STATE_PATH", "customer_state.enc"))
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")  # Telegram /start payload rules
STOPPED_STATUSES = {"paused", "booked", "cancelled", "canceled", "done", "stop", "stopped"}

WELCOME = (
    "✅ <b>You're connected to SageVia campsite alerts.</b>\n"
    "We're watching {n} stay(s) for you and will message you here the moment a site opens up.\n\n"
    "You book it yourself; SageVia never books for you. Send /stop anytime to turn alerts off."
)
UNKNOWN_CODE = (
    "Hmm, we couldn't find that sign-up code. If you just signed up, give it a few minutes "
    "and tap the link again. Questions? Reply here and we'll help."
)
HELP = (
    "This bot sends your SageVia campsite alerts. To connect, tap the link from your sign-up page. "
    "Send /stop to turn alerts off."
)
STOPPED = "🛑 Alerts are off. To turn them back on, tap your sign-up link again."


# --------------------------------------------------------------------------- #
# Encrypted state
# --------------------------------------------------------------------------- #
def _fernet():
    from cryptography.fernet import Fernet

    if not STATE_KEY:
        raise SystemExit("STATE_KEY secret is not set.")
    key = base64.urlsafe_b64encode(hashlib.sha256(STATE_KEY.encode()).digest())
    return Fernet(key)


def empty_state() -> dict[str, Any]:
    return {"links": {}, "tg_offset": 0, "seen": {}, "resolved": {}, "failures": {}, "warned": {}}


def load_state() -> dict[str, Any]:
    state = empty_state()
    if STATE_PATH.exists():
        try:
            state.update(json.loads(_fernet().decrypt(STATE_PATH.read_bytes())))
        except Exception:  # noqa: BLE001
            log("state unreadable, starting fresh")
    return state


def save_state(state: dict[str, Any]) -> None:
    today = dt.date.today().isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v.get("date", today) >= today}
    STATE_PATH.write_bytes(_fernet().encrypt(json.dumps(state, sort_keys=True).encode()))


# --------------------------------------------------------------------------- #
# Watch list from the sheet
# --------------------------------------------------------------------------- #
def _split(v: str) -> list[str]:
    return [p.strip() for p in re.split(r"[;,]", v or "") if p.strip()]


def _cdate(v: str) -> dt.date:
    """Accept 2027-04-25 or 4/25/2027 (how Sheets shows hand-typed US dates)."""
    v = v.strip()
    try:
        return _date(v)
    except ValueError:
        return dt.datetime.strptime(v, "%m/%d/%Y").date()


def parse_watches(csv_text: str) -> list[dict[str, Any]]:
    rows = csv.DictReader(io.StringIO(csv_text))
    today = dt.date.today()
    out = []
    for row in rows:
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        code = r.get("code", "")
        if not CODE_RE.match(code) or r.get("status", "").lower() in STOPPED_STATUSES:
            continue
        try:
            start, end = _cdate(r["start"]), _cdate(r["end"])
        except (KeyError, ValueError):
            continue
        if end <= today or not r.get("provider"):
            continue
        entry: dict[str, Any] = {
            "code": code,
            "name": r.get("name") or "Your campground",
            "provider": r["provider"].lower(),
            "start": start,
            "end": end,
            "min_nights": int(r.get("min_nights") or 1),
        }
        if r.get("campground_ids"):
            entry["campground_ids"] = _split(r["campground_ids"])
        if r.get("search"):
            entry["search"] = r["search"]
        if r.get("state"):
            entry["state"] = r["state"]
        if r.get("must_contain"):
            entry["must_contain"] = _split(r["must_contain"])
        if r.get("rv_length"):
            entry["rv_length"] = int(float(r["rv_length"]))
        if r.get("book_url"):
            entry["book_url"] = r["book_url"]
        if r.get("system"):
            entry["system"] = r["system"]
        if not entry.get("campground_ids") and not entry.get("search"):
            continue
        where = ",".join(entry.get("campground_ids", [])) or entry.get("search", "")
        entry["id"] = "c:" + hashlib.sha1(f"{code}|{entry['provider']}|{where}|{start}|{end}".encode()).hexdigest()[:16]
        out.append(entry)
    return out


def fetch_watches() -> list[dict[str, Any]]:
    if not SHEET_URL:
        raise SystemExit("CUSTOMER_WATCHES_CSV_URL secret is not set.")
    r = requests.get(SHEET_URL, timeout=30)
    r.raise_for_status()
    return parse_watches(r.content.decode("utf-8-sig"))


# --------------------------------------------------------------------------- #
# Telegram linking (/start CODE, /stop)
# --------------------------------------------------------------------------- #
def tg_get_updates(offset: int) -> list[dict[str, Any]]:
    r = requests.get(
        f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
        params={"offset": offset, "timeout": 0, "allowed_updates": json.dumps(["message"])},
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("result", [])


def link_chats(state: dict[str, Any], watches: list[dict[str, Any]]) -> int:
    """Process new bot messages. Returns how many customers connected this run."""
    counts: dict[str, int] = {}
    for w in watches:
        counts[w["code"]] = counts.get(w["code"], 0) + 1
    connected = 0
    for upd in tg_get_updates(int(state.get("tg_offset", 0))):
        state["tg_offset"] = int(upd["update_id"]) + 1
        msg = upd.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        if not chat or (msg.get("chat") or {}).get("type") != "private":
            continue
        text = (msg.get("text") or "").strip()
        if text.startswith("/start"):
            code = text[len("/start"):].strip()
            if code not in counts and code:
                # The sagevia.life feed lists hashed codes (sha256, first 24 hex chars)
                hashed = hashlib.sha256(code.encode()).hexdigest()[:24]
                if hashed in counts:
                    code = hashed
            if code in counts:
                state["links"][code] = chat
                telegram(WELCOME.format(n=counts[code]), chat_id=chat, token=BOT_TOKEN)
                connected += 1
            else:
                telegram(UNKNOWN_CODE if code else HELP, chat_id=chat, token=BOT_TOKEN)
        elif text.startswith("/stop"):
            for c in [c for c, cid in state["links"].items() if cid == chat]:
                del state["links"][c]
            telegram(STOPPED, chat_id=chat, token=BOT_TOKEN)
        else:
            telegram(HELP, chat_id=chat, token=BOT_TOKEN)
    return connected


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def site_key(entry: dict[str, Any], s: Any) -> str:
    return f"{entry['id']}|{s.facility_id}|{s.campsite_id}|{s.booking_date.date()}"


def run() -> int:
    if not BOT_TOKEN:
        raise SystemExit("SAGEVIA_BOT_TOKEN secret is not set.")
    watches = fetch_watches()
    state = load_state()
    connected = link_chats(state, watches)

    live_watches = [w for w in watches if w["code"] in state["links"]]
    total_new = errors = 0
    for i, entry in enumerate(live_watches, 1):
        eid = entry["id"]
        chat = state["links"][entry["code"]]
        try:
            ids = resolve(entry, state)
            sites = search(entry, ids)
            state["failures"][eid] = 0
        except Exception as exc:  # noqa: BLE001
            errors += 1
            n = state["failures"].get(eid, 0) + 1
            state["failures"][eid] = n
            state["resolved"].pop(eid, None)
            log(f"[{i}/{len(live_watches)}] check failed ({type(exc).__name__}), streak {n}")
            if n == FAILURE_ALERT_AFTER and not state["warned"].get(eid) and OWNER_CHAT_ID:
                # Warn Tracie (owner), not the customer, using her personal bot.
                telegram(
                    f"⚠️ SageVia can't check a customer watch: <b>{html.escape(entry['name'])}</b> "
                    f"({n} tries in a row). Check the sheet row or ask Claude to look."
                )
                state["warned"][eid] = True
            continue

        new = []
        for s in sites:
            k = site_key(entry, s)
            if k not in state["seen"]:
                state["seen"][k] = {"date": s.booking_date.date().isoformat(), "entry": eid}
                new.append(s)
        live = {site_key(entry, s) for s in sites}
        for k in [k for k, v in state["seen"].items() if v.get("entry") == eid and k not in live]:
            del state["seen"][k]

        log(f"[{i}/{len(live_watches)}] ok: {len(sites)} open, {len(new)} new")
        if new:
            total_new += len(new)
            if not telegram(build_alert(entry, new), chat_id=chat, token=BOT_TOKEN):
                for s in new:
                    state["seen"].pop(site_key(entry, s), None)
        state["warned"].pop(eid, None)
        time.sleep(1.5)

    # Forget alert memory for watches that left the sheet.
    current = {w["id"] for w in watches}
    for k in [k for k, v in state["seen"].items() if v.get("entry") not in current]:
        del state["seen"][k]

    save_state(state)
    log(
        f"customers done: {len(watches)} watches, {len(live_watches)} connected, "
        f"{connected} newly linked, {total_new} new openings, {errors} errors"
    )
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--new-code", action="store_true", help="print a fresh sign-up code")
    args = ap.parse_args()
    if args.new_code:
        import secrets

        print(secrets.token_urlsafe(9).replace("-", "x").replace("_", "y"))
        return
    raise SystemExit(run())


if __name__ == "__main__":
    main()
