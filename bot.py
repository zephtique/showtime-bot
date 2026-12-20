#!/usr/bin/env python3
"""
Star Cineplex showtime watcher -> Telegram.

Opens https://starcineplex.com/showtimes in a headless browser, clicks each
date tab (Sun 20, Mon 21, ...), and checks whether your movie(s) actually have
showtimes on that date. Messages you the moment a NEW date opens up.

Usage:
  python bot.py            # run forever (local PC / server)
  python bot.py --once     # single check (GitHub Actions / cron)
  python bot.py --debug    # show what the scraper sees, no Telegram
  python bot.py --test     # send a Telegram test message

Settings (environment variables):
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID   required for alerts
  MOVIES   comma-separated titles to watch   (default: "Avengers: Doomsday")
           leave empty ("") to alert on ANY new date with any showtimes
  BRANCH   only watch one branch, e.g. "Bali Arcade"  (default: all branches)
  POLL_SECONDS  loop interval when running forever (default 120)
"""
import os, re, sys, json, time, random, datetime as dt
from pathlib import Path
import requests
from playwright.sync_api import sync_playwright

URL = "https://starcineplex.com/showtimes"
MOVIES = [m.strip() for m in os.environ.get("MOVIES", "Avengers: Doomsday").split(",") if m.strip()]
BRANCH = os.environ.get("BRANCH", "").strip()
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "120"))
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))

MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
MNUM = {m: i + 1 for i, m in enumerate(MONTHS.split("|"))}
RE_D_M = re.compile(rf"\b(\d{{1,2}})\s*({MONTHS})[a-z]*\b", re.I)
RE_TIME = re.compile(r"\b\d{1,2}:\d{2}\s*(?:AM|PM)\b", re.I)

# Finds the date tabs: elements whose text looks like "Sun 20 Dec"
TAB_JS = r"""
() => {
  const re = /^(mon|tue|wed|thu|fri|sat|sun)[a-z]*\s+\d{1,2}\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*$/i;
  const norm = e => (e.innerText || '').trim().replace(/\s+/g, ' ');
  const els = [...document.querySelectorAll('button, a, li, div, span, [role=tab]')];
  const hits = els.filter(e => re.test(norm(e)));
  const inner = hits.filter(e => !hits.some(o => o !== e && e.contains(o)));
  return inner.map((e, i) => { e.setAttribute('data-st-tab', String(i)); return norm(e); });
}
"""


def tab_to_iso(label, today):
    m = RE_D_M.search(label)
    if not m:
        return None
    d, mon = int(m.group(1)), MNUM[m.group(2)[:3].title()]
    year = today.year
    try:
        if dt.date(year, mon, d) < today - dt.timedelta(days=30):
            year += 1
        return dt.date(year, mon, d).isoformat()
    except ValueError:
        return None


def click_tab(page, label):
    labels = page.evaluate(TAB_JS)  # re-tag in case the page re-rendered
    if label in labels:
        page.locator(f'[data-st-tab="{labels.index(label)}"]').first.click(timeout=3000)
        return True
    return False


def scrape(debug=False):
    """Return {iso_date: released_bool} for every date tab on the page."""
    today = dt.date.today()
    result = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
            viewport={"width": 1366, "height": 900},
        )
        page = ctx.new_page()
        page.goto(URL, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(2500)

        # Branch filter
        try:
            if BRANCH:
                page.get_by_text(BRANCH, exact=False).first.click(timeout=3000)
            else:
                page.get_by_text("All branches", exact=True).first.click(timeout=3000)
            page.wait_for_timeout(800)
        except Exception as e:
            if debug:
                print("branch click skipped:", e)

        labels = page.evaluate(TAB_JS)
        if debug:
            print("Date tabs found:", labels)

        if not labels:
            # Fallback: no tabs recognised -> treat any date text on page as released
            text = page.inner_text("body")
            for d, mon in RE_D_M.findall(text):
                iso = tab_to_iso(f"{d} {mon}", today)
                if iso:
                    result[iso] = True
            if debug:
                print("No tabs recognised; fallback dates:", sorted(result))
                print(text[:2500])
            browser.close()
            return result

        for label in labels:
            iso = tab_to_iso(label, today)
            if not iso:
                continue
            try:
                click_tab(page, label)
                page.wait_for_timeout(1200)
            except Exception as e:
                if debug:
                    print(f"could not click {label}: {e}")
                continue
            text = page.inner_text("body")
            has_times = bool(RE_TIME.search(text))
            if MOVIES:
                has_movie = any(m.lower() in text.lower() for m in MOVIES)
                released = has_movie and has_times
            else:
                released = has_times
            result[iso] = released
            if debug:
                print(f"  {label:<14} -> {'RELEASED' if released else 'nothing'} "
                      f"(times on page: {len(RE_TIME.findall(text))})")
        browser.close()
    return result


def telegram(msg):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        print("[no telegram config]", msg)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "disable_web_page_preview": True},
        timeout=20,
    )
    if not r.ok:
        print("Telegram error:", r.text)


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(s):
    STATE_FILE.write_text(json.dumps(s, indent=2))


def pretty(iso):
    return dt.date.fromisoformat(iso).strftime("%a %d %b")


def check(state):
    what = ", ".join(MOVIES) or "any movie"
    where = BRANCH or "all branches"
    try:
        found = scrape()
    except Exception as e:
        fails = state.get("fails", 0) + 1
        state["fails"] = fails
        print(f"scrape failed ({fails}): {e}")
        if fails == 5:
            telegram(f"⚠️ Watcher has failed 5 times in a row.\n{e}")
        return

    state["fails"] = 0
    released = sorted(d for d, ok in found.items() if ok)
    prev = state.get("released")
    # remember everything ever seen as released, so a date never alerts twice
    seen = sorted(set(prev or []) | set(released))
    state["released"] = seen

    if prev is None:
        telegram(f"✅ Watching {what} ({where}).\nCurrently open: "
                 f"{', '.join(pretty(d) for d in released) or 'nothing yet'}\n{URL}")
        return

    new = sorted(set(released) - set(prev))
    if new:
        telegram(f"🎟️ New showtimes for {what}!\n"
                 + "\n".join(f"• {pretty(d)}" for d in new) + f"\n\n{URL}")
    print(f"{dt.datetime.now():%H:%M:%S} released={released} new={new}")


def main():
    if "--test" in sys.argv:
        telegram("✅ Test message: your showtime bot can reach you.")
        return
    if "--debug" in sys.argv:
        print("Watching:", MOVIES or "any movie", "| branch:", BRANCH or "all")
        res = scrape(debug=True)
        print("Result:", {pretty(k): v for k, v in sorted(res.items())})
        return
    state = load_state()
    while True:
        check(state)
        save_state(state)
        if "--once" in sys.argv:
            break
        time.sleep(POLL_SECONDS + random.randint(-20, 20))


if __name__ == "__main__":
    main()
