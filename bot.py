#!/usr/bin/env python3
"""
Star Cineplex showtime watcher -> Telegram, with chat commands.

Checks https://starcineplex.com/showtimes, clicks each date tab, and messages
you when a NEW date opens for a movie you're watching.

Telegram commands (send them to your bot):
  /status              what it's watching, last check, open dates
  /check [movie]       force a check now and report the open dates
  /pause  /resume      stop / restart alerts
  /watch Dune          add a movie (partial titles work)
  /unwatch Dune        remove a movie
  /branch Finlay Square   watch one branch   (/branch all = every branch)
  /help                list commands

Run:
  python bot.py            loop forever (local PC / server)
  python bot.py --once     one run (GitHub Actions / cron)
  python bot.py --debug    show what the scraper sees, no Telegram
  python bot.py --test     send a Telegram test message

Env vars: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID (required);
          MOVIES, BRANCH = starting defaults (after that, use the commands);
          POLL_SECONDS (loop mode), STATE_FILE.
"""
import os, re, sys, json, time, random, datetime as dt
from pathlib import Path
import requests

URL = "https://starcineplex.com/showtimes"
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "120"))
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
DEFAULT_MOVIES = [m.strip() for m in os.environ.get("MOVIES", "Avengers: Doomsday").split(",") if m.strip()]
DEFAULT_BRANCH = os.environ.get("BRANCH", "").strip()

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


class BranchNotFound(Exception):
    pass


# ----------------------------- scraping -----------------------------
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


def scrape(movies, branch, debug=False):
    """Return {iso_date: set(movies that have showtimes that day)}."""
    from playwright.sync_api import sync_playwright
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
        if branch:
            try:
                page.get_by_text(branch, exact=False).first.click(timeout=4000)
            except Exception:
                browser.close()
                raise BranchNotFound(branch)
        else:
            try:
                page.get_by_text("All branches", exact=True).first.click(timeout=3000)
            except Exception as e:
                if debug:
                    print("'All branches' click skipped:", e)
        page.wait_for_timeout(800)

        labels = page.evaluate(TAB_JS)
        if debug:
            print("Date tabs found:", labels)

        if not labels:
            # Fallback: tabs not recognised -> any date text counts for every movie
            text = page.inner_text("body")
            for d, mon in RE_D_M.findall(text):
                iso = tab_to_iso(f"{d} {mon}", today)
                if iso:
                    result[iso] = set(movies)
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
            low = text.lower()
            has_times = bool(RE_TIME.search(text))
            result[iso] = {m for m in movies if has_times and m.lower() in low}
            if debug:
                print(f"  {label:<14} -> {sorted(result[iso]) or 'nothing'} "
                      f"(times on page: {len(RE_TIME.findall(text))})")
        browser.close()
    return result


# ----------------------------- telegram -----------------------------
def telegram(msg):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        print("[no telegram config]", msg)
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "disable_web_page_preview": True},
            timeout=20,
        )
        if not r.ok:
            print("Telegram error:", r.status_code, r.text)
    except requests.RequestException as e:
        print("Telegram send failed:", type(e).__name__)


def get_updates(offset=None):
    params = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if offset is not None:
        params["offset"] = offset
    try:
        r = requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates",
                         params=params, timeout=20)
        return r.json().get("result", []) if r.ok else []
    except requests.RequestException as e:
        print("getUpdates failed:", type(e).__name__)
        return []


# ----------------------------- state -----------------------------
def load_state():
    try:
        state = json.loads(STATE_FILE.read_text())
    except Exception:
        state = {}
    if not isinstance(state.get("released"), dict):  # old format -> re-baseline
        state["released"] = {}
    state.setdefault("settings", {"movies": list(DEFAULT_MOVIES),
                                  "branch": DEFAULT_BRANCH, "paused": False})
    return state


def save_state(s):
    STATE_FILE.write_text(json.dumps(s, indent=2))


def pretty(iso):
    return dt.date.fromisoformat(iso).strftime("%a %d %b")


def rkey(movie, branch):
    return f"{movie.lower()}@{(branch or 'all').lower()}"


# ----------------------------- commands -----------------------------
HELP = ("Commands:\n"
        "/status – what I'm watching and last check\n"
        "/check [movie] – force a check now (e.g. /check Dune)\n"
        "/pause, /resume – stop / restart alerts\n"
        "/watch <movie> – add a movie (e.g. /watch Dune)\n"
        "/unwatch <movie> – remove a movie\n"
        "/branch <name> – watch one branch (e.g. /branch Finlay Square)\n"
        "/branch all – watch every branch\n"
        "Replies can take a few minutes if I run on a schedule.")


def status_text(state):
    s = state["settings"]
    lc = state.get("last_check")
    if lc:
        mins = int((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(lc)).total_seconds() // 60)
        last = f"{mins} min ago" if mins >= 1 else "just now"
    else:
        last = "never"
    lines = ["⏸️ Paused" if s["paused"] else "✅ Running",
             f"Last check: {last}",
             f"Movies: {', '.join(s['movies']) or 'none (use /watch)'}",
             f"Branch: {s['branch'] or 'all branches'}"]
    for m in s["movies"]:
        dates = state["released"].get(rkey(m, s["branch"]))
        if dates is not None:
            lines.append(f"{m}: {', '.join(pretty(d) for d in dates) or 'no dates open yet'}")
    if state.get("fails"):
        lines.append(f"⚠️ Failed checks in a row: {state['fails']}")
    return "\n".join(lines)


def handle_command(text, state):
    s = state["settings"]
    parts = text.strip().split(None, 1)
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        return HELP
    if cmd == "/status":
        return status_text(state)
    if cmd == "/check":
        if not arg and not s["movies"]:
            return "Nothing to check yet. Use /check <movie> or /watch <movie>."
        wanted = [arg] if arg else list(s["movies"])
        prior = (state.get("force") or {}).get("movies", [])
        merged = prior + [m for m in wanted if m.lower() not in [x.lower() for x in prior]]
        state["force"] = {"movies": merged}
        return f"🔎 Checking {', '.join(merged)} now. Results follow after the next check."
    if cmd == "/pause":
        s["paused"] = True
        return "⏸️ Paused. Anything that opens meanwhile will be reported after /resume."
    if cmd == "/resume":
        s["paused"] = False
        return "▶️ Resumed. Checking on the next run."
    if cmd == "/watch":
        if not arg:
            return "Usage: /watch <movie>, e.g. /watch Dune"
        if arg.lower() in [m.lower() for m in s["movies"]]:
            return f"Already watching {arg}."
        s["movies"].append(arg)
        return f"👀 Now watching: {', '.join(s['movies'])}\nI'll send the currently open dates on the next check."
    if cmd == "/unwatch":
        if not arg:
            return "Usage: /unwatch <movie>"
        keep = [m for m in s["movies"] if m.lower() != arg.lower()]
        if len(keep) == len(s["movies"]):
            return f"I wasn't watching '{arg}'. Now watching: {', '.join(s['movies']) or 'nothing'}"
        s["movies"] = keep
        return f"Removed {arg}. Now watching: {', '.join(keep) or 'nothing (use /watch)'}"
    if cmd == "/branch":
        if not arg:
            return f"Current branch: {s['branch'] or 'all branches'}\nUsage: /branch <name> or /branch all"
        s["branch"] = "" if arg.lower() in ("all", "any", "all branches") else arg
        return f"📍 Branch set to: {s['branch'] or 'all branches'}\nI'll send the currently open dates on the next check."
    return "Unknown command. Send /help for the list."


def process_commands(state):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    if "tg_offset" not in state:  # first run: skip any old backlog
        ups = get_updates()
        state["tg_offset"] = (max(u["update_id"] for u in ups) + 1) if ups else 0
        return
    for u in get_updates(state["tg_offset"] or None):
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        if str((msg.get("chat") or {}).get("id")) != TELEGRAM_CHAT_ID:
            continue  # ignore anyone who isn't you
        if text.startswith("/"):
            telegram(handle_command(text, state))


# ----------------------------- main check -----------------------------
def check(state):
    s = state["settings"]
    force = state.pop("force", None)           # set by /check
    active = (not s["paused"]) and bool(s["movies"])
    if not active and force is None:
        return
    movies, branch = list(s["movies"]), s["branch"]
    where = branch or "all branches"

    report = []                                 # movies to report on, even if nothing is new
    if force is not None:
        report = force["movies"]
    lowered = [m.lower() for m in movies]
    extra = [m for m in report if m.lower() not in lowered]   # one-off movie, not added to the watchlist
    to_scrape = movies + extra

    try:
        found = scrape(to_scrape, branch)
    except BranchNotFound:
        s["branch"] = ""
        telegram(f"❓ Couldn't find a branch matching '{branch}' on the page. "
                 "Switched back to all branches. Try /branch with part of the name, e.g. /branch Bali.")
        return
    except Exception as e:
        if active:
            state["fails"] = state.get("fails", 0) + 1
        print(f"scrape failed: {type(e).__name__}: {e}")
        if force is not None:
            telegram(f"⚠️ Couldn't check right now ({type(e).__name__}). The site may be blocking the bot.")
        elif state.get("fails") == 5:
            telegram(f"⚠️ Watcher has failed 5 checks in a row ({type(e).__name__}). "
                     "The site may be blocking it.")
        return

    state["fails"] = 0
    state["last_check"] = dt.datetime.now(dt.timezone.utc).isoformat()

    if active:
        for movie in movies:
            key = rkey(movie, branch)
            dates = sorted(d for d, ms in found.items() if movie in ms)
            prev = state["released"].get(key)
            state["released"][key] = sorted(set(prev or []) | set(dates))
            if prev is None:
                telegram(f"✅ Watching {movie} ({where}).\nCurrently open: "
                         f"{', '.join(pretty(d) for d in dates) or 'nothing yet'}\n{URL}")
                continue
            new = sorted(set(dates) - set(prev))
            if new:
                telegram(f"🎟️ New showtimes for {movie} ({where})!\n"
                         + "\n".join(f"• {pretty(d)}" for d in new) + f"\n\n{URL}")
            print(f"{dt.datetime.now():%H:%M:%S} {movie}: open={dates} new={new}")

    for movie in report:                        # answer to /check
        dates = sorted(d for d, ms in found.items() if movie in ms)
        note = " (alerts are paused)" if s["paused"] else ""
        telegram(f"🔎 {movie} ({where}) right now{note}:\n"
                 + (", ".join(pretty(d) for d in dates) if dates else "no showtimes found")
                 + f"\n\n{URL}")


def main():
    if "--test" in sys.argv:
        telegram("✅ Test message: your showtime bot can reach you.")
        return
    if "--debug" in sys.argv:
        print("Watching:", DEFAULT_MOVIES, "| branch:", DEFAULT_BRANCH or "all")
        res = scrape(DEFAULT_MOVIES, DEFAULT_BRANCH, debug=True)
        print("Result:", {pretty(k): sorted(v) for k, v in sorted(res.items())})
        return
    state = load_state()
    while True:
        process_commands(state)
        check(state)
        save_state(state)
        if "--once" in sys.argv:
            break
        time.sleep(POLL_SECONDS + random.randint(-20, 20))


if __name__ == "__main__":
    main()
