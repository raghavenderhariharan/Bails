"""Income and Expenses tabs show By category; there is no organizer box or card."""
from test_november_features import admin, app, post  # noqa: F401


def test_by_category_and_no_organizer(app):
    c = admin(app)
    for tab in ("/income", "/expenses"):
        body = c.get(tab).get_data(as_text=True)
        assert "<h2>By category</h2>" in body
        assert "<h2>By organizer" not in body and 'id="e-organizer"' not in body


def test_editing_an_entry_keeps_a_stored_organizer(app):
    """The column stays in the database; saving an entry leaves its value alone."""
    from models import Transaction, db
    c = admin(app)
    post(c, "/transactions/new", {"txn_date": "2026-11-02", "kind": "income", "amount": "100",
                                  "category": "Tournament"}, path="/")
    with app.app_context():
        t = Transaction.query.one()
        t.organizer = "Octa Legends (Rohit)"
        db.session.commit()
        tid = t.id
    post(c, f"/transactions/{tid}/edit", {"txn_date": "2026-11-02", "kind": "income", "amount": "200",
                                          "category": "Tournament"}, path="/")
    with app.app_context():
        t = db.session.get(Transaction, tid)
        assert t.amount == 200 and t.organizer == "Octa Legends (Rohit)"
