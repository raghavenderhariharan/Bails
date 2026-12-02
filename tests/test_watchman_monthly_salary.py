"""A watchman's salary can differ by month; months not set use the default (20,000)."""
import json
import re
from io import BytesIO

from test_november_features import admin, app, post  # noqa: F401


def _ids(client):
    page = client.get("/watchmen?period=month&month=2026-11").get_data(as_text=True)
    return re.findall(r'name="pay_(\d+)_2026-11"', page)


def _settle(app, query):
    from finance import parse_period, watchman_settlement
    with app.app_context():
        s = watchman_settlement(parse_period(query))
        return {r["name"]: (r["salary"], r["net"]) for r in s["rows"]}, s


def test_quarter_adds_each_months_salary(app):
    c = admin(app)
    wid = _ids(c)[0]
    # Oct 20,000 (default), Nov 25,000, Dec 25,000.
    body = post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": "25,000", f"pay_{wid}_2026-12": "25000"},
                path="/watchmen").get_data(as_text=True)
    assert "Monthly salaries saved." in body
    rows, s = _settle(app, {"period": "quarter", "year": "2026", "quarter": "4"})
    first = next(r for r in s["rows"] if str(r["watchman"].id) == wid)
    assert first["salary"] == 70000 and first["varies"]
    nov, _ = _settle(app, {"period": "month", "month": "2026-11"})
    oct_, _ = _settle(app, {"period": "month", "month": "2026-10"})
    assert nov[first["name"]][0] == 25000 and oct_[first["name"]][0] == 20000


def test_back_to_default_removes_the_override(app):
    from models import WatchmanSalary
    c = admin(app)
    wid = _ids(c)[0]
    post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": "25000"}, path="/watchmen")
    with app.app_context():
        assert WatchmanSalary.query.count() == 1
    post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": "20,000"}, path="/watchmen")
    with app.app_context():
        assert WatchmanSalary.query.count() == 0
    post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": "25000"}, path="/watchmen")
    post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": ""}, path="/watchmen")  # cleared box
    with app.app_context():
        assert WatchmanSalary.query.count() == 0


def test_bad_amount_is_rejected(app):
    c = admin(app)
    wid = _ids(c)[0]
    body = post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": "abc"}, path="/watchmen").get_data(as_text=True)
    assert "must be a number" in body


def test_grid_shows_override_and_totals(app):
    c = admin(app)
    wid = _ids(c)[0]
    post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": "25000"}, path="/watchmen")
    page = c.get("/watchmen?period=quarter&year=2026&quarter=4").get_data(as_text=True)
    assert "Salary by month" in page and "Oct 2026" in page and "Dec 2026" in page
    assert re.search(rf'pay--override"\s+name="pay_{wid}_2026-11" value="25,000"', page)
    assert f'name="pay_{wid}_2026-10" value="20,000"' in page
    assert "varies by month" in page


def test_changing_the_default_moves_unset_months_only(app):
    from models import Watchman, db
    c = admin(app)
    wid = int(_ids(c)[0])
    post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": "25000"}, path="/watchmen")
    with app.app_context():
        w = db.session.get(Watchman, wid)
        w.monthly_salary = 22000
        db.session.commit()
        name = w.name
    rows, _ = _settle(app, {"period": "quarter", "year": "2026", "quarter": "4"})
    assert rows[name][0] == 22000 + 25000 + 22000


def test_backup_round_trip_keeps_monthly_salaries(app):
    from backup import build_backup, restore_backup
    from models import WatchmanSalary
    c = admin(app)
    wid = _ids(c)[0]
    post(c, "/watchmen/salaries", {f"pay_{wid}_2026-11": "25000"}, path="/watchmen")
    with app.app_context():
        data = json.loads(json.dumps(build_backup()))
        assert data["watchman_salaries"][0]["month"] == "2026-11"
        assert data["watchman_salaries"][0]["amount"] == "25000.00"
        WatchmanSalary.query.delete()
        restore_backup(data)
        assert [(r.month.isoformat(), int(r.amount)) for r in WatchmanSalary.query.all()] == [("2026-11-01", 25000)]
