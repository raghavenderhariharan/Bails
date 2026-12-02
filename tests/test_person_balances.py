"""Money held in personal accounts, from "Paid by X" / "Paid to X" in the Party."""
from test_november_features import admin, app, post  # noqa: F401


def add(c, day, kind, amount, party):
    category = "Ground booking" if kind == "income" else "Electricity"
    post(c, "/transactions/new", {"txn_date": day, "kind": kind, "amount": str(amount),
                                  "category": category, "party": party}, path="/")


def test_paid_tag_parsing():
    from finance import paid_tag
    assert paid_tag("Paid by Raghu") == ("by", "Raghu")
    assert paid_tag("paid to  raghu ") == ("to", "raghu")
    assert paid_tag("ECL - Paid to: Siva K.") == ("to", "Siva K")
    assert paid_tag("Customer") is None and paid_tag("Paid") is None


def test_holding_per_person(app):
    c = admin(app)
    add(c, "2026-10-05", "income", 17000, "Paid to Raghu")     # customer paid into Raghu's account
    add(c, "2026-10-09", "expense", 2450, "Paid by Raghu")     # Raghu paid the bill himself
    add(c, "2026-11-03", "income", 9000, "paid to raghu")      # same person, any case
    add(c, "2026-11-04", "expense", 1500, "Paid by Siva")
    add(c, "2026-11-06", "income", 6500, "Customer")           # not counted
    body = c.get("/transactions?period=month&month=2026-11").get_data(as_text=True)
    card = body[body.index("Money in personal accounts"):body.index("<h2>Ledger</h2>")]
    raghu = card[card.index("<strong>Raghu</strong>"):card.index("<strong>Siva</strong>")]
    # November: received 9,000, paid 0; to date 17,000 + 9,000 − 2,450 = 23,550 held.
    assert "₹9,000" in raghu and "₹23,550" in raghu and "Raghu holds this for the ground" in raghu
    siva = card[card.index("<strong>Siva</strong>"):]
    assert "₹1,500" in siva and "Ground owes Siva" in siva
    assert "1 entry in Nov 2026 has no" in card

    from finance import parse_period, person_balances
    with app.app_context():
        oct_ = person_balances(parse_period({"period": "month", "month": "2026-10"}))
    assert [(r["name"], r["to"], r["by"], r["holding"]) for r in oct_["rows"]] == [("Raghu", 17000, 2450, 14550)]


def test_empty_state(app):
    body = admin(app).get("/transactions?period=all").get_data(as_text=True)
    assert "No entries name a person yet" in body
