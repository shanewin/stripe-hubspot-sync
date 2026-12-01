"""Turn Stripe events into HubSpot updates.

Every handler recomputes values from Stripe (rather than adding to what HubSpot has),
so processing the same event twice gives the same result.
"""
import calendar
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import stripe

from hubspot_client import HubSpotError

log = logging.getLogger("sync")

STATUS_MAP = {
    "active": "current",
    "trialing": "current",
    "past_due": "past_due",
    "unpaid": "unpaid",
    "incomplete": "incomplete",   # first payment hasn't succeeded yet
    "paused": "paused",
    "canceled": "canceled",
    "incomplete_expired": "canceled",
}
ENDED_STATUSES = {"canceled", "incomplete_expired"}  # no recurring revenue
TASK_PREFIX = "Payment failed: "
TASK_TIMEZONE = ZoneInfo("America/New_York")  # account team's time zone
TASK_DUE_HOUR = 9                             # tasks are due at 9am the next business day


def to_date(unix_ts):
    """Stripe timestamp -> HubSpot date (YYYY-MM-DD, UTC)."""
    return datetime.fromtimestamp(unix_ts, tz=timezone.utc).strftime("%Y-%m-%d")


class Syncer:
    def __init__(self, hubspot, owner_id="", closed_won_stage=""):
        self.hs = hubspot
        self.owner_id = owner_id                  # blank = tasks are created unassigned
        self.closed_won_stage = closed_won_stage  # blank = deals are left alone

    # --- Finding the HubSpot company for a Stripe customer ---
    def company_id_for(self, customer_id):
        customer = stripe.Customer.retrieve(customer_id).to_dict()
        company_id = customer.get("metadata", {}).get("hubspot_company_id")
        if company_id:
            return company_id
        company = self.hs.find_company_by("stripe_customer_id", customer_id)
        if company:
            return company["id"]
        log.warning("No HubSpot company linked to Stripe customer %s - skipping", customer_id)
        return None

    # --- Event router ---
    def handle(self, event):
        handlers = {
            "customer.subscription.created": self.on_subscription,
            "customer.subscription.updated": self.on_subscription,
            "customer.subscription.deleted": self.on_subscription,
            "invoice.paid": self.on_invoice_paid,
            "invoice.payment_failed": self.on_payment_failed,
            "credit_note.created": self.on_credit_note,
            # Only refresh the billing snapshot (card, balance, next invoice, links)
            "customer.updated": self.on_account_change,
            "payment_method.updated": self.on_account_change,
            "invoice.finalized": self.on_account_change,
            "invoice.voided": self.on_invoice_voided,
        }
        handler = handlers.get(event["type"])
        if not handler:
            log.info("Ignoring %s", event["type"])
            return "ignored"
        handler(event)
        return "processed"

    # --- Handlers ---
    # Stripe doesn't guarantee delivery order and redelivers failed events later, so the
    # object inside an event can be stale. Handlers re-read the current object from Stripe.

    def save(self, company_id, customer_id, props):
        """Write props plus a fresh billing snapshot to the company in one update."""
        props = {**props, **billing_snapshot(customer_id)}
        # Stripe signs a new hosted-invoice URL on every read. Only rewrite the link when it
        # points at a different invoice, so the field's history isn't flooded with identical links.
        if props.get("stripe_invoice_number"):
            current = self.hs.get_company(company_id, ["stripe_invoice_number"])["properties"]
            if current.get("stripe_invoice_number") == props["stripe_invoice_number"]:
                props.pop("stripe_invoice_url", None)
        self.hs.update_company(company_id, props)
        return props

    def on_account_change(self, event):
        obj = event["data"]["object"]
        customer_id = obj["id"] if obj.get("object") == "customer" else obj.get("customer")
        if not customer_id:
            return  # e.g. a payment method not attached to any customer
        company_id = self.company_id_for(customer_id)
        if not company_id:
            return
        props = self.save(company_id, customer_id, {})
        log.info("Company %s billing snapshot refreshed from %s: %s", company_id, event["type"], props)

    def subscription_status(self, sub_id):
        """HubSpot payment status for a subscription's current Stripe status, or None if unmapped."""
        status = stripe.Subscription.retrieve(sub_id)["status"]
        mapped = STATUS_MAP.get(status)
        if not mapped:
            log.warning("Unmapped Stripe subscription status %r on %s - payment status left unchanged",
                        status, sub_id)
        return mapped

    def on_subscription(self, event):
        sub = stripe.Subscription.retrieve(event["data"]["object"]["id"]).to_dict()
        company_id = self.company_id_for(sub["customer"])
        if not company_id:
            return

        mrr = monthly_amount(sub)
        props = {
            "stripe_subscription_id": sub["id"],
            "stripe_mrr": 0 if sub["status"] in ENDED_STATUSES else mrr,
        }
        status = STATUS_MAP.get(sub["status"])
        if status:
            props["stripe_payment_status"] = status
        else:
            log.warning("Unmapped Stripe subscription status %r on %s - payment status left unchanged",
                        sub["status"], sub["id"])
        props.update(commitment_props(sub))
        props = self.save(company_id, sub["customer"], props)
        log.info("Company %s updated from %s: %s", company_id, event["type"], props)

        deal_id = sub.get("metadata", {}).get("hubspot_deal_id")
        if event["type"] == "customer.subscription.created" and deal_id and self.closed_won_stage:
            self.hs.update_deal(deal_id, {"dealstage": self.closed_won_stage, "amount": mrr})
            log.info("Deal %s moved to Closed Won", deal_id)

    def on_invoice_paid(self, event):
        invoice = stripe.Invoice.retrieve(event["data"]["object"]["id"]).to_dict()
        company_id = self.company_id_for(invoice["customer"])
        if not company_id:
            return
        props = {}

        # Status comes from the subscription as it is now: another invoice may still be unpaid.
        sub_id = subscription_id_of(invoice)
        status = self.subscription_status(sub_id) if sub_id else "current"
        if status:
            props["stripe_payment_status"] = status

        # Only move the last payment date forward, so a late redelivery of an old invoice can't regress it.
        paid_at = (invoice.get("status_transitions") or {}).get("paid_at") or invoice["created"]
        paid_date = to_date(paid_at)
        current = self.hs.get_company(company_id, ["stripe_last_payment_date"])["properties"]
        latest = hubspot_date(current.get("stripe_last_payment_date"))
        if not latest or paid_date > latest:
            props["stripe_last_payment_date"] = paid_date

        props = self.save(company_id, invoice["customer"], props)
        log.info("Company %s: invoice %s paid %s", company_id, invoice.get("number"), props)
        self.close_payment_tasks(company_id, invoice, f"invoice paid {paid_date}")

    def on_invoice_voided(self, event):
        invoice = stripe.Invoice.retrieve(event["data"]["object"]["id"]).to_dict()
        company_id = self.company_id_for(invoice["customer"])
        if not company_id:
            return
        props = self.save(company_id, invoice["customer"], {})
        log.info("Company %s: invoice %s voided, snapshot refreshed: %s", company_id, invoice.get("number"), props)
        self.close_payment_tasks(company_id, invoice, "invoice voided")

    def on_payment_failed(self, event):
        invoice = stripe.Invoice.retrieve(event["data"]["object"]["id"]).to_dict()
        company_id = self.company_id_for(invoice["customer"])
        if not company_id:
            return
        if invoice["status"] in ("paid", "void"):
            # A late or redelivered failure for an invoice that has since been settled.
            log.info("Company %s: ignoring old payment failure on %s - invoice is now %s",
                     company_id, invoice.get("number"), invoice["status"])
            return
        self.save(company_id, invoice["customer"], {"stripe_payment_status": "past_due"})
        amount = invoice["amount_due"] / 100
        log.info("Company %s: payment FAILED on %s ($%.2f, attempt %s) - marked past due",
                 company_id, invoice.get("number"), amount, invoice.get("attempt_count"))
        try:
            existing = self.open_payment_tasks(company_id, invoice)
        except HubSpotError as e:
            if e.status != 403:
                raise
            existing = []  # no tasks scope - try_create_task logs the explanation
        if existing:
            # Stripe retries the same invoice several times; one open task per invoice is enough.
            log.info("Task %s already open for %s - not creating another", existing[0]["id"], invoice.get("number"))
            return
        self.try_create_task(
            company_id,
            subject=f"{TASK_PREFIX}{invoice.get('number')} (${amount:,.2f})",
            body=(f"Stripe could not charge invoice {invoice.get('number')} for ${amount:,.2f}. "
                  f"Stripe will retry automatically. Contact the client to update their card. "
                  f"Invoice: {invoice.get('hosted_invoice_url')}"),
        )

    def on_credit_note(self, event):
        note = event["data"]["object"]
        company_id = self.company_id_for(note["customer"])
        if not company_id:
            return
        # Recompute the total from all of the customer's credit notes so repeats don't double count.
        notes = stripe.CreditNote.list(customer=note["customer"], limit=100).auto_paging_iter()
        total = sum(n["total"] for n in notes if n["status"] == "issued") / 100
        self.save(company_id, note["customer"], {"stripe_total_refunded": total})
        log.info("Company %s: credit note %s for $%.2f (%s). Total refunded now $%.2f",
                 company_id, note["number"], note["total"] / 100, note.get("reason"), total)

    # --- Tasks (needs a tasks scope; the HubSpot key may not have one) ---
    # A task belongs to an invoice through its subject: "Payment failed: <invoice number> (...)".
    def open_payment_tasks(self, company_id, invoice):
        prefix = f"{TASK_PREFIX}{invoice.get('number')} ("
        tasks = self.hs.company_tasks(company_id, ["hs_task_subject", "hs_task_status", "hs_task_body"])
        return [t for t in tasks
                if (t["properties"].get("hs_task_subject") or "").startswith(prefix)
                and t["properties"].get("hs_task_status") != "COMPLETED"]

    def close_payment_tasks(self, company_id, invoice, reason):
        """Mark this invoice's open 'Payment failed' tasks complete, noting why."""
        try:
            for task in self.open_payment_tasks(company_id, invoice):
                body = task["properties"].get("hs_task_body") or ""
                self.hs.update_task(task["id"], {
                    "hs_task_status": "COMPLETED",
                    "hs_task_body": f"{body}<br><br>Closed automatically: {reason}.",
                })
                log.info("Task %s for %s closed: %s", task["id"], invoice.get("number"), reason)
        except HubSpotError as e:
            if e.status != 403:
                raise
            log.warning("Could not close tasks for %s - HubSpot key lacks a tasks scope", invoice.get("number"))

    def try_create_task(self, company_id, subject, body):
        payload = {
            "properties": {
                "hs_task_subject": subject,
                "hs_task_body": body,
                "hs_task_status": "NOT_STARTED",
                "hs_task_priority": "HIGH",
                "hs_timestamp": task_due_date(datetime.now(timezone.utc)).isoformat(),  # due date
                **({"hubspot_owner_id": self.owner_id} if self.owner_id else {}),
            },
            "associations": [{
                "to": {"id": company_id},
                "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 192}],
            }],
        }
        try:
            task = self.hs.request("POST", "/crm/v3/objects/tasks", json=payload)
            log.info("Task %s created for owner %s", task["id"], self.owner_id)
        except HubSpotError as e:
            if e.status == 403:
                log.warning("Task NOT created - HubSpot key lacks a tasks scope. "
                            "Use a HubSpot workflow on stripe_payment_status = Past due instead.")
            else:
                raise


def task_due_date(now):
    """Next business day at TASK_DUE_HOUR in the team's time zone (Fri/Sat/Sun -> Monday)."""
    local = now.astimezone(TASK_TIMEZONE)
    due = local + timedelta(days=1)
    while due.weekday() >= 5:  # 5 = Saturday, 6 = Sunday
        due += timedelta(days=1)
    return due.replace(hour=TASK_DUE_HOUR, minute=0, second=0, microsecond=0)


def billing_snapshot(customer_id):
    """Account-level billing details, recomputed from Stripe's current state every time.

    Empty strings clear a HubSpot field (e.g. no open invoice -> no retry date).
    """
    customer = stripe.Customer.retrieve(
        customer_id, expand=["invoice_settings.default_payment_method"]).to_dict()
    subs = [s.to_dict() for s in stripe.Subscription.list(
        customer=customer_id, status="all", limit=10, expand=["data.default_payment_method"])]
    sub = next((s for s in subs if s["status"] not in ENDED_STATUSES), None)
    open_invoices = sorted(
        (i.to_dict() for i in stripe.Invoice.list(customer=customer_id, status="open", limit=100)
         .auto_paging_iter()),
        key=lambda i: i["created"])

    mode = "" if customer.get("livemode") else "test/"
    props = {"stripe_dashboard_url": f"https://dashboard.stripe.com/{stripe_account_id()}/{mode}customers/{customer_id}"}

    # Card on file: the subscription's own payment method wins over the customer default
    pm = (sub or {}).get("default_payment_method") or \
        (customer.get("invoice_settings") or {}).get("default_payment_method")
    props.update(payment_method_props(pm))

    # What's owed now, and how the oldest unpaid invoice is going
    props["stripe_open_balance"] = sum(i["amount_remaining"] for i in open_invoices) / 100
    oldest = open_invoices[0] if open_invoices else None
    attempts = oldest["attempt_count"] if oldest else 0
    props["stripe_failed_attempts"] = attempts
    retry_at = oldest.get("next_payment_attempt") if oldest and attempts else None
    props["stripe_next_retry_date"] = to_date(retry_at) if retry_at else ""

    # Link to send the client: the unpaid invoice if there is one, otherwise the latest
    invoice = oldest
    if not invoice:
        latest = stripe.Invoice.list(customer=customer_id, limit=1).data
        invoice = latest[0].to_dict() if latest else None
    props["stripe_invoice_number"] = (invoice.get("number") or "") if invoice else ""
    props["stripe_invoice_url"] = (invoice.get("hosted_invoice_url") or "") if invoice else ""

    props.update(next_invoice_props(customer_id, sub))
    return props


_account_id = None


def stripe_account_id():
    """This Stripe account's ID (looked up once), so dashboard links open the right account/sandbox."""
    global _account_id
    if not _account_id:
        _account_id = stripe.Account.retrieve()["id"]
    return _account_id


def payment_method_props(pm):
    if not isinstance(pm, dict):
        return {"stripe_card": "None on file", "stripe_card_expires": ""}
    card = pm.get("card")
    if not card:  # bank account, Link, etc.
        return {"stripe_card": pm.get("type", "other").replace("_", " ").title(), "stripe_card_expires": ""}
    last_day = calendar.monthrange(card["exp_year"], card["exp_month"])[1]
    return {
        "stripe_card": f"{card['brand'].title()} •••• {card['last4']}",
        "stripe_card_expires": f"{card['exp_year']:04d}-{card['exp_month']:02d}-{last_day:02d}",
    }


def next_invoice_props(customer_id, sub):
    """Date and amount (incl. tax and discounts) of the subscription's next invoice."""
    empty = {"stripe_next_invoice_date": "", "stripe_next_invoice_amount": ""}
    if not sub or sub.get("cancel_at_period_end") or sub["status"] == "paused":
        return empty
    period_end = sub["items"]["data"][0].get("current_period_end") or sub.get("current_period_end")
    try:
        preview = stripe.Invoice.create_preview(customer=customer_id, subscription=sub["id"]).to_dict()
    except stripe.InvalidRequestError as e:
        log.warning("No next-invoice preview for %s: %s", sub["id"], e.user_message or e)
        return empty
    return {
        "stripe_next_invoice_date": to_date(period_end) if period_end else "",
        "stripe_next_invoice_amount": preview["amount_due"] / 100,
    }


def subscription_id_of(invoice):
    """Invoice's subscription ID (newer Stripe API versions nest it under parent)."""
    sub = invoice.get("subscription") or (
        ((invoice.get("parent") or {}).get("subscription_details") or {}).get("subscription"))
    return sub["id"] if isinstance(sub, dict) else sub


def hubspot_date(value):
    """HubSpot date value (YYYY-MM-DD or epoch ms) -> YYYY-MM-DD, or None."""
    if not value:
        return None
    if str(value).isdigit():
        return to_date(int(value) / 1000)
    return str(value)[:10]


def monthly_amount(sub):
    """Monthly recurring revenue for a subscription, before tax and discounts."""
    total = 0.0
    for item in sub["items"]["data"]:
        price = item["price"]
        recurring = price.get("recurring") or {}
        amount = (price.get("unit_amount") or 0) * item.get("quantity", 1) / 100
        interval, count = recurring.get("interval"), recurring.get("interval_count", 1)
        if interval == "year":
            amount /= 12 * count
        elif interval == "month":
            amount /= count
        elif interval == "week":
            amount *= 52 / 12 / count
        total += amount
    return round(total, 2)


def commitment_props(sub):
    """Phase and commitment end date, read from the subscription schedule if there is one."""
    meta = sub.get("metadata", {})
    phase = meta.get("phase") or ("commitment" if meta.get("commitment_months", "0") != "0" else None)
    props = {"stripe_phase": phase} if phase else {}
    # Stripe releases the schedule when the last phase starts, so the end date is also kept in metadata.
    if meta.get("commitment_end_date"):
        props["stripe_commitment_end_date"] = meta["commitment_end_date"]

    schedule_id = sub.get("schedule")
    if schedule_id:
        schedule = stripe.SubscriptionSchedule.retrieve(schedule_id).to_dict()
        for p in schedule["phases"]:
            if p.get("metadata", {}).get("commitment_months", "0") != "0" and p.get("end_date"):
                props["stripe_commitment_end_date"] = to_date(p["end_date"])
                break
    return props
