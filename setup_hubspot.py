"""One-time setup: create stripe_ fields, a test company and deal, and link them to Stripe.

Safe to run more than once: existing fields and records are reused, not duplicated.
"""
import stripe
from dotenv import dotenv_values

from hubspot_client import HubSpot

env = dotenv_values(".env")
stripe.api_key = env["STRIPE_SECRET_KEY"]
hs = HubSpot(env["HUBSPOT_TOKEN"])

OWNER_ID = env.get("HUBSPOT_OWNER_ID") or None              # owner of the test company/deal
STRIPE_CUSTOMER_ID = env.get("TEST_STRIPE_CUSTOMER_ID")     # an existing Stripe *test* customer
COMPANY_NAME = "Test Client SD"
DEAL_NAME = "Test Client SD - RevOps Retainer"
GROUP = "stripe_billing"
PIPELINE_ID = "default"
STAGE_START = env.get("HUBSPOT_TEST_DEAL_STAGE_ID")         # stage the test deal starts in


def text(name, label):
    return {"name": name, "label": label, "groupName": GROUP, "type": "string", "fieldType": "text"}


def number(name, label):
    return {"name": name, "label": label, "groupName": GROUP, "type": "number", "fieldType": "number"}


def date(name, label):
    return {"name": name, "label": label, "groupName": GROUP, "type": "date", "fieldType": "date"}


def select(name, label, options):
    return {
        "name": name, "label": label, "groupName": GROUP,
        "type": "enumeration", "fieldType": "select",
        "options": [{"label": lbl, "value": val, "displayOrder": i} for i, (val, lbl) in enumerate(options)],
    }


COMPANY_PROPERTIES = [
    text("stripe_customer_id", "Stripe Customer ID"),
    text("stripe_subscription_id", "Stripe Subscription ID"),
    select("stripe_payment_status", "Stripe Payment Status", [
        ("current", "Current"), ("past_due", "Past due"), ("unpaid", "Unpaid"),
        ("incomplete", "Incomplete"), ("paused", "Paused"), ("canceled", "Canceled"),
    ]),
    number("stripe_mrr", "Stripe MRR"),
    date("stripe_last_payment_date", "Stripe Last Payment Date"),
    date("stripe_commitment_end_date", "Stripe Commitment End Date"),
    select("stripe_phase", "Stripe Phase", [("commitment", "Commitment"), ("month_to_month", "Month to month")]),
    number("stripe_total_refunded", "Stripe Total Refunded"),
    # Billing snapshot - refreshed from Stripe on every event
    date("stripe_next_invoice_date", "Stripe Next Invoice Date"),
    number("stripe_next_invoice_amount", "Stripe Next Invoice Amount"),
    text("stripe_card", "Stripe Card on File"),
    date("stripe_card_expires", "Stripe Card Expires"),
    number("stripe_open_balance", "Stripe Open Balance"),
    number("stripe_failed_attempts", "Stripe Failed Payment Attempts"),
    date("stripe_next_retry_date", "Stripe Next Retry Date"),
    text("stripe_invoice_number", "Stripe Invoice Number"),
    text("stripe_invoice_url", "Stripe Invoice Link"),
    text("stripe_dashboard_url", "Stripe Dashboard Link"),
]


def main():
    # 1. Fields
    hs.create_property_group("companies", GROUP, "Stripe Billing")
    for prop in COMPANY_PROPERTIES:
        created = hs.create_property("companies", prop)
        if created:
            print(f"Field {prop['name']}: created")
        elif prop["type"] == "enumeration":
            # Keep dropdown options in sync with this file (adds any new ones)
            hs.update_property("companies", prop["name"], {"options": prop["options"]})
            print(f"Field {prop['name']}: already exists, options updated")
        else:
            print(f"Field {prop['name']}: already exists")

    if not STRIPE_CUSTOMER_ID or not STAGE_START:
        print("\nFields done. Set TEST_STRIPE_CUSTOMER_ID and HUBSPOT_TEST_DEAL_STAGE_ID in .env "
              "to also create the linked test company and deal.")
        return
    owner = {"hubspot_owner_id": OWNER_ID} if OWNER_ID else {}

    # 2. Company
    company = hs.find_company_by("name", COMPANY_NAME)
    if company:
        print(f"Company: found {company['id']}")
    else:
        company = hs.create_company({"name": COMPANY_NAME, **owner,
                                     "stripe_customer_id": STRIPE_CUSTOMER_ID})
        print(f"Company: created {company['id']}")
    company_id = company["id"]
    hs.update_company(company_id, {"stripe_customer_id": STRIPE_CUSTOMER_ID})

    # 3. Deal, linked to the company
    deal = hs.find_deal_by_name(DEAL_NAME)
    if deal:
        print(f"Deal: found {deal['id']}")
    else:
        deal = hs.create_deal({
            "dealname": DEAL_NAME,
            "amount": "2500",
            "pipeline": PIPELINE_ID,
            "dealstage": STAGE_START,
            **owner,
        })
        print(f"Deal: created {deal['id']}")
    deal_id = deal["id"]
    hs.associate_deal_to_company(deal_id, company_id)
    print("Deal linked to company")

    # 4. Link Stripe back to HubSpot
    stripe.Customer.modify(STRIPE_CUSTOMER_ID,
                           metadata={"hubspot_company_id": company_id, "hubspot_deal_id": deal_id})
    subs = stripe.Subscription.list(customer=STRIPE_CUSTOMER_ID, limit=1)
    if subs.data:
        stripe.Subscription.modify(subs.data[0].id, metadata={"hubspot_deal_id": deal_id})
        print(f"Stripe customer and subscription {subs.data[0].id} now point to HubSpot")

    print(f"\nDone. HubSpot company {company_id}, deal {deal_id}")


if __name__ == "__main__":
    main()
