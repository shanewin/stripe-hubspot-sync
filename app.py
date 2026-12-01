"""Webhook receiver: Stripe -> this app -> HubSpot.

Run:   .venv/bin/python app.py
Then:  stripe listen --forward-to localhost:4242/webhook
"""
import json
import logging

import stripe
from dotenv import dotenv_values
from flask import Flask, request

from card_api import create_card_blueprint
from hubspot_client import HubSpot, HubSpotError
from sync import Syncer

env = dotenv_values(".env")
stripe.api_key = env["STRIPE_SECRET_KEY"]
WEBHOOK_SECRET = env["STRIPE_WEBHOOK_SECRET"]
OWNER_ID = env.get("HUBSPOT_OWNER_ID") or ""                    # who gets "Payment failed" tasks
CLOSED_WON_STAGE = env.get("HUBSPOT_CLOSED_WON_STAGE_ID") or ""  # deal stage when a subscription starts

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("sync.log")],
)
log = logging.getLogger("app")

app = Flask(__name__)
hubspot = HubSpot(env["HUBSPOT_TOKEN"])
syncer = Syncer(hubspot, OWNER_ID, CLOSED_WON_STAGE)
app.register_blueprint(create_card_blueprint(hubspot, env))  # GET /hubspot/card for the HubSpot app card
processed_event_ids = set()  # Stripe can deliver the same event more than once


@app.post("/webhook")
def webhook():
    payload = request.get_data()
    try:
        # Rejects anything not signed by Stripe
        stripe.Webhook.construct_event(payload, request.headers.get("Stripe-Signature", ""), WEBHOOK_SECRET)
    except (ValueError, stripe.SignatureVerificationError) as e:
        log.warning("Rejected webhook: %s", e)
        return "invalid signature", 400

    event = json.loads(payload)
    if event["id"] in processed_event_ids:
        log.info("Duplicate %s %s - already processed", event["type"], event["id"])
        return "duplicate", 200

    try:
        result = syncer.handle(event)
    except HubSpotError as e:
        # Non-2xx tells Stripe to retry this event later
        log.error("HubSpot error on %s %s: %s", event["type"], event["id"], e)
        return "hubspot error", 500
    except Exception:
        log.exception("Failed on %s %s", event["type"], event["id"])
        return "error", 500

    processed_event_ids.add(event["id"])
    return result, 200


if __name__ == "__main__":
    app.run(port=4242)
