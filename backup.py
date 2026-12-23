"""Full-database backup and restore, independent of the storage backend.

The app runs on SQLite locally and Postgres on Render, so "the database" is not
always a single file. This module reads every row through the ORM and produces
one portable JSON document that can be downloaded, kept, and restored to either
backend. Money is emitted as strings so no precision is lost.
"""
from datetime import date, datetime, timezone
from decimal import Decimal

from models import (
    ExPartner, GroundBooking, GroundPayment, MailRecipient, Partner, Setting, Transaction, Watchman,
    WatchmanSalary, db,
)

# Bump only if the shape below changes in a way a restore must branch on.
# Shared with the iPhone app, which reads and writes format 8: everything added
# since (partner phone/email, mail_recipients, period, scope) is optional and
# ignored by readers that don't know it. Format 9 files written by an earlier
# build of this site are still accepted.
BACKUP_FORMAT = 8
READABLE_FORMAT = 9


def _iso(value):
    return value.isoformat() if value is not None else None


def _txn_row(t, watchman_name):
    return {
        "txn_date": _iso(t.txn_date),
        "kind": t.kind,
        "category": t.category,
        "description": t.description,
        "slot": t.slot,
        "party": t.party,
        "organizer": t.organizer or "",
        "amount": f"{Decimal(t.amount or 0):.2f}",
        "notes": t.notes,
        "watchman": watchman_name.get(t.watchman_id),
        "created_at": _iso(t.created_at),
        "updated_at": _iso(t.updated_at),
    }


def _booking_row(b):
    return {"booking_date": _iso(b.booking_date), "slot": b.slot, "booked_by": b.booked_by, "note": b.note,
            "amount_discussed": f"{Decimal(b.amount_discussed or 0):.2f}",
            "amount_advance": f"{Decimal(b.amount_advance or 0):.2f}",
            "amount_paid": f"{Decimal(b.amount_paid or 0):.2f}"}


def _money(value):
    try:
        amount = Decimal(str(value if value not in (None, "") else "0"))
    except (ArithmeticError, ValueError):
        return Decimal("0")
    return amount if amount.is_finite() and amount >= 0 else Decimal("0")


def build_period_backup(period, generated_at=None) -> dict:
    """A backup of one period, in the same format the iPhone app writes.

    It holds that period's transactions, calendar bookings and dated ground
    payments, plus partners, watchmen, sellers and settings in full, with
    ``settings.opening_balance`` set to the balance brought forward into the
    period. ``period`` names it for the app's restore warning.

    ``scope`` (website only) lets this site restore just that date range and
    leave everything else alone; the app ignores it and replaces everything.
    """
    from finance import period_opening

    data = build_backup(generated_at=generated_at)
    lo, hi = period.start.isoformat(), period.end.isoformat()
    data["transactions"] = [t for t in data["transactions"] if lo <= (t["txn_date"] or "") <= hi]
    data["ground_bookings"] = [b for b in data["ground_bookings"] if lo <= (b["booking_date"] or "") <= hi]
    data["ground_payments"] = [g for g in data["ground_payments"] if g["txn_date"] and lo <= g["txn_date"] <= hi]
    data["settings"]["opening_balance"] = f"{period_opening(period):.2f}"
    data["period"] = period.label
    data["scope"] = {"kind": period.kind, "label": period.label, "start": lo, "end": hi}

    income = sum((Decimal(t["amount"]) for t in data["transactions"] if t["kind"] == "income"), Decimal("0"))
    expense = sum((Decimal(t["amount"]) for t in data["transactions"] if t["kind"] == "expense"), Decimal("0"))
    data["summary"].update({
        "transactions": len(data["transactions"]),
        "income": f"{income:.2f}",
        "expense": f"{expense:.2f}",
        "net": f"{income - expense:.2f}",
        "watchman_tagged": sum(1 for t in data["transactions"] if t.get("watchman")),
        "ground_bookings": len(data["ground_bookings"]),
        "ground_payments": len(data["ground_payments"]),
    })
    return data


def build_backup(generated_at=None) -> dict:
    """Serialise partners, transactions and settings into one plain dict."""
    partners = Partner.query.order_by(Partner.sort_order, Partner.id).all()
    transactions = Transaction.query.order_by(Transaction.txn_date, Transaction.id).all()
    settings = Setting.query.order_by(Setting.key).all()
    watchmen = Watchman.query.order_by(Watchman.sort_order, Watchman.id).all()
    ex_partners = ExPartner.query.order_by(ExPartner.sort_order, ExPartner.id).all()
    bookings = GroundBooking.query.order_by(GroundBooking.booking_date, GroundBooking.slot).all()
    ground_payments = GroundPayment.query.order_by(GroundPayment.txn_date, GroundPayment.id).all()
    # Names are the stable keys that survive a restore (ids are reassigned).
    watchman_name = {w.id: w.name for w in watchmen}
    ex_name = {e.id: e.name for e in ex_partners}
    partner_name_by_id = {p.id: p.name for p in partners}

    income = sum((t.amount for t in transactions if t.kind == "income"), Decimal("0"))
    expense = sum((t.amount for t in transactions if t.kind == "expense"), Decimal("0"))

    return {
        "format": BACKUP_FORMAT,
        "app": "Bails Cricket Ground Ledger",
        "generated_at": _iso(generated_at or datetime.now(timezone.utc)),
        # A quick integrity glance without opening the rows.
        "summary": {
            "transactions": len(transactions),
            "partners": len(partners),
            "income": f"{income:.2f}",
            "expense": f"{expense:.2f}",
            "net": f"{income - expense:.2f}",
            "watchmen": len(watchmen),
            "watchman_tagged": sum(1 for t in transactions if t.watchman_id),
            "ex_partners": len(ex_partners),
            "ground_bookings": len(bookings),
            "ground_payments": len(ground_payments),
        },
        "settings": {s.key: s.value for s in settings},
        "mail_recipients": [m.email for m in MailRecipient.query.order_by(MailRecipient.sort_order, MailRecipient.id)],
        "partners": [
            {
                "name": p.name,
                "equity_pct": f"{Decimal(p.equity_pct or 0):.3f}",
                "sort_order": p.sort_order,
                "is_active": bool(p.is_active),
                "phone": p.phone or "",
                "email": p.email or "",
            }
            for p in partners
        ],
        "transactions": [_txn_row(t, watchman_name) for t in transactions],
        "watchmen": [
            {
                "name": w.name,
                "monthly_salary": f"{Decimal(w.monthly_salary or 0):.2f}",
                "sort_order": w.sort_order,
                "is_active": bool(w.is_active),
            }
            for w in watchmen
        ],
        "ground_bookings": [_booking_row(b) for b in bookings],
        # Months where a watchman's salary differs from their default.
        "watchman_salaries": [
            {"watchman": watchman_name.get(s.watchman_id), "month": s.month.strftime("%Y-%m"),
             "amount": f"{Decimal(s.amount or 0):.2f}"}
            for s in WatchmanSalary.query.order_by(WatchmanSalary.month, WatchmanSalary.id)
            if s.watchman_id in watchman_name
        ],
        "ex_partners": [
            {
                "name": e.name,
                "share_pct": f"{Decimal(e.share_pct or 0):.3f}",
                "closing_amount": f"{Decimal(e.closing_amount or 0):.2f}",
                "account_number": e.account_number,
                "sort_order": e.sort_order,
            }
            for e in ex_partners
        ],
        "ground_payments": [
            {
                "detail": gp.detail,
                "paid_to": ex_name.get(gp.ex_partner_id),
                "paid_by": partner_name_by_id.get(gp.partner_id),
                "txn_number": gp.txn_number,
                "txn_date": _iso(gp.txn_date),
                "amount": f"{Decimal(gp.amount or 0):.2f}",
                "note": gp.note,
            }
            for gp in ground_payments
        ],
    }


def _parse_dt(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _txn_from_backup(t, watchmen_by_name):
    txn_date = date.fromisoformat(t["txn_date"])
    kind = t["kind"]
    if kind not in ("income", "expense"):
        raise ValueError(f"Unknown transaction kind in backup: {kind!r}")
    row = Transaction(
        txn_date=txn_date,
        kind=kind,
        category=str(t.get("category", ""))[:80],
        description=str(t.get("description", ""))[:255],
        slot=str(t.get("slot", ""))[:40],
        party=str(t.get("party", ""))[:120],
        organizer=str(t.get("organizer") or "")[:120] if kind == "income" else "",
        amount=Decimal(str(t.get("amount", "0"))),
        notes=str(t.get("notes", "")),
    )
    tagged = watchmen_by_name.get(t.get("watchman")) if t.get("watchman") else None
    if tagged is not None and kind == "expense":
        row.watchman_id = tagged.id
    created = _parse_dt(t.get("created_at"))
    updated = _parse_dt(t.get("updated_at"))
    if created:
        row.created_at = created
    if updated:
        row.updated_at = updated
    return row


def restore_backup(data: dict) -> dict:
    """Replace all data with the contents of a backup dict. Returns counts.

    Everything happens in one transaction: either the whole restore commits, or
    nothing changes.
    """
    if not isinstance(data, dict) or "transactions" not in data:
        raise ValueError("This does not look like a Bails ledger backup.")
    try:
        fmt = int(data.get("format", 0))
    except (TypeError, ValueError):
        raise ValueError("This does not look like a Bails ledger backup.")
    if fmt > READABLE_FORMAT:
        raise ValueError(
            f"Backup format {data.get('format')} is newer than this app "
            f"understands ({READABLE_FORMAT}). Update the app first."
        )
    if data.get("scope"):
        return _restore_period(data)
    if "partners" not in data:
        raise ValueError("This does not look like a Bails ledger backup.")

    GroundBooking.query.delete()
    GroundPayment.query.delete()
    WatchmanSalary.query.delete()
    ExPartner.query.delete()
    Watchman.query.delete()
    Transaction.query.delete()
    Partner.query.delete()
    Setting.query.delete()

    for key, value in (data.get("settings") or {}).items():
        db.session.add(Setting(key=str(key)[:64], value=str(value)[:255]))

    # Watchmen first, so transactions can be re-tagged to them by name.
    watchmen_by_name = {}
    for index, w in enumerate(data.get("watchmen") or []):
        watchman = Watchman(
            name=str(w["name"])[:120],
            monthly_salary=Decimal(str(w.get("monthly_salary", "20000"))),
            sort_order=int(w.get("sort_order", index)),
            is_active=bool(w.get("is_active", True)),
        )
        db.session.add(watchman)
        watchmen_by_name[watchman.name] = watchman

    ex_by_name = {}
    for index, e in enumerate(data.get("ex_partners") or []):
        ex = ExPartner(
            name=str(e["name"])[:120],
            share_pct=Decimal(str(e.get("share_pct", "0"))),
            closing_amount=Decimal(str(e.get("closing_amount", "0"))),
            account_number=str(e.get("account_number", ""))[:255],
            sort_order=int(e.get("sort_order", index)),
        )
        db.session.add(ex)
        ex_by_name[ex.name] = ex
    db.session.flush()

    for index, p in enumerate(data.get("partners") or []):
        db.session.add(
            Partner(
                name=str(p["name"])[:120],
                equity_pct=Decimal(str(p.get("equity_pct", "0"))),
                sort_order=int(p.get("sort_order", index)),
                is_active=bool(p.get("is_active", True)),
                phone=str(p.get("phone") or "")[:40],
                email=str(p.get("email") or "")[:255],
            )
        )

    for t in data.get("transactions") or []:
        db.session.add(_txn_from_backup(t, watchmen_by_name))

    partners_by_name = {p.name: p for p in Partner.query.all()}
    for gp in data.get("ground_payments") or []:
        ex = ex_by_name.get(gp.get("paid_to"))
        payer = partners_by_name.get(gp.get("paid_by"))
        when = None
        if gp.get("txn_date"):
            try:
                when = date.fromisoformat(gp["txn_date"])
            except ValueError:
                when = None
        db.session.add(GroundPayment(
            detail=str(gp.get("detail", ""))[:120],
            ex_partner_id=ex.id if ex else None,
            partner_id=payer.id if payer else None,
            txn_number=str(gp.get("txn_number", ""))[:80],
            txn_date=when,
            amount=Decimal(str(gp.get("amount", "0"))),
            note=str(gp.get("note", ""))[:255],
        ))

    _add_bookings(data.get("ground_bookings") or [])

    seen_pay = set()
    for row in data.get("watchman_salaries") or []:
        w = watchmen_by_name.get(row.get("watchman")) if isinstance(row, dict) else None
        try:
            year, month = (int(x) for x in str(row.get("month", "")).split("-")[:2])
            key = (w.id, date(year, month, 1)) if w else None
            amount = Decimal(str(row.get("amount", "")))
        except (ValueError, ArithmeticError, AttributeError):
            continue
        if key and key not in seen_pay and amount.is_finite():
            seen_pay.add(key)
            db.session.add(WatchmanSalary(watchman_id=key[0], month=key[1], amount=amount))

    # Older backups predate the mail list; keep the current one in that case.
    if "mail_recipients" in data:
        MailRecipient.query.delete()
        seen = set()
        for address in data.get("mail_recipients") or []:
            address = str(address).strip().lower()[:255]
            if address and address not in seen:
                seen.add(address)
                db.session.add(MailRecipient(email=address, sort_order=len(seen)))

    db.session.commit()
    return {
        "partners": len(data.get("partners") or []),
        "transactions": len(data.get("transactions") or []),
        "settings": len(data.get("settings") or {}),
        "watchmen": len(data.get("watchmen") or []),
        "watchman_tagged": sum(1 for t in (data.get("transactions") or []) if t.get("watchman")),
        "ex_partners": len(data.get("ex_partners") or []),
        "ground_payments": len(data.get("ground_payments") or []),
        "ground_bookings": len(data.get("ground_bookings") or []),
    }


def _add_bookings(rows) -> int:
    seen = set()
    for b in rows:
        try:
            when = date.fromisoformat(b["booking_date"])
        except (KeyError, TypeError, ValueError):
            continue
        key = (when, str(b.get("slot", ""))[:40])
        if not key[1] or key in seen:
            continue
        seen.add(key)
        db.session.add(GroundBooking(
            booking_date=when, slot=key[1],
            booked_by=str(b.get("booked_by", ""))[:120],
            note=str(b.get("note", ""))[:255],
            # Older backups have no amounts: those blocks start at 0.
            amount_discussed=_money(b.get("amount_discussed")),
            amount_advance=_money(b.get("amount_advance")),
            amount_paid=_money(b.get("amount_paid")),
        ))
    return len(seen)


def _restore_period(data: dict) -> dict:
    """Replace one date range's transactions and bookings; touch nothing else."""
    scope = data["scope"]
    try:
        start, end = date.fromisoformat(scope["start"]), date.fromisoformat(scope["end"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("The backup's period is missing or unreadable.")
    if start > end:
        raise ValueError("The backup's period is back to front.")
    rows = data.get("transactions") or []
    for t in rows:
        try:
            day = date.fromisoformat(t["txn_date"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("A transaction in the backup has no valid date.")
        if not (start <= day <= end):
            raise ValueError(f"Transaction dated {day} is outside the backup's period.")

    Transaction.query.filter(Transaction.txn_date >= start, Transaction.txn_date <= end).delete()
    GroundBooking.query.filter(GroundBooking.booking_date >= start,
                               GroundBooking.booking_date <= end).delete()
    watchmen_by_name = {w.name: w for w in Watchman.query.all()}
    for t in rows:
        db.session.add(_txn_from_backup(t, watchmen_by_name))
    in_range = [b for b in (data.get("ground_bookings") or [])
                if isinstance(b, dict) and start.isoformat() <= str(b.get("booking_date", "")) <= end.isoformat()]
    bookings = _add_bookings(in_range)
    db.session.commit()
    return {
        "scope": scope.get("label") or f"{start} to {end}",
        "transactions": len(rows),
        "ground_bookings": bookings,
        "partners": 0,
        "watchmen": 0,
    }
