"""Net worth history: the change at each entry, growth per year, and what
each account stood at on a past date. None of it changes what is saved."""
import re
from datetime import date
from decimal import Decimal as D

import pytest

import app as webapp
import networth as nw
from app import create_app

TODAY = date(2026, 11, 30)
CSV = """type,date,account,kind,amount,status
account,,Savings,asset,,active
account,,401k,asset,,active
account,,Car loan,debt,,active
value,2025-11-28,Savings,,8000.00,
value,2025-11-28,Car loan,,12000.00,
value,2026-05-30,Savings,,9000.00,
value,2026-05-30,401k,,20000.00,
value,2026-08-29,Savings,,9500.00,
value,2026-08-29,Car loan,,10000.00,
value,2026-11-29,Savings,,9000.00,
value,2026-11-29,401k,,23000.00,
"""


def book():
    parsed, errors = nw.parse_networth_csv(CSV)
    assert errors == []
    return parsed


def test_the_change_at_each_entry():
    snaps = nw.series(book())
    assert [s.net for s in snaps] == [D("-4000.00"), D("17000.00"), D("19500.00"), D("22000.00")]
    assert [(s.date, c) for s, c in nw.changes(snaps)] == [
        (date(2026, 5, 30), D("21000.00")), (date(2026, 8, 29), D("2500.00")), (date(2026, 11, 29), D("2500.00"))]
    assert nw.changes(snaps[:1]) == [] and nw.changes([]) == []


def test_growth_is_a_yearly_rate_over_the_real_days_between_entries():
    snaps = nw.series(book())
    three, six, twelve = (nw.growth(snaps, m) for m in nw.GROWTH_MONTHS)
    # 3 months: from Aug 29 (19,500) to Nov 29 (22,000), 92 days.
    assert (three.since, three.days, three.change) == (date(2026, 8, 29), 92, D("2500.00"))
    assert three.percent == pytest.approx(((22000 / 19500) ** (365 / 92) - 1) * 100, abs=0.05) == 61.4
    # 6 months: wants May 29. The May 30 entry is a day short of that and is still the one used.
    assert (six.wanted, six.since, six.days, six.change) == (date(2026, 5, 29), date(2026, 5, 30), 183, D("5000.00"))
    assert six.percent == pytest.approx(((22000 / 17000) ** (365 / 183) - 1) * 100, abs=0.05)
    # 12 months: net worth was below zero then, so there is a dollar change but no percent.
    assert (twelve.since, twelve.days, twelve.change, twelve.percent) == (date(2025, 11, 28), 366, D("26000.00"), None)


def test_growth_uses_the_entry_closest_to_the_mark():
    S = nw.Snapshot
    snaps = [S(date(2026, 7, 30), D("900"), D("0")), S(date(2026, 8, 31), D("1000"), D("0")),
             S(date(2026, 9, 20), D("1050"), D("0")), S(date(2026, 11, 29), D("1100"), D("0"))]
    assert nw.growth(snaps, 3).since == date(2026, 8, 31)      # 2 days short of Aug 29 beats a month too far back
    assert nw.growth(snaps[2:], 3).since is None               # Sep 20 is 22 days short: too recent to call 3 months
    assert nw.growth(snaps[:1], 3).since is None               # a single entry has nothing to compare with


def test_growth_needs_an_entry_old_enough():
    snaps = nw.series(book())[-2:]                       # Aug 29 and Nov 29 only
    three, six, twelve = (nw.growth(snaps, m) for m in nw.GROWTH_MONTHS)
    assert three.since == date(2026, 8, 29)
    assert (six.since, six.change, six.percent, six.wanted) == (None, None, None, date(2026, 5, 29))
    assert twelve.since is None and twelve.wanted == date(2025, 11, 29)
    assert nw.growth([], 3) is None


def test_a_full_year_of_ten_percent_is_ten_percent_and_losses_are_negative():
    S = nw.Snapshot
    up = [S(date(2025, 11, 29), D("10000"), D("0")), S(date(2026, 11, 29), D("11000"), D("0"))]
    assert nw.growth(up, 12).percent == 10.0 and nw.growth(up, 3).percent == 10.0   # the only earlier entry is old enough for both
    down = [S(date(2026, 8, 29), D("10000"), D("0")), S(date(2026, 11, 29), D("9000"), D("0"))]
    g = nw.growth(down, 3)
    assert g.change == D("-1000.00") and g.percent == -34.2
    flat = [S(date(2026, 8, 29), D("5000"), D("0")), S(date(2026, 11, 29), D("5000"), D("0"))]
    assert nw.growth(flat, 3).percent == 0.0
    gone = [S(date(2026, 8, 29), D("5000"), D("0")), S(date(2026, 11, 29), D("0"), D("0"))]
    assert nw.growth(gone, 3).percent is None and nw.growth(gone, 3).change == D("-5000.00")
    assert [webapp.percent(v) for v in (10.0, -34.2, 0.0, 1234.5)] == ["+10.0%", "−34.2%", "0.0%", "+1,234.5%"]


def test_what_each_account_stood_at_on_a_past_date():
    held = {h.account.name: h for h in nw.holdings(book(), date(2026, 8, 29))}
    assert list(held) == ["401k", "Savings", "Car loan"]                 # assets first, then debts
    assert (held["Savings"].amount, held["Savings"].previous, held["Savings"].change) == (D("9500.00"), D("9000.00"), D("500.00"))
    # The 401k wasn't updated that day: it keeps May's figure and says when it is from.
    assert (held["401k"].amount, held["401k"].recorded, held["401k"].change) == (D("20000.00"), date(2026, 5, 30), D("0.00"))
    assert (held["Car loan"].amount, held["Car loan"].previous) == (D("10000.00"), D("12000.00"))
    first = {h.account.name: h for h in nw.holdings(book(), date(2025, 11, 28))}
    assert list(first) == ["Savings", "Car loan"] and all(h.previous is None for h in first.values())
    # The pieces always add up to the entry's totals.
    b = book()
    for s in nw.series(b):
        held = nw.holdings(b, s.date)
        assert sum(h.amount for h in held if h.account.kind == "asset") == s.assets
        assert sum(h.amount for h in held if h.account.kind == "debt") == s.debts


def test_one_accounts_history_newest_first():
    assert [(v.date, v.amount, c) for v, c in nw.account_history(book(), "savings")] == [
        (date(2026, 11, 29), D("9000.00"), D("-500.00")), (date(2026, 8, 29), D("9500.00"), D("500.00")),
        (date(2026, 5, 30), D("9000.00"), D("1000.00")), (date(2025, 11, 28), D("8000.00"), None)]
    assert nw.account_history(book(), "Nope") == []


def test_the_change_chart_draws_gains_above_the_line_and_losses_below():
    S = nw.Snapshot
    snaps = [S(date(2026, 1, 1) .replace(month=m), D(v), D("0")) for m, v in ((1, "1000"), (2, "1500"), (3, "1200"), (4, "1200"))]
    chart = webapp.build_change_chart(nw.changes(snaps))
    up, down, flat = chart["bars"]
    assert (up["up"], down["up"], flat["up"]) == (True, False, True)
    assert up["y"] + up["h"] == pytest.approx(chart["zero"], abs=0.06) and down["y"] == pytest.approx(chart["zero"], abs=0.06)
    assert flat["h"] == 1.5 and up["title"] == "Feb 1, 2026: +$500.00" and down["title"] == "Mar 1, 2026: −$300.00"
    assert all(0 <= b["x"] and b["x"] + b["w"] <= 1000 and 0 <= b["y"] and b["y"] + b["h"] <= 301 for b in chart["bars"])
    assert webapp.build_change_chart([]) is None
    many = [S(date(2020, 1, 1).replace(year=2020 + i // 12, month=i % 12 + 1), D(1000 + i * 10), D("0")) for i in range(40)]
    chart = webapp.build_change_chart(nw.changes(many))
    assert (chart["shown"], chart["total"], len(chart["bars"])) == (24, 39, 24) and chart["last"] == "Apr 1, 2023"


# ----------------------------------------------------------------- the pages

@pytest.fixture
def client(tmp_path):
    (tmp_path / "ledger.csv").write_text("id,type,date,description,category,amount,frequency,status\n"
                                         "b1,balance,2026-11-16,Start,,1000.00,,active\n", encoding="utf-8")
    (tmp_path / "networth.csv").write_text(CSV, encoding="utf-8")
    c = create_app(data_dir=str(tmp_path), password="", today=lambda: TODAY).test_client()
    c.file = tmp_path / "networth.csv"
    return c


def text(response):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.get_data(as_text=True)))


def test_the_net_worth_page_shows_growth_the_change_chart_and_links_to_each_entry(client):
    before = client.file.read_bytes()
    raw = client.get("/networth").get_data(as_text=True)
    page = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw))
    assert "Growth per year" in page and "3 months +61.4% a year +$2,500.00 since Aug 29, 2026" in page
    assert "6 months +67.2% a year +$5,000.00 since May 30, 2026" in page
    assert "12 months +$26,000.00 Since Nov 28, 2025. No yearly rate while net worth is zero or below." in page
    assert "Change at each entry" in page and raw.count("<rect") == 3 and "Nov 29, 2026: +$2,500.00" in raw
    for day in ("2025-11-28", "2026-05-30", "2026-08-29", "2026-11-29"):
        assert f'href="/networth/dates/{day}"' in raw
    assert client.file.read_bytes() == before                      # looking never rewrites the file


def test_an_entry_page_lists_every_account_as_it_stood(client):
    page = text(client.get("/networth/dates/2026-08-29"))
    assert "Net worth on Aug 29, 2026 $19,500.00 +$2,500.00 since May 30, 2026" in page
    assert "Earlier: May 30" in page and "Later: Nov 29" in page
    assert "Assets $29,500.00 401k No change, carried from May 30, 2026 $20,000.00 Savings +$500.00 $9,500.00" in page
    assert "Debts $10,000.00 Car loan −$2,000.00 $10,000.00" in page
    first = text(client.get("/networth/dates/2025-11-28"))
    assert "Your first snapshot" in first and "Earlier:" not in first and "Savings First balance $8,000.00" in first
    assert client.get("/networth/dates/2026-08-30").status_code == 404     # nothing recorded that day
    assert client.get("/networth/dates/nonsense").status_code == 404


def test_an_account_page_shows_its_balance_history(client):
    page = text(client.get("/networth/accounts/Savings"))
    assert "Balance history Nov 29, 2026 −$500.00 $9,000.00 Aug 29, 2026 +$500.00 $9,500.00" in page and "First balance $8,000.00" in page


def test_with_one_entry_or_none_the_new_sections_stay_out_of_the_way(client):
    client.file.write_text("type,date,account,kind,amount,status\naccount,,Savings,asset,,active\nvalue,2026-11-29,Savings,,9000.00,\n", encoding="utf-8")
    page = text(client.get("/networth"))
    assert "Growth per year" not in page and "Change at each entry" not in page and "Snapshots" in page
    assert client.get("/networth/dates/2026-11-29").status_code == 200
    client.file.unlink()
    assert "Track your net worth" in text(client.get("/networth"))
