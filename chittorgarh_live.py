"""
chittorgarh_live.py — the live subscription source for Model L (decision H14).

NSE times out on every path for our User-Agent and BSE returns 403 even on its own
robots.txt, so Chittorgarh is the only permitted source publishing subscription *during*
bidding. It is **single-source**: there is nothing to reconcile against, so every reading
carries `single_source_unverified` and every email carries the verify-on-your-broker caveat.

Two pages, both verified working 2026-10-02:

  `/ipo/`                        the dashboard calendar — company, id, an `O`(pen)/`P`(ast)
                                 badge, and the issue window "30 Sep - 05 Oct"
  `/ipo_subscription/x/{id}/`    live category-wise subscription while the IPO is open

**Politeness (B2, H14).** robots.txt is re-read at the start of every run and the run aborts
if it no longer permits access or if a Claude/Anthropic token ever appears in it. Minimum
3.2 s between requests, single-threaded, one non-browser User-Agent. **Every fetch is logged
with its timestamp and exact URL** to `data/live_fetch_log.csv`, so the request history is
auditable against the site's expectations.

**Segment comes from the source, not from a size heuristic.** The mainboard and SME
dashboards are separate pages; an IPO is tagged by which one listed it. Guessing SME from
issue size would silently misclassify, and an SME verdict must never be presented as a
mainboard one (shadow-mode decision).

    python chittorgarh_live.py            # today's market view
    python chittorgarh_live.py --json
"""
from __future__ import annotations
import sys as _sys
if hasattr(_sys.stdout, "reconfigure"):
    _sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import argparse
import io
import json
import re
import sys
import time
from pathlib import Path
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from stage4a_id_walk import robots_ok                     # noqa: E402

# A generic client name. It used to carry the user's own email address as a contact; a
# site asking automated clients for contact details is not a reason to hand over a
# personal address, and it was being sent to Chittorgarh on every request.
UA = {"User-Agent": "ipo-agent/1.0 (personal non-commercial research)"}
MIN_GAP_S = 3.2
FETCH_LOG = ROOT / "data" / "live_fetch_log.csv"
DASHBOARDS = (("mainboard", "https://www.chittorgarh.com/ipo/"),
              ("sme", "https://www.chittorgarh.com/ipo/ipo_dashboard.asp?a=sme"))
SUB_URL = "https://www.chittorgarh.com/ipo_subscription/x/{id}/"

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
# The real markup, RE-VERIFIED against the live page on 2026-10-13 after the parser
# silently went to 0 rows. What it is today:
#
#   <a class=" text-decoration-none" title="HD Fire Protect "
#      href="/ipo/hd-fire-protect-ipo/2628/">HD Fire Protect <!-- --> <!-- --> </a>
#   <span class="float-end ms-2">13 - 15 Oct</span>
#
# What it was on 2026-10-02, and what the old regex REQUIRED:
#
#   ...</a><span><span ... title="Open">O</span></span><span class="float-end">30 Sep - 05 Oct</span>
#
# **The state badge is gone from the page entirely** - no title="Open" anywhere on either
# dashboard. The old pattern made that `<span><span title=...>` block mandatory, so every
# row stopped matching and the dashboards reported "0 dated rows" while still listing every
# IPO. The badge group is now OPTIONAL: if Chittorgarh restores it the label is used again,
# and until then the state is derived from the dates, which `open_ipos` already did as its
# fallback. A required element that can vanish is a parser that can go silent.
# **2026-12-09: the badge is back, and some badges are TWO letters.** Verified on the live
# page: title="Open" O, title="Closing Today" CT, title="Listing Today" LT. This group
# captured a single letter, so a CT or LT row did not match this pattern AT ALL and the
# issue silently left the dashboard read - on exactly the day its badge flips to CT, which
# is its close date and the only day Model L decides anything. Foodlink on 30 November and
# every December close were lost to it. Allowing 1-3 letters, because the next badge the
# site adds should not be able to do this a third time.
ROW = re.compile(
    r'href="/ipo/([a-z0-9\-]+)/(\d{3,6})/"[^>]*>(?P<name>[^<]{2,70}?)\s*'
    r'(?:<!--[^>]*-->\s*)*</a>\s*'
    r'(?:<span>\s*<span[^>]*title="(?P<state_title>[^"]*)"[^>]*>'
    r'\s*(?P<badge>[A-Za-z]{1,3})\s*</span>\s*</span>\s*)?'
    r'<span[^>]*class="[^"]*float-end[^"]*"[^>]*>\s*(?P<win>[^<]+?)\s*</span>',
    re.S)


def state_from_label(label: str) -> str | None:
    """The site's own state label -> our state, or None to defer to the dates.

    Order matters and is the whole point: "Closing Today" starts with "clos", and the
    previous code mapped anything starting with "clos" to `past`. An issue on its final
    day would have been read as finished even once the row matched.
    """
    lbl = (label or "").strip().lower()
    if not lbl:
        return None
    if lbl.startswith("closing"):
        return "open"                      # bidding is open until the cutoff TODAY
    if lbl.startswith("open") or lbl.startswith("active"):
        return "open"
    if lbl.startswith("upcom") or lbl.startswith("forthcom"):
        return "upcoming"
    if lbl.startswith("listing") or lbl.startswith("listed"):
        return "past"                      # bidding is over; it is a listing event
    if lbl.startswith("past") or lbl.startswith("clos"):
        return "past"
    return None


def closes_today_from_label(label: str) -> bool:
    """True only for the site's own "Closing Today" label."""
    return (label or "").strip().lower().startswith("closing")


class Blocked(RuntimeError):
    pass


def _log_fetch(url: str, status, nbytes, note: str = "") -> None:
    row = pd.DataFrame([{"fetched_at_ist": str(pd.Timestamp.now()), "url": url,
                         "http_status": status, "bytes": nbytes, "note": note}])
    FETCH_LOG.parent.mkdir(parents=True, exist_ok=True)
    row.to_csv(FETCH_LOG, mode="a", header=not FETCH_LOG.exists(), index=False,
               encoding="utf-8")


class Live:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update(UA)
        self._last = 0.0
        ok, why = robots_ok(self.s)
        _log_fetch("https://www.chittorgarh.com/robots.txt", 200 if ok else "refused", 0, why)
        if not ok:
            raise Blocked(f"Chittorgarh robots.txt no longer permits this access: {why}")
        self.robots_note = why

    def get(self, url: str) -> str:
        gap = MIN_GAP_S - (time.time() - self._last)
        if gap > 0:
            time.sleep(gap)
        self._last = time.time()
        r = self.s.get(url, timeout=40)
        _log_fetch(url, r.status_code, len(r.content))
        if r.status_code != 200:
            raise Blocked(f"{url} returned HTTP {r.status_code}")
        return r.text

    # ------------------------------------------------------------------ calendar
    def open_ipos(self, today: pd.Timestamp) -> tuple[list[dict], list[str]]:
        """Every IPO the dashboards mark open, plus the ones not yet opened."""
        out, diag = [], []
        for segment, url in DASHBOARDS:
            try:
                html = self.get(url)
            except Blocked as e:
                diag.append(f"{segment} dashboard unavailable: {e}")
                continue
            n = 0
            for m in ROW.finditer(html):
                name = re.sub(r"\s+", " ", m.group("name")).replace("&amp;", "&").strip()
                win = re.sub(r"\s+", " ", m.group("win"))
                o, c = self._window(win, today)
                if o is None:
                    continue
                n += 1
                out.append({"ipo": name, "ipo_id": int(m.group(2)), "slug": m.group(1),
                            "segment": segment, "badge": m.group("badge") or "",
                            "state_title": (m.group("state_title") or "").strip(),
                            "window": win, "opens": o, "closes": c,
                            "dashboard": url})
            diag.append(f"{segment} dashboard: {n} dated rows")
        # de-duplicate: an IPO can appear on both dashboards; mainboard wins
        seen, uniq = set(), []
        for r in sorted(out, key=lambda r: r["segment"] != "mainboard"):
            k = re.sub(r"[^a-z0-9]", "", r["ipo"].lower())
            if k in seen:
                continue
            seen.add(k)
            uniq.append(r)
        for r in uniq:
            # The site's own label wins over my date arithmetic: it knows about an
            # extended window or an early close, and the dates on the dashboard carry no
            # year. The dates are the fallback when no label is present.
            lbl = r.get("state_title") or ""
            r["state"] = state_from_label(lbl) or (
                "open" if r["opens"] <= today <= r["closes"] else
                "upcoming" if r["opens"] > today else "past")
            # The site saying "Closing Today" outranks the window arithmetic, which has no
            # year on the dashboard and cannot see an extended or shortened window.
            r["closes_today"] = bool(closes_today_from_label(lbl)
                                     or r["closes"].date() == today.date())
            r["day_of"] = (today - r["opens"]).days + 1
            r["days_total"] = (r["closes"] - r["opens"]).days + 1
        return uniq, diag

    @staticmethod
    def _window(win: str, today: pd.Timestamp):
        """'30 Sep - 05 Oct' or '13 - 15 Oct' -> (open, close).

        **The same-month form has only ONE month token.** The old parser pulled
        `(day, mon)` pairs with a single findall, so "13 - 15 Oct" yielded exactly one pair
        and the window collapsed to open == close == 15 Oct. Every cross-month window parsed
        correctly, which is why it survived: "30 Sep - 05 Oct" has a month on both sides.
        HD Fire Protect's window is "13 - 15 Oct", so day 1 of the first live test would
        have been read as "not open yet".

        The open side therefore INHERITS the month and year from the close side when it
        carries no month of its own. No calendar arithmetic can recover a month that was
        never printed; it has to be taken from the other end of the range.

        The year is never printed either. It is chosen as the one that puts the date nearest
        to today, so a December window read in January resolves to last year rather than
        eleven months into the future.
        """
        parts = re.split(r"\s*(?:-|to|–|—)\s*", win.strip(), maxsplit=1)
        toks = [re.search(r"(\d{1,2})\s*([A-Za-z]{3,})?", pt) for pt in parts]
        toks = [t for t in toks if t]
        if not toks:
            return None, None

        def mk(d, mon):
            mo = MONTHS.get(mon[:3].lower()) if mon else None
            if not mo:
                return None
            best = None
            for y in (today.year - 1, today.year, today.year + 1):
                try:
                    cand = pd.Timestamp(year=y, month=mo, day=int(d))
                except ValueError:
                    continue
                if best is None or abs((cand - today).days) < abs((best - today).days):
                    best = cand
            return best

        last = toks[-1]
        c = mk(last.group(1), last.group(2))
        if c is None:
            return None, None
        if len(toks) == 1:
            return c, c
        first = toks[0]
        o = mk(first.group(1), first.group(2))
        if o is None:
            # No month on the open side: it is in the close side's month, unless that puts
            # the open AFTER the close, in which case the range straddles a month end and
            # the open belongs to the previous month.
            try:
                o = pd.Timestamp(year=c.year, month=c.month, day=int(first.group(1)))
            except ValueError:
                return None, None
            if o > c:
                o = (c.replace(day=1) - pd.Timedelta(days=1)).replace(day=int(first.group(1)))
        if c < o:                      # window crosses a year boundary
            c = c + pd.DateOffset(years=1)
        return o, c

    # ------------------------------------------------------------------ subscription
    def subscription(self, ipo_id: int) -> dict:
        """Current category-wise subscription. Returns {} with a reason on failure."""
        url = SUB_URL.format(id=ipo_id)
        try:
            html = self.get(url)
        except Blocked as e:
            return {"ok": False, "why": str(e), "url": url}
        try:
            tabs = pd.read_html(io.StringIO(html))
        except Exception as e:
            return {"ok": False, "why": f"no table: {type(e).__name__}", "url": url}
        got = {"ok": False, "url": url, "source": "chittorgarh",
               "reconciled": "single_source_unverified"}
        for t in tabs:
            hdr = " ".join(str(c) for c in t.columns).lower()
            if "subscription" not in hdr or t.shape[1] < 2:
                continue
            for a, b in zip(t.iloc[:, 0].astype(str), t.iloc[:, 1].astype(str)):
                lab = a.lower()
                v = re.search(r"([\d.]+)\s*x", b, re.I) or re.search(r"^([\d.]+)$", b.strip())
                if not v:
                    continue
                try:
                    x = float(v.group(1))
                except ValueError:
                    continue
                if "qualified" in lab or lab.startswith("qib"):
                    got["qib_x"] = x
                elif "non institutional" in lab or "nii" in lab or "hni" in lab:
                    got["hni_x"] = x
                elif "retail" in lab:
                    got["rii_x"] = x
                elif "employee" in lab:
                    got["emp_x"] = x
                elif lab.startswith("total"):
                    got["total_x"] = x
            if "total_x" in got:
                got["ok"] = True
                break
        if not got["ok"]:
            got["why"] = ("the subscription table has no Total row yet — normal before "
                          "bidding opens or very early on day 1")
        return got


def market_view(today: pd.Timestamp | None = None) -> dict:
    today = (today or pd.Timestamp.now()).normalize()
    lv = Live()
    ipos, diag = lv.open_ipos(today)
    diag.insert(0, f"robots.txt: {lv.robots_note}")
    closing = [r for r in ipos if r["state"] == "open" and r["closes_today"]]
    open_not = [r for r in ipos if r["state"] == "open" and not r["closes_today"]]
    upcoming = [r for r in ipos if r["state"] == "upcoming"]
    for r in closing + open_not:
        r["sub"] = lv.subscription(r["ipo_id"])
        if not r["sub"].get("ok"):
            diag.append(f"{r['ipo']}: {r['sub'].get('why')}")
    return {"as_of": str(pd.Timestamp.now()), "today": str(today.date()),
            "closing_today": closing, "open_not_closing": open_not,
            "upcoming": upcoming, "diagnostics": diag,
            "n_open": len(closing) + len(open_not)}


def self_test() -> int:
    """Offline checks on the dashboard parser. This module had NONE until 2026-12-09,
    which is why a two-letter badge could silently remove every closing issue from the
    live read for nine days. It is on the live import path; it gets a self-test."""
    ok = fail = 0

    def chk(name, cond, extra=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  PASS  {name}")
        else:
            fail += 1
            print(f"  FAIL  {name}  {extra}")

    print("[badge] a TWO-letter badge must still match the row")
    # Captured verbatim from the live page on 2026-12-09. The site's badges are
    # title="Open" O, title="Closing Today" CT, title="Listing Today" LT.
    ct = ('<a class=" text-decoration-none" title="Gujarat Victory Forging " '
          'href="/ipo/gujarat-victory-forging-ipo/2975/">Gujarat Victory Forging '
          '<!-- --> <!-- --> </a><span><span data-component="keyword-popup" '
          'data-record-id="1385" class="badge rounded-pill bg-danger ms-0" '
          'title="Closing Today">CT</span></span>'
          '<span class="float-end ms-2">07 - 09 Dec</span>')
    m = ROW.search(ct)
    chk("a Closing Today row matches at all", m is not None,
        "it does not match, so the issue vanishes on its close date")
    if m:
        chk("the name is read", m.group("name").strip() == "Gujarat Victory Forging")
        chk("the two-letter badge is captured", m.group("badge") == "CT",
            repr(m.group("badge")))
        chk("the title is captured", m.group("state_title") == "Closing Today")
        chk("the window is captured", m.group("win").strip() == "07 - 09 Dec")
    chk("a Listing Today row matches too",
        ROW.search(ct.replace('title="Closing Today">CT',
                              'title="Listing Today">LT')) is not None)
    chk("the one-letter Open badge still matches",
        ROW.search(ct.replace('title="Closing Today">CT',
                              'title="Open">O')) is not None)
    chk("a row with NO badge still matches",
        ROW.search('<a class="x" title="Zed " href="/ipo/zed-ipo/1234/">Zed </a>'
                   '<span class="float-end ms-2">07 - 09 Dec</span>') is not None)

    print("[label] 'Closing Today' is OPEN and closing today, never past")
    chk("closing today -> open", state_from_label("Closing Today") == "open")
    chk("and it is flagged as closing today", closes_today_from_label("Closing Today"))
    chk("'Closed' -> past", state_from_label("Closed") == "past")
    chk("'Past Issue' -> past", state_from_label("Past Issue") == "past")
    chk("'Open' -> open", state_from_label("Open") == "open")
    chk("'Listing Today' -> past, bidding is over",
        state_from_label("Listing Today") == "past")
    chk("'Listing Today' is NOT flagged as closing today",
        not closes_today_from_label("Listing Today"))
    chk("'Upcoming' -> upcoming", state_from_label("Upcoming") == "upcoming")
    chk("an empty label defers to the dates", state_from_label("") is None)
    chk("'Closing Today' is not swallowed by the 'clos' rule",
        state_from_label("Closing Today") != "past")

    print("[window] the dashboard's two window forms")
    o, c = Live._window("07 - 09 Dec", pd.Timestamp("2026-12-09"))
    chk("same-month form parses", (o.day, c.day, c.month) == (7, 9, 12), f"{o} {c}")
    o2, c2 = Live._window("30 Nov - 02 Dec", pd.Timestamp("2026-12-01"))
    chk("cross-month form parses", (o2.month, c2.month) == (11, 12), f"{o2} {c2}")

    print(f"\n{ok} passed, {fail} failed")
    return 1 if fail else 0


if __name__ == "__main__":
    import os
    os.chdir(ROOT)
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        raise SystemExit(self_test())
    mv = market_view()
    if a.json:
        print(json.dumps(mv, indent=2, default=str))
    else:
        print(f"as of {mv['as_of']} — {mv['n_open']} open, "
              f"{len(mv['closing_today'])} closing today")
        for k in ("closing_today", "open_not_closing", "upcoming"):
            for r in mv[k]:
                s = r.get("sub", {})
                tot = f"{s.get('total_x')}x" if s.get("ok") else "(no subscription)"
                print(f"  [{k:17s}] {r['ipo'][:32]:34s} {r['segment']:9s} "
                      f"{r['window']:16s} day {r.get('day_of')}/{r.get('days_total')} {tot}")
        for d in mv["diagnostics"]:
            print(f"    - {d}")
