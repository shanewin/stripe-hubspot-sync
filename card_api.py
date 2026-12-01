"""Backend for the HubSpot "Stripe Billing" app card.

The card (hubspot-card/) calls GET /hubspot/card through hubspot.fetch. HubSpot appends
portalId/userId/... to the query string and signs the request (X-HubSpot-Signature-v3).
This endpoint returns live Stripe history the synced company properties don't hold:
invoices, monthly payments, refunds and plan line items.
"""
import base64
import hashlib
import hmac
import logging
import time
from collections import OrderedDict
from datetime import datetime, timezone

import stripe
from flask import Blueprint, jsonify, request

from hubspot_client import HubSpotError

log = logging.getLogger("card")

# HubSpot's v3 signature is computed over the URL with these characters decoded.
_URL_DECODE = {"%3A": ":", "%2F": "/", "%3F": "?", "%40": "@", "%21": "!", "%24": "$", "%27": "'",
               "%28": "(", "%29": ")", "%2A": "*", "%2C": ",", "%3B": ";"}
MAX_SIGNATURE_AGE_MS = 5 * 60 * 1000


def valid_hubspot_signature(secret, method, url, body, signature, timestamp):
    """Check HubSpot's X-HubSpot-Signature-v3 header."""
    try:
        if abs(time.time() * 1000 - int(timestamp)) > MAX_SIGNATURE_AGE_MS:
            return False
    except (TypeError, ValueError):
        return False
    for encoded, char in _URL_DECODE.items():
        url = url.replace(encoded, char).replace(encoded.lower(), char)
    message = f"{method}{url}{body}{timestamp}".encode()
    expected = base64.b64encode(hmac.new(secret.encode(), message, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(expected, signature or "")


def to_date(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d") if ts else None


def create_card_blueprint(hubspot, env):
    """env keys: HUBSPOT_APP_CLIENT_SECRET (required unless CARD_ALLOW_UNSIGNED=1),
    CARD_PUBLIC_BASE_URL (the https URL HubSpot calls), HUBSPOT_PORTAL_ID (optional lock)."""
    bp = Blueprint("card", __name__)
    secret = env.get("HUBSPOT_APP_CLIENT_SECRET") or ""
    allow_unsigned = env.get("CARD_ALLOW_UNSIGNED") == "1"
    public_base = (env.get("CARD_PUBLIC_BASE_URL") or "").rstrip("/")
    portal_lock = env.get("HUBSPOT_PORTAL_ID") or ""

    if not secret and not allow_unsigned:
        log.warning("Card endpoint disabled: set HUBSPOT_APP_CLIENT_SECRET (or CARD_ALLOW_UNSIGNED=1 for local dev)")

    def authorized():
        if secret:
            # Verify against the public URL HubSpot called, not the local one Flask sees.
            path = request.full_path[:-1] if request.full_path.endswith("?") else request.full_path
            url = (public_base or request.host_url.rstrip("/")) + path
            ok = valid_hubspot_signature(secret, request.method, url, request.get_data(as_text=True),
                                         request.headers.get("X-HubSpot-Signature-v3"),
                                         request.headers.get("X-HubSpot-Request-Timestamp"))
            if not ok:
                log.warning("Card request rejected: bad or missing HubSpot signature")
                return False
        elif not allow_unsigned:
            return False
        if portal_lock and request.args.get("portalId") != portal_lock:
            log.warning("Card request rejected: portal %s", request.args.get("portalId"))
            return False
        return True

    @bp.get("/hubspot/card")
    def card():
        if not authorized():
            return jsonify(error="unauthorized"), 401
        company_id = request.args.get("companyId", "")
        if not company_id.isdigit():
            return jsonify(error="companyId required"), 400
        try:
            company = hubspot.get_company(company_id, ["stripe_customer_id"])
        except HubSpotError as e:
            if e.status == 404:
                return jsonify(error="company not found"), 404
            return jsonify(error=f"HubSpot lookup failed ({e.status})"), 502
        customer_id = (company.get("properties") or {}).get("stripe_customer_id")
        if not customer_id:
            return jsonify(linked=False), 200
        try:
            return jsonify(linked=True, **card_data(customer_id)), 200
        except stripe.StripeError as e:
            log.exception("Stripe error building card for company %s", company_id)
            return jsonify(error=f"Stripe error: {e.user_message or type(e).__name__}"), 502

    return bp


def card_data(customer_id):
    customer = stripe.Customer.retrieve(customer_id).to_dict()
    # Customers on a Stripe test clock live in simulated time; use it for "today".
    as_of = time.time()
    if customer.get("test_clock"):
        as_of = stripe.test_helpers.TestClock.retrieve(customer["test_clock"])["frozen_time"]

    invoices = [i.to_dict() for i in stripe.Invoice.list(customer=customer_id, limit=100).auto_paging_iter()]
    invoices = [i for i in invoices if i["status"] != "draft"]
    notes = [n.to_dict() for n in stripe.CreditNote.list(customer=customer_id, limit=100).auto_paging_iter()]
    notes = [n for n in notes if n["status"] == "issued"]

    paid = [i for i in invoices if i["status"] == "paid"]
    lifetime_paid = sum(i["amount_paid"] for i in paid) / 100
    refunded = sum(n["total"] for n in notes) / 100
    # Charges are the source of truth for failures (an invoice paid by hand after a
    # failure can still show attempt_count 1).
    charges = [c.to_dict() for c in stripe.Charge.list(customer=customer_id, limit=100).auto_paging_iter()]
    failed = [c for c in charges if c["status"] == "failed"]
    succeeded = [c for c in charges if c["status"] == "succeeded"]

    return {
        "asOf": to_date(as_of),
        "customer": {
            "since": to_date(customer["created"]),
            "email": customer.get("email"),
            "currency": (customer.get("currency") or "usd").upper(),
            # Stripe stores credit as a negative balance
            "creditBalance": max(0, -(customer.get("balance") or 0)) / 100,
        },
        "subscription": subscription_data(customer_id),
        "invoices": [{
            "id": i["id"],
            "number": i.get("number"),
            "date": to_date((i.get("status_transitions") or {}).get("finalized_at") or i["created"]),
            "paidDate": to_date((i.get("status_transitions") or {}).get("paid_at")),
            "amount": i["total"] / 100,
            "amountDue": i["amount_remaining"] / 100,
            "status": i["status"],
            "attempts": i.get("attempt_count", 0),
            "url": i.get("hosted_invoice_url"),
        } for i in invoices[:12]],
        "monthly": monthly_totals(paid, notes, as_of),
        "creditNotes": [{
            "number": n["number"],
            "date": to_date(n["created"]),
            "amount": n["total"] / 100,
            "reason": (n.get("reason") or "other").replace("_", " "),
            "invoice": n.get("invoice") if isinstance(n.get("invoice"), str) else (n.get("invoice") or {}).get("id"),
        } for n in notes],
        "totals": {
            "lifetimePaid": lifetime_paid,
            "refunded": refunded,
            "net": round(lifetime_paid - refunded, 2),
            "paidInvoices": len(paid),
            "successfulPayments": len(succeeded),
            "failedPayments": len(failed),
            "lastFailure": to_date(max(c["created"] for c in failed)) if failed else None,
        },
    }


def subscription_data(customer_id):
    subs = [s.to_dict() for s in stripe.Subscription.list(customer=customer_id, status="all", limit=10)]
    if not subs:
        return None
    sub = next((s for s in subs if s["status"] not in ("canceled", "incomplete_expired")), subs[0])
    products = {}
    items = []
    for item in sub["items"]["data"]:
        price = item["price"]
        product_id = price["product"] if isinstance(price["product"], str) else price["product"]["id"]
        if product_id not in products:
            products[product_id] = stripe.Product.retrieve(product_id)["name"]
        recurring = price.get("recurring") or {}
        items.append({
            "name": products[product_id],
            "quantity": item.get("quantity", 1),
            "unitAmount": (price.get("unit_amount") or 0) / 100,
            "interval": recurring.get("interval"),
            "intervalCount": recurring.get("interval_count", 1),
        })
    first = sub["items"]["data"][0] if sub["items"]["data"] else {}
    return {
        "id": sub["id"],
        "status": sub["status"],
        "startDate": to_date(sub.get("start_date")),
        "periodStart": to_date(first.get("current_period_start") or sub.get("current_period_start")),
        "periodEnd": to_date(first.get("current_period_end") or sub.get("current_period_end")),
        "cancelAtPeriodEnd": bool(sub.get("cancel_at_period_end")),
        "cancelAt": to_date(sub.get("cancel_at")),
        "canceledAt": to_date(sub.get("canceled_at")),
        "items": items,
    }


def monthly_totals(paid, notes, as_of, months=12):
    """Paid and refunded per calendar month for the last `months` months (oldest first)."""
    now = datetime.fromtimestamp(as_of, tz=timezone.utc)
    keys = []
    y, m = now.year, now.month
    for _ in range(months):
        keys.append(f"{y:04d}-{m:02d}")
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    buckets = OrderedDict((k, {"month": k, "paid": 0.0, "refunded": 0.0}) for k in reversed(keys))
    for i in paid:
        ts = (i.get("status_transitions") or {}).get("paid_at") or i["created"]
        k = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m")
        if k in buckets:
            buckets[k]["paid"] += i["amount_paid"] / 100
    for n in notes:
        k = datetime.fromtimestamp(n["created"], tz=timezone.utc).strftime("%Y-%m")
        if k in buckets:
            buckets[k]["refunded"] += n["total"] / 100
    return list(buckets.values())
