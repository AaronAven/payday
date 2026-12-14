#!/usr/bin/env python3
"""Payday — local budget app (stdlib only, no installs needed).

Run:  python3 server.py
Open http://127.0.0.1:8799 in a browser.
"""
import calendar
import datetime as dt
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import tempfile
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("PAYDAY_DB", ROOT / "budget.db"))  # PAYDAY_DB: test on a copy
BACKUPS = Path(os.environ.get("PAYDAY_BACKUPS", ROOT / "backups"))
STATIC = ROOT / "static"
LOGOS = STATIC / "logos"
DOMAIN_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
STATIC_FILES = {  # url -> (file, content type)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/apple-touch-icon.png": ("icon-180.png", "image/png"),
    "/apple-touch-icon-precomposed.png": ("icon-180.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/favicon.png": ("favicon.png", "image/png"),
    "/favicon.ico": ("favicon.png", "image/png"),
    "/wordmark.svg": ("wordmark.svg", "image/svg+xml"),
    "/wordmark-dark.svg": ("wordmark-dark.svg", "image/svg+xml"),
}
PORT = int(os.environ.get("PORT", 8799))
ALLOWED_NETS = [ipaddress.ip_network("127.0.0.1/32")]
BILLS_TRANSFER_ID = 0  # the "Bills" line on a payday card

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, name TEXT NOT NULL, color TEXT, sort INT DEFAULT 0,
    logo TEXT);
CREATE TABLE IF NOT EXISTS transfers(id INTEGER PRIMARY KEY, name TEXT NOT NULL, amount REAL NOT NULL,
    account_id INT, sort INT DEFAULT 0, active INT DEFAULT 1, logo TEXT);
CREATE TABLE IF NOT EXISTS bills(id INTEGER PRIMARY KEY, name TEXT NOT NULL, day INT NOT NULL,
    interval_months INT DEFAULT 1, start_date TEXT NOT NULL, end_date TEXT,
    category TEXT DEFAULT 'subscription', logo TEXT,
    from_savings INT DEFAULT 0,  -- covered by a payday transfer, so not added to the Bills total
    remind INT DEFAULT 0);  -- "due tomorrow" reminder in the calendar feed
CREATE TABLE IF NOT EXISTS bill_prices(bill_id INT, effective_from TEXT, amount REAL,
    PRIMARY KEY(bill_id, effective_from));
CREATE TABLE IF NOT EXISTS bill_paid(bill_id INT, due TEXT, amount REAL, PRIMARY KEY(bill_id, due));
CREATE TABLE IF NOT EXISTS transfer_done(payday TEXT, transfer_id INT, amount REAL,
    PRIMARY KEY(payday, transfer_id));
CREATE TABLE IF NOT EXISTS goals(id INTEGER PRIMARY KEY, name TEXT NOT NULL, amount REAL NOT NULL,
    due_date TEXT NOT NULL, logo TEXT, note TEXT);
-- a goal's cost split across paydays; each slice is added to that payday's Bills
CREATE TABLE IF NOT EXISTS goal_slices(goal_id INT, payday TEXT, amount REAL, PRIMARY KEY(goal_id, payday));
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, date TEXT NOT NULL, title TEXT NOT NULL,
    amount REAL, done INT DEFAULT 0,
    in_bills INT DEFAULT 0,  -- one-time charge added to that pay period's Bills
    logo TEXT, note TEXT);
-- a different amount for one charge of a bill (the usual price is unchanged)
CREATE TABLE IF NOT EXISTS bill_overrides(bill_id INT, due TEXT, amount REAL, PRIMARY KEY(bill_id, due));
"""


# A logo is either a website (its icon is downloaded once into static/logos/) or an emoji.
def clean_logo(v):
    """Accept an emoji or a website; 'https://www.Example.com/x' -> 'example.com'."""
    v = (v or "").strip()
    if not v:
        return None
    if "." in v and " " not in v:
        v = re.sub(r"^[a-z]+://", "", v.lower()).split("/")[0]
        v = v[4:] if v.startswith("www.") else v
    return v


def logo_file(domain):
    """Path to a cached logo, downloading it the first time it's needed."""
    if not DOMAIN_RE.match(domain):
        return None
    path = LOGOS / f"{domain}.png"
    if not path.exists():
        LOGOS.mkdir(exist_ok=True)
        url = f"https://www.google.com/s2/favicons?domain={domain}&sz=128"
        with urllib.request.urlopen(url, timeout=10) as r:
            path.write_bytes(r.read())
    return path


# Fictional startup data. No personal database is distributed.
def seed(con):
    con.executescript("""
    insert into settings values ('payday_anchor','2026-12-18'),('payday_interval_days','14'),('bills_account','1');
    insert into accounts values(1,'Everyday','#328277',1,'💳'),(2,'Savings','#3355aa',2,'🏦');
    insert into transfers(id,name,amount,account_id,logo) values(1,'Rent',625,1,'🏡'),(2,'Groceries',145,1,'🥑'),(3,'Japan trip',160,2,'🗻'),(4,'Rainy day',75,2,'☔️');
    insert into settings values('goals_account','2'),('notify_payday','0'),('notify_time','09:00');
    insert into transfer_done values('2026-12-18',1,625),('2026-12-18',3,160);
    """)
    for i,(name,day,logo,price) in enumerate([('Internet',21,'🌐',58),('Music',23,'🎧',11.99),('Climbing gym',27,'🧗',54),('Phone',2,'📱',35),('Electricity',7,'💡',82),('Streaming',15,'🍿',12.99)],1):
     con.execute("insert into bills(id,name,day,logo,start_date) values(?,?,?,?,'2024-01-01')",(i,name,day,logo))
     con.execute("insert into bill_prices values(?,'2024-01-01',?)",(i,price))
    con.execute("UPDATE bills SET category='utilities' WHERE name IN ('Internet','Electricity','Phone')")
    con.execute("UPDATE bills SET category='fitness' WHERE name='Climbing gym'")
    con.execute("INSERT INTO bill_prices VALUES(2,'2026-08-01',13.99)")
    con.execute("INSERT INTO events(date,title,amount,logo) VALUES('2026-12-22','Train tickets',84,'🚆')")
    con.execute("INSERT INTO events(date,title,amount,logo) VALUES('2026-06-12','Bike service',135,'🚲')")


def db():
    fresh = not DB_PATH.exists()
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    if fresh:
        seed(con)
    con.commit()
    return con


# ---------- core logic ----------

def d(s):
    return dt.date.fromisoformat(s)


def setting(con, key):
    r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


def payday_on_or_after(con, day):
    """The upcoming payday. On payday itself it's still that payday; the day after, it rolls to the next."""
    anchor = d(setting(con, "payday_anchor"))
    step = int(setting(con, "payday_interval_days"))
    k = -(-(day - anchor).days // step)  # ceil division
    return anchor + dt.timedelta(days=step * k)


def paydays_between(con, start, end):  # [start, end)
    step = dt.timedelta(days=int(setting(con, "payday_interval_days")))
    out, p = [], payday_on_or_after(con, start)
    while p < end:
        out.append(p)
        p += step
    return out


def price_at(prices, day):
    amt = prices[0][1] if prices else 0
    for eff, a in prices:
        if eff <= day.isoformat():
            amt = a
    return amt


def bill_occurrences(con, start, end):  # [start, end)
    """Bills due in the range. A bill counts as paid once its date arrives (or if ticked early)."""
    today = dt.date.today()
    bills = con.execute("SELECT * FROM bills").fetchall()
    prices = {}
    for r in con.execute("SELECT bill_id,effective_from,amount FROM bill_prices ORDER BY effective_from"):
        prices.setdefault(r[0], []).append((r[1], r[2]))
    ticked = {(r[0], r[1]) for r in con.execute(
        "SELECT bill_id,due FROM bill_paid WHERE due>=? AND due<?", (start.isoformat(), end.isoformat()))}
    overrides = {(r[0], r[1]): r[2] for r in con.execute(
        "SELECT bill_id,due,amount FROM bill_overrides WHERE due>=? AND due<?", (start.isoformat(), end.isoformat()))}
    out = []
    y, m = start.year, start.month
    while dt.date(y, m, 1) < end:
        for b in bills:
            sd = d(b["start_date"])
            months = (y - sd.year) * 12 + (m - sd.month)
            if months < 0 or months % max(1, b["interval_months"]):
                continue
            due = dt.date(y, m, min(b["day"], calendar.monthrange(y, m)[1]))
            if due < start or due >= end or due < sd or (b["end_date"] and due > d(b["end_date"])):
                continue
            usual = price_at(prices.get(b["id"], []), due)
            changed = overrides.get((b["id"], due.isoformat()))
            out.append({
                "bill_id": b["id"], "name": b["name"], "due": due.isoformat(),
                "amount": usual if changed is None else changed,
                "usual": None if changed is None else usual,
                "paid": due <= today or (b["id"], due.isoformat()) in ticked,
                "auto": due <= today, "category": b["category"], "logo": b["logo"],
                "from_savings": bool(b["from_savings"]),
            })
        m += 1
        if m > 12:
            y, m = y + 1, 1
    out.sort(key=lambda o: (o["due"], o["name"]))
    return out


def split_goal(con, goal_id):
    """Spread what's left of a goal evenly over the paydays from the upcoming one up to its date.
    Slices on paydays that have already passed are kept as they were."""
    g = con.execute("SELECT amount,due_date FROM goals WHERE id=?", (goal_id,)).fetchone()
    upcoming = payday_on_or_after(con, dt.date.today())
    con.execute("DELETE FROM goal_slices WHERE goal_id=? AND payday>=?", (goal_id, upcoming.isoformat()))
    saved = con.execute("SELECT COALESCE(SUM(amount),0) FROM goal_slices WHERE goal_id=?", (goal_id,)).fetchone()[0]
    remaining = max(0, round((g["amount"] - saved) * 100))
    paydays = paydays_between(con, upcoming, d(g["due_date"]) + dt.timedelta(days=1)) or [upcoming]
    base, extra = divmod(remaining, len(paydays))
    for i, p in enumerate(paydays):
        cents = base + (1 if i < extra else 0)
        if cents:
            con.execute("INSERT INTO goal_slices VALUES(?,?,?)", (goal_id, p.isoformat(), cents / 100))


def goal_account(con):
    """Save-up money goes to the same account as Rent unless set otherwise."""
    gid = setting(con, "goals_account")
    if gid:
        return int(gid)
    r = con.execute("SELECT account_id FROM transfers WHERE name='Rent'").fetchone()
    return r[0] if r else None


def goal_slices_on(con, payday):
    """Goal shares due on a payday, shaped like payday transfer lines (transfer_id = -goal_id)."""
    acct = con.execute("SELECT name,color,logo FROM accounts WHERE id=?", (goal_account(con),)).fetchone()
    out = []
    for r in con.execute("""SELECT g.id,g.name,g.due_date,g.logo,s.amount,
            (SELECT COUNT(*) FROM goal_slices x WHERE x.goal_id=g.id AND x.payday<=s.payday) idx,
            (SELECT COUNT(*) FROM goal_slices x WHERE x.goal_id=g.id) n
            FROM goal_slices s JOIN goals g ON g.id=s.goal_id WHERE s.payday=?""", (payday.isoformat(),)):
        out.append({"transfer_id": -r["id"], "goal_id": r["id"], "name": r["name"], "amount": r["amount"],
                    "account": acct["name"] if acct else None, "color": acct["color"] if acct else None,
                    "account_logo": acct["logo"] if acct else None, "logo": r["logo"] or "🎯",
                    "goal_due": r["due_date"], "idx": r["idx"], "of": r["n"]})
    return out


def payday_card(con, day):
    today = dt.date.today()
    p = payday_on_or_after(con, day)
    step = dt.timedelta(days=int(setting(con, "payday_interval_days")))
    nxt = p + step
    done = {r[0]: r[1] for r in con.execute(
        "SELECT transfer_id,amount FROM transfer_done WHERE payday=?", (p.isoformat(),))}
    lines = []
    for t in con.execute("""SELECT t.id,t.name,t.amount,t.logo,a.name acct,a.color,a.logo acct_logo FROM transfers t
            LEFT JOIN accounts a ON a.id=t.account_id WHERE t.active=1 ORDER BY a.sort,t.sort,t.id"""):
        lines.append({"transfer_id": t["id"], "name": t["name"], "amount": done.get(t["id"], t["amount"]),
                      "account": t["acct"], "color": t["color"], "account_logo": t["acct_logo"],
                      "logo": t["logo"], "done": t["id"] in done})
    for g in goal_slices_on(con, p):
        g["amount"] = done.get(g["transfer_id"], g["amount"])
        g["done"] = g["transfer_id"] in done
        # sit with the other transfers to the same account
        at = max((i + 1 for i, l in enumerate(lines) if l["account"] == g["account"]), default=len(lines))
        lines.insert(at, g)
    bills = bill_occurrences(con, p, nxt)
    # one-off events marked "add to Bills" count once, in the pay period they fall in
    for e in con.execute("SELECT * FROM events WHERE in_bills=1 AND amount IS NOT NULL AND date>=? AND date<?",
                         (p.isoformat(), nxt.isoformat())):
        bills.append({"event_id": e["id"], "name": e["title"], "due": e["date"], "amount": e["amount"],
                      "paid": e["date"] <= today.isoformat() or bool(e["done"]), "auto": e["date"] <= today.isoformat(),
                      "logo": e["logo"] or "📌", "from_savings": False, "category": "one-off",
                      "note": e["note"]})
    bills.sort(key=lambda o: (o["due"], o["name"]))
    bills_total = sum(b["amount"] for b in bills if not b["from_savings"])
    ba = con.execute("SELECT name,color,sort,logo FROM accounts WHERE id=?", (setting(con, "bills_account"),)).fetchone()
    bills_line = {"transfer_id": BILLS_TRANSFER_ID, "name": "Bills",
                  "amount": done.get(BILLS_TRANSFER_ID, bills_total),
                  "account": ba["name"] if ba else None, "color": ba["color"] if ba else None,
                  "account_logo": ba["logo"] if ba else None, "logo": "🧾", "done": BILLS_TRANSFER_ID in done}
    # put the Bills line with the rest of its account's transfers
    idx = max((i + 1 for i, l in enumerate(lines) if ba and l["account"] == ba["name"]), default=len(lines))
    lines.insert(idx, bills_line)
    events = [dict(r) for r in con.execute(
        "SELECT * FROM events WHERE date>=? AND date<? AND NOT (in_bills=1 AND amount IS NOT NULL) ORDER BY date",
        (p.isoformat(), nxt.isoformat()))]
    current = payday_on_or_after(con, today)
    return {"payday": p.isoformat(), "next": nxt.isoformat(), "prev": (p - step).isoformat(),
            "is_current": p == current, "days_until": (p - today).days,
            "lines": lines, "bills": bills, "bills_total": bills_total, "events": events,
            "total": sum(l["amount"] for l in lines)}


def month_view(con, ym):
    y, m = map(int, ym.split("-"))
    start = dt.date(y, m, 1)
    end = dt.date(y + (m == 12), m % 12 + 1, 1)
    n_transfers = con.execute("SELECT COUNT(*) FROM transfers WHERE active=1").fetchone()[0] + 1
    paydays = []
    for p in paydays_between(con, start, end):
        n_done = con.execute("SELECT COUNT(*) FROM transfer_done WHERE payday=?", (p.isoformat(),)).fetchone()[0]
        n_goals = con.execute("SELECT COUNT(*) FROM goal_slices WHERE payday=?", (p.isoformat(),)).fetchone()[0]
        paydays.append({"date": p.isoformat(), "done": n_done, "of": n_transfers + n_goals})
    goals = [dict(r) for r in con.execute(
        "SELECT * FROM goals WHERE due_date>=? AND due_date<? ORDER BY due_date", (start.isoformat(), end.isoformat()))]
    for g in goals:
        g["logo"] = g["logo"] or "🎯"
    return {
        "month": ym, "bills": bill_occurrences(con, start, end), "paydays": paydays, "goals": goals,
        "events": [dict(r) for r in con.execute(
            "SELECT * FROM events WHERE date>=? AND date<? ORDER BY date", (start.isoformat(), end.isoformat()))],
    }


def year_view(con, y):
    months = []
    for m in range(1, 13):
        start = dt.date(y, m, 1)
        end = dt.date(y + (m == 12), m % 12 + 1, 1)
        occ = bill_occurrences(con, start, end)
        saved = con.execute("SELECT COALESCE(SUM(amount),0) FROM transfer_done WHERE payday>=? AND payday<?",
                            (start.isoformat(), end.isoformat())).fetchone()[0]
        one_offs = con.execute("SELECT COALESCE(SUM(amount),0) FROM events WHERE date>=? AND date<? "
                               "AND amount IS NOT NULL", (start.isoformat(), end.isoformat())).fetchone()[0]
        one_offs += con.execute("SELECT COALESCE(SUM(amount),0) FROM goals WHERE due_date>=? AND due_date<?",
                                (start.isoformat(), end.isoformat())).fetchone()[0]
        months.append({"month": m, "bills": sum(o["amount"] for o in occ if not o["from_savings"]), "set_aside": saved, "one_offs": one_offs})
    changes = []
    for b in con.execute("SELECT id,name,logo FROM bills"):
        ps = con.execute("SELECT effective_from,amount FROM bill_prices WHERE bill_id=? ORDER BY effective_from",
                         (b[0],)).fetchall()
        for (_, a0), (e1, a1) in zip(ps, ps[1:]):
            if a1 != a0:
                changes.append({"name": b[1], "logo": b[2], "date": e1, "from": a0, "to": a1,
                                "pct": round((a1 - a0) / a0 * 100) if a0 else None})
    changes.sort(key=lambda c: c["date"], reverse=True)
    monthly = sum(b["amount"] / max(1, b["interval_months"])
                  for b in active_bills(con, dt.date.today()) if not b["from_savings"])
    return {"year": y, "months": months, "price_changes": changes, "monthly_run_rate": round(monthly, 2)}


def active_bills(con, today):
    out = []
    for b in con.execute("SELECT * FROM bills ORDER BY day,name"):
        if b["end_date"] and d(b["end_date"]) <= today:  # cancelled
            continue
        ps = con.execute("SELECT effective_from,amount FROM bill_prices WHERE bill_id=? ORDER BY effective_from",
                         (b["id"],)).fetchall()
        row = {k: b[k] for k in ("id", "name", "day", "interval_months", "start_date", "end_date", "category", "logo")}
        row["from_savings"] = bool(b["from_savings"])
        row["remind"] = bool(b["remind"])
        row["amount"] = price_at([(p[0], p[1]) for p in ps], today)
        row["history"] = [{"from": p[0], "amount": p[1]} for p in ps]
        out.append(row)
    return out


def goals_view(con):
    today = dt.date.today()
    upcoming = payday_on_or_after(con, today).isoformat()
    out = []
    for g in con.execute("SELECT * FROM goals ORDER BY due_date"):
        sl = con.execute("SELECT payday,amount FROM goal_slices WHERE goal_id=? ORDER BY payday", (g["id"],)).fetchall()
        out.append({**dict(g), "logo": g["logo"],
                    "saved": sum(a for p, a in sl if p <= today.isoformat()),
                    "saved_before_upcoming": sum(a for p, a in sl if p < upcoming),
                    "paydays_done": sum(1 for p, _ in sl if p <= today.isoformat()), "paydays": len(sl),
                    "per_payday": sl[-1][1] if sl else 0, "finished": g["due_date"] < today.isoformat()})
    return out


def config_view(con):
    return {
        "reminders": {"payday": setting(con, "notify_payday") == "1", "time": setting(con, "notify_time") or "09:00"},
        "goals": goals_view(con), "goals_account": goal_account(con),
        "settings": {r[0]: r[1] for r in con.execute("SELECT key,value FROM settings")},
        "accounts": [dict(r) for r in con.execute("SELECT id,name,color,sort,logo FROM accounts ORDER BY sort,id")],
        "transfers": [dict(r) for r in con.execute(
            "SELECT id,name,amount,account_id,logo FROM transfers WHERE active=1 ORDER BY sort,id")],
        "bills": active_bills(con, dt.date.today()),
    }


# ---------- mutations ----------

def clean_note(v):
    v = (v or "").strip()
    return v or None


def set_moved(con, payday, transfer_id, amount):
    if amount is None:
        con.execute("DELETE FROM transfer_done WHERE payday=? AND transfer_id=?", (payday, transfer_id))
    else:
        con.execute("INSERT OR REPLACE INTO transfer_done VALUES(?,?,?)", (payday, transfer_id, float(amount)))


def act(con, action, b):
    today = dt.date.today().isoformat()
    if action == "toggle_bill":
        if b["paid"]:
            con.execute("INSERT OR REPLACE INTO bill_paid VALUES(?,?,?)", (b["bill_id"], b["due"], b.get("amount")))
        else:
            con.execute("DELETE FROM bill_paid WHERE bill_id=? AND due=?", (b["bill_id"], b["due"]))
    elif action == "set_moved":
        # one payday line moved with this amount, or not moved (amount null) — also used to undo
        set_moved(con, b["payday"], b["transfer_id"], b.get("amount"))
    elif action == "set_moved_batch":
        for it in b["items"]:
            set_moved(con, b["payday"], it["transfer_id"], it.get("amount"))
    elif action == "set_bill_amount":
        if b.get("amount") is None or float(b["amount"]) == float(b.get("usual", -1)):
            con.execute("DELETE FROM bill_overrides WHERE bill_id=? AND due=?", (b["bill_id"], b["due"]))
        else:
            con.execute("INSERT OR REPLACE INTO bill_overrides VALUES(?,?,?)", (b["bill_id"], b["due"], float(b["amount"])))
    elif action == "save_reminders":
        con.execute("INSERT OR REPLACE INTO settings VALUES('notify_payday',?)", ("1" if b.get("payday") else "0",))
        if re.match(r"^\d{2}:\d{2}$", b.get("time") or ""):
            con.execute("INSERT OR REPLACE INTO settings VALUES('notify_time',?)", (b["time"],))
    elif action == "toggle_transfer":
        if b["done"]:
            con.execute("INSERT OR REPLACE INTO transfer_done VALUES(?,?,?)",
                        (b["payday"], b["transfer_id"], b["amount"]))
        else:
            con.execute("DELETE FROM transfer_done WHERE payday=? AND transfer_id=?",
                        (b["payday"], b["transfer_id"]))
    elif action == "toggle_event":
        con.execute("UPDATE events SET done=? WHERE id=?", (1 if b["done"] else 0, b["id"]))
    elif action == "save_event":
        in_bills = 1 if b.get("in_bills") and b.get("amount") is not None else 0
        vals = (b["date"], b["title"], b.get("amount"), in_bills, clean_logo(b.get("logo")), clean_note(b.get("note")))
        if b.get("id"):
            con.execute("UPDATE events SET date=?,title=?,amount=?,in_bills=?,logo=?,note=? WHERE id=?", (*vals, b["id"]))
        else:
            con.execute("INSERT INTO events(date,title,amount,in_bills,logo,note) VALUES(?,?,?,?,?,?)", vals)
    elif action == "delete_event":
        con.execute("DELETE FROM events WHERE id=?", (b["id"],))
    elif action == "save_bill":
        vals = (b["name"], int(b["day"]), int(b.get("interval_months") or 1), b.get("category") or "subscription",
                clean_logo(b.get("logo")), 1 if b.get("from_savings") else 0, 1 if b.get("remind") else 0)
        when = b.get("effective_from") or today
        if b.get("id"):
            con.execute("UPDATE bills SET name=?,day=?,interval_months=?,category=?,logo=?,from_savings=?,remind=? WHERE id=?", (*vals, b["id"]))
            cur = con.execute("SELECT amount FROM bill_prices WHERE bill_id=? AND effective_from<=? "
                              "ORDER BY effective_from DESC LIMIT 1", (b["id"], when)).fetchone()
            if cur is None or cur[0] != float(b["amount"]):
                con.execute("INSERT OR REPLACE INTO bill_prices VALUES(?,?,?)", (b["id"], when, float(b["amount"])))
        else:
            bid = con.execute("INSERT INTO bills(name,day,interval_months,category,logo,from_savings,remind,start_date) VALUES(?,?,?,?,?,?,?,?)",
                              (*vals, when)).lastrowid
            con.execute("INSERT INTO bill_prices VALUES(?,?,?)", (bid, when, float(b["amount"])))
    elif action == "save_goal":
        vals = (b["name"], float(b["amount"]), b["due_date"], clean_logo(b.get("logo")), clean_note(b.get("note")))
        if b.get("id"):
            con.execute("UPDATE goals SET name=?,amount=?,due_date=?,logo=?,note=? WHERE id=?", (*vals, b["id"]))
            gid = b["id"]
        else:
            gid = con.execute("INSERT INTO goals(name,amount,due_date,logo,note) VALUES(?,?,?,?,?)", vals).lastrowid
        split_goal(con, gid)
    elif action == "delete_goal":
        con.execute("DELETE FROM goal_slices WHERE goal_id=?", (b["id"],))
        con.execute("DELETE FROM goals WHERE id=?", (b["id"],))
    elif action == "cancel_bill":
        con.execute("UPDATE bills SET end_date=? WHERE id=?", (b.get("end_date") or today, b["id"]))
    elif action == "save_transfer":
        if b.get("id"):
            con.execute("UPDATE transfers SET name=?,amount=?,account_id=?,logo=? WHERE id=?",
                        (b["name"], float(b["amount"]), b.get("account_id"), clean_logo(b.get("logo")), b["id"]))
        else:
            con.execute("INSERT INTO transfers(name,amount,account_id,logo,sort) VALUES(?,?,?,?,99)",
                        (b["name"], float(b["amount"]), b.get("account_id"), clean_logo(b.get("logo"))))
    elif action == "remove_transfer":
        con.execute("UPDATE transfers SET active=0 WHERE id=?", (b["id"],))
    elif action == "save_settings":
        for k in ("payday_anchor", "payday_interval_days", "bills_account", "goals_account"):
            if b.get(k):
                con.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(b[k])))
    else:
        raise ValueError(f"unknown action {action}")
    con.commit()


# ---------- backups ----------

def write_backup(con, path):
    """A consistent copy of the database (safe while the app is in use)."""
    path = Path(path)
    path.unlink(missing_ok=True)
    con.execute("VACUUM INTO ?", (str(path),))
    return path


def auto_backup():
    """One copy a day in backups/, keeping the latest 14."""
    BACKUPS.mkdir(exist_ok=True)
    today = BACKUPS / f"Payday {dt.date.today().isoformat()}.db"
    if not today.exists():
        con = db()
        try:
            write_backup(con, today)
        finally:
            con.close()
    daily = sorted(p for p in BACKUPS.glob("Payday 2*.db"))
    for old in daily[:-14]:
        old.unlink()


def is_backup(path):
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        n = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN "
                        "('settings','bills','transfers','accounts')").fetchone()[0]
        con.close()
        return n == 4
    except sqlite3.DatabaseError:
        return False


def restore(data):
    """Replace all data with an uploaded backup; today's data is kept in backups/ first."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        f.write(data)
        upload = Path(f.name)
    try:
        if not is_backup(upload):
            raise ValueError("That file isn't a Payday backup.")
        BACKUPS.mkdir(exist_ok=True)
        con = db()
        try:
            write_backup(con, BACKUPS / f"Before restore {dt.datetime.now():%Y-%m-%d %H%M%S}.db")
        finally:
            con.close()
        shutil.move(str(upload), DB_PATH)
        db().close()  # bring an older backup up to date
    finally:
        upload.unlink(missing_ok=True)


# ---------- reminders: a calendar feed the iPhone subscribes to ----------

def ics_text(s):
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def reminders_ics(con):
    """Paydays and the bills marked "remind me" as all-day events, each with an alert the day before
    at the reminder time. Subscribe once in iPhone Settings → Calendar → Accounts → Add Subscribed Calendar."""
    h, m = map(int, (setting(con, "notify_time") or "09:00").split(":"))
    before = dt.timedelta(hours=24) - dt.timedelta(hours=h, minutes=m)  # from midnight of the day back to h:m the day before
    trigger = f"-PT{before.seconds // 3600}H{before.seconds % 3600 // 60}M"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Payday//Budget//EN", "CALSCALE:GREGORIAN",
           "X-WR-CALNAME:Payday", "REFRESH-INTERVAL;VALUE=DURATION:PT6H", "X-PUBLISHED-TTL:PT6H"]

    def event(uid, day, title, desc, alarm):
        nxt = day + dt.timedelta(days=1)
        out.extend(["BEGIN:VEVENT", f"UID:{uid}@payday", f"DTSTAMP:{stamp}",
                    f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{nxt:%Y%m%d}",
                    f"SUMMARY:{ics_text(title)}", f"DESCRIPTION:{ics_text(desc)}", "TRANSP:TRANSPARENT"])
        if alarm:
            out.extend(["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{ics_text(title)}",
                        f"TRIGGER:{trigger}", "END:VALARM"])
        out.append("END:VEVENT")

    today = dt.date.today()
    notify_payday = setting(con, "notify_payday") == "1"
    p = payday_on_or_after(con, today)
    for _ in range(6):
        c = payday_card(con, p)
        by_acct = {}
        for l in c["lines"]:
            by_acct[l["account"] or "Other"] = by_acct.get(l["account"] or "Other", 0) + l["amount"]
        split = " · ".join(f"{a} {money(v)}" for a, v in by_acct.items())
        event(f"payday-{p}", p, f"💸 Payday · {money(c['total'])} to move", split, notify_payday)
        p = d(c["next"])
    remind = {r[0] for r in con.execute("SELECT id FROM bills WHERE remind=1")}
    for b in bill_occurrences(con, today, today + dt.timedelta(days=62)):
        if b["bill_id"] in remind and not b["paid"]:
            event(f"bill-{b['bill_id']}-{b['due']}", d(b["due"]), f"{b['name']} {money(b['amount'])} due",
                  "From Payday", True)
    out.append("END:VCALENDAR")
    return "\r\n".join(out) + "\r\n"


def money(v):
    return f"${v:,.0f}" if round(v) == v else f"${v:,.2f}"


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def allowed(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0].split("%")[0])
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            return any(ip in n for n in ALLOWED_NETS)
        except ValueError:
            return False

    def send(self, code, body, ctype="application/json", cache="no-store"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.allowed():
            return self.send(403, {"error": "forbidden"})
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        today = dt.date.today()
        try:
            if u.path.startswith("/logos/") and u.path.endswith(".png"):
                try:
                    path = logo_file(u.path[len("/logos/"):-len(".png")])
                except OSError:
                    path = None
                if not path:
                    return self.send(404, {"error": "no logo"})
                return self.send(200, path.read_bytes(), "image/png", "max-age=604800")
            if u.path in ("/payday.ics", "/calendar.ics"):
                con = db()
                try:
                    return self.send(200, reminders_ics(con).encode(), "text/calendar; charset=utf-8")
                finally:
                    con.close()
            if u.path == "/api/backup":
                auto_backup()
                tmp = Path(tempfile.gettempdir()) / "payday-download.db"
                con = db()
                try:
                    data = write_backup(con, tmp).read_bytes()
                finally:
                    con.close()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="Payday backup {today.isoformat()}.db"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if u.path in STATIC_FILES:
                name, ctype = STATIC_FILES[u.path]
                cache = "no-store" if name == "index.html" else "max-age=86400"
                return self.send(200, (STATIC / name).read_bytes(), ctype, cache)
            auto_backup()
            con = db()
            try:
                if u.path == "/api/payday":
                    body = payday_card(con, d(q["date"]) if "date" in q else today)
                elif u.path == "/api/month":
                    body = month_view(con, q.get("ym", today.strftime("%Y-%m")))
                elif u.path == "/api/year":
                    body = year_view(con, int(q.get("y", today.year)))
                elif u.path == "/api/config":
                    body = config_view(con)
                else:
                    return self.send(404, {"error": "not found"})
            finally:
                con.close()
            self.send(200, body)
        except Exception as e:  # noqa: BLE001 — surface errors to the UI
            self.send(500, {"error": str(e)})

    def do_POST(self):
        if not self.allowed():
            return self.send(403, {"error": "forbidden"})
        u = urlparse(self.path)
        if not u.path.startswith("/api/"):
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if u.path == "/api/restore":
                restore(self.rfile.read(n))
                return self.send(200, {"ok": True})
            body = json.loads(self.rfile.read(n) or b"{}")
            con = db()
            try:
                act(con, u.path[len("/api/"):], body)
            finally:
                con.close()
            self.send(200, {"ok": True})
        except Exception as e:  # noqa: BLE001
            self.send(400, {"error": str(e)})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    db().close()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Payday running on http://localhost:{PORT}")
    srv.serve_forever()
