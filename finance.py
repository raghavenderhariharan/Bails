"""Period filtering, aggregation and partner-share maths.

All money is handled as ``Decimal`` end to end and rounded only at the final
presentation/allocation step, so totals never drift.
"""
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy import case, func, or_

from models import EXPENSE, INCOME, Setting, Transaction, db

TWOPLACES = Decimal("0.01")
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def q2(value) -> Decimal:
    """Round to 2 decimal places, half-up (what people expect for money)."""
    return Decimal(value or 0).quantize(TWOPLACES, rounding=ROUND_HALF_UP)


def fmt_money(value) -> str:
    """Format a number with Indian digit grouping: 1234567.5 -> '12,34,567.50'."""
    amount = q2(value)
    negative = amount < 0
    if negative:
        amount = -amount
    whole, _, frac = f"{amount:.2f}".partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    out = f"{whole}.{frac}" if frac != "00" else whole
    return f"-{out}" if negative else out


# --------------------------------------------------------------------------- #
# Period filter
# --------------------------------------------------------------------------- #

PERIOD_KINDS = ("month", "quarter", "year", "all", "custom")


@dataclass(frozen=True)
class Period:
    kind: str
    start: Optional[date]
    end: Optional[date]
    label: str
    # Echoed back into links and the filter form so the choice survives navigation.
    params: dict

    def query_args(self, **overrides) -> dict:
        merged = {"period": self.kind, **self.params}
        merged.update(overrides)
        return merged


def _month_end(year: int, month: int) -> date:
    return date(year, month, monthrange(year, month)[1])


def _safe_int(raw, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _parse_iso(raw) -> Optional[date]:
    try:
        return date.fromisoformat(str(raw).strip())
    except (TypeError, ValueError):
        return None


def data_bounds():
    """Earliest and latest transaction dates, or (None, None) when empty."""
    row = db.session.query(func.min(Transaction.txn_date), func.max(Transaction.txn_date)).one()
    return row[0], row[1]


def default_anchor() -> date:
    """Anchor the default view on the newest data, falling back to today."""
    _, latest = data_bounds()
    return latest or date.today()


def parse_period(args) -> Period:
    """Build a Period from request query args, tolerating any bad input."""
    anchor = default_anchor()
    kind = (args.get("period") or "month").strip().lower()
    if kind not in PERIOD_KINDS:
        kind = "month"

    if kind == "month":
        raw = (args.get("month") or "").strip()
        year, month = anchor.year, anchor.month
        if len(raw) == 7 and raw[4] == "-":
            year = _safe_int(raw[:4], year)
            month = _safe_int(raw[5:7], month)
        if not 1 <= month <= 12:
            month = anchor.month
        year = min(max(year, 1970), 2200)
        start, end = date(year, month, 1), _month_end(year, month)
        return Period(kind, start, end, f"{MONTH_NAMES[month - 1]} {year}", {"month": f"{year:04d}-{month:02d}"})

    if kind == "quarter":
        year = min(max(_safe_int(args.get("year"), anchor.year), 1970), 2200)
        quarter = _safe_int(args.get("quarter"), (anchor.month - 1) // 3 + 1)
        if not 1 <= quarter <= 4:
            quarter = (anchor.month - 1) // 3 + 1
        first = 3 * (quarter - 1) + 1
        start, end = date(year, first, 1), _month_end(year, first + 2)
        label = f"Q{quarter} {year} ({MONTH_NAMES[first - 1]}–{MONTH_NAMES[first + 1]})"
        return Period(kind, start, end, label, {"year": str(year), "quarter": str(quarter)})

    if kind == "year":
        year = min(max(_safe_int(args.get("year"), anchor.year), 1970), 2200)
        return Period(kind, date(year, 1, 1), date(year, 12, 31), f"Year {year}", {"year": str(year)})

    if kind == "custom":
        start = _parse_iso(args.get("from"))
        end = _parse_iso(args.get("to"))
        if start and end and start > end:
            start, end = end, start
        if not start and not end:
            # Stay in the custom branch with no bounds so the From/To inputs
            # actually render; downgrading to a month would make the custom
            # range unreachable from the UI.
            return Period(kind, None, None, "All dates \u2014 pick a range", {"from": "", "to": ""})
        lo = start.isoformat() if start else ""
        hi = end.isoformat() if end else ""
        if start and end:
            label = f"{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}"
        elif start:
            label = f"From {start.strftime('%d %b %Y')}"
        else:
            label = f"Up to {end.strftime('%d %b %Y')}"
        return Period(kind, start, end, label, {"from": lo, "to": hi})

    return Period("all", None, None, "All time", {})


def apply_period(query, period: Period):
    if period.start:
        query = query.filter(Transaction.txn_date >= period.start)
    if period.end:
        query = query.filter(Transaction.txn_date <= period.end)
    return query


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #

def opening_balance() -> Decimal:
    return q2(Setting.get("opening_balance", "0") or "0")


def totals(period: Period) -> dict:
    """Income, expense and net for a period, computed in one query."""
    rows = (
        apply_period(db.session.query(Transaction.kind, func.sum(Transaction.amount)), period)
        .group_by(Transaction.kind)
        .all()
    )
    by_kind = {kind: q2(total) for kind, total in rows}
    income = by_kind.get(INCOME, Decimal("0"))
    expense = by_kind.get(EXPENSE, Decimal("0"))
    count = apply_period(db.session.query(func.count(Transaction.id)), period).scalar() or 0
    return {
        "income": income,
        "expense": expense,
        "net": q2(income - expense),
        "count": count,
        "margin": q2((income - expense) / income * 100) if income > 0 else None,
    }


def balance_as_of(day: Optional[date]) -> Decimal:
    """Opening balance plus every signed transaction up to and including ``day``."""
    query = db.session.query(
        func.coalesce(func.sum(case((Transaction.kind == INCOME, Transaction.amount), else_=-Transaction.amount)), 0)
    )
    if day:
        query = query.filter(Transaction.txn_date <= day)
    return q2(opening_balance() + q2(query.scalar()))


def period_opening(period: Period) -> Decimal:
    """Balance brought forward into a period (the closing balance of the day before)."""
    if period.start:
        return balance_as_of(period.start - timedelta(days=1))
    return opening_balance()


def category_breakdown(period: Period, kind: str, limit: int = 8) -> list:
    """Totals per category for one kind, largest first, tail folded into 'Other'."""
    rows = (
        apply_period(
            db.session.query(Transaction.category, func.sum(Transaction.amount)).filter(Transaction.kind == kind),
            period,
        )
        .group_by(Transaction.category)
        .order_by(func.sum(Transaction.amount).desc())
        .all()
    )
    items = [{"label": (cat or "Uncategorised"), "amount": q2(total)} for cat, total in rows]
    if len(items) > limit:
        head, tail = items[: limit - 1], items[limit - 1 :]
        head.append({"label": f"Other ({len(tail)} categories)", "amount": q2(sum(i["amount"] for i in tail))})
        items = head
    return items


def _month_index(day: date) -> int:
    """Months since year 0, so window arithmetic never has to special-case December."""
    return day.year * 12 + (day.month - 1)


def _from_month_index(index: int):
    year, month = divmod(index, 12)
    return year, month + 1


def monthly_series(start_year: int, start_month: int, months: int = 12) -> list:
    """Income/expense/net per month for ``months`` starting at the given month."""
    start_index = start_year * 12 + (start_month - 1)
    end_year, end_month = _from_month_index(start_index + months - 1)
    window_start = date(start_year, start_month, 1)
    window_end = _month_end(end_year, end_month)

    rows = (
        db.session.query(Transaction.txn_date, Transaction.kind, Transaction.amount)
        .filter(Transaction.txn_date >= window_start, Transaction.txn_date <= window_end)
        .all()
    )
    buckets = {}
    for txn_date, kind, amount in rows:
        key = (txn_date.year, txn_date.month)
        slot = buckets.setdefault(key, {"income": Decimal("0"), "expense": Decimal("0")})
        slot["income" if kind == INCOME else "expense"] += Decimal(amount or 0)

    series = []
    for offset in range(months):
        yy, mm = _from_month_index(start_index + offset)
        slot = buckets.get((yy, mm), {"income": Decimal("0"), "expense": Decimal("0")})
        income, expense = q2(slot["income"]), q2(slot["expense"])
        series.append(
            {
                "key": f"{yy:04d}-{mm:02d}",
                "label": f"{MONTH_NAMES[mm - 1]} {str(yy)[2:]}",
                "full_label": f"{MONTH_NAMES[mm - 1]} {yy}",
                "income": income,
                "expense": expense,
                "net": q2(income - expense),
            }
        )
    return series


def monthly_trend(end_day: Optional[date] = None, months: int = 12) -> list:
    """The ``months`` window ENDING at ``end_day`` (trailing view)."""
    anchor = end_day or default_anchor()
    start_year, start_month = _from_month_index(_month_index(anchor) - (months - 1))
    return monthly_series(start_year, start_month, months)


def trend_window(period: "Period", months: int = 12) -> dict:
    """The 12-month window the dashboard chart should show.

    Anchored at the first month that actually has entries, so a ledger that
    begins in Oct 2026 opens on Oct 2026 rather than on eleven empty columns.
    Once the ledger (or the selected period) runs past that window, the window
    rolls forward to end on the month in view, so the chart stays current.
    """
    first, last = data_bounds()
    focus = period.end or last or date.today()
    focus_index = _month_index(focus)

    if first is None:
        # No entries yet: show the month in view plus the eleven before it.
        start_index = focus_index - (months - 1)
    else:
        start_index = _month_index(first)
        if focus_index > start_index + months - 1:
            start_index = focus_index - (months - 1)
        # Never start after the month in view (e.g. a filter set before the data).
        start_index = min(start_index, focus_index)

    start_year, start_month = _from_month_index(start_index)
    series = monthly_series(start_year, start_month, months)
    # Each month opens on the previous month's closing balance.
    running = balance_as_of(date(start_year, start_month, 1) - timedelta(days=1))
    for month in series:
        month["opening"] = running
        running = q2(running + month["net"])
        month["closing"] = running
    return {
        "series": series,
        "start_label": series[0]["full_label"],
        "end_label": series[-1]["full_label"],
        "label": f"{series[0]['full_label']} \u2013 {series[-1]['full_label']}",
    }


# --------------------------------------------------------------------------- #
# Partner shares
# --------------------------------------------------------------------------- #

def partner_shares(net: Decimal, partners: list) -> dict:
    """Split ``net`` across partners by equity, with the rounding remainder
    given to the largest stake so the parts always re-sum to the whole.
    """
    net = q2(net)
    equity_total = sum((Decimal(p.equity_pct or 0) for p in partners), Decimal("0"))
    rows = []
    for partner in partners:
        equity = Decimal(partner.equity_pct or 0)
        share = q2(net * equity / Decimal("100")) if equity_total else Decimal("0")
        rows.append({"partner": partner, "name": partner.name, "equity": equity, "share": share})

    allocated = sum((r["share"] for r in rows), Decimal("0"))
    remainder = q2(net - allocated)
    if rows and remainder != 0 and equity_total == Decimal("100"):
        # Hand the sub-paisa remainder to the biggest stake (stable tie-break by name).
        target = max(rows, key=lambda r: (r["equity"], r["name"]))
        target["share"] = q2(target["share"] + remainder)
        allocated = q2(allocated + remainder)

    return {
        "rows": rows,
        "equity_total": q2(equity_total),
        "allocated": q2(allocated),
        "unallocated": q2(net - allocated),
        "balanced": q2(equity_total) == Decimal("100.00"),
        "net": net,
    }


# --------------------------------------------------------------------------- #
# Watchman salary settlement
# --------------------------------------------------------------------------- #

def months_in_period(period: Period) -> int:
    """Whole calendar months a period spans (minimum 1).

    Salary is monthly, so a quarter is 3 months of salary, a year is 12, and so
    on. ``all`` time is measured across the data that exists.
    """
    return len(period_month_starts(period))


def period_month_starts(period: Period) -> list:
    """The first day of every month the period touches (at least one).
    Open-ended periods run across the data that exists."""
    start, end = period.start, period.end
    if start is None or end is None:
        first, last = data_bounds()
        start = start or first
        end = end or last
        if start is None or end is None:
            today = date.today()
            return [date(today.year, today.month, 1)]
    if start > end:
        start, end = end, start
    out = []
    for index in range(_month_index(start), _month_index(end) + 1):
        yy, mm = _from_month_index(index)
        out.append(date(yy, mm, 1))
    return out


def salary_grid(watchmen: list, months: list) -> dict:
    """{(watchman_id, month): (amount, is_override)} for each watchman and month."""
    from models import WatchmanSalary

    overrides = {}
    if watchmen and months:
        rows = WatchmanSalary.query.filter(
            WatchmanSalary.watchman_id.in_([w.id for w in watchmen]),
            WatchmanSalary.month >= months[0], WatchmanSalary.month <= months[-1]).all()
        overrides = {(r.watchman_id, r.month): q2(r.amount) for r in rows}
    grid = {}
    for w in watchmen:
        for m in months:
            if (w.id, m) in overrides:
                grid[(w.id, m)] = (overrides[(w.id, m)], True)
            else:
                grid[(w.id, m)] = (q2(w.monthly_salary), False)
    return grid


def watchman_settlement(period: Period) -> dict:
    """Per-watchman salary, petty cash for the period, and net payable.

    Salary is added up month by month: each month uses that month's salary if
    one was set, otherwise the watchman's default. Petty cash is any
    **expense** transaction tagged to a watchman (``Transaction.watchman_id``),
    entered from the Expenses tab.
    """
    from sqlalchemy import func

    from models import Watchman

    month_starts = period_month_starts(period)
    months = len(month_starts)
    watchmen = Watchman.query.filter_by(is_active=True).order_by(
        Watchman.sort_order, Watchman.id
    ).all()
    grid = salary_grid(watchmen, month_starts)

    # Sum tagged expenses per watchman within the period, in one query.
    totals_query = apply_period(
        db.session.query(
            Transaction.watchman_id, func.coalesce(func.sum(Transaction.amount), 0)
        ).filter(Transaction.kind == EXPENSE, Transaction.watchman_id.isnot(None)),
        period,
    )
    petty_by_watchman = {
        wid: q2(total) for wid, total in totals_query.group_by(Transaction.watchman_id).all()
    }

    rows = []
    salary_total = petty_total = net_total = Decimal("0")
    for w in watchmen:
        monthly = q2(w.monthly_salary)
        by_month = [grid[(w.id, m)] for m in month_starts]
        salary = q2(sum((amount for amount, _ in by_month), Decimal("0")))
        petty = petty_by_watchman.get(w.id, Decimal("0"))
        net = q2(salary - petty)
        rows.append(
            {
                "watchman": w,
                "name": w.name,
                "monthly_salary": monthly,
                "varies": len({amount for amount, _ in by_month}) > 1 or any(o for _, o in by_month),
                "salary": salary,
                "petty": petty,
                "net": net,
            }
        )
        salary_total += salary
        petty_total += petty
        net_total += net

    return {
        "rows": rows,
        "months": months,
        "month_starts": month_starts,
        "grid": grid,
        "salary_total": q2(salary_total),
        "petty_total": q2(petty_total),
        "net_total": q2(net_total),
    }


# --------------------------------------------------------------------------- #
# Ground purchase ledger (seller / partner / payment detail)
# --------------------------------------------------------------------------- #
LEASE_VALUE_KEY = "ground_lease_value"


def lease_value() -> Decimal:
    return q2(Setting.get(LEASE_VALUE_KEY, "0") or "0")


def ground_settlement() -> dict:
    """The whole ground-purchase picture, all derived from the payments.

    Payments are the single source of truth: each adds to one ex-partner's
    received total and one current partner's contributed total, so
    ``paid_to_ex`` and ``paid_by_partners`` always equal the payment total.
    """
    from sqlalchemy import func

    from models import ExPartner, GroundPayment, Partner

    lease = lease_value()

    ex_partners = ExPartner.query.order_by(ExPartner.sort_order, ExPartner.id).all()
    partners = Partner.query.order_by(Partner.sort_order, Partner.id).all()
    payments = (
        GroundPayment.query.order_by(GroundPayment.txn_date, GroundPayment.id).all()
    )

    # Sum payments grouped by seller and by paying partner, each in one query.
    def _sum_by(column):
        rows = (
            db.session.query(column, func.coalesce(func.sum(GroundPayment.amount), 0))
            .group_by(column)
            .all()
        )
        return {key: q2(total) for key, total in rows if key is not None}

    paid_to = _sum_by(GroundPayment.ex_partner_id)
    paid_by = _sum_by(GroundPayment.partner_id)

    ex_rows = []
    for ex in ex_partners:
        closing = q2(ex.closing_amount)
        paid = paid_to.get(ex.id, Decimal("0"))
        ex_rows.append({
            "ex": ex, "name": ex.name, "account_number": ex.account_number,
            "share": Decimal(ex.share_pct or 0),
            "closing": closing, "paid": paid, "remaining": q2(closing - paid),
        })

    equity_total = sum((Decimal(p.equity_pct or 0) for p in partners), Decimal("0"))
    partner_rows = []
    for p in partners:
        equity = Decimal(p.equity_pct or 0)
        split = q2(lease * equity / Decimal("100")) if lease else Decimal("0")
        paid = paid_by.get(p.id, Decimal("0"))
        partner_rows.append({
            "partner": p, "name": p.name, "equity": equity,
            "split": split, "paid": paid, "remaining": q2(split - paid),
        })

    closing_total = q2(sum((r["closing"] for r in ex_rows), Decimal("0")))
    share_total = q2(sum((r["share"] for r in ex_rows), Decimal("0")))
    split_total = q2(sum((r["split"] for r in partner_rows), Decimal("0")))
    paid_total = q2(sum((q2(p.amount) for p in payments), Decimal("0")))

    return {
        "lease": lease,
        "ex_rows": ex_rows,
        "partner_rows": partner_rows,
        "payments": payments,
        "closing_total": closing_total,
        "split_total": split_total,
        "paid_total": paid_total,
        "remaining_total": q2(lease - paid_total),
        # Tally checks (the paid side always balances by construction).
        "closing_matches_lease": closing_total == lease,
        "split_matches_lease": split_total == lease,
        "equity_total": q2(equity_total),
        "equity_balanced": q2(equity_total) == Decimal("100.00"),
        # Sellers' shareholding in the ground.
        "share_total": share_total,
        "shares_balanced": share_total == Decimal("100.00"),
        # One flag for the summary tile.
        "tally_ok": (closing_total == lease
                     and q2(sum((r["split"] for r in partner_rows), Decimal("0"))) == lease
                     and share_total == Decimal("100.00")
                     and q2(equity_total) == Decimal("100.00")),
    }


# --------------------------------------------------------------------------- #
# Ground calendar
# --------------------------------------------------------------------------- #

def booking_summary(start: Optional[date], end: Optional[date]) -> dict:
    """Calendar bookings in a date range (open ends allowed), in day/slot order,
    with the counts the calendar page, the export and the email all show."""
    from models import BOOKING_SLOTS, FULL_DAY, GroundBooking

    query = GroundBooking.query
    if start:
        query = query.filter(GroundBooking.booking_date >= start)
    if end:
        query = query.filter(GroundBooking.booking_date <= end)
    # Full Day first, then slots in time-of-day order ("2:30 PM" sorts before "7:00 AM" as text).
    slot_order = {s: i for i, s in enumerate(BOOKING_SLOTS)}
    bookings = sorted(query.all(), key=lambda b: (b.booking_date, slot_order.get(b.slot, -1)))

    by_day = {}
    for b in bookings:
        by_day.setdefault(b.booking_date, set()).add(b.slot)
    full = {d for d, taken in by_day.items() if FULL_DAY in taken or set(BOOKING_SLOTS) <= taken}
    return {
        "bookings": bookings,
        "by_day": by_day,
        "full_days": len(full),
        "full_day_dates": full,
        "days_blocked": len(by_day),
        "blocked_slots": sum(len(BOOKING_SLOTS) if b.slot == FULL_DAY else 1 for b in bookings),
        "slots_per_day": len(BOOKING_SLOTS),
    }


# --------------------------------------------------------------------------- #
# Labels shared by the dashboard, exports and the email (same wording as the
# iPhone app, so the two never disagree).
# --------------------------------------------------------------------------- #

PERIOD_TAGS = {"month": "Monthly", "quarter": "Quarterly", "year": "Yearly",
               "all": "All time", "custom": "Custom"}
# The word used in file names: BailsLedger-Monthly-Oct-2026.xlsx
FILE_KINDS = {"month": "Monthly", "quarter": "Quarterly", "year": "Yearly",
              "all": "All", "custom": "Custom"}


def net_label(kind: str, net) -> str:
    """'Net Profit (Monthly)', or 'Net Loss (Quarterly)' when the period lost money."""
    word = "Loss" if Decimal(net or 0) < 0 else "Profit"
    return f"Net {word} ({PERIOD_TAGS.get(kind, 'Custom')})"


def file_label(period: Period) -> str:
    """The period label made filename-safe: 'Q4 2026 (Oct–Dec)' -> 'Q4-2026-Oct-Dec'."""
    import re

    return re.sub(r"[^A-Za-z0-9]+", "-", period.label).strip("-") or "All-time"


def file_stem(prefix: str, period: Period) -> str:
    """'BailsLedger-Monthly-Oct-2026', 'BailsCalendar-Quarterly-Q4-2026-Oct-Dec'."""
    return f"{prefix}-{FILE_KINDS.get(period.kind, 'Custom')}-{file_label(period)}"


def period_months(period: Period) -> list:
    """Month-by-month balances inside a period (the dashboard card and the
    Excel "Month by month" table).

    The first month opens on the balance brought forward into the period; each
    later month opens on the previous month's closing. Open-ended periods
    cover the months from the first to the last entry. A custom range that
    starts or ends mid-month counts only the range's own entries.
    """
    start, end = period.start, period.end
    first, last = data_bounds()
    start = start or first
    end = end or last
    if start is None or end is None or start > end:
        return []

    rows = (
        db.session.query(Transaction.txn_date, Transaction.kind, Transaction.amount)
        .filter(Transaction.txn_date >= start, Transaction.txn_date <= end)
        .all()
    )
    buckets = {}
    for txn_date, kind, amount in rows:
        slot = buckets.setdefault((txn_date.year, txn_date.month), [Decimal("0"), Decimal("0")])
        slot[0 if kind == INCOME else 1] += Decimal(amount or 0)

    running = period_opening(period)
    months = []
    for index in range(_month_index(start), _month_index(end) + 1):
        yy, mm = _from_month_index(index)
        income, expense = (q2(v) for v in buckets.get((yy, mm), (0, 0)))
        net = q2(income - expense)
        months.append({
            "month": date(yy, mm, 1),
            "label": f"{MONTH_NAMES[mm - 1]} {yy}",
            "opening": running,
            "income": income,
            "expense": expense,
            "net": net,
            "closing": q2(running + net),
        })
        running = q2(running + net)
    return months


# --------------------------------------------------------------------------- #
# Money held in personal accounts ("Paid by Raghu" / "Paid to Raghu")
# --------------------------------------------------------------------------- #

import re as _re

_PAID_RE = _re.compile(r"\bpaid\s+(by|to)\b[\s:\-]*(.+)", _re.I)


def paid_tag(party: str):
    """('by' | 'to', name) from a party like "Paid by Raghu", else None."""
    m = _PAID_RE.search(party or "")
    if not m:
        return None
    name = _re.sub(r"\s+", " ", m.group(2)).strip(" .,;-")
    return (m.group(1).lower(), name) if name else None


def person_balances(period: Period) -> dict:
    """Who is holding the ground's money while it sits in personal accounts.

    From each entry's Party:
    * "Paid to X": the money went into X's account (e.g. a customer paid Raghu),
      so X is holding that much for the ground.
    * "Paid by X": X paid it out of their own account (e.g. Raghu paid the
      electricity bill), so the ground owes X that much.

    Holding = paid to − paid by. Positive: X has the ground's money with them.
    Negative: the ground owes X. Shown for the period and to date (every entry
    up to the period's end).
    """
    query = Transaction.query.filter(
        or_(Transaction.party.ilike("%paid by%"), Transaction.party.ilike("%paid to%")))
    if period.end:
        query = query.filter(Transaction.txn_date <= period.end)

    people = {}
    for t in query.all():
        tag = paid_tag(t.party)
        if not tag:
            continue
        way, name = tag
        row = people.setdefault(name.casefold(), {
            "name": name, "to": Decimal("0"), "by": Decimal("0"),
            "to_date_to": Decimal("0"), "to_date_by": Decimal("0"), "entries": 0})
        amount = Decimal(t.amount or 0)
        row["to_date_" + way] += amount
        if period.start is None or t.txn_date >= period.start:
            row[way] += amount
            row["entries"] += 1

    rows = []
    for row in sorted(people.values(), key=lambda r: r["name"].casefold()):
        rows.append({
            "name": row["name"],
            "to": q2(row["to"]), "by": q2(row["by"]), "net": q2(row["to"] - row["by"]),
            "entries": row["entries"],
            "holding": q2(row["to_date_to"] - row["to_date_by"]),
        })

    untagged = apply_period(Transaction.query, period).filter(
        ~or_(Transaction.party.ilike("%paid by%"), Transaction.party.ilike("%paid to%"))).count()
    return {
        "rows": rows,
        "to": q2(sum((r["to"] for r in rows), Decimal("0"))),
        "by": q2(sum((r["by"] for r in rows), Decimal("0"))),
        "net": q2(sum((r["net"] for r in rows), Decimal("0"))),
        "holding": q2(sum((r["holding"] for r in rows), Decimal("0"))),
        "untagged": untagged,
    }


# --------------------------------------------------------------------------- #
# Income by organizer (ties the ledger's income to the calendar's bookings)
# --------------------------------------------------------------------------- #

def _short_name(name: str) -> str:
    """'Octa Legends (Rohit)' -> 'octa legends' (for matching)."""
    return _re.sub(r"\s*\([^)]*\)\s*", " ", name or "").strip().casefold()


def organizer_breakdown(period: Period) -> dict:
    """Income per organizer, next to what their calendar blocks are worth.

    An income entry belongs to the organizer named in its Organizer box. Older
    entries without one are matched when an organizer's name (without the
    bracketed contact, e.g. "Octa Legends") appears in the Party, Description
    or Notes. Per organizer:

    * Income in the period, and how many entries.
    * Games: their calendar blocks in the period, and in all.
    * Contract value: the discussed amounts of all their blocks; Advance: the
      advance set against those blocks.
    * Received to date: all their income up to the period's end.
    * Balance due = contract value - received to date.
    """
    from models import GroundBooking

    groups = {}

    def group(name):
        key = _short_name(name) or name.strip().casefold()
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"name": name.strip(), "income": Decimal("0"), "entries": 0,
                               "received": Decimal("0"), "games": 0, "games_period": 0,
                               "contract": Decimal("0"), "advance": Decimal("0")}
        return g

    for b in GroundBooking.query.all():
        if not (b.booked_by or "").strip():
            continue
        g = group(b.booked_by)
        g["games"] += 1
        g["contract"] += Decimal(b.amount_discussed or 0)
        g["advance"] += Decimal(b.amount_advance or 0)
        if (period.start is None or b.booking_date >= period.start) and (period.end is None or b.booking_date <= period.end):
            g["games_period"] += 1

    query = Transaction.query.filter(Transaction.kind == INCOME)
    if period.end:
        query = query.filter(Transaction.txn_date <= period.end)
    known = sorted(((k, g) for k, g in groups.items() if len(k) >= 3), key=lambda kg: -len(kg[0]))
    unlinked = {"income": Decimal("0"), "entries": 0}
    for t in query.all():
        g = None
        if (t.organizer or "").strip():
            g = group(t.organizer)
        else:
            text = " ".join(x for x in (t.party, t.description, t.notes) if x).casefold()
            g = next((grp for key, grp in known if key in text), None)
        in_period = period.start is None or t.txn_date >= period.start
        amount = Decimal(t.amount or 0)
        if g is None:
            if in_period:
                unlinked["income"] += amount
                unlinked["entries"] += 1
            continue
        g["received"] += amount
        if in_period:
            g["income"] += amount
            g["entries"] += 1

    rows = []
    for g in groups.values():
        if not (g["income"] or g["games_period"] or g["contract"] or g["received"]):
            continue
        balance = q2(g["contract"] - g["received"]) if g["contract"] else None
        rows.append({**g, "income": q2(g["income"]), "received": q2(g["received"]),
                     "contract": q2(g["contract"]), "advance": q2(g["advance"]), "balance": balance})
    rows.sort(key=lambda r: (-r["income"], r["name"].casefold()))
    return {
        "rows": rows,
        "income": q2(sum((r["income"] for r in rows), Decimal("0"))),
        "contract": q2(sum((r["contract"] for r in rows), Decimal("0"))),
        "received": q2(sum((r["received"] for r in rows), Decimal("0"))),
        "balance": q2(sum((r["balance"] or Decimal("0") for r in rows), Decimal("0"))),
        "unlinked": {"income": q2(unlinked["income"]), "entries": unlinked["entries"]},
    }
