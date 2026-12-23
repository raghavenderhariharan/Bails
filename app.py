"""Bails Cricket Ground - income & expenditure ledger.

A single-operator Flask app: password gate, credit/debit entry, period filters
and partner profit shares.
"""
import calendar as _calendar
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps

from urllib.parse import urlsplit

from flask import (
    Flask, Response, abort, current_app, flash, jsonify, redirect, render_template, request, session,
    url_for,
)
from flask_wtf.csrf import CSRFError, CSRFProtect
from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from config import Config
from finance import (
    MONTH_NAMES, PERIOD_TAGS, apply_period, balance_as_of, category_breakdown, data_bounds, file_label, file_stem,
    fmt_money, LEASE_VALUE_KEY, booking_summary, ground_settlement, lease_value, net_label,
    opening_balance, organizer_breakdown, parse_period, partner_shares, period_months, period_opening,
    person_balances, q2, totals,
    trend_window, watchman_settlement,
)
from models import (
    EXPENSE, EXPENSE_CATEGORIES, INCOME, INCOME_CATEGORIES, KINDS,
    BOOKING_SLOTS, FULL_DAY, ROLE_ADMIN, ROLE_LABELS, ROLE_PARTNER, ROLES, SLOTS,
    DEFAULT_MAIL_RECIPIENTS, ExPartner, GroundBooking, GroundPayment, MailRecipient, Partner, Setting,
    Transaction, Watchman, WatchmanSalary, db,
)
import mailer
import sitesync

csrf = CSRFProtect()

# In-process login throttle. Good enough for a single-instance deployment; it
# resets on restart, which is acceptable for a one-operator tool.
_login_attempts: dict = {}
# Timestamps of recent failures from any address, used as a backstop against an
# attacker rotating source addresses to dodge the per-address counter.
_global_failures: list = []


def create_app(config_object=Config) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.from_object(config_object)
    app.config["ADMIN_PASSWORD_HASH"] = generate_password_hash(app.config["ADMIN_PASSWORD"])

    # Only honour X-Forwarded-* when we know how many proxies to trust, so
    # request.remote_addr is the address the trusted hop actually observed
    # rather than anything the caller chose to send.
    hops = app.config.get("TRUSTED_PROXY_COUNT", 0)
    if hops:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)

    db.init_app(app)
    csrf.init_app(app)

    with app.app_context():
        _bootstrap(app)

    _register_filters(app)
    _register_routes(app)
    return app


# --------------------------------------------------------------------------- #
# Bootstrap
# --------------------------------------------------------------------------- #

# Seeded from the "Partner Amounts Paid" sheet in BAILS TRANSACTION LEDGER.xlsx.
# Editable at any time on the Partner Profit tab.
DEFAULT_PARTNERS = [
    ("Vara Prasad", Decimal("20")),
    ("Aravind", Decimal("20")),
    ("Siva Konderu", Decimal("20")),
    ("Raghavender Hariharan", Decimal("20")),
    ("Bhanu", Decimal("10")),
    ("DRR sir", Decimal("10")),
]

# Two watchmen, each on a fixed monthly salary. Editable on the Watchmen tab.
DEFAULT_WATCHMEN = [
    ("Watchman 1", Decimal("20000")),
    ("Watchman 2", Decimal("20000")),
]

# Older ground-purchase ledger (sellers + payments), seeded from the spreadsheet.
# Account numbers are NOT seeded (public repo) -- entered in the app only.
DEFAULT_LEASE_VALUE = Decimal("3950000")
# (name, share %, closing amount owed in rupees)
DEFAULT_EX_PARTNERS = [
    ("Bhamandlapally Kishore", Decimal("20"), Decimal("790000")),
    ("Naresh Kumar Jain", Decimal("20"), Decimal("790000")),
    ("Nethula Nirosha / Nagaraju", Decimal("20"), Decimal("790000")),
    ("Bhanu Kantu Raja Shree", Decimal("20"), Decimal("885000")),
    ("Kallem Sridhar Reddy", Decimal("10"), Decimal("300000")),
    ("Santosh Gadre", Decimal("10"), Decimal("395000")),
]
# (detail, paid_to ex-partner, paid_by current partner, txn number, date, amount)
DEFAULT_GROUND_PAYMENTS = [
    ("Token Advance", "Bhamandlapally Kishore", "Raghavender Hariharan", "625219440711", date(2026, 9, 9), Decimal("100000")),
    ("Partner Payment - 1", "Kallem Sridhar Reddy", "Siva Konderu", "2609-151304261600", date(2026, 9, 15), Decimal("300000")),
    ("Partner Payment - 2", "Bhamandlapally Kishore", "Raghavender Hariharan", "625817060282", date(2026, 9, 16), Decimal("500000")),
    ("Partner Payment - 3", "Bhanu Kantu Raja Shree", "Aravind", "626112905784", date(2026, 9, 18), Decimal("500000")),
    ("Partner Payment - 4", "Nethula Nirosha / Nagaraju", "DRR sir", "Cash", date(2026, 10, 2), Decimal("200000")),
    ("Partner Payment - 5", "Nethula Nirosha / Nagaraju", "Raghavender Hariharan", "628320542432", date(2026, 10, 10), Decimal("190000")),
]


def _ensure_columns(app: Flask) -> None:
    """Add columns that create_all() cannot add to a table that already exists.

    create_all() only creates missing tables, never alters existing ones, so a
    new column on `transactions` (which already exists on a deployed database)
    must be added explicitly. ALTER TABLE ADD COLUMN works on both SQLite and
    Postgres; the check makes it a safe no-op when the column is already there.
    """
    from sqlalchemy import inspect as sa_inspect, text

    try:
        inspector = sa_inspect(db.engine)
        if "transactions" not in inspector.get_table_names():
            return  # fresh DB; create_all() already built the full table
        columns = {c["name"] for c in inspector.get_columns("transactions")}
        if "watchman_id" not in columns:
            db.session.execute(text("ALTER TABLE transactions ADD COLUMN watchman_id INTEGER"))
            db.session.commit()
            app.logger.info("Added transactions.watchman_id")
        if "ex_partners" in inspector.get_table_names():
            ex_columns = {c["name"] for c in inspector.get_columns("ex_partners")}
            if "share_pct" not in ex_columns:
                db.session.execute(text(
                    "ALTER TABLE ex_partners ADD COLUMN share_pct NUMERIC(6,3) NOT NULL DEFAULT 0"))
                db.session.commit()
                app.logger.info("Added ex_partners.share_pct")
        partner_columns = {c["name"] for c in inspector.get_columns("partners")}
        for column, ddl in (("phone", "VARCHAR(40)"), ("email", "VARCHAR(255)")):
            if column not in partner_columns:
                db.session.execute(text(
                    f"ALTER TABLE partners ADD COLUMN {column} {ddl} NOT NULL DEFAULT ''"))
                db.session.commit()
                app.logger.info("Added partners.%s", column)
        if "organizer" not in columns:
            db.session.execute(text(
                "ALTER TABLE transactions ADD COLUMN organizer VARCHAR(120) NOT NULL DEFAULT ''"))
            db.session.commit()
            app.logger.info("Added transactions.organizer")
        if "ground_bookings" in inspector.get_table_names():
            booking_columns = {c["name"] for c in inspector.get_columns("ground_bookings")}
            for column in ("amount_discussed", "amount_advance", "amount_paid"):
                if column not in booking_columns:
                    db.session.execute(text(
                        f"ALTER TABLE ground_bookings ADD COLUMN {column} NUMERIC(12,2) NOT NULL DEFAULT 0"))
                    db.session.commit()
                    app.logger.info("Added ground_bookings.%s", column)
    except (OperationalError, ProgrammingError) as exc:  # pragma: no cover
        db.session.rollback()
        app.logger.warning("column migration skipped: %s", exc)


def _bootstrap(app: Flask) -> None:
    """Create tables and seed defaults, safely under multiple Gunicorn workers.

    Every worker runs this at import. On Postgres two workers can reach
    create_all() or the seed insert at the same moment, so both steps tolerate
    "someone else already did it" instead of crashing the worker.
    """
    for attempt in range(3):
        try:
            db.create_all()
            break
        except (IntegrityError, OperationalError, ProgrammingError) as exc:
            # Another worker is creating the same tables; re-check and move on.
            db.session.rollback()
            if attempt == 2:
                app.logger.warning("create_all() did not settle: %s", exc)
            else:
                time.sleep(0.3 * (attempt + 1))

    _ensure_columns(app)

    try:
        if db.session.query(Partner.id).first() is None:
            for index, (name, equity) in enumerate(DEFAULT_PARTNERS):
                db.session.add(Partner(name=name, equity_pct=equity, sort_order=index, is_active=True))
        if db.session.get(Setting, "opening_balance") is None:
            db.session.add(Setting(key="opening_balance", value="0"))
        if db.session.query(Watchman.id).first() is None:
            for index, (name, salary) in enumerate(DEFAULT_WATCHMEN):
                db.session.add(Watchman(name=name, monthly_salary=salary,
                                        sort_order=index, is_active=True))
        if db.session.get(Setting, LEASE_VALUE_KEY) is None:
            db.session.add(Setting(key=LEASE_VALUE_KEY, value=str(DEFAULT_LEASE_VALUE)))
        if db.session.query(ExPartner.id).first() is None:
            _seed_ground_ledger()
        # Seed the mail list once; after that an emptied list stays empty.
        if db.session.get(Setting, "mail_recipients_seeded") is None:
            if db.session.query(MailRecipient.id).first() is None:
                for index, address in enumerate(DEFAULT_MAIL_RECIPIENTS):
                    db.session.add(MailRecipient(email=address, sort_order=index))
            db.session.add(Setting(key="mail_recipients_seeded", value="1"))
        db.session.commit()
    except IntegrityError:
        # A concurrent worker seeded first. Its rows are equivalent to ours.
        db.session.rollback()
    except (OperationalError, ProgrammingError) as exc:  # pragma: no cover
        db.session.rollback()
        app.logger.warning("seeding skipped: %s", exc)


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #

def current_role():
    """The signed-in role, or None. Unknown values are treated as signed out."""
    if not session.get("authed"):
        return None
    role = session.get("role")
    if role == ROLE_PARTNER and not current_app.config.get("PARTNER_LOGIN"):
        return None  # partner sign-in is switched off
    return role if role in ROLES else None


def is_admin() -> bool:
    return current_role() == ROLE_ADMIN


def _seed_ground_ledger() -> None:
    """Populate the older sellers+payments ledger from the spreadsheet (once)."""
    ex_by_name = {}
    for index, (name, share, closing) in enumerate(DEFAULT_EX_PARTNERS):
        ex = ExPartner(name=name, share_pct=share, closing_amount=closing,
                       account_number="", sort_order=index)
        db.session.add(ex)
        ex_by_name[name] = ex
    partner_by_name = {p.name.strip().lower(): p for p in Partner.query.all()}
    db.session.flush()
    for detail, paid_to, paid_by, number, when, amount in DEFAULT_GROUND_PAYMENTS:
        ex = ex_by_name.get(paid_to)
        payer = partner_by_name.get(paid_by.strip().lower())
        db.session.add(GroundPayment(
            detail=detail, ex_partner_id=ex.id if ex else None,
            partner_id=payer.id if payer else None,
            txn_number=number, txn_date=when, amount=amount))


def login_required(view):
    """Any signed-in role may read."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_role() is None:
            return redirect(url_for("login", next=request.full_path if request.method == "GET" else None))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    """Only the admin role may change data.

    This is the real permission boundary: the templates also hide the controls,
    but a partner who posts the form by hand must still be refused here.
    """

    @wraps(view)
    def wrapped(*args, **kwargs):
        role = current_role()
        if role is None:
            return redirect(url_for("login", next=None))
        if role != ROLE_ADMIN:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _drive_ready(app) -> bool:
    """True when a usable Drive (or any) mirror folder is configured."""
    folder = app.config.get("DRIVE_EXPORT_DIR", "")
    if not folder:
        return False
    return os.path.isdir(os.path.abspath(os.path.expanduser(folder)))


def _throttle_key() -> str:
    """The caller's address.

    This is deliberately NOT read from X-Forwarded-For: that header is
    attacker-controlled, and keying the throttle on it would hand out a fresh
    attempt counter on every request. ProxyFix has already rewritten
    remote_addr from the trusted hop when TRUSTED_PROXY_COUNT says to.
    """
    return request.remote_addr or "unknown"


def _prune_attempts(window: float) -> None:
    """Drop expired buckets so an unauthenticated caller cannot grow the dict."""
    now = time.monotonic()
    for key in [k for k, (_, seen) in _login_attempts.items() if now - seen > window]:
        _login_attempts.pop(key, None)
    if len(_login_attempts) > Config.MAX_THROTTLE_ENTRIES:
        # Pathological case only: keep the most recent buckets.
        for key, _ in sorted(_login_attempts.items(), key=lambda kv: kv[1][1])[
            : len(_login_attempts) - Config.MAX_THROTTLE_ENTRIES
        ]:
            _login_attempts.pop(key, None)


def _locked_out(app) -> int:
    """Seconds remaining on a lockout, or 0 when the caller may try again."""
    window = app.config["LOGIN_LOCKOUT_SECONDS"]
    _prune_attempts(window)
    record = _login_attempts.get(_throttle_key())
    if not record:
        return 0
    count, first_seen = record
    if time.monotonic() - first_seen > window:
        _login_attempts.pop(_throttle_key(), None)
        return 0
    if count >= app.config["MAX_LOGIN_ATTEMPTS"]:
        return int(window - (time.monotonic() - first_seen)) + 1
    return 0


def _global_pressure(app) -> int:
    """How many failures from any address landed inside the current window."""
    window = app.config["LOGIN_LOCKOUT_SECONDS"]
    cutoff = time.monotonic() - window
    _global_failures[:] = [t for t in _global_failures if t > cutoff][-10000:]
    return len(_global_failures)


def _record_failure(app) -> None:
    key = _throttle_key()
    now = time.monotonic()
    count, first_seen = _login_attempts.get(key, (0, now))
    if now - first_seen > app.config["LOGIN_LOCKOUT_SECONDS"]:
        count, first_seen = 0, now
    _login_attempts[key] = (count + 1, first_seen)
    _global_failures.append(now)
    _prune_attempts(app.config["LOGIN_LOCKOUT_SECONDS"])


# --------------------------------------------------------------------------- #
# Parsing helpers
# --------------------------------------------------------------------------- #

class FormError(ValueError):
    """Raised with a human-readable message when submitted data is unusable."""


def _parse_amount(raw) -> Decimal:
    text = (raw or "").strip().replace(",", "").replace("₹", "")
    if not text:
        raise FormError("Amount is required.")
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        raise FormError("Amount must be a number.")
    if not value.is_finite():
        raise FormError("Amount must be a number.")
    if value <= 0:
        raise FormError("Amount must be greater than zero.")
    if value >= Decimal("100000000"):
        raise FormError("Amount looks too large — please check it.")
    return q2(value)


def _parse_date(raw) -> date:
    text = (raw or "").strip()
    if not text:
        raise FormError("Date is required.")
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise FormError("Date must be in YYYY-MM-DD format.")


def _parse_kind(raw) -> str:
    kind = (raw or "").strip().lower()
    if kind not in KINDS:
        raise FormError("Type must be Income or Expense.")
    return kind


def _clip(raw, limit: int) -> str:
    return (raw or "").strip()[:limit]


def _parse_watchman_id(form, kind):
    """A watchman tag is only meaningful on an expense; ignore it otherwise."""
    raw = (form.get("watchman_id") or "").strip()
    if kind != EXPENSE or not raw:
        return None
    try:
        watchman_id = int(raw)
    except (TypeError, ValueError):
        raise FormError("Choose a valid watchman, or leave it blank.")
    if db.session.get(Watchman, watchman_id) is None:
        raise FormError("Choose a valid watchman, or leave it blank.")
    return watchman_id


def _txn_from_form(form) -> dict:
    kind = _parse_kind(form.get("kind"))
    category = _clip(form.get("category"), 80)
    if not category:
        raise FormError("Category is required.")
    return {
        "txn_date": _parse_date(form.get("txn_date")),
        "kind": kind,
        "category": category,
        "description": _clip(form.get("description"), 255),
        "slot": _clip(form.get("slot"), 40),
        "party": _clip(form.get("party"), 120),
        # Only income comes from an organizer.
        "organizer": _clip(form.get("organizer"), 120) if kind == INCOME else "",
        "amount": _parse_amount(form.get("amount")),
        "notes": _clip(form.get("notes"), 2000),
        "watchman_id": _parse_watchman_id(form, kind),
    }


def _safe_redirect(target, fallback_endpoint="dashboard"):
    """Only ever redirect to a plain path on this host.

    Prefix checks alone are not enough: browsers strip tabs, newlines and other
    control characters before resolving a URL, so "/\tevil.com" and
    "/\\evil.com" can both leave the site. Parse it and require an empty
    scheme and netloc.
    """
    if not target:
        return redirect(url_for(fallback_endpoint))
    candidate = str(target)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return redirect(url_for(fallback_endpoint))
    candidate = candidate.strip()
    if not candidate.startswith("/") or candidate.startswith("//") or candidate.startswith("/\\"):
        return redirect(url_for(fallback_endpoint))
    parts = urlsplit(candidate)
    if parts.scheme or parts.netloc:
        return redirect(url_for(fallback_endpoint))
    return redirect(candidate)


# --------------------------------------------------------------------------- #
# Template filters
# --------------------------------------------------------------------------- #

def _organizer_names() -> list:
    """Names for the entry dialog's Organizer box: calendar organizers first."""
    try:
        names = [n for (n,) in db.session.query(GroundBooking.booked_by).distinct() if n and n.strip()]
        names += [n for (n,) in db.session.query(Transaction.organizer).distinct() if n and n.strip()]
    except Exception:  # pragma: no cover - never break a page over this
        return []
    seen, out = set(), []
    for n in names:
        if n.strip().casefold() not in seen:
            seen.add(n.strip().casefold())
            out.append(n.strip())
    return sorted(out, key=str.casefold)


def _register_filters(app: Flask) -> None:
    app.jinja_env.filters["money"] = fmt_money


    @app.template_filter("rupees")
    def _rupees(value):
        """Whole rupees with the sign before the symbol: −₹3,58,596."""
        amount = q2(value).quantize(Decimal("1"))
        text = app.config["CURRENCY_SYMBOL"] + fmt_money(abs(amount))
        return ("\u2212" + text) if amount < 0 else text

    @app.template_filter("signed_money")
    def _signed_money(value):
        amount = q2(value)
        return ("+" if amount > 0 else "") + fmt_money(amount)

    @app.context_processor
    def _inject():
        # Active watchmen power the "petty cash" dropdown in the global entry
        # dialog; only needed for admins, but cheap (two rows) and simplest here.
        try:
            active_watchmen = (
                Watchman.query.filter_by(is_active=True)
                .order_by(Watchman.sort_order, Watchman.id)
                .all()
                if is_admin() else []
            )
        except Exception:  # pragma: no cover - never break a page over this
            active_watchmen = []
        return {
            "active_watchmen": active_watchmen,
            "CURRENCY": app.config["CURRENCY_SYMBOL"],
            "INCOME": INCOME,
            "EXPENSE": EXPENSE,
            "INCOME_CATEGORIES": INCOME_CATEGORIES,
            "EXPENSE_CATEGORIES": EXPENSE_CATEGORIES,
            "SLOTS": SLOTS,
            "today_iso": date.today().isoformat(),
            "now_date": date.today(),
            "role": current_role(),
            "role_label": ROLE_LABELS.get(current_role(), ""),
            "is_admin": is_admin(),
            "can_edit": is_admin(),
            "partner_passcode_required": bool(app.config.get("PARTNER_PASSCODE")),
            "partner_login": bool(app.config.get("PARTNER_LOGIN")),
            "drive_sync_ready": _drive_ready(app),
            "mail_transport": mailer.transport() if is_admin() else "",
            "current_year": date.today().year,
            "MONTH_NAMES": MONTH_NAMES,
            "PERIOD_TAGS": PERIOD_TAGS,
            "organizer_names": _organizer_names() if is_admin() else [],
            "net_label": net_label,
        }


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

def _year_choices():
    first, last = data_bounds()
    years = {date.today().year}
    if first:
        years.update(range(first.year, (last or first).year + 1))
    return sorted(years, reverse=True)


def _filter_context(period):
    return {"period": period, "year_choices": _year_choices()}


def _export_filename(period, prefix: str = "BailsLedger", ext: str = "xlsx") -> str:
    """BailsLedger-Monthly-Oct-2026.xlsx, BailsCalendar-Quarterly-Q4-2026-Oct-Dec.csv."""
    return f"{file_stem(prefix, period)}.{ext}"


def _register_routes(app: Flask) -> None:

    def _sign_in(role: str, next_target):
        session.clear()
        session["authed"] = True
        session["role"] = role
        session.permanent = True
        return _safe_redirect(next_target)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        """The start screen: choose Admin (password) or Partner (view only)."""
        if current_role() is not None:
            return redirect(url_for("dashboard"))

        next_target = request.values.get("next")
        # ?as=admin shows the password step; otherwise show the role chooser.
        # With partner sign-in switched off there is nothing to choose.
        step = "admin" if (request.values.get("as") == "admin" or not app.config.get("PARTNER_LOGIN")) else "choose"
        wait = _locked_out(app)

        if request.method == "POST":
            if wait:
                flash(f"Too many failed attempts. Try again in {wait} seconds.", "error")
                return render_template("login.html", step="admin", locked=True,
                                       next_target=next_target), 429
            # Slow every attempt once the window is busy, so rotating source
            # addresses buys an attacker rate but not speed.
            if _global_pressure(app) >= app.config["GLOBAL_FAILURE_THRESHOLD"]:
                time.sleep(app.config["GLOBAL_FAILURE_DELAY_SECONDS"])
            password = request.form.get("password", "")
            if check_password_hash(app.config["ADMIN_PASSWORD_HASH"], password):
                _login_attempts.pop(_throttle_key(), None)
                return _sign_in(ROLE_ADMIN, next_target)
            _record_failure(app)
            flash("Incorrect password.", "error")
            return render_template("login.html", step="admin", locked=False,
                                   next_target=next_target), 401

        return render_template("login.html", step=step, locked=bool(wait),
                               next_target=next_target)

    @app.post("/login/partner")
    def login_partner():
        """Partner sign-in: view only, and password-free unless PARTNER_PASSCODE is set."""
        if current_role() is not None:
            return redirect(url_for("dashboard"))
        if not app.config.get("PARTNER_LOGIN"):
            flash("Partner sign-in is turned off. Sign in as Admin.", "error")
            return redirect(url_for("login"))

        expected = app.config.get("PARTNER_PASSCODE", "")
        if expected:
            wait = _locked_out(app)
            if wait:
                flash(f"Too many failed attempts. Try again in {wait} seconds.", "error")
                return render_template("login.html", step="partner", locked=True,
                                       next_target=request.form.get("next")), 429
            supplied = request.form.get("passcode", "")
            if not secrets.compare_digest(supplied, expected):
                _record_failure(app)
                flash("Incorrect partner passcode.", "error")
                return render_template("login.html", step="partner", locked=False,
                                       next_target=request.form.get("next")), 401
            _login_attempts.pop(_throttle_key(), None)

        return _sign_in(ROLE_PARTNER, request.form.get("next"))

    @app.post("/logout")
    def logout():
        session.clear()
        flash("Signed out.", "success")
        return redirect(url_for("login"))

    # ---------------- dashboard ----------------

    @app.get("/")
    @login_required
    def dashboard():
        period = parse_period(request.args)
        summary = totals(period)
        partners = Partner.query.filter_by(is_active=True).order_by(Partner.sort_order, Partner.id).all()
        shares = partner_shares(summary["net"], partners)
        trend = trend_window(period)
        # Scoped to the selected period so the card never contradicts the KPIs above.
        recent = (
            apply_period(Transaction.query, period)
            .order_by(Transaction.txn_date.desc(), Transaction.id.desc())
            .limit(8)
            .all()
        )
        return render_template(
            "dashboard.html",
            summary=summary,
            shares=shares,
            trend=trend["series"],
            trend_label=trend["label"],
            recent=recent,
            closing_balance=balance_as_of(period.end),
            opening=period_opening(period),
            months=period_months(period),
            forecast=_dashboard_forecast(),
            **_filter_context(period),
        )

    def _dashboard_forecast():
        """The next-year forecast for the dashboard card; never breaks the page."""
        try:
            from forecast import build_forecast

            return build_forecast(years=1)
        except Exception as exc:  # pragma: no cover - defensive
            app.logger.warning("forecast failed: %s", exc)
            return None

    # ---------------- ledger tabs ----------------

    def _ledger(kind: str, template: str):
        period = parse_period(request.args)
        query = apply_period(Transaction.query.filter(Transaction.kind == kind), period)
        search = (request.args.get("q") or "").strip()
        if search:
            like = f"%{search}%"
            query = query.filter(
                or_(
                    Transaction.description.ilike(like),
                    Transaction.party.ilike(like),
                    Transaction.category.ilike(like),
                    Transaction.notes.ilike(like),
                )
            )
        category = (request.args.get("category") or "").strip()
        if category:
            query = query.filter(Transaction.category == category)

        # Oldest first, so the ledger reads the way a book does.
        rows = query.order_by(Transaction.txn_date.asc(), Transaction.id.asc()).all()
        subtotal = q2(sum((r.amount for r in rows), Decimal("0")))
        watchman_names = {w.id: w.name for w in Watchman.query.all()} if kind == EXPENSE else {}
        return render_template(
            template,
            kind=kind,
            rows=rows,
            subtotal=subtotal,
            watchman_names=watchman_names,
            summary=totals(period),
            breakdown=category_breakdown(period, kind),
            organizers=organizer_breakdown(period) if kind == INCOME else None,
            search=search,
            active_category=category,
            categories=(INCOME_CATEGORIES if kind == INCOME else EXPENSE_CATEGORIES),
            **_filter_context(period),
        )

    @app.get("/income")
    @login_required
    def income():
        return _ledger(INCOME, "income.html")

    @app.get("/expenses")
    @login_required
    def expenses():
        return _ledger(EXPENSE, "expenses.html")

    @app.get("/transactions")
    @login_required
    def transactions():
        period = parse_period(request.args)
        query = apply_period(Transaction.query, period)
        kind = (request.args.get("kind") or "").strip().lower()
        if kind in KINDS:
            query = query.filter(Transaction.kind == kind)
        search = (request.args.get("q") or "").strip()
        if search:
            like = f"%{search}%"
            query = query.filter(
                or_(
                    Transaction.description.ilike(like),
                    Transaction.party.ilike(like),
                    Transaction.category.ilike(like),
                    Transaction.notes.ilike(like),
                )
            )

        # The running balance must be a real ledger balance, so accumulate it
        # over EVERY entry in the period -- not just the rows that survive the
        # kind/search filters -- and then show it against the rows on display.
        unfiltered = (
            apply_period(Transaction.query, period)
            .order_by(Transaction.txn_date.asc(), Transaction.id.asc())
            .all()
        )
        running = balance_as_of(period.start - timedelta(days=1)) if period.start else opening_balance()
        balances = {}
        for row in unfiltered:
            running = q2(running + row.signed_amount)
            balances[row.id] = running

        ascending = query.order_by(Transaction.txn_date.asc(), Transaction.id.asc()).all()
        for row in ascending:
            row.running_balance = balances.get(row.id, running)

        # Footer totals describe the rows actually listed, so they reconcile
        # with the body even when a kind or search filter is applied.
        shown_income = q2(sum((r.amount for r in ascending if r.kind == INCOME), Decimal("0")))
        shown_expense = q2(sum((r.amount for r in ascending if r.kind == EXPENSE), Decimal("0")))

        return render_template(
            "transactions.html",
            # Ascending, so the running balance builds downwards.
            rows=ascending,
            summary=totals(period),
            shown={"income": shown_income, "expense": shown_expense,
                   "net": q2(shown_income - shown_expense)},
            filtered=bool(kind or search),
            kind_filter=kind,
            search=search,
            people=person_balances(period),
            **_filter_context(period),
        )

    # ---------------- partners ----------------

    # ---------------- ground payment ledger (admin only) ----------------

    @app.get("/ground")
    @admin_required
    def ground():
        return render_template(
            "ground.html",
            g=ground_settlement(),
            ex_partners=ExPartner.query.order_by(ExPartner.sort_order, ExPartner.id).all(),
            partners=Partner.query.order_by(Partner.sort_order, Partner.id).all(),
            **_filter_context(parse_period({"period": "all"})),
        )

    @app.post("/ground/sellers/save")
    @admin_required
    def ground_sellers_save():
        """Save the lease value and each seller's name / closing amount / account."""
        rows = ExPartner.query.order_by(ExPartner.sort_order, ExPartner.id).all()
        try:
            raw_lease = (request.form.get("lease_value") or "0").strip().replace(",", "")
            try:
                lease = Decimal(raw_lease or "0")
            except (InvalidOperation, ValueError):
                raise FormError("Lease value must be a number.")
            if not lease.is_finite() or lease < 0 or lease >= Decimal("10000000000"):
                raise FormError("Lease value looks wrong \u2014 check it.")
            seen = set()
            for ex in rows:
                name = _clip(request.form.get(f"sname_{ex.id}"), 120)
                if not name:
                    raise FormError("Seller names cannot be blank.")
                if name.lower() in seen:
                    raise FormError(f"Duplicate seller name: {name}")
                seen.add(name.lower())
                raw = (request.form.get(f"closing_{ex.id}") or "0").strip().replace(",", "")
                try:
                    closing = Decimal(raw or "0")
                except (InvalidOperation, ValueError):
                    raise FormError(f"Closing amount for {name} must be a number.")
                if not closing.is_finite() or closing < 0 or closing >= Decimal("10000000000"):
                    raise FormError(f"Closing amount for {name} looks wrong.")
                raw_share = (request.form.get(f"share_{ex.id}") or "0").strip().replace("%", "")
                try:
                    share = Decimal(raw_share or "0")
                except (InvalidOperation, ValueError):
                    raise FormError(f"Share % for {name} must be a number.")
                if not share.is_finite() or not (Decimal("0") <= share <= Decimal("100")):
                    raise FormError(f"Share % for {name} must be between 0 and 100.")
                ex.name = name
                ex.share_pct = share
                ex.closing_amount = q2(closing)
                ex.account_number = _clip(request.form.get(f"account_{ex.id}"), 255)
        except FormError as exc:
            db.session.rollback()
            flash(str(exc), "error")
            return _safe_redirect(request.form.get("next"), "ground")
        try:
            final_names = {ex.id: ex.name for ex in rows}
            for ex in rows:
                ex.name = f"__bails_tmp_{ex.id}__"
            db.session.flush()
            for ex in rows:
                ex.name = final_names[ex.id]
            Setting.put(LEASE_VALUE_KEY, str(q2(lease)))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Those seller names clash with each other. Please make them unique.", "error")
            return _safe_redirect(request.form.get("next"), "ground")
        flash("Ground ledger updated.", "success")
        return _safe_redirect(request.form.get("next"), "ground")

    def _ground_payment_from_form(form):
        detail = _clip(form.get("detail"), 120)
        if not detail:
            raise FormError("A description is required.")
        ex_id = form.get("ex_partner_id") or ""
        partner_id = form.get("partner_id") or ""
        ex = db.session.get(ExPartner, int(ex_id)) if ex_id.isdigit() else None
        payer = db.session.get(Partner, int(partner_id)) if partner_id.isdigit() else None
        if ex is None:
            raise FormError("Choose who the payment was made to.")
        if payer is None:
            raise FormError("Choose which partner paid.")
        raw_date = (form.get("txn_date") or "").strip()
        when = None
        if raw_date:
            try:
                when = datetime.strptime(raw_date, "%Y-%m-%d").date()
            except ValueError:
                raise FormError("Date must be in YYYY-MM-DD format.")
        return {
            "detail": detail,
            "ex_partner_id": ex.id,
            "partner_id": payer.id,
            "txn_number": _clip(form.get("txn_number"), 80),
            "txn_date": when,
            "amount": _parse_amount(form.get("amount")),
            "note": _clip(form.get("note"), 255),
        }

    @app.post("/ground/payment/new")
    @admin_required
    def ground_payment_create():
        try:
            payload = _ground_payment_from_form(request.form)
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(request.form.get("next"), "ground")
        db.session.add(GroundPayment(**payload))
        db.session.commit()
        flash(f"Payment of {app.config['CURRENCY_SYMBOL']}{fmt_money(payload['amount'])} recorded.", "success")
        return _safe_redirect(request.form.get("next"), "ground")

    @app.post("/ground/payment/<int:payment_id>/edit")
    @admin_required
    def ground_payment_update(payment_id: int):
        payment = db.session.get(GroundPayment, payment_id)
        if payment is None:
            abort(404)
        try:
            payload = _ground_payment_from_form(request.form)
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(request.form.get("next"), "ground")
        for key, value in payload.items():
            setattr(payment, key, value)
        db.session.commit()
        flash("Payment updated.", "success")
        return _safe_redirect(request.form.get("next"), "ground")

    @app.post("/ground/payment/<int:payment_id>/delete")
    @admin_required
    def ground_payment_delete(payment_id: int):
        payment = db.session.get(GroundPayment, payment_id)
        if payment is None:
            abort(404)
        db.session.delete(payment)
        db.session.commit()
        flash("Payment deleted.", "success")
        return _safe_redirect(request.form.get("next"), "ground")

    # ---------------- booking calendar ----------------

    def _booking_money(form, name, label, blank=Decimal("0")):
        """A block's amount from the form: blank means ``blank``; else 0 or more rupees."""
        raw = (form.get(name) or "").strip().replace(",", "").replace("\u20b9", "")
        if not raw:
            return blank
        try:
            value = q2(Decimal(raw))
        except (InvalidOperation, ValueError):
            raise FormError(f"{label} must be a number of rupees.")
        if not value.is_finite() or value < 0 or value >= Decimal("100000000"):
            raise FormError(f"{label} looks wrong \u2014 check it.")
        return value

    def _payment_status(discussed, pending):
        if discussed <= 0:
            return "Not set"
        if pending > 0:
            return "Pending"
        return "Paid" if pending == 0 else "Overpaid"

    def _booking_payments(bookings):
        """The month's blocks with their money, for the Admin-only payments card."""
        rows, totals = [], {"discussed": Decimal("0"), "advance": Decimal("0"), "paid": Decimal("0"),
                            "pending": Decimal("0")}
        for b in bookings:
            row = {"booking": b, "discussed": q2(b.amount_discussed), "advance": q2(b.amount_advance),
                   "paid": q2(b.amount_paid), "pending": q2(b.amount_pending)}
            row["status"] = _payment_status(row["discussed"], row["pending"])
            rows.append(row)
            for key in totals:
                totals[key] += row[key]
        return {"rows": rows, **{k: q2(v) for k, v in totals.items()},
                "unset": sum(1 for r in rows if r["status"] == "Not set")}

    def _organizer_payments():
        """Every organizer's blocks and money, across the whole calendar."""
        people = {}
        for b in GroundBooking.query.all():
            name = (b.booked_by or "").strip() or "(no name)"
            row = people.setdefault(name.casefold(), {
                "name": name, "blocks": 0, "discussed": Decimal("0"), "advance": Decimal("0"),
                "paid": Decimal("0"), "pending": Decimal("0"), "next": None})
            row["blocks"] += 1
            row["discussed"] += Decimal(b.amount_discussed or 0)
            row["advance"] += Decimal(b.amount_advance or 0)
            row["paid"] += Decimal(b.amount_paid or 0)
            row["pending"] += b.amount_pending
            if b.booking_date >= date.today() and (row["next"] is None or b.booking_date < row["next"]):
                row["next"] = b.booking_date
        rows = [{**r, **{k: q2(r[k]) for k in ("discussed", "advance", "paid", "pending")}}
                for r in people.values() if r["discussed"] or r["advance"] or r["paid"]]
        rows.sort(key=lambda r: (-r["pending"], r["name"].casefold()))
        return {"rows": rows, **{k: q2(sum((r[k] for r in rows), Decimal("0")))
                                 for k in ("discussed", "advance", "paid", "pending")}}

    def _calendar_changed():
        """Push the change to the public website's calendar (in the background)."""
        try:
            sitesync.trigger(app)
        except Exception as exc:  # pragma: no cover - never fail the request over the mirror
            app.logger.warning("site sync could not start: %s", exc)

    def _calendar_month(raw):
        """Parse ?month=YYYY-MM, defaulting to the current month."""
        today = date.today()
        try:
            year, month = (int(p) for p in (raw or "").split("-"))
            if 1 <= month <= 12 and 1970 <= year <= 2200:
                return year, month
        except (TypeError, ValueError):
            pass
        return today.year, today.month

    @app.get("/calendar")
    @login_required
    def booking_calendar():
        year, month = _calendar_month(request.args.get("month"))
        first = date(year, month, 1)
        last = date(year, month, _calendar.monthrange(year, month)[1])
        month_stats = booking_summary(first, last)
        bookings = month_stats["bookings"]
        by_day = {}
        for b in bookings:
            by_day.setdefault(b.booking_date, []).append(b)

        weeks = []
        for week in _calendar.Calendar(firstweekday=0).monthdatescalendar(year, month):
            row = []
            for day in week:
                items = by_day.get(day, [])
                taken = {b.slot for b in items}
                if FULL_DAY in taken or set(BOOKING_SLOTS) <= taken:
                    status = "full"
                elif items:
                    status = "partial"
                else:
                    status = "free"
                row.append({
                    "date": day, "in_month": day.month == month, "today": day == date.today(),
                    "bookings": items, "status": status,
                    "free_slots": [] if FULL_DAY in taken else [s for s in BOOKING_SLOTS if s not in taken],
                })
            weeks.append(row)

        prev_month = (first - timedelta(days=1)).strftime("%Y-%m")
        next_month = (last + timedelta(days=1)).strftime("%Y-%m")
        full_days = month_stats["full_days"]
        blocked_slots = month_stats["blocked_slots"]
        # The Export / Send mail dialogs start on the month being viewed.
        period = parse_period({"period": "month", "month": first.strftime("%Y-%m")})
        return render_template(
            "calendar.html",
            weeks=weeks, year=year, month=month,
            month_label=first.strftime("%B %Y"), month_key=first.strftime("%Y-%m"),
            prev_month=prev_month, next_month=next_month,
            this_month=date.today().strftime("%Y-%m"),
            bookings=bookings, full_days=full_days, blocked_slots=blocked_slots,
            day_bookings=[{"id": b.id, "date": b.booking_date.isoformat(), "slot": b.slot,
                           "by": b.booked_by or "", "note": b.note or "",
                           **({"discussed": f"{q2(b.amount_discussed):f}", "advance": f"{q2(b.amount_advance):f}",
                               "paid": f"{q2(b.amount_paid):f}", "pending": f"{q2(b.amount_pending):f}"}
                              if is_admin() else {})} for b in bookings],
            payments=_booking_payments(bookings) if is_admin() else None,
            organizers=_organizer_payments() if is_admin() else None,
            unblocked=session.get("unblocked", []) if is_admin() else [],
            site_sync=sitesync.configured() if is_admin() else False,
            site_status=sitesync.last_status() if is_admin() else None,
            booking_slots=BOOKING_SLOTS, full_day=FULL_DAY,
            weekday_names=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            **_filter_context(period),
        )

    @app.post("/calendar/block")
    @admin_required
    def booking_create():
        target = request.form.get("next")
        try:
            when = _parse_date(request.form.get("booking_date"))
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(target, "booking_calendar")
        slots = request.form.getlist("slot")
        if not slots:
            flash("Choose at least one slot, or Full Day.", "error")
            return _safe_redirect(target, "booking_calendar")
        valid = set(BOOKING_SLOTS) | {FULL_DAY}
        if any(s not in valid for s in slots):
            flash("Unknown slot.", "error")
            return _safe_redirect(target, "booking_calendar")
        if FULL_DAY in slots:
            slots = [FULL_DAY]

        existing = {b.slot for b in GroundBooking.query.filter_by(booking_date=when).all()}
        label = when.strftime("%d %b %Y")
        if FULL_DAY in existing:
            flash(f"{label} is already blocked for the full day.", "error")
            return _safe_redirect(target, "booking_calendar")
        if slots == [FULL_DAY] and existing:
            flash(f"{label} already has {', '.join(sorted(existing))} blocked \u2014 "
                  f"remove those first to block the full day.", "error")
            return _safe_redirect(target, "booking_calendar")
        clash = [s for s in slots if s in existing]
        if clash:
            flash(f"{', '.join(clash)} on {label} is already blocked.", "error")
            return _safe_redirect(target, "booking_calendar")

        booked_by = _clip(request.form.get("booked_by"), 120)
        note = _clip(request.form.get("note"), 255)
        try:
            discussed = _booking_money(request.form, "amount_discussed", "Discussed amount")
            advance = _booking_money(request.form, "amount_advance", "Advance")
            paid = _booking_money(request.form, "amount_paid", "Paid amount")
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(target, "booking_calendar")
        for s in slots:
            db.session.add(GroundBooking(booking_date=when, slot=s, booked_by=booked_by, note=note,
                                         amount_discussed=discussed, amount_advance=advance,
                                         amount_paid=paid))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("That slot was just blocked by someone else. Please refresh.", "error")
            return _safe_redirect(target, "booking_calendar")
        _calendar_changed()
        _forget_unblocked(when, slots)
        flash(f"{'Re-blocked' if request.form.get('reblock') else 'Blocked'} {', '.join(slots)} on {label}.", "success")
        return _safe_redirect(target, "booking_calendar")

    @app.post("/calendar/<int:booking_id>/edit")
    @admin_required
    def booking_update(booking_id: int):
        """Move or re-enter one booking: change its date, slot, name or note."""
        booking = db.session.get(GroundBooking, booking_id)
        target = request.form.get("next")
        if booking is None:
            flash("That booking was unblocked meanwhile, so there was nothing to change.", "error")
            return _safe_redirect(target, "booking_calendar")
        try:
            when = _parse_date(request.form.get("booking_date"))
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(target, "booking_calendar")
        slot = (request.form.get("slot") or "").strip()
        if slot not in set(BOOKING_SLOTS) | {FULL_DAY}:
            flash("Choose a slot, or Full Day.", "error")
            return _safe_redirect(target, "booking_calendar")

        others = {b.slot for b in GroundBooking.query.filter_by(booking_date=when).all()
                  if b.id != booking.id}
        label = when.strftime("%d %b %Y")
        if FULL_DAY in others:
            flash(f"{label} is already blocked for the full day.", "error")
            return _safe_redirect(target, "booking_calendar")
        if slot == FULL_DAY and others:
            flash(f"{label} already has {', '.join(sorted(others))} blocked \u2014 "
                  f"remove those first to block the full day.", "error")
            return _safe_redirect(target, "booking_calendar")
        if slot in others:
            flash(f"{slot} on {label} is already blocked.", "error")
            return _safe_redirect(target, "booking_calendar")

        booking.booking_date = when
        booking.slot = slot
        booking.booked_by = _clip(request.form.get("booked_by"), 120)
        booking.note = _clip(request.form.get("note"), 255)
        try:
            booking.amount_discussed = _booking_money(request.form, "amount_discussed", "Discussed amount")
            booking.amount_advance = _booking_money(request.form, "amount_advance", "Advance")
            booking.amount_paid = _booking_money(request.form, "amount_paid", "Paid amount")
        except FormError as exc:
            db.session.rollback()
            flash(str(exc), "error")
            return _safe_redirect(target, "booking_calendar")
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("That slot was just blocked by someone else. Please refresh.", "error")
            return _safe_redirect(target, "booking_calendar")
        _calendar_changed()
        flash(f"Updated: {slot} on {label}.", "success")
        return _safe_redirect(target, "booking_calendar")

    # ---------------- bulk calendar blocks ----------------

    BULK_LIMIT = 400
    _MONTH_ABBR = {m.lower(): i for i, m in enumerate(MONTH_NAMES, start=1)}
    _DAY_WORDS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun", "monday", "tuesday", "wednesday",
                  "thursday", "friday", "saturday", "sunday", "day", "date", "time", "organizer",
                  "organiser", "total", "slot", "booked", "by"}

    def _bulk_date(token):
        import re

        token = token.strip()
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", token)
        if m:
            y, mo, d = (int(x) for x in m.groups())
            return date(y, mo, d)
        m = re.fullmatch(r"(\d{1,2})[-/ .]([A-Za-z]{3,9})[-/ .,]*(\d{2,4})", token)
        if m:
            d, name, y = m.groups()
            mo = _MONTH_ABBR.get(name[:3].lower())
            if mo:
                y = int(y) + (2000 if len(y) == 2 else 0)
                return date(y, mo, int(d))
        m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", token)
        if m:  # day first, the Indian way
            d, mo, y = (int(x) for x in m.groups())
            y += 2000 if y < 100 else 0
            return date(y, mo, d)
        return None

    def _bulk_slot(token):
        import re

        t = re.sub(r"[\s.]+", " ", token.strip().lower())
        if t in ("full day", "fullday", "full", "all day", "whole day", "all slots"):
            return FULL_DAY
        m = re.fullmatch(r"(\d{1,2})(?:[: ](\d{2}))? ?(am|pm)?", t)
        if m:
            hour, minute, half = int(m.group(1)), int(m.group(2) or 0), m.group(3)
            if half == "pm" and hour < 12:
                hour += 12
            return {(7, 0): "7:00 AM", (10, 45): "10:45 AM", (14, 30): "2:30 PM", (2, 30): "2:30 PM"}.get((hour, minute))
        return None

    _MONEY_CELL = re.compile(r"(?:\u20b9|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d{1,2})?)\s*(?:/-)?", re.I)

    def _bulk_amount(cell):
        """A pasted cell that is an amount of money (100 or more), else None."""
        m = _MONEY_CELL.fullmatch(cell.strip())
        if not m:
            return None
        try:
            value = q2(Decimal(m.group(1).replace(",", "")))
        except (InvalidOperation, ValueError):
            return None
        return value if Decimal("100") <= value < Decimal("100000000") else None

    def _bulk_paste(text):
        """Rows pasted from a spreadsheet: Organizer · Date · Day · Time, then
        optionally the discussed amount and the advance for that game.

        The organizer is the first text cell; amounts are the first and second
        cells that are money (other numbers and text after them are ignored).
        Lines without a date (headers, "Total") are skipped. Returns
        (rows, problems) with rows as (date, slot, booked_by, discussed, advance)."""
        requests_, problems = [], []
        for number, line in enumerate((text or "").splitlines(), start=1):
            if not line.strip():
                continue
            # Split on tabs, ";", 2+ spaces, or a comma that isn't inside a number like 7,000.
            cells = [c.strip() for c in re.split(r"\t|,(?!\d)(?=\s*\S)|\s{2,}|;", line) if c.strip()]
            when = slot = None
            names, money = [], []
            for cell in cells:
                if when is None:
                    try:
                        when = _bulk_date(cell)
                    except ValueError:
                        problems.append(f"Line {number}: {cell} is not a real date.")
                        when = False
                        continue
                    if when:
                        continue
                    when = None
                found = _bulk_slot(cell)
                if found and slot is None:
                    slot = found
                    continue
                amount = _bulk_amount(cell)
                if amount is not None:
                    money.append(amount)
                elif cell.lower() not in _DAY_WORDS and not _bulk_slot(cell):
                    try:
                        if _bulk_date(cell):
                            continue  # e.g. the Day column copied as a date
                    except ValueError:
                        pass
                    names.append(cell)
            if when is False:
                continue
            if when is None:
                # Space-separated text (no tabs): find the date and time inside the line.
                found = re.search(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[-/ .][A-Za-z]{3,9}[-/ .,]*\d{2,4}"
                                  r"|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}", line)
                if not found:
                    continue  # header or total row
                try:
                    when = _bulk_date(found.group(0))
                except ValueError:
                    when = None
                if not when:
                    problems.append(f"Line {number}: {found.group(0)} is not a real date.")
                    continue
                rest = line[found.end():]
                hit = re.search(r"full\s*day|all\s*day|\d{1,2}[:.]\d{2}\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm)",
                                rest, re.I)
                slot = _bulk_slot(hit.group(0)) if hit else None
                names = [line[:found.start()].strip(" ,;\t-")]
                money = []
            if slot is None:
                problems.append(f"Line {number}: no slot (7:00 AM, 10:45 AM, 2:30 PM or Full day) on {when:%d %b %Y}.")
                continue
            discussed = money[0] if money else None
            advance = money[1] if len(money) > 1 else None
            if discussed is not None and advance is not None and advance > discussed:
                problems.append(f"Line {number}: the advance ({fmt_money(advance)}) is more than the amount "
                                f"({fmt_money(discussed)}) on {when:%d %b %Y}.")
                continue
            requests_.append((when, slot, _clip(names[0] if names else "", 120), discussed, advance))
        return requests_, problems

    def _bulk_requests(form):
        """What the bulk dialog asked for, as rows of
        (date, slot, booked_by, note, discussed, advance); an amount is None
        when it wasn't given."""
        note = _clip(form.get("note"), 255)
        try:
            shared_discussed = _booking_money(form, "amount_discussed", "Discussed amount", blank=None)
            shared_advance = _booking_money(form, "amount_advance", "Advance", blank=None)
        except FormError as exc:
            return [], [str(exc)]
        if form.get("mode") == "paste":
            rows, problems = _bulk_paste(form.get("rows"))
            default_by = _clip(form.get("booked_by"), 120)
            return [(d, s, by or default_by, note,
                     shared_discussed if disc is None else disc,
                     shared_advance if adv is None else adv)
                    for d, s, by, disc, adv in rows], problems
        try:
            start = _parse_date(form.get("start"))
            end = _parse_date(form.get("end"))
        except FormError as exc:
            return [], [str(exc)]
        if end < start:
            return [], ["The end date is before the start date."]
        if (end - start).days > 366:
            return [], ["Pick a range of a year or less."]
        days = {int(d) for d in form.getlist("weekday") if str(d).isdigit() and 0 <= int(d) <= 6}
        if not days:
            return [], ["Tick at least one day of the week."]
        slots = [x for x in form.getlist("slot") if x in set(BOOKING_SLOTS) | {FULL_DAY}]
        if not slots:
            return [], ["Choose at least one slot, or Full Day."]
        if FULL_DAY in slots:
            slots = [FULL_DAY]
        booked_by = _clip(form.get("booked_by"), 120)
        out, day = [], start
        while day <= end:
            if day.weekday() in days:
                out += [(day, slot, booked_by, note, shared_discussed, shared_advance) for slot in slots]
            day += timedelta(days=1)
        return out, []

    def _bulk_plan(rows):
        """Check every row against the calendar (and the rows before it).

        A row for a block that is already there (same organizer) becomes an
        "update" when it brings amounts that differ from the block's."""
        if not rows:
            return []
        lo, hi = min(r[0] for r in rows), max(r[0] for r in rows)
        taken, existing = {}, {}
        for b in GroundBooking.query.filter(GroundBooking.booking_date >= lo,
                                            GroundBooking.booking_date <= hi).all():
            taken.setdefault(b.booking_date, {})[b.slot] = b.booked_by or ""
            existing[(b.booking_date, b.slot)] = b
        plan = []
        for when, slot, by, note, discussed, advance in rows:
            day = taken.setdefault(when, {})
            booking = None
            if slot in day:
                same = (day[slot] or "").strip().lower() == (by or "").strip().lower()
                status = "already" if same else "clash"
                reason = "Already blocked" + ("" if same else f" for {day[slot] or 'someone else'}")
                booking = existing.get((when, slot)) if same else None
                if booking is not None and (
                        (discussed is not None and q2(booking.amount_discussed) != discussed)
                        or (advance is not None and q2(booking.amount_advance) != advance)):
                    status, reason = "update", "Already blocked \u2014 amounts will be updated"
            elif FULL_DAY in day:
                status, reason = "clash", f"Day blocked in full for {day[FULL_DAY] or 'someone else'}"
            elif slot == FULL_DAY and day:
                status, reason = "clash", f"{', '.join(sorted(day))} already blocked"
            else:
                status, reason = "add", ""
                day[slot] = by
            plan.append({"date": when, "slot": slot, "by": by, "note": note, "status": status, "reason": reason,
                         "discussed": discussed, "advance": advance, "booking": booking})
        return plan

    @app.post("/calendar/site-sync")
    @admin_required
    def booking_site_sync():
        target = request.form.get("next")
        if not sitesync.configured():
            flash("The website sync isn't set up on this server (see DEPLOY.md \u2192 Website calendar).", "error")
        else:
            sitesync.trigger(app)
            flash("Syncing the website calendar now. Refresh in a minute to see the result.", "success")
        return _safe_redirect(target, "booking_calendar")

    @app.post("/calendar/bulk/preview")
    @admin_required
    def booking_bulk_preview():
        rows, problems = _bulk_requests(request.form)
        if len(rows) > BULK_LIMIT:
            problems.append(f"That is {len(rows)} blocks; the most at once is {BULK_LIMIT}.")
            rows = []
        plan = _bulk_plan(rows)

        def money(v):
            return "" if v is None else f"{app.config['CURRENCY_SYMBOL']}{fmt_money(v)}"

        return jsonify(
            problems=problems,
            add=sum(1 for p in plan if p["status"] == "add"),
            update=sum(1 for p in plan if p["status"] == "update"),
            rows=[{"date": p["date"].isoformat(), "label": p["date"].strftime("%a %d %b %Y"),
                   "slot": p["slot"], "by": p["by"], "status": p["status"], "reason": p["reason"],
                   "discussed": money(p["discussed"]), "advance": money(p["advance"])}
                  for p in plan],
        )

    @app.post("/calendar/bulk")
    @admin_required
    def booking_bulk():
        target = request.form.get("next")
        rows, problems = _bulk_requests(request.form)
        if problems:
            flash(" ".join(problems), "error")
            return _safe_redirect(target, "booking_calendar")
        if len(rows) > BULK_LIMIT:
            flash(f"That is {len(rows)} blocks; the most at once is {BULK_LIMIT}.", "error")
            return _safe_redirect(target, "booking_calendar")
        plan = _bulk_plan(rows)
        added = [p for p in plan if p["status"] == "add"]
        updated = [p for p in plan if p["status"] == "update"]
        if not added and not updated:
            flash("Nothing new to block: every slot asked for is already blocked.", "error")
            return _safe_redirect(target, "booking_calendar")
        for p in added:
            db.session.add(GroundBooking(booking_date=p["date"], slot=p["slot"], booked_by=p["by"], note=p["note"],
                                         amount_discussed=p["discussed"] or Decimal("0"),
                                         amount_advance=p["advance"] or Decimal("0")))
        for p in updated:
            if p["discussed"] is not None:
                p["booking"].amount_discussed = p["discussed"]
            if p["advance"] is not None:
                p["booking"].amount_advance = p["advance"]
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Someone blocked one of those slots meanwhile. Nothing was saved; please try again.", "error")
            return _safe_redirect(target, "booking_calendar")
        if added:
            _calendar_changed()
        skipped = [p for p in plan if p["status"] not in ("add", "update")]
        parts = []
        if added:
            parts.append(f"Blocked {len(added)} slot{'' if len(added) == 1 else 's'}.")
        if updated:
            parts.append(f"Updated the amounts on {len(updated)} block{'' if len(updated) == 1 else 's'}.")
        if skipped:
            parts.append(f"Skipped {len(skipped)} already blocked.")
        flash(" ".join(parts), "success" if not any(p["status"] == "clash" for p in skipped) else "warning")
        return _safe_redirect(target, "booking_calendar")

    def _remember_unblocked(bookings):
        """Keep what was just unblocked so the day sheet can offer Re-block."""
        kept = [u for u in session.get("unblocked", [])
                if not any(u["date"] == b.booking_date.isoformat() and u["slot"] == b.slot for b in bookings)]
        kept += [{"date": b.booking_date.isoformat(), "slot": b.slot,
                  "by": b.booked_by or "", "note": b.note or "",
                  "discussed": f"{q2(b.amount_discussed):f}", "advance": f"{q2(b.amount_advance):f}",
                  "paid": f"{q2(b.amount_paid):f}"} for b in bookings]
        session["unblocked"] = kept[-12:]

    def _forget_unblocked(when, slots):
        if session.get("unblocked"):
            session["unblocked"] = [u for u in session["unblocked"]
                                    if not (u["date"] == when.isoformat() and u["slot"] in slots)]

    @app.post("/calendar/<int:booking_id>/delete")
    @admin_required
    def booking_delete(booking_id: int):
        booking = db.session.get(GroundBooking, booking_id)
        if booking is None:
            # Already gone (a double click, or unblocked in another tab): nothing to do.
            flash("That slot is already unblocked.", "success")
            return _safe_redirect(request.form.get("next"), "booking_calendar")
        label = f"{booking.slot} on {booking.booking_date.strftime('%d %b %Y')}"
        _remember_unblocked([booking])
        db.session.delete(booking)
        db.session.commit()
        _calendar_changed()
        flash(f"Unblocked {label}.", "success")
        return _safe_redirect(request.form.get("next"), "booking_calendar")

    @app.post("/calendar/day/unblock")
    @admin_required
    def booking_day_unblock():
        """Unblock every slot on one day."""
        target = request.form.get("next")
        try:
            when = _parse_date(request.form.get("booking_date"))
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(target, "booking_calendar")
        bookings = GroundBooking.query.filter_by(booking_date=when).all()
        if not bookings:
            flash(f"Nothing is blocked on {when.strftime('%d %b %Y')}.", "error")
            return _safe_redirect(target, "booking_calendar")
        _remember_unblocked(bookings)
        for b in bookings:
            db.session.delete(b)
        db.session.commit()
        _calendar_changed()
        flash(f"Unblocked the whole day: {when.strftime('%d %b %Y')} ({len(bookings)} block"
              f"{'' if len(bookings) == 1 else 's'}).", "success")
        return _safe_redirect(target, "booking_calendar")

    # ---------------- revenue forecast ----------------

    @app.get("/forecast")
    @login_required
    def revenue_forecast():
        from forecast import YEARS_CHOICES, build_forecast

        years = _safe_years(request.args.get("years"), YEARS_CHOICES)
        fiscal = request.args.get("basis", "fy") != "cal"
        result = build_forecast(years=years, fiscal=fiscal)
        chart = {
            "labels": [m["label"] for m in result["months"]],
            "income": [float(m["income"]) for m in result["months"]],
            "expenses": [float(m["expenses"]) for m in result["months"]],
            "low": [float(m["income_low"]) for m in result["months"]],
            "high": [float(m["income_high"]) for m in result["months"]],
            "status": [m["status"] for m in result["months"]],
            "rent_label": result["rent"]["start"].strftime("%b %Y") if result["rent"]["monthly"] else "",
        }
        return render_template(
            "forecast.html", fc=result, chart=chart, years=years, fiscal=fiscal,
            years_choices=YEARS_CHOICES,
        )

    def _safe_years(raw, choices):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 3
        return value if value in choices else 3

    @app.post("/forecast/rent")
    @admin_required
    def forecast_rent_save():
        from forecast import save_rent_settings

        target = request.form.get("next")
        try:
            amount = Decimal((request.form.get("rent_monthly") or "0").replace(",", "").strip() or "0")
        except (InvalidOperation, ValueError):
            amount = Decimal("-1")
        if not amount.is_finite() or amount < 0 or amount >= Decimal("100000000"):
            flash("Rent must be a number of rupees (0 for no rent).", "error")
            return _safe_redirect(target, "revenue_forecast")
        raw = (request.form.get("rent_start") or "").strip()
        try:
            start = date(int(raw[:4]), int(raw[5:7]), 1)
        except (ValueError, IndexError):
            flash("Choose the month the rent starts.", "error")
            return _safe_redirect(target, "revenue_forecast")
        save_rent_settings(q2(amount), start)
        if amount == 0:
            flash("No ground rent in the forecast.", "success")
        else:
            flash(f"Ground rent set to {app.config['CURRENCY_SYMBOL']}{fmt_money(amount)} a month "
                  f"from {start.strftime('%b %Y')}.", "success")
        return _safe_redirect(target, "revenue_forecast")

    # ---------------- watchmen ----------------

    @app.get("/watchmen")
    @login_required
    def watchmen():
        period = parse_period(request.args)
        settlement = watchman_settlement(period)
        names = {w.id: w.name for w in Watchman.query.all()}
        # The petty-cash breakdown is just the tagged expense entries themselves.
        entries = (
            apply_period(
                Transaction.query.filter(
                    Transaction.kind == EXPENSE, Transaction.watchman_id.isnot(None)
                ),
                period,
            )
            .order_by(Transaction.txn_date.asc(), Transaction.id.asc())
            .all()
        )
        return render_template(
            "watchmen.html",
            settlement=settlement,
            entries=entries,
            watchman_names=names,
            all_watchmen=Watchman.query.order_by(Watchman.sort_order, Watchman.id).all(),
            **_filter_context(period),
        )

    @app.post("/watchmen/salaries")
    @admin_required
    def watchmen_salaries_save():
        """Save the salary-by-month grid. A month left at the default stores nothing."""
        target = request.form.get("next")
        watchmen = {w.id: w for w in Watchman.query.all()}
        changes = []
        try:
            for key, raw in request.form.items():
                m = re.fullmatch(r"pay_(\d+)_(\d{4})-(\d{2})", key)
                if not m:
                    continue
                w = watchmen.get(int(m.group(1)))
                if w is None:
                    continue
                try:
                    month = date(int(m.group(2)), int(m.group(3)), 1)
                except ValueError:
                    continue
                text_value = (raw or "").strip().replace(",", "")
                try:
                    amount = q2(Decimal(text_value)) if text_value else q2(w.monthly_salary)
                except (InvalidOperation, ValueError):
                    raise FormError(f"Salary for {w.name} in {month:%b %Y} must be a number.")
                if not amount.is_finite() or amount < 0 or amount >= Decimal("100000000"):
                    raise FormError(f"Salary for {w.name} in {month:%b %Y} looks wrong \u2014 check it.")
                changes.append((w, month, amount))
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(target, "watchmen")

        existing = {(r.watchman_id, r.month): r for r in WatchmanSalary.query.filter(
            WatchmanSalary.watchman_id.in_([w.id for w, _, _ in changes] or [0])).all()}
        changed = 0
        for w, month, amount in changes:
            row = existing.get((w.id, month))
            if amount == q2(w.monthly_salary):
                if row is not None:
                    db.session.delete(row)  # back to the default
                    changed += 1
            elif row is None:
                db.session.add(WatchmanSalary(watchman_id=w.id, month=month, amount=amount))
                changed += 1
            elif q2(row.amount) != amount:
                row.amount = amount
                changed += 1
        db.session.commit()
        flash("Monthly salaries saved." if changed else "No salary changes to save.", "success")
        return _safe_redirect(target, "watchmen")

    @app.post("/watchmen/save")
    @admin_required
    def watchmen_save():
        rows = Watchman.query.order_by(Watchman.sort_order, Watchman.id).all()
        seen = set()
        try:
            for w in rows:
                name = _clip(request.form.get(f"name_{w.id}"), 120)
                if not name:
                    raise FormError("Watchman names cannot be blank.")
                if name.lower() in seen:
                    raise FormError(f"Duplicate watchman name: {name}")
                seen.add(name.lower())
                raw = (request.form.get(f"salary_{w.id}") or "0").strip().replace(",", "")
                try:
                    salary = Decimal(raw or "0")
                except (InvalidOperation, ValueError):
                    raise FormError(f"Salary for {name} must be a number.")
                if not salary.is_finite() or salary < 0 or salary >= Decimal("100000000"):
                    raise FormError(f"Salary for {name} looks wrong \u2014 check it.")
                w.name = name
                w.monthly_salary = q2(salary)
                w.is_active = request.form.get(f"active_{w.id}") == "on"
        except FormError as exc:
            db.session.rollback()
            flash(str(exc), "error")
            return _safe_redirect(request.form.get("next"), "watchmen")
        try:
            final_names = {w.id: w.name for w in rows}
            for w in rows:
                w.name = f"__bails_tmp_{w.id}__"
            db.session.flush()
            for w in rows:
                w.name = final_names[w.id]
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Those watchman names clash with each other. Please make them unique.", "error")
            return _safe_redirect(request.form.get("next"), "watchmen")
        flash("Watchmen updated.", "success")
        return _safe_redirect(request.form.get("next"), "watchmen")

    @app.get("/partners")
    @login_required
    def partners():
        period = parse_period(request.args)
        summary = totals(period)
        partner_rows = Partner.query.order_by(Partner.sort_order, Partner.id).all()
        active = [p for p in partner_rows if p.is_active]
        ground = ground_settlement()
        paid_by = {r["partner"].id: r["paid"] for r in ground["partner_rows"]}
        has_payments = {pid for (pid,) in db.session.query(GroundPayment.partner_id)
                        .filter(GroundPayment.partner_id.isnot(None)).distinct()}
        return render_template(
            "partners.html",
            summary=summary,
            shares=partner_shares(summary["net"], active),
            all_partners=partner_rows,
            ground=ground,
            paid_by=paid_by,
            has_payments=has_payments,
            **_filter_context(period),
        )

    @app.post("/partners/save")
    @admin_required
    def partners_save():
        partner_rows = Partner.query.order_by(Partner.sort_order, Partner.id).all()
        seen = set()
        try:
            for partner in partner_rows:
                name = _clip(request.form.get(f"name_{partner.id}"), 120)
                if not name:
                    raise FormError("Partner names cannot be blank.")
                if name.lower() in seen:
                    raise FormError(f"Duplicate partner name: {name}")
                seen.add(name.lower())
                raw_equity = (request.form.get(f"equity_{partner.id}") or "0").strip()
                try:
                    equity = Decimal(raw_equity or "0")
                except (InvalidOperation, ValueError):
                    raise FormError(f"Equity for {name} must be a number.")
                if not equity.is_finite() or not (Decimal("0") <= equity <= Decimal("100")):
                    raise FormError(f"Equity for {name} must be between 0 and 100.")
                email = _clip(request.form.get(f"email_{partner.id}"), 255).lower()
                if email:
                    try:
                        mailer.parse_recipients(email)
                    except mailer.MailError:
                        raise FormError(f"Email for {name} is not a valid address.")
                partner.name = name
                partner.equity_pct = equity
                partner.phone = _clip(request.form.get(f"phone_{partner.id}"), 40)
                partner.email = email
                partner.is_active = request.form.get(f"active_{partner.id}") == "on"
        except FormError as exc:
            db.session.rollback()
            flash(str(exc), "error")
            return _safe_redirect(request.form.get("next"), "partners")

        try:
            # Swapping two names would momentarily duplicate one, so stage the
            # rename behind temporary unique values first.
            final_names = {p.id: p.name for p in partner_rows}
            for partner in partner_rows:
                partner.name = f"__bails_tmp_{partner.id}__"
            db.session.flush()
            for partner in partner_rows:
                partner.name = final_names[partner.id]
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Those partner names clash with each other. Please make them unique.", "error")
            return _safe_redirect(request.form.get("next"), "partners")

        total = sum((Decimal(p.equity_pct or 0) for p in partner_rows if p.is_active), Decimal("0"))
        if total != Decimal("100"):
            flash(f"Saved, but active equity totals {total}% — it should be 100%.", "warning")
        else:
            flash("Partners updated.", "success")
        return _safe_redirect(request.form.get("next"), "partners")

    @app.post("/partners/new")
    @admin_required
    def partner_create():
        target = request.form.get("next")
        name = _clip(request.form.get("name"), 120)
        if not name:
            flash("Give the new partner a name.", "error")
            return _safe_redirect(target, "partners")
        if Partner.query.filter(db.func.lower(Partner.name) == name.lower()).first():
            flash(f"There is already a partner called {name}.", "error")
            return _safe_redirect(target, "partners")
        try:
            equity = Decimal((request.form.get("equity") or "0").strip() or "0")
        except (InvalidOperation, ValueError):
            equity = Decimal("-1")
        if not equity.is_finite() or not (Decimal("0") <= equity <= Decimal("100")):
            flash("Equity must be a number between 0 and 100.", "error")
            return _safe_redirect(target, "partners")
        last = db.session.query(db.func.max(Partner.sort_order)).scalar()
        db.session.add(Partner(name=name, equity_pct=equity, is_active=True,
                               sort_order=(last if last is not None else -1) + 1))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash(f"There is already a partner called {name}.", "error")
            return _safe_redirect(target, "partners")
        flash(f"Added {name} at {equity.normalize():f}%. Check the split still totals 100%.", "success")
        return _safe_redirect(target, "partners")

    @app.post("/partners/<int:partner_id>/delete")
    @admin_required
    def partner_delete(partner_id: int):
        partner = db.session.get(Partner, partner_id)
        if partner is None:
            abort(404)
        target = request.form.get("next")
        if GroundPayment.query.filter_by(partner_id=partner.id).first():
            flash(f"{partner.name} has ground payments recorded, so they can't be removed. "
                  f"Turn off Active to stop them sharing profit instead.", "error")
            return _safe_redirect(target, "partners")
        name = partner.name
        db.session.delete(partner)
        db.session.commit()
        flash(f"Removed {name}. Check the split still totals 100%.", "success")
        return _safe_redirect(target, "partners")

    # ---------------- transaction writes ----------------

    @app.post("/transactions/new")
    @admin_required
    def transaction_create():
        try:
            payload = _txn_from_form(request.form)
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(request.form.get("next"))
        db.session.add(Transaction(**payload))
        db.session.commit()
        noun = "Income" if payload["kind"] == INCOME else "Expense"
        flash(f"{noun} of {app.config['CURRENCY_SYMBOL']}{fmt_money(payload['amount'])} recorded.", "success")
        return _safe_redirect(request.form.get("next"))

    @app.post("/transactions/<int:txn_id>/edit")
    @admin_required
    def transaction_update(txn_id: int):
        txn = db.session.get(Transaction, txn_id)
        if txn is None:
            abort(404)
        try:
            payload = _txn_from_form(request.form)
        except FormError as exc:
            flash(str(exc), "error")
            return _safe_redirect(request.form.get("next"))
        for key, value in payload.items():
            setattr(txn, key, value)
        db.session.commit()
        flash("Entry updated.", "success")
        return _safe_redirect(request.form.get("next"))

    @app.post("/transactions/<int:txn_id>/delete")
    @admin_required
    def transaction_delete(txn_id: int):
        txn = db.session.get(Transaction, txn_id)
        if txn is None:
            abort(404)
        db.session.delete(txn)
        db.session.commit()
        flash("Entry deleted.", "success")
        return _safe_redirect(request.form.get("next"))

    # ---------------- excel / csv export ----------------

    XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def _workbook_bytes(period, calendar_only=False):
        import io
        from exporter import build_calendar_workbook, build_workbook

        builder = build_calendar_workbook if calendar_only else build_workbook
        workbook = builder(period, generated_at=datetime.now(timezone.utc))
        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def _download(payload, mimetype, filename):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        return Response(payload, mimetype=mimetype, headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(payload)),
        })

    @app.get("/export.xlsx")
    @login_required
    def export_xlsx():
        period = parse_period(request.args)
        return _download(_workbook_bytes(period), XLSX_MIME, _export_filename(period))

    @app.get("/export.csv")
    @login_required
    def export_csv():
        from exporter import ledger_csv

        period = parse_period(request.args)
        return _download(ledger_csv(period), "text/csv; charset=utf-8", _export_filename(period, ext="csv"))

    @app.get("/export/calendar.xlsx")
    @login_required
    def export_calendar_xlsx():
        period = parse_period(request.args)
        return _download(_workbook_bytes(period, calendar_only=True), XLSX_MIME,
                         _export_filename(period, prefix="BailsCalendar"))

    @app.get("/export/calendar.csv")
    @login_required
    def export_calendar_csv():
        from exporter import calendar_csv

        period = parse_period(request.args)
        return _download(calendar_csv(period), "text/csv; charset=utf-8",
                         _export_filename(period, prefix="BailsCalendar", ext="csv"))

    @app.get("/export/preview")
    @login_required
    def export_preview():
        """The figures the Export / Send mail dialogs show for the chosen period."""
        period = parse_period(request.args)
        summary = totals(period)
        cur = app.config["CURRENCY_SYMBOL"]
        bookings = booking_summary(period.start, period.end)
        return jsonify(
            label=period.label,
            kind=period.kind,
            opening=f"{cur}{fmt_money(period_opening(period))}",
            income=f"{cur}{fmt_money(summary['income'])}",
            expense=f"{cur}{fmt_money(summary['expense'])}",
            net=f"{cur}{fmt_money(summary['net'])}",
            net_label=net_label(period.kind, summary["net"]),
            closing=f"{cur}{fmt_money(balance_as_of(period.end))}",
            count=summary["count"],
            days_blocked=bookings["days_blocked"],
            full_days=bookings["full_days"],
            blocked_slots=bookings["blocked_slots"],
            files={
                "ledger_xlsx": _export_filename(period),
                "ledger_csv": _export_filename(period, ext="csv"),
                "calendar_xlsx": _export_filename(period, prefix="BailsCalendar"),
                "calendar_csv": _export_filename(period, prefix="BailsCalendar", ext="csv"),
            },
        )

    def _drive_target():
        """The configured mirror folder, or None when it is not usable."""
        folder = app.config.get("DRIVE_EXPORT_DIR", "")
        if not folder:
            return None
        folder = os.path.abspath(os.path.expanduser(folder))
        if not os.path.isdir(folder):
            return None
        return folder

    @app.post("/export/drive")
    @admin_required
    def export_to_drive():
        """Write the workbook into the mirror folder, replacing the file in place."""
        folder = _drive_target()
        if folder is None:
            flash("No sync folder is configured. Set DRIVE_EXPORT_DIR to a Google "
                  "Drive folder on this machine.", "error")
            return _safe_redirect(request.form.get("next"))

        period = parse_period(request.args if request.method == "GET" else request.form)
        filename = os.path.basename(app.config.get("DRIVE_EXPORT_FILENAME") or "BailsLedgerBook.xlsx")
        if not filename.endswith(".xlsx"):
            filename += ".xlsx"
        destination = os.path.join(folder, filename)

        try:
            payload = _workbook_bytes(period)
            # Write to a temp file in the same folder, then move it into place, so
            # Drive never uploads a half-written workbook.
            temporary = destination + ".part"
            with open(temporary, "wb") as handle:
                handle.write(payload)
            os.replace(temporary, destination)
        except OSError as exc:
            app.logger.warning("drive export failed: %s", exc)
            flash(f"Could not write to the sync folder: {exc.strerror or exc}", "error")
            return _safe_redirect(request.form.get("next"))

        size_kb = max(1, len(payload) // 1024)
        flash(f"Saved {filename} ({size_kb} KB) to the sync folder \u2014 "
              f"Google Drive will upload it shortly.", "success")
        return _safe_redirect(request.form.get("next"))

    # ---------------- email ----------------

    def _mail_draft(period) -> dict:
        """Subject and body written from the figures for the chosen period.

        Same wording as the iPhone app. The ground calendar is in the attached
        workbook only, not in the body.
        """
        cur = app.config["CURRENCY_SYMBOL"]
        summary = totals(period)
        partners = Partner.query.filter_by(is_active=True).order_by(Partner.sort_order, Partner.id).all()
        shares = partner_shares(summary["net"], partners)
        opening = period_opening(period)
        closing = balance_as_of(period.end)
        tag = PERIOD_TAGS.get(period.kind, "Custom")
        noun = {"all": "all-time"}.get(period.kind, tag.lower())

        def money(value):
            return f"{cur}{fmt_money(value)}"

        margin = f" ({summary['margin']}% margin)" if summary["margin"] is not None else ""
        lines = [
            "Hello,",
            "",
            f"Please find attached the Bail's Cricket Ground {noun} ledger for {period.label}.",
            "",
            f"Summary \u2014 {period.label}",
            f"\u2022 Opening balance: {money(opening)}",
            f"\u2022 Income (credit): {money(summary['income'])}",
            f"\u2022 Expenses (debit): {money(summary['expense'])}",
            f"\u2022 {net_label(period.kind, summary['net'])}: {money(summary['net'])}{margin}",
            f"\u2022 Closing balance: {money(closing)}",
            f"\u2022 Entries: {summary['count']}",
        ]
        months = period_months(period)
        if len(months) >= 2:
            lines += ["", "Month by month (opening \u2192 closing)"]
            lines += [f"\u2022 {m['label']}: {money(m['opening'])} \u2192 {money(m['closing'])}" for m in months]
        if shares["rows"]:
            lines += ["", "Partner share of loss" if summary["net"] < 0 else "Partner profit share"]
            for row in shares["rows"]:
                lines.append(f"\u2022 {row['name']} ({row['equity'].normalize():f}%): {money(row['share'])}")

        filename = _export_filename(period)
        lines += [
            "",
            f"The attached spreadsheet ({filename}) has the summary, every transaction with its "
            "running balance, and month-by-month balances.",
            "",
            "Regards,",
            "Bail's Cricket Ground Ledger",
        ]
        label = "All time" if period.kind == "all" else tag
        return {
            "subject": f"Bails Cricket Ground \u00b7 {label} ledger & calendar \u00b7 {period.label}",
            "body": "\n".join(lines),
            "filename": filename,
        }

    def _saved_recipients() -> list:
        return [m.email for m in MailRecipient.query.order_by(MailRecipient.sort_order, MailRecipient.id)]

    @app.get("/mail/draft")
    @admin_required
    def mail_draft():
        period = parse_period(request.args)
        return jsonify(label=period.label, recipients=_saved_recipients(),
                       defaults=DEFAULT_MAIL_RECIPIENTS, **_mail_draft(period))

    @app.post("/mail/send")
    @admin_required
    def mail_send():
        target = request.form.get("next")
        period = parse_period(request.form)
        try:
            recipients = mailer.parse_recipients(request.form.get("recipients"))
        except mailer.MailError as exc:
            flash(str(exc), "error")
            return _safe_redirect(target)
        if not recipients:
            flash("Add at least one email address.", "error")
            return _safe_redirect(target)

        draft = _mail_draft(period)
        subject = _clip(request.form.get("subject"), 200) or draft["subject"]
        body = (request.form.get("body") or "").strip()[:20000] or draft["body"]

        if request.form.get("remember") == "on" and recipients != _saved_recipients():
            MailRecipient.query.delete()
            for index, address in enumerate(recipients):
                db.session.add(MailRecipient(email=address, sort_order=index))
            db.session.commit()

        if not mailer.transport():
            flash("Email isn't set up on this server yet, so nothing was sent. "
                  "Use \u201cOpen in Gmail\u201d, or see DEPLOY.md to set it up.", "error")
            return _safe_redirect(target)
        try:
            message = mailer.build_message(recipients, subject, body,
                                           _workbook_bytes(period), draft["filename"])
            mailer.deliver(message)
        except mailer.MailError as exc:
            app.logger.warning("mail send failed: %s", exc)
            flash(f"Email not sent: {exc}", "error")
            return _safe_redirect(target)
        flash(f"Emailed the {period.label} ledger to {', '.join(recipients)}.", "success")
        return _safe_redirect(target)

    # ---------------- backup ----------------

    @app.get("/admin/backup.json")
    @admin_required
    def admin_backup():
        """Download a portable snapshot: the whole database, or one period.

        With no period (or "All time") it is a full backup of every table. With
        a month/quarter/year/custom range it holds just that range's entries
        and calendar bookings, and restoring it replaces only that range.

        Works the same on SQLite and Postgres: it reads every row through the
        ORM rather than copying a file. Restore with restore_backup.py or the
        Restore button.
        """
        import json
        from backup import build_backup, build_period_backup

        period = parse_period(request.args) if request.args.get("period") else None
        if request.args.get("full") or (period is not None and not (period.start and period.end)):
            period = None  # all time, an open-ended custom range, or "full backup" asked for
        now = datetime.now(timezone.utc)
        stamp = date.today().isoformat()
        if period is None:
            snapshot = build_backup(generated_at=now)
            filename = f"bails-ledger-backup-{stamp}.json"
        else:
            snapshot = build_period_backup(period, generated_at=now)
            filename = f"bails-ledger-backup-{file_label(period)}-{stamp}.json"
        payload = json.dumps(snapshot, indent=2, ensure_ascii=False)
        return Response(
            payload,
            mimetype="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(payload.encode("utf-8"))),
            },
        )

    @app.post("/admin/restore")
    @admin_required
    def admin_restore():
        """Replace the whole database from an uploaded backup JSON file.

        Destructive and admin-only, so it is gated three ways: the admin role,
        a type-the-word confirmation, and restore_backup()'s own all-or-nothing
        transaction (a bad file changes nothing).
        """
        import json
        from backup import restore_backup

        target = request.form.get("next")
        if (request.form.get("confirm") or "").strip().upper() != "RESTORE":
            flash("Type RESTORE to confirm before restoring.", "error")
            return _safe_redirect(target)

        upload = request.files.get("backup_file")
        if upload is None or not upload.filename:
            flash("Choose a backup .json file to restore.", "error")
            return _safe_redirect(target)

        raw = upload.read()
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            flash("That file is not valid JSON \u2014 is it a ledger backup?", "error")
            return _safe_redirect(target)

        try:
            counts = restore_backup(data)
        except ValueError as exc:
            db.session.rollback()
            flash(f"Restore failed: {exc} Nothing was changed.", "error")
            return _safe_redirect(target)
        except Exception as exc:  # pragma: no cover - defensive
            db.session.rollback()
            app.logger.warning("restore failed: %s", exc)
            flash("Restore failed. Nothing was changed.", "error")
            return _safe_redirect(target)

        _calendar_changed()
        if counts.get("scope"):
            flash(
                f"Restored {counts['scope']}: {counts['transactions']} transactions and "
                f"{counts['ground_bookings']} calendar bookings. Other periods were not touched.",
                "success",
            )
        else:
            flash(
                f"Restored {counts['transactions']} transactions, {counts['partners']} partners "
                f"and {counts.get('watchmen', 0)} watchmen from the backup.",
                "success",
            )
        return _safe_redirect(target)

    # ---------------- ops ----------------

    @app.get("/healthz")
    def healthz():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify(status="ok"), 200
        except Exception:  # pragma: no cover - surfaced to the platform probe
            return jsonify(status="degraded"), 503

    @app.errorhandler(CSRFError)
    def csrf_expired(_):
        """A stale or missing token should send the operator back, not 400."""
        flash("That form expired or could not be verified. Please try again.", "error")
        target = request.form.get("next") or request.referrer
        if target and urlsplit(target).netloc in ("", urlsplit(request.url_root).netloc):
            return _safe_redirect(urlsplit(target).path or "/"), 400
        return redirect(url_for("dashboard" if session.get("authed") else "login")), 400

    @app.errorhandler(403)
    def forbidden(_):
        return render_template(
            "error.html", code=403,
            message="Partner access is view-only. Sign in as Admin to add, edit or delete entries.",
        ), 403

    @app.errorhandler(413)
    def too_large(_):
        flash("That file is too large to be a ledger backup.", "error")
        return redirect(url_for("dashboard") if session.get("authed") else url_for("login")), 413

    @app.errorhandler(404)
    def not_found(_):
        return render_template("error.html", code=404,
                              message="That page does not exist."), 404

    @app.errorhandler(500)
    def server_error(_):  # pragma: no cover
        db.session.rollback()
        return render_template("error.html", code=500,
                               message="Something went wrong on our side."), 500


app = create_app()

if __name__ == "__main__":
    app.run(debug=bool(os.environ.get("FLASK_DEBUG")), port=int(os.environ.get("PORT", 5000)))
