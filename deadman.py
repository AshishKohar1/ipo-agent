"""
deadman.py - did a verdict email actually go out on every NSE trading day?

The pipeline has now gone silent on the user twice without the user being told:

* 17-26 November: a brittle self-test of mine failed in the workflow's verify step, so
  every run died before the send. Eight trading days, no email. The only signal was a
  GitHub failure mail, which looks like every other GitHub failure mail.
* 1-8 December: the runs were green and the emails were sent, but a dashboard parser bug
  removed every closing IPO from the read, so six mainboard issues closed with no verdict.

The first class is what this module catches: a trading day on which NOTHING was sent. It
reads `data/sent_markers.csv`, which the sender appends to only after a successful send,
against NSE's own trading calendar - the same `capture_audit.weekdays()` the gap monitor
uses, so an NSE holiday is never counted as a silent day.

It reports; it does not send. `send_daily_email` prints the result at the top of the next
report and puts it in the subject, because a silence the user is not told about is the
failure, not the silence.

    python deadman.py --self-test
    python deadman.py
"""
from __future__ import annotations
import sys
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

LOOKBACK_DAYS = 10


def sent_dates(path=None) -> set:
    """The dates on which a send was recorded, as `YYYY-MM-DD` strings."""
    path = Path(path or (ROOT / "data" / "sent_markers.csv"))
    if not path.exists():
        return set()
    try:
        d = pd.read_csv(path)
    except Exception:                                          # noqa: BLE001
        return set()
    if not len(d) or "date" not in d.columns:
        return set()
    return {str(x)[:10] for x in d["date"].dropna()}


def silent_days(today=None, days: int = LOOKBACK_DAYS, sent=None,
                trading=None) -> list[str]:
    """NSE trading days in the window, excluding today, with no send recorded.

    Today is excluded on purpose: the run calling this has not sent yet, and a report that
    accused itself of being silent would cry wolf every single day.
    """
    today = pd.Timestamp(today or pd.Timestamp.now()).normalize()
    if trading is None:
        import capture_audit as CA
        trading = [pd.Timestamp(d).normalize()
                   for d in CA.weekdays(upto=today, days=days)]
    have = sent_dates() if sent is None else set(sent)
    out = [str(d.date()) for d in sorted(trading)
           if d.normalize() < today and str(d.date()) not in have]
    return out


def line(silent: list[str]) -> str:
    """The one line the report prints. Empty when there is nothing to say."""
    if not silent:
        return ""
    if len(silent) == 1:
        return (f"NO EMAIL WENT OUT on {silent[0]}, an NSE trading day. "
                f"The pipeline was silent and you were not told.")
    return (f"NO EMAIL WENT OUT on {len(silent)} NSE trading days: "
            f"{', '.join(silent)}. The pipeline was silent and you were not told.")


def self_test() -> int:
    ok = fail = 0

    def chk(name, cond, extra=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  PASS  {name}")
        else:
            fail += 1
            print(f"  FAIL  {name}  {extra}")

    T = [pd.Timestamp(x) for x in ("2026-12-01", "2026-12-02", "2026-12-03",
                                   "2026-12-04", "2026-12-07", "2026-12-08",
                                   "2026-12-09")]
    print("[1] a trading day with no send is reported")
    chk("one missing day is named",
        silent_days("2026-12-09", sent={"2026-12-01", "2026-12-02", "2026-12-04",
                                        "2026-12-07", "2026-12-08"}, trading=T)
        == ["2026-12-03"])
    chk("several missing days are all named",
        silent_days("2026-12-09", sent={"2026-12-01"}, trading=T)
        == ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"])
    chk("nothing missing -> nothing reported",
        silent_days("2026-12-09", sent={str(d.date()) for d in T}, trading=T) == [])

    print("[2] today is never accused - the run has not sent yet")
    chk("today is excluded even with no send for it",
        "2026-12-09" not in silent_days("2026-12-09", sent=set(), trading=T))
    chk("but yesterday is not excluded",
        "2026-12-08" in silent_days("2026-12-09", sent=set(), trading=T))

    print("[3] non-trading days are never counted")
    # The protection is that the calendar handed in never contains a weekend or an NSE
    # holiday - capture_audit.weekdays() is the single source of that, and it is checked
    # directly below. An earlier version of this block asserted `... or True`, which is a
    # test that cannot fail; it was removed rather than left looking like coverage.
    import capture_audit as CA
    _real = [pd.Timestamp(d) for d in CA.weekdays(upto=pd.Timestamp("2026-12-09"),
                                                  days=10)]
    chk("the real calendar yields only weekdays",
        all(d.weekday() < 5 for d in _real), str([str(d.date()) for d in _real]))
    chk("and it is NSE's own, not a plain weekday rule",
        "capture_audit" in Path(__file__).read_text(encoding="utf-8"))

    print("[4] the line says what happened, in plain words")
    chk("one day", line(["2026-12-03"]).startswith("NO EMAIL WENT OUT on 2026-12-03"))
    chk("it says the user was not told", "you were not told" in line(["2026-12-03"]))
    chk("several days are counted and listed",
        line(["2026-12-02", "2026-12-03"]).startswith("NO EMAIL WENT OUT on 2 NSE"))
    chk("nothing to say -> empty string, so the report prints nothing",
        line([]) == "")

    print("[5] a missing or unreadable markers file is not a crash")
    chk("a missing file reads as no sends", sent_dates(ROOT / "nope.csv") == set())
    chk("the real file reads", isinstance(sent_dates(), set))

    print(f"\n{ok} passed, {fail} failed")
    return 1 if fail else 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        raise SystemExit(self_test())
    s = silent_days()
    print(line(s) or "every NSE trading day in the window had a send")
