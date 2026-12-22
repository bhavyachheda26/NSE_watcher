"""
NSE announcement watcher - polls NSE's public announcements RSS feed and alerts
you on filings that match the keyword filter. Uses ZERO tokens.

Needs only Python 3.8+ (no extra packages).

QUICK START (Windows, from a Command Prompt in this folder):
  1) Test the feed:        python nse_alert.py --test
  2) Run during market:    python nse_alert.py
Optional flags:
  --depends                also alert on DEPENDS items (results, clarifications...)
  --always                 run outside market hours too (for testing)
  --interval 300           seconds between polls (default 300 = the feed's own 5-min refresh)
  --replay                 on start, alert on items already in the feed (default: skip them)

Optional Telegram alerts (you create the bot yourself with @BotFather):
  set TELEGRAM_BOT_TOKEN=...   and   set TELEGRAM_CHAT_ID=...

Files it writes next to the script:  seen.json (already-alerted items), alerts_log.csv (every alert).

Rules it follows: one request per poll, identifies itself honestly, and if NSE answers
403 or 429 it backs off and tells you - it does NOT try to get around a block.
This is a keyword filter, not a judgement of the news. Open the PDF before acting.
"""
import csv, json, os, re, sys, time, urllib.request, urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

FEED = "https://nsearchives.nseindia.in/content/RSS/Online_announcements.xml"
IST = timezone(timedelta(hours=5, minutes=30))
HERE = os.path.dirname(os.path.abspath(__file__))
SEEN = os.path.join(HERE, "seen.json")
LOG = os.path.join(HERE, "alerts_log.csv")
UA = "nse-alert-personal-script/1.0 (personal use; polls every 5 min)"

# ---- same keyword logic as filter_filings.py ----
NEG = [
    "qualified institutional placement", r"\bqip\b", "preferential", "rights issue",
    "fund raising", "fund-raising", "warrants", "convertible debenture",
    "insolvency", r"\bcirp\b", "section 7", "default", "downgrade",
    "show cause", "penalty", r"gst (order|demand)", r"demand order", "income-tax",
    "income tax", "search and seizure", "cyber", "fire", "shutdown", "closure order",
    "strike", "lockout", r"(resignation|cessation).*(ceo|cfo|chief executive|chief financial|managing director|auditor|chairman)", "change in auditors",
    "termination", r"cancellation of (order|contract)", "blacklist", "pledge",
    "invocation", "encumbrance", "arbitration", "litigation", "fraud", "forensic",
    "qualified opinion", "restatement",
]
POS = [
    "bagging", "receiving of order", "order received", "letter of award", r"\bloa\b",
    "buy back", "buyback", "tender offer", "dividend", "bonus", "stock split",
    "sub-division", "acquisition", "commercial production",
    "commissioning", "capacity expansion", "new plant", "revocation", "approval",
    "usfda", "sanction", "upgrade", "re-affirmed", "reaffirmed",
]
DEPENDS = [
    "outcome of board meeting", "financial results", "clarification", "rumour",
    "price movement", "spurt in volume", "scheme of arrangement", "amalgamation",
    "merger", "demerger", "open offer", "delisting", "joint venture", "subsidiari",
    "credit rating", "action(s) taken", "action(s) initiated", "orders passed",
    "news verification", "board meeting intimation", "resignation", "cessation",
    "sale or disposal", "sale of", "wholly owned subsidiary",
]
IGNORE = [
    "trading window", "shareholders meeting", "analysts/institutional", "analyst/investor",
    "newspaper publication", "esop", "esos", "esps", "change in director", "demise",
    "postal ballot", "voting results", "scrutinizer", "certificate under", "regulation 74",
    "compliance certificate", "loss of share certificate", "duplicate share", "record date",
    "address change", "disclosure under regulation 51", "confirmation of redemption",
]


def _hit(text, pats):
    return [p for p in pats if re.search(p, text)]


def classify(subject, details):
    s, d = (subject or "").lower(), (details or "").lower()
    both = s + " | " + d
    ign = _hit(s, IGNORE)
    if ign and not _hit(s, NEG):
        if "dividend" in both:
            return "POSITIVE", ["dividend"]
        return "IGNORE", ign
    n = _hit(both, NEG)
    if n:
        return "NEGATIVE", n
    p = _hit(both, POS)
    if p:
        return "POSITIVE", p
    dp = _hit(both, DEPENDS)
    if dp:
        return "DEPENDS", dp
    return "IGNORE", []


# ---- feed handling ----
def parse_feed(xml_bytes):
    """Return list of dicts: company, link, detail, subject, time (datetime, IST)."""
    root = ET.fromstring(xml_bytes)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = (it.findtext("description") or "").strip()
        pub = (it.findtext("pubDate") or "").strip()
        detail, _, subject = desc.partition("|SUBJECT:")
        try:
            t = datetime.strptime(pub, "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
        except ValueError:
            t = None
        items.append({"company": title, "link": link, "detail": detail.strip(),
                      "subject": subject.strip(), "time": t, "key": link + "|" + pub})
    return items


def fetch():
    req = urllib.request.Request(FEED, headers={"User-Agent": UA, "Accept": "application/xml,text/xml"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def market_open(now):
    if now.weekday() >= 5:
        return False
    return (now.hour, now.minute) >= (9, 0) and (now.hour, now.minute) <= (15, 45)


# ---- alerting ----
def beep():
    try:
        import winsound
        winsound.Beep(1000, 300)
    except Exception:
        print("\a", end="")


def telegram(text):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    try:
        data = json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print("  (telegram send failed:", e, ")")


def alert(item, bucket, why):
    tag = {"NEGATIVE": "[NEG]", "POSITIVE": "[POS]", "DEPENDS": "[CHECK]"}[bucket]
    when = item["time"].strftime("%H:%M:%S") if item["time"] else "?"
    msg = f"{tag} {when} {item['company']}\n{item['subject']}\n{item['detail'][:300]}\n{item['link']}"
    print("\n" + msg + f"\n  matched: {', '.join(why)}")
    beep()
    telegram(msg)
    new = not os.path.exists(LOG)
    with open(LOG, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["logged_at", "filed_at", "bucket", "company", "subject", "detail", "matched", "link"])
        w.writerow([datetime.now(IST).strftime("%d-%b-%Y %H:%M:%S"), when, bucket, item["company"],
                    item["subject"], item["detail"][:500], "; ".join(why), item["link"]])


def load_seen():
    try:
        return set(json.load(open(SEEN)))
    except Exception:
        return set()


def save_seen(s):
    json.dump(sorted(s)[-5000:], open(SEEN, "w"))


def process(items, seen, want, announce=True, since=None):
    n = 0
    for it in reversed(items):  # oldest first
        if it["key"] in seen:
            continue
        seen.add(it["key"])
        if since and (not it["time"] or it["time"] < since):
            continue
        b, why = classify(it["subject"], it["detail"])
        if announce and b in want:
            alert(it, b, why)
            n += 1
    return n


def self_test():
    print("Fetching feed once...")
    try:
        data = fetch()
    except urllib.error.HTTPError as e:
        print(f"FAILED: NSE answered HTTP {e.code}. If 403/429 the feed does not accept scripts from this PC/network.")
        print("This script will not try to get around that. Tell Claude the code and we choose another route.")
        return 1
    except Exception as e:
        print("FAILED:", repr(e))
        return 1
    items = parse_feed(data)
    counts = {}
    for it in items:
        b, _ = classify(it["subject"], it["detail"])
        counts[b] = counts.get(b, 0) + 1
    times = [i["time"] for i in items if i["time"]]
    print(f"OK. {len(data):,} bytes, {len(items)} items.")
    if times:
        print("Newest item:", max(times).strftime("%d-%b-%Y %H:%M:%S"), "| oldest:", min(times).strftime("%d-%b-%Y %H:%M:%S"))
        print("Age of newest item now:", str(datetime.now(IST) - max(times)).split(".")[0])
    print("Buckets:", counts)
    open(os.path.join(HERE, "feed_sample.xml"), "wb").write(data)
    print("Saved feed_sample.xml (so you can send me the first 3 items if anything looks off).")
    return 0


STATE_ONCE = os.path.join(HERE, "state_once.json")


def run_once(want, always):
    """One check, state kept in state_once.json (for GitHub Actions / any 5-min scheduler)."""
    now = datetime.now(IST)
    if not (always or market_open(now)):
        print(now.strftime("%d-%b %H:%M"), "IST: outside market hours, nothing to do.")
        return 0
    try:
        state = json.load(open(STATE_ONCE))
    except Exception:
        state = {}
    first = "seen" not in state
    seen = set(state.get("seen", []))
    try:
        items = parse_feed(fetch())
    except urllib.error.HTTPError as e:
        print(f"NSE answered HTTP {e.code}. Not working around it.")
        today = now.strftime("%Y-%m-%d")
        if e.code in (403, 429) and state.get("blocked_msg") != today:
            telegram(f"NSE watcher: NSE answered HTTP {e.code} - the cloud runner is being blocked, so you are NOT being watched.")
            state["blocked_msg"] = today
            json.dump(state, open(STATE_ONCE, "w"))
        return 0
    except Exception as e:
        print("error:", repr(e))
        return 0
    # Cold start (no saved state): only alert on filings from the last 10 minutes.
    since = now - timedelta(minutes=10) if first else None
    n = process(items, seen, want, announce=True, since=since)
    # Once a day: "I'm alive" message, so silence can be told apart from a dead watcher.
    today = now.strftime("%Y-%m-%d")
    if state.get("heartbeat") != today:
        times = [i["time"] for i in items if i["time"]]
        newest = max(times).strftime("%d-%b %H:%M") if times else "unknown"
        telegram(f"NSE watcher active at {now:%H:%M} IST. Checked {len(items)} filings; newest NSE filing {newest}. "
                 "Alerts follow only when a filing matches the filter.")
        state["heartbeat"] = today
    state["seen"] = sorted(seen)[-5000:]
    json.dump(state, open(STATE_ONCE, "w"))
    print(f"{now:%H:%M:%S} IST checked {len(items)} items, {n} alert(s)" + (" (cold start)" if first else ""))
    return 0


def main():
    a = sys.argv[1:]
    if "--test" in a:
        sys.exit(self_test())
    if "--telegram-test" in a:
        if not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
            print("Telegram token/chat id not set.")
            sys.exit(1)
        telegram("NSE watcher: Telegram test OK. Alerts will arrive here.")
        print("Sent test message. Check Telegram.")
        sys.exit(0)
    if "--once" in a:
        w = {"NEGATIVE", "POSITIVE"} | ({"DEPENDS"} if "--depends" in a else set())
        sys.exit(run_once(w, "--always" in a))
    interval = int(a[a.index("--interval") + 1]) if "--interval" in a else 300
    want = {"NEGATIVE", "POSITIVE"} | ({"DEPENDS"} if "--depends" in a else set())
    always, replay = "--always" in a, "--replay" in a
    seen = load_seen()
    first = True
    backoff = 0
    print("Watching NSE announcements. Alerting on:", ", ".join(sorted(want)), "| Ctrl+C to stop")
    while True:
        now = datetime.now(IST)
        if not (always or market_open(now)):
            print(now.strftime("%H:%M"), "outside market hours - waiting")
            time.sleep(60)
            continue
        try:
            items = parse_feed(fetch())
            backoff = 0
            n = process(items, seen, want, announce=(replay or not first))
            if first and not replay:
                print(f"{now:%H:%M:%S} baseline set: {len(items)} existing items skipped.")
            else:
                print(f"{now:%H:%M:%S} checked {len(items)} items, {n} alert(s)")
            first = False
            save_seen(seen)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                backoff = min(max(backoff * 2, 600), 1800)
                print(f"{now:%H:%M:%S} NSE answered HTTP {e.code} (blocked/rate-limited). Backing off {backoff//60} min. Not working around it.")
                telegram(f"NSE watcher: HTTP {e.code}, backing off {backoff//60} min")
                time.sleep(backoff)
                continue
            print(f"{now:%H:%M:%S} HTTP error {e.code}")
        except Exception as e:
            print(f"{now:%H:%M:%S} error: {e!r}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
