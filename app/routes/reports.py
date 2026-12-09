# app/routes/reports.py
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
import re

from flask import Blueprint, Response, render_template, request
from flask_login import login_required
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from ..extensions import db
from ..permissions import roles_required
from ..models import BillingQueue, DispenseTxn, Invoice, InvoiceLine, Patient, Payment, Visit
from ..timezone import eat_now, eat_today

bp = Blueprint("reports", __name__)

@bp.route("/reports/aging")
@login_required
@roles_required("admin")
def aging_report():
    as_of = request.args.get("as_of")
    as_of_date = datetime.strptime(as_of, "%Y-%m-%d").date() if as_of else eat_today()
    invoices = Invoice.query.all()
    buckets = {"Current (<30)": [], "30-59": [], "60-89": [], "90+": []}
    for inv in invoices:
        bal = inv.balance
        if bal <= 0: continue
        age = (as_of_date - datetime.strptime(inv.issue_date, "%Y-%m-%d").date()).days
        if age < 30: buckets["Current (<30)"].append(inv)
        elif age < 60: buckets["30-59"].append(inv)
        elif age < 90: buckets["60-89"].append(inv)
        else: buckets["90+"].append(inv)
    return render_template("report_aging.html", buckets=buckets, as_of=as_of_date)

@bp.route("/reports/payer_split")
@login_required
@roles_required("admin")
def payer_split():
    invoices = Invoice.query.all()
    totals = {"Cash": {"billed": 0, "paid": 0}, "Insurance": {"billed": 0, "paid": 0}}
    for inv in invoices:
        if not inv.payer_type: continue
        totals[inv.payer_type]["billed"] += float(inv.amount or 0)
        totals[inv.payer_type]["paid"] += float(inv.paid_total or 0)
    return render_template("report_payer_split.html", totals=totals)


def _parse_date_param(raw_date, fallback):
    if not raw_date:
        return fallback
    try:
        return datetime.strptime(raw_date, "%Y-%m-%d").date()
    except ValueError:
        return fallback


def _as_money(value):
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _contains_any(text, keywords):
    if not text:
        return False
    lowered = text.lower()
    return any(keyword in lowered for keyword in keywords)


def _extract_pharmacy_clear_ts(description):
    if not description:
        return None
    m = re.search(r"Cleared from pharmacy queue\s*@([0-9T:\-]+(?:Z)?)", description)
    if not m:
        m = re.search(r"Closed in pharmacy \(sent to billing\)\s*@([0-9T:\-]+(?:Z)?)", description)
    if not m:
        return None
    raw_ts = m.group(1)
    if raw_ts.endswith("Z"):
        raw_ts = raw_ts[:-1]
    try:
        return datetime.fromisoformat(raw_ts)
    except ValueError:
        return None


COLLECTION_METHODS = ("Cash", "Mobile Money", "Card", "Bank")


def _revenue_reports(start_date, end_date):
    start, end = str(start_date), str(end_date)
    method = func.lower(func.trim(Payment.method))
    method_names = {name.lower(): name for name in COLLECTION_METHODS}
    payments = (
        db.session.query(Payment.payment_date, method, func.sum(Payment.amount))
        .filter(Payment.payment_date.between(start, end), method.in_(method_names))
        .group_by(Payment.payment_date, method)
    )
    amounts_by_day = defaultdict(dict)
    for day, payment_method, amount in payments:
        amounts_by_day[day][method_names[payment_method]] = _as_money(amount)

    invoices = (
        Invoice.query.filter(Invoice.payer_type == "Insurance", Invoice.issue_date.between(start, end))
        .options(joinedload(Invoice.patient), joinedload(Invoice.insurance_claim))
    )
    insurance_by_day = defaultdict(Decimal)
    company_sales = defaultdict(Decimal)
    company_counts = defaultdict(int)
    for invoice in invoices:
        provider = invoice.patient.insurance_provider if invoice.patient else None
        claim_insurer = invoice.insurance_claim.insurer_name if invoice.insurance_claim else None
        company = (claim_insurer or provider or "").strip() or "Unspecified"
        amount = _as_money(invoice.amount)
        insurance_by_day[invoice.issue_date] += amount
        company_sales[company] += amount
        company_counts[company] += 1

    daily_rows = []
    for day in sorted(amounts_by_day.keys() | insurance_by_day.keys()):
        amounts = [_as_money(amounts_by_day[day].get(name)) for name in COLLECTION_METHODS]
        collected = sum(amounts)
        insurance_sales = _as_money(insurance_by_day.get(day))
        daily_rows.append({
            "date": day,
            "amounts": amounts,
            "collected": collected,
            "insurance_sales": insurance_sales,
            "combined": collected + insurance_sales,
        })

    # The balance is a snapshot at the end of the range, including older unpaid invoices.
    balance = Invoice.amount - func.coalesce(func.sum(Payment.amount), 0)
    outstanding = (
        db.session.query(Invoice.issue_date, Invoice.number, Patient.first_name, Patient.last_name, balance)
        .join(Patient, Patient.id == Invoice.patient_id)
        .outerjoin(Payment, (Payment.invoice_id == Invoice.id) & (Payment.payment_date <= end))
        .filter(Invoice.payer_type == "Cash", Invoice.issue_date <= end)
        .group_by(Invoice.id, Invoice.issue_date, Invoice.number, Invoice.amount, Patient.first_name, Patient.last_name)
        .having(balance > 0)
        .order_by(Invoice.issue_date, Invoice.id)
    )
    outstanding_rows = []
    for issue_date, number, first_name, last_name, amount in outstanding:
        # Cash invoices have no due date. Age is measured from the issue date.
        issued = _parse_date_param(issue_date, end_date)
        outstanding_rows.append((f"{first_name} {last_name}", number, _as_money(amount), (end_date - issued).days))

    return {
        "collection_methods": COLLECTION_METHODS,
        "daily_rows": daily_rows,
        "insurance_company_rows": [
            (company, company_counts[company], company_sales[company])
            for company in sorted(company_sales, key=str.casefold)
        ],
        "outstanding_rows": outstanding_rows,
    }


@bp.route("/reports")
@login_required
@roles_required("reception", "nurse", "accountant", "admin")
def reports_dashboard():
    today = eat_now().date()
    start_date = _parse_date_param(request.args.get("start_date"), today)
    end_date = _parse_date_param(request.args.get("end_date"), today)
    if end_date < start_date:
        start_date, end_date = end_date, start_date

    start_dt = datetime.combine(start_date, datetime.min.time())
    end_dt = datetime.combine(end_date + timedelta(days=1), datetime.min.time())

    visits_in_range = Visit.query.filter(Visit.created_at >= start_dt, Visit.created_at < end_dt).all()
    patient_ids = list({v.patient_id for v in visits_in_range if v.patient_id})

    first_visits = {}
    if patient_ids:
        for pid in patient_ids:
            fv = (
                Visit.query.filter_by(patient_id=pid)
                .order_by(Visit.created_at.asc())
                .first()
            )
            if fv and fv.created_at:
                first_visits[pid] = fv.created_at

    new_patients = 0
    returning_patients = 0
    booked_visits = 0
    walk_in_visits = 0

    for visit in visits_in_range:
        first_seen_at = first_visits.get(visit.patient_id)
        if first_seen_at and start_dt <= first_seen_at < end_dt:
            new_patients += 1
        else:
            returning_patients += 1

        if _contains_any(visit.reason, ["book", "appointment", "follow up", "follow-up"]):
            booked_visits += 1
        else:
            walk_in_visits += 1

    # Queue / waiting-time report
    queue_entries = (
        BillingQueue.query
        .filter(BillingQueue.visit_id.isnot(None))
        .filter(BillingQueue.kind.in_(["TRIAGE", "PHARMACY"]))
        .filter(BillingQueue.added_at >= start_dt, BillingQueue.added_at < end_dt)
        .all()
    )

    queue_by_visit = defaultdict(list)
    for entry in queue_entries:
        queue_by_visit[entry.visit_id].append(entry)

    visit_ids = [v.id for v in visits_in_range]
    invoice_lines = InvoiceLine.query.join(Invoice, Invoice.id == InvoiceLine.invoice_id).filter(Invoice.visit_id.in_(visit_ids)).all() if visit_ids else []
    drug_visits = {line.invoice.visit_id for line in invoice_lines if (line.kind or "").lower() == "drug" and line.invoice and line.invoice.visit_id}

    dispense_by_visit = defaultdict(list)
    if visit_ids:
        for dispense in DispenseTxn.query.filter(DispenseTxn.visit_id.in_(visit_ids)).all():
            dispense_by_visit[dispense.visit_id].append(dispense)

    turnaround_minutes = []
    for visit in visits_in_range:
        visit_queue = queue_by_visit.get(visit.id, [])
        triage_starts = [q.added_at for q in visit_queue if (q.kind or "").upper() == "TRIAGE" and q.added_at]
        pharmacy_starts = [q.added_at for q in visit_queue if (q.kind or "").upper() == "PHARMACY" and q.added_at]

        if triage_starts:
            start_ts = min(triage_starts)
        elif pharmacy_starts:
            # Patients sent directly to pharmacy should start timing at pharmacy queue entry.
            start_ts = min(pharmacy_starts)
        else:
            start_ts = visit.created_at

        if not start_ts:
            continue

        if visit.id in drug_visits:
            pharmacy_clears = []
            for q in visit_queue:
                if (q.kind or "").upper() != "PHARMACY":
                    continue
                parsed = _extract_pharmacy_clear_ts(getattr(q, "description", ""))
                if parsed:
                    pharmacy_clears.append(parsed)

            if pharmacy_clears:
                end_ts = max(pharmacy_clears)
            else:
                clears = [d.when for d in dispense_by_visit.get(visit.id, []) if d.when]
                end_ts = max(clears) if clears else visit.closed_at
        else:
            end_ts = visit.closed_at

        if end_ts and end_ts >= start_ts:
            turnaround_minutes.append((end_ts - start_ts).total_seconds() / 60)

    avg_turnaround_mins = round(sum(turnaround_minutes) / len(turnaround_minutes), 1) if turnaround_minutes else 0

    context = {
        "start_date": start_date,
        "end_date": end_date,
        "patient_traffic": {
            "new": new_patients,
            "returning": returning_patients,
            "walk_in": walk_in_visits,
            "booked": booked_visits,
            "total": len(visits_in_range),
        },
        "queue_report": {
            "average_turnaround_minutes": avg_turnaround_mins,
            "visits_measured": len(turnaround_minutes),
        },
        **_revenue_reports(start_date, end_date),
    }

    if request.args.get("export") == "pdf":
        html = render_template("reports_dashboard_pdf.html", **context)
        try:
            from xhtml2pdf import pisa
        except Exception:
            return Response(html, mimetype="text/html")

        pdf_io = BytesIO()
        result = pisa.CreatePDF(src=html, dest=pdf_io, encoding="utf-8")
        if result.err:
            return Response(html, mimetype="text/html")
        filename = f"reports_{start_date}_{end_date}.pdf"
        return Response(
            pdf_io.getvalue(),
            mimetype="application/pdf",
            headers={"Content-Disposition": f"inline; filename={filename}"},
        )

    return render_template("reports_dashboard.html", **context)
