"""Income tab: By organizer, tied to the calendar's discussed amounts."""
from test_november_features import _block, admin, app, post  # noqa: F401


def income(c, day, amount, organizer="", party="", description=""):
    post(c, "/transactions/new", {"txn_date": day, "kind": "income", "amount": str(amount), "category": "Tournament",
                                  "organizer": organizer, "party": party, "description": description}, path="/")


def block(c, day, slot, by, discussed, advance="0"):
    post(c, "/calendar/block", {"booking_date": day, "slot": slot, "booked_by": by,
                                "amount_discussed": discussed, "amount_advance": advance}, path="/calendar")


def test_by_organizer_card(app):
    c = admin(app)
    octa = "Octa Legends (Rohit)"
    for day in ("2026-11-14", "2026-11-21", "2026-12-05"):
        block(c, day, "7:00 AM", octa, "7000", "500")
    block(c, "2027-01-10", "Full Day", "A1 Corporate (Abdul Qadir)", "20000", "2000")
    income(c, "2026-11-01", 6000, organizer=octa, party="Paid to Raghu")   # the advance
    income(c, "2026-11-14", 6500, organizer=octa)
    income(c, "2026-11-21", 6500, description="Octa Legends game")       # old entry: matched by name
    income(c, "2026-11-25", 10000, organizer="A1 Corporate (Abdul Qadir)")
    income(c, "2026-11-26", 3000, party="Walk-in")                        # not linked
    body = c.get("/income?period=month&month=2026-11").get_data(as_text=True)
    card = body[body.index("By organizer"):body.index("Credit entries")]
    octa_row = card[card.index("Octa Legends (Rohit)"):card.index("A1 Corporate")]
    # Nov income 19,000 (3 entries); 2 of 3 games in Nov; contract 21,000; balance 21,000 - 19,000.
    assert "₹19,000" in octa_row and "3 entries" in octa_row and "of 3" in octa_row
    assert "₹21,000" in octa_row and "₹1,500" in octa_row and "₹2,000" in octa_row
    a1 = card[card.index("A1 Corporate"):]
    assert "₹20,000" in a1 and "₹10,000" in a1
    assert "₹3,000 from 1 income entry in Nov 2026 is not linked" in card


def test_expense_never_gets_an_organizer(app):
    from models import Transaction
    c = admin(app)
    post(c, "/transactions/new", {"txn_date": "2026-11-02", "kind": "expense", "amount": "100",
                                  "category": "Electricity", "organizer": "Octa"}, path="/")
    with app.app_context():
        assert Transaction.query.one().organizer == ""


def test_organizer_box_suggests_calendar_names(app):
    c = admin(app)
    _block(c, "2026-12-12", "7:00 AM", by="Spring Strikers (Arun)")
    body = c.get("/income").get_data(as_text=True)
    assert 'id="e-organizer"' in body and '<option value="Spring Strikers (Arun)">' in body


def test_expenses_tab_has_no_organizer_card(app):
    assert "<h2>By organizer" not in admin(app).get("/expenses").get_data(as_text=True)


def test_income_shows_organizer_not_category_expenses_keep_category(app):
    c = admin(app)
    assert "<h2>By category</h2>" not in c.get("/income").get_data(as_text=True)
    assert "<h2>By category</h2>" in c.get("/expenses").get_data(as_text=True)
