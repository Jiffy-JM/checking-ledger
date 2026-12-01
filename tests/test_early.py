"""Early payments toward a credit card: money sent ahead of a due date comes
off the card payment it counts toward."""
import json
import pathlib
import re
import shutil
import subprocess
from datetime import date
from decimal import Decimal as D

import pytest

import ledger_core as core
import networth as nw
from app import create_app
from test_preview import differences, python_side

ROOT = pathlib.Path(__file__).resolve().parent.parent
TODAY = date(2026, 11, 30)
HEAD = "id,type,date,description,category,amount,frequency,status,card,close_day,due_day,estimate\n"
# Visa closes the 25th and is due the 22nd. November's statement is entered.
BASE = HEAD + """b1,balance,2026-11-16,Starting balance,,5000.00,,active,,,,
visa,card,,Visa,,0,,active,,25,22,average
s1,onetime,2026-11-22,Visa payment,creditcard,-500.00,,active,visa,,,
"""


def rows(extra=""):
    parsed, errors = core.parse_ledger_csv(BASE + extra)
    assert errors == []
    return parsed


def visa(parsed):
    return next(c for c in core.cards(parsed) if c.id == "visa")


def forecast(parsed, end=date(2027, 3, 1)):
    return {r.date: r for r in core.forecast_rows(parsed, date(2026, 11, 16), end)}


def early(day, amount, rid="e1"):
    return f"{rid},onetime,{day},Visa early payment,creditcard,-{amount},,active,visa,,,early\n"


def test_an_early_payment_comes_off_the_next_estimate_only():
    parsed = rows(early("2026-11-30", "200.00"))
    est = forecast(parsed)
    assert est[date(2026, 12, 22)].amount == D("-300.00") and est[date(2026, 12, 22)].early == D("200.00")
    assert est[date(2027, 1, 22)].amount == D("-500.00") and est[date(2027, 1, 22)].early == 0
    # The estimate itself is unchanged: an early payment is not a statement.
    assert core.card_estimate(parsed, visa(parsed)).amount == D("500.00")
    assert core.card_statements(parsed, visa(parsed))[0].id == "s1" and len(core.card_statements(parsed, visa(parsed))) == 1


def test_total_money_out_is_the_same_only_sooner():
    plain, paid = rows(), rows(early("2026-11-30", "200.00"))
    def balance(parsed, day):
        planned = parsed + core.forecast_rows(parsed, date(2026, 11, 16), date(2027, 3, 1))
        return core.end_of_day(planned, day)
    assert balance(paid, date(2026, 12, 1)) == balance(plain, date(2026, 12, 1)) - D("200.00")
    assert balance(paid, date(2026, 12, 22)) == balance(plain, date(2026, 12, 22))
    assert balance(paid, date(2027, 2, 22)) == balance(plain, date(2027, 2, 22))


def test_the_window_for_an_estimate_runs_from_the_last_due_date_through_this_one():
    for day, due in (("2026-11-23", date(2026, 12, 22)), ("2026-12-22", date(2026, 12, 22)),
                     ("2026-12-23", date(2027, 1, 22))):
        est = forecast(rows(early(day, "100.00")))
        assert est[due].amount == D("-400.00"), day
        assert all(r.amount == D("-500.00") for r in est.values() if r.date != due)


def test_paying_more_than_is_due_stops_at_zero():
    est = forecast(rows(early("2026-11-30", "900.00")))
    assert est[date(2026, 12, 22)].amount == 0 and est[date(2026, 12, 22)].early == D("500.00")
    assert est[date(2027, 1, 22)].amount == D("-500.00")           # nothing is carried over


def test_several_early_payments_add_up_and_a_paused_one_does_not_count():
    two = early("2026-11-30", "200.00") + early("2026-12-10", "50.00", "e2")
    assert forecast(rows(two))[date(2026, 12, 22)].amount == D("-250.00")
    paused = two.replace("e2,onetime,2026-12-10,Visa early payment,creditcard,-50.00,,active", "e2,onetime,2026-12-10,Visa early payment,creditcard,-50.00,,paused")
    assert forecast(rows(paused))[date(2026, 12, 22)].amount == D("-300.00")


def test_an_entered_statement_drops_only_by_payments_made_after_it_closed():
    """December's statement (closed Nov 25, due Dec 22) is entered at 600.
    A payment before the close is already inside that 600; one after isn't."""
    december = "s2,onetime,2026-12-22,Visa payment,creditcard,-600.00,,active,visa,,,\n"
    before = rows(december + early("2026-11-24", "100.00"))
    after = rows(december + early("2026-11-30", "100.00"))
    assert core.statement_reductions(before) == {}
    assert core.statement_reductions(after) == {"s2": D("100.00")}
    events = {e.row_id: e for e in core.events_in(after, date(2026, 11, 16), date(2026, 12, 31))}
    assert events["s2"].amount == D("-500.00") and events["s2"].early == D("100.00") and events["e1"].amount == D("-100.00")
    assert core.end_of_day(after, date(2026, 12, 22)) == D("5000.00") - 500 - 600      # 500 Nov + 100 early + 500 left
    nxt = core.next_payment(after, visa(after), TODAY)
    assert (nxt.due, nxt.early, nxt.amount) == (date(2026, 12, 22), D("100.00"), D("500.00"))
    assert core.next_payment(before, visa(before), TODAY).amount == D("600.00")


def test_the_average_counts_what_the_month_came_to_not_what_was_left():
    """Paid 100 before December's statement closed, so the bank printed 600
    for a month that came to 700. Estimates use (500 + 700) / 2."""
    december = "s2,onetime,2026-12-22,Visa payment,creditcard,-600.00,,active,visa,,,\n"
    parsed = rows(december + early("2026-11-24", "100.00"))
    est = core.card_estimate(parsed, visa(parsed))
    assert (est.amount, est.count) == (D("600.00"), 2)
    assert core.card_estimate(rows(december), visa(rows(december))).amount == D("550.00")
    # A payment after the close changes what is left to pay, not the average.
    late = rows(december + early("2026-11-30", "100.00"))
    assert core.card_estimate(late, visa(late)).amount == D("550.00")


def test_a_balance_update_saves_the_reduced_estimate_once():
    parsed = rows(early("2026-11-30", "200.00"))
    after, _ = core.take_snapshot(parsed, date(2026, 12, 28), date(2026, 12, 28))
    saved = [r for r in after if r.estimate == core.ASSUMED]
    assert [(r.date, r.amount) for r in saved] == [(date(2026, 12, 22), D("-300.00"))]
    assert core.statement_reductions(after) == {}                  # not taken off a second time
    assert core.anchor(after).amount == D("5000.00") - 500 - 200 - 300
    text = core.to_csv_text(after)
    again, errors = core.parse_ledger_csv(text)
    assert errors == [] and core.to_csv_text(again) == text and ",early" in text


def test_the_early_mark_needs_a_card_and_money_out():
    loose, errors = core.parse_ledger_csv(BASE + "x1,onetime,2026-11-30,Loose,creditcard,-50.00,,active,,,,early\n"
                                                 "x2,onetime,2026-11-30,Refund,creditcard,50.00,,active,visa,,,early\n")
    assert errors == [] and [r.estimate for r in loose if r.id in ("x1", "x2")] == ["", ""]


def test_a_fixed_amount_card_and_a_card_with_no_estimate():
    fixed = BASE.replace("visa,card,,Visa,,0,,active,,25,22,average", "visa,card,,Visa,,800.00,,active,,25,22,fixed")
    parsed, _ = core.parse_ledger_csv(fixed + early("2026-11-30", "300.00"))
    assert forecast(parsed)[date(2026, 12, 22)].amount == D("-500.00")
    bare, _ = core.parse_ledger_csv(HEAD + "b1,balance,2026-11-16,Start,,5000.00,,active,,,,\n"
                                    "visa,card,,Visa,,0,,active,,25,22,average\n" + early("2026-11-30", "300.00"))
    nxt = core.next_payment(bare, visa(bare), TODAY)
    assert nxt.amount is None and nxt.early == D("300.00") and core.forecast_rows(bare, date(2026, 11, 16), date(2027, 3, 1)) == []
    assert core.end_of_day(bare, date(2026, 12, 31)) == D("4700.00")


# ----------------------------------------------------------------- the pages

@pytest.fixture
def client(tmp_path):
    (tmp_path / "ledger.csv").write_text(BASE, encoding="utf-8")
    c = create_app(data_dir=str(tmp_path), password="", today=lambda: TODAY).test_client()
    c.token = re.search(r'name="_csrf" value="([^"]+)"', c.get("/cards/visa").get_data(as_text=True)).group(1)
    c.ledger = core.Ledger(str(tmp_path / "ledger.csv"))
    return c


def text(response):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.get_data(as_text=True)))


def test_recording_an_early_payment_on_the_card_page(client):
    assert "Next payment, due Dec 22, 2026: $500.00 (estimate)" in text(client.get("/cards/visa"))
    r = client.post("/cards/visa/early", data={"_csrf": client.token, "date": "2026-11-30", "amount": "200"}, follow_redirects=True)
    page = text(r)
    assert "It comes off the Visa payment due Dec 22, 2026. $300.00 is left for that date." in page
    assert "Next payment, due Dec 22, 2026: $300.00 (estimate of $500.00, less $200.00 paid early)" in page
    assert "Paid Nov 30, 2026" in page and "Counts toward the payment due Dec 22, 2026" in page
    saved = [r for r in client.ledger.load() if r.estimate == core.EARLY]
    assert [(r.date, r.amount, r.card, r.description, r.category) for r in saved] == \
        [(date(2026, 11, 30), D("-200.00"), "visa", "Visa early payment", "creditcard")]
    overview = text(client.get("/?h=3m"))
    assert "Visa early payment" in overview and "after $200.00 paid early" in overview
    assert "Dec 22, estimate, $200.00 paid early" in text(client.get("/transactions"))


def test_bad_early_payments_are_refused_and_nothing_is_saved(client):
    for data in ({"date": "2026-11-30", "amount": ""}, {"date": "2026-11-30", "amount": "-5"},
                 {"date": "2026-11-30", "amount": "0"}, {"date": "nope", "amount": "50"}, {"date": "", "amount": "50"}):
        page = text(client.post("/cards/visa/early", data={"_csrf": client.token, **data}))
        assert "Enter the amount you paid" in page or "Pick the date" in page
    assert not [r for r in client.ledger.load() if r.estimate == core.EARLY]
    assert client.post("/cards/nope/early", data={"_csrf": client.token, "date": "2026-11-30", "amount": "5"}).status_code == 404
    assert client.post("/cards/visa/early", data={"date": "2026-11-30", "amount": "5"}).status_code == 400


def test_editing_keeps_it_an_early_payment_and_deleting_undoes_it(client):
    client.post("/cards/visa/early", data={"_csrf": client.token, "date": "2026-11-30", "amount": "200"})
    row = next(r for r in client.ledger.load() if r.estimate == core.EARLY)
    assert "An early payment toward Visa" in text(client.get(f"/transactions/{row.id}"))
    client.post(f"/transactions/{row.id}", data={"_csrf": client.token, "description": row.description, "direction": "out",
                                                 "amount": "250", "category": "creditcard", "date": "2026-12-01"})
    edited = next(r for r in client.ledger.load() if r.id == row.id)
    assert (edited.estimate, edited.amount, edited.card) == (core.EARLY, D("-250.00"), "visa")
    assert "$250.00 is left" not in text(client.get("/cards/visa")) and "Next payment, due Dec 22, 2026: $250.00" in text(client.get("/cards/visa"))
    client.post(f"/transactions/{row.id}/delete", data={"_csrf": client.token})
    assert "Next payment, due Dec 22, 2026: $500.00 (estimate)" in text(client.get("/cards/visa"))


def test_deleting_the_card_leaves_plain_one_time_rows(client):
    client.post("/cards/visa/early", data={"_csrf": client.token, "date": "2026-11-30", "amount": "200"})
    client.post("/cards/visa/delete", data={"_csrf": client.token})
    left = [r for r in client.ledger.load() if r.type == "onetime"]
    assert len(left) == 2 and all(r.card == "" and r.estimate == "" for r in left)


def test_a_ledger_saved_before_this_feature_is_unchanged():
    parsed = rows()
    assert core.to_csv_text(parsed) == core.to_csv_text(core.parse_ledger_csv(core.to_csv_text(parsed))[0])
    assert core.statement_reductions(parsed) == {} and all(r.early == 0 for r in forecast(parsed).values())


# ------------------------------------------------------------- the preview

@pytest.mark.skipif(shutil.which("node") is None, reason="Node isn't installed")
@pytest.mark.parametrize("day", ["2026-11-30", "2026-12-23", "2027-01-05", "2027-02-27"])
def test_the_preview_agrees_on_early_payments(day, tmp_path):
    source = tmp_path / "source.csv"
    source.write_text(BASE.replace("visa,card,,Visa,,0,,active,,25,22,average\n",
                                   "visa,card,,Visa,,0,,active,,25,22,average\nstore,card,,Store,,180.00,,active,,31,28,fixed\n")
                      + "s2,onetime,2026-12-22,Visa payment,creditcard,-612.34,,active,visa,,,\n"
                      + "p1,recurring,2026-11-20,Paycheck,income,1500.00,biweekly,active,,,,\n"
                      + early("2026-11-24", "100.00") + early("2026-11-30", "75.50", "e2")
                      + early("2027-01-10", "999.00", "e3") + early("2027-02-01", "120.00", "e4")
                      + "e5,onetime,2026-12-15,Store early payment,creditcard,-60.00,,active,store,,,early\n"
                      + "e6,onetime,2027-01-31,Store early payment,creditcard,-500.00,,active,store,,,early\n", encoding="utf-8")
    subprocess.run(["node", str(ROOT / "tests" / "preview_dump.js"), day, str(tmp_path), str(source)], check=True, timeout=60)
    parsed, errors = core.parse_ledger_csv((tmp_path / "ledger.csv").read_text(encoding="utf-8"))
    book, errors2 = nw.parse_networth_csv((tmp_path / "networth.csv").read_text(encoding="utf-8"))
    assert errors == [] and errors2 == []
    js = json.loads((tmp_path / "js.json").read_text(encoding="utf-8"))
    side = python_side(date.fromisoformat(day), parsed, book)
    assert differences(js, side) == []
    assert side["paid_off"] == {"s2": "75.50"} and any(row[-2] != "0.00" for row in side["cards"])
