"""Discussed amount, advance, paid on the day and pending, per calendar block (Admin only)."""
import json
import re
from datetime import date

from test_november_features import _block, _booking, _csrf, admin, app, post  # noqa: F401


def _b(app, day, slot):
    from models import GroundBooking
    with app.app_context():
        b = GroundBooking.query.filter_by(booking_date=date.fromisoformat(day), slot=slot).one()
        return b.amount_discussed, b.amount_advance, b.amount_paid, b.amount_pending


def test_block_with_amounts_and_edit_paid(app):
    c = admin(app)
    post(c, "/calendar/block", {"booking_date": "2026-12-12", "slot": "7:00 AM", "booked_by": "Octa Legends (Rohit)",
                                "amount_discussed": "7,000", "amount_advance": "500"}, path="/calendar")
    assert _b(app, "2026-12-12", "7:00 AM") == (7000, 500, 0, 6500)
    bid = _booking(app, "2026-12-12", "7:00 AM")
    post(c, f"/calendar/{bid}/edit", {"booking_date": "2026-12-12", "slot": "7:00 AM", "booked_by": "Octa Legends (Rohit)",
                                      "amount_discussed": "7000", "amount_advance": "500", "amount_paid": "6500"},
         path="/calendar")
    assert _b(app, "2026-12-12", "7:00 AM") == (7000, 500, 6500, 0)


def test_bad_amount_is_refused(app):
    c = admin(app)
    body = post(c, "/calendar/block", {"booking_date": "2026-12-13", "slot": "7:00 AM", "amount_discussed": "abc"},
                path="/calendar").get_data(as_text=True)
    assert "Discussed amount must be a number of rupees." in body
    from models import GroundBooking
    with app.app_context():
        assert GroundBooking.query.count() == 0


def test_payments_cards_on_the_calendar(app):
    c = admin(app)
    post(c, "/calendar/block", {"booking_date": "2026-12-12", "slot": "7:00 AM", "booked_by": "Octa Legends (Rohit)",
                                "amount_discussed": "7000", "amount_advance": "500"}, path="/calendar")
    post(c, "/calendar/block", {"booking_date": "2026-12-12", "slot": "10:45 AM", "booked_by": "Spring Strikers (Arun)",
                                "amount_discussed": "6000", "amount_advance": "1000", "amount_paid": "5000"},
         path="/calendar")
    _block(c, "2026-12-13", "Full Day", by="Walk-in")      # no amount
    body = c.get("/calendar?month=2026-12").get_data(as_text=True)
    card = body[body.index("Booking payments"):body.index("By organizer")]
    assert "₹13,000" in card and "₹1,500" in card and "₹5,000" in card and "₹6,500" in card
    assert ">Pending<" in card and ">Paid<" in card and ">Not set<" in card
    assert "(1 without an amount)" in card
    org = body[body.index("By organizer"):]
    assert org.index("Octa Legends (Rohit)") < org.index("Spring Strikers (Arun)")  # most pending first
    days = json.loads(body.split('id="calDay" type="application/json">')[1].split("</script>")[0])
    octa = next(d for d in days if d["slot"] == "7:00 AM")
    assert octa["discussed"] == "7000.00" and octa["pending"] == "6500.00"


def test_amounts_never_reach_the_website():
    from types import SimpleNamespace as B
    import sitesync
    p = sitesync.payload(B(id=5, booking_date=date(2026, 12, 12), slot="7:00 AM", booked_by="Octa Legends (Rohit)",
                           note="", amount_discussed=7000, amount_advance=500, amount_paid=0))
    assert "7000" not in json.dumps(p) and "500" not in json.dumps(p)


def test_paste_from_the_bookings_sheet_sets_and_updates_amounts(app):
    c = admin(app)
    _block(c, "2026-12-19", "7:00 AM", by="Octa Legends (Rohit)")      # already there, no amount
    sheet = ("Organizer\tDate\tDay\tTime\tRate / game\tAdvance adjusted\tPayable by organizer\tPaid amount\n"
             "Octa Legends (Rohit)\t19-Dec-2026\tSaturday\t7:00 AM\t7,000\t500\t6,500\t\t3,000\tUpcoming\n"
             "A1 Corporate (Abdul Qadir)\t10-Jan-2027\tSunday\tFull day\t20,000\t2,000\t18,000\t\t8,000\tUpcoming\n"
             "Total\t\t\t\t\t19,000\t196,000\n")
    page = c.get("/calendar").get_data(as_text=True)
    d = c.post("/calendar/bulk/preview", data={"csrf_token": _csrf(page), "mode": "paste", "rows": sheet}).get_json()
    assert d["problems"] == [] and d["add"] == 1 and d["update"] == 1
    assert [(r["status"], r["by"], r["discussed"], r["advance"]) for r in d["rows"]] == [
        ("update", "Octa Legends (Rohit)", "₹7,000", "₹500"),
        ("add", "A1 Corporate (Abdul Qadir)", "₹20,000", "₹2,000")]
    body = post(c, "/calendar/bulk", {"mode": "paste", "rows": sheet}, path="/calendar").get_data(as_text=True)
    assert "Blocked 1 slot. Updated the amounts on 1 block." in body
    assert _b(app, "2026-12-19", "7:00 AM") == (7000, 500, 0, 6500)
    assert _b(app, "2027-01-10", "Full Day") == (20000, 2000, 0, 18000)


def test_repeat_with_shared_amounts(app):
    c = admin(app)
    post(c, "/calendar/bulk", {"mode": "repeat", "start": "2027-01-10", "end": "2027-01-31", "weekday": "6",
                               "slot": "Full Day", "booked_by": "A1 Corporate (Abdul Qadir)",
                               "amount_discussed": "20000", "amount_advance": "2000"}, path="/calendar")
    assert _b(app, "2027-01-24", "Full Day") == (20000, 2000, 0, 18000)


def test_backup_keeps_amounts_and_old_backups_start_at_zero(app):
    from backup import build_backup, restore_backup
    c = admin(app)
    post(c, "/calendar/block", {"booking_date": "2026-12-12", "slot": "7:00 AM", "booked_by": "Octa",
                                "amount_discussed": "7000", "amount_advance": "500", "amount_paid": "100"},
         path="/calendar")
    with app.app_context():
        data = json.loads(json.dumps(build_backup()))
        row = data["ground_bookings"][0]
        assert (row["amount_discussed"], row["amount_advance"], row["amount_paid"]) == ("7000.00", "500.00", "100.00")
        restore_backup(data)
    assert _b(app, "2026-12-12", "7:00 AM") == (7000, 500, 100, 6400)
    with app.app_context():
        for r in data["ground_bookings"]:
            for k in ("amount_discussed", "amount_advance", "amount_paid"):
                r.pop(k)
        restore_backup(data)
    assert _b(app, "2026-12-12", "7:00 AM") == (0, 0, 0, 0)


def test_reblock_keeps_the_amounts(app):
    c = admin(app)
    post(c, "/calendar/block", {"booking_date": "2026-12-12", "slot": "7:00 AM", "booked_by": "Octa",
                                "amount_discussed": "7000", "amount_advance": "500"}, path="/calendar")
    bid = _booking(app, "2026-12-12", "7:00 AM")
    body = post(c, f"/calendar/{bid}/delete", {}, path="/calendar").get_data(as_text=True)
    freed = json.loads(body.split('id="calFreed" type="application/json">')[1].split("</script>")[0])
    assert freed[0]["discussed"] == "7000.00" and freed[0]["advance"] == "500.00"
