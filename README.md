# Stripe → HubSpot Billing Sync

Shows each customer's Stripe billing status on their HubSpot company record, so sales and account teams can spot payment problems without logging into Stripe.

<img src="docs/screenshots/card-summary.png" alt="Stripe Billing card on a HubSpot company record" width="560">

## What it does

- **Keeps 18 billing fields up to date** on every linked HubSpot company: payment status, MRR, open balance, next invoice, card on file, and more.
- **Creates a task when a payment fails**, assigned to the account owner, and closes it automatically once the invoice is paid.
- **Moves the deal to Closed Won** when the customer's subscription starts (optional).
- **Adds a "Stripe Billing" card** to company records, with alerts, invoices, a 12-month payments chart and refunds.

## How it works

```
 Stripe                      This app                         HubSpot
┌──────────┐  "something   ┌──────────────────────┐  writes  ┌───────────────────────┐
│ Customer │  happened"    │ 1. Checks the notice │ ───────► │ Company fields        │
│ Invoices │ ────────────► │    is really Stripe  │          │ Tasks · Deal stage    │
│ Payments │               │ 2. Reads the latest  │          └───────────┬───────────┘
└──────────┘ ◄──────────── │    state from Stripe │                      │ shows
               reads       │ 3. Finds the company │ ◄──── card asks ─────┤
                           └──────────────────────┘   for live history   ▼
                                                                 Stripe Billing card
```

1. Stripe sends a notice (a *webhook*) whenever billing changes.
2. The app verifies it, then re-reads the customer from Stripe. Notices can arrive late or out of order, so the app never trusts their contents.
3. It finds the matching HubSpot company and updates its fields.
4. When someone opens the company, the card shows those fields and asks the app for live history (invoices, payments, refunds) straight from Stripe.

## How records are linked

**One Stripe customer = one HubSpot company.** Either side can hold the link:

| Where | Field | Example |
|---|---|---|
| Stripe customer → metadata | `hubspot_company_id` | `12345678901` |
| HubSpot company → property | **Stripe Customer ID** | `cus_AbC123` |

The app checks Stripe first, then HubSpot. Customers with neither are skipped. Filling in **Stripe Customer ID** on the company is usually easiest.

Optional: put `hubspot_deal_id` in the **subscription's** metadata to have that deal moved to Closed Won when the subscription starts.

## Data mapping

### Stripe → HubSpot company fields

All fields are created in a property group called **Stripe Billing**.

| HubSpot field | Internal name | Comes from Stripe | How it's worked out |
|---|---|---|---|
| Stripe Customer ID | `stripe_customer_id` | Customer ID | Copied. Used for linking. |
| Stripe Subscription ID | `stripe_subscription_id` | Subscription ID | Copied |
| Stripe Payment Status | `stripe_payment_status` | Subscription status | active / trialing → **Current** · past_due → **Past due** · unpaid → **Unpaid** · incomplete → **Incomplete** · paused → **Paused** · canceled → **Canceled**. A failed payment sets **Past due**. |
| Stripe MRR | `stripe_mrr` | Subscription prices × quantities | Converted to a monthly amount (yearly ÷ 12, weekly × 52 ÷ 12). Before tax and discounts. 0 when canceled. |
| Stripe Phase | `stripe_phase` | Subscription metadata `phase` / `commitment_months` | "Commitment" or "Month to month" |
| Stripe Commitment End Date | `stripe_commitment_end_date` | Subscription schedule, or metadata `commitment_end_date` | End of the commitment phase |
| Stripe Last Payment Date | `stripe_last_payment_date` | Invoice paid date | Only ever moves forward |
| Stripe Total Refunded | `stripe_total_refunded` | Credit notes | Sum of all issued credit notes |
| Stripe Next Invoice Date | `stripe_next_invoice_date` | Current billing period end | Blank if canceling or paused |
| Stripe Next Invoice Amount | `stripe_next_invoice_amount` | Stripe's preview of the next invoice | Includes tax and discounts |
| Stripe Card on File | `stripe_card` | Default payment method | e.g. "Visa •••• 4242" |
| Stripe Card Expires | `stripe_card_expires` | Card expiry month/year | Last day of the expiry month (handy for "expiring soon" workflows) |
| Stripe Open Balance | `stripe_open_balance` | Unpaid invoices | Total still owed |
| Stripe Failed Payment Attempts | `stripe_failed_attempts` | Oldest unpaid invoice | Number of failed charge attempts |
| Stripe Next Retry Date | `stripe_next_retry_date` | Oldest unpaid invoice | When Stripe will retry automatically |
| Stripe Invoice Number | `stripe_invoice_number` | Unpaid invoice, else latest | Copied |
| Stripe Invoice Link | `stripe_invoice_url` | Same invoice | Payment page link to send the customer |
| Stripe Dashboard Link | `stripe_dashboard_url` | Customer + account | Opens the customer in Stripe |

### Which Stripe events trigger an update

| Stripe event | What happens in HubSpot |
|---|---|
| `customer.subscription.created` | Company fields updated. Linked deal → Closed Won, amount = MRR. |
| `customer.subscription.updated` / `.deleted` | MRR, status, phase, commitment end date updated |
| `invoice.paid` | Status → Current, last payment date set, that invoice's open task closed |
| `invoice.payment_failed` | Status → Past due, **task created** for the owner (one per invoice) |
| `invoice.voided` | That invoice's open task closed |
| `credit_note.created` | Total refunded recalculated |
| `customer.updated`, `payment_method.updated`, `invoice.finalized` | Card, balance, next invoice and links refreshed |

### Payment-failed tasks

One high-priority task per failed invoice, due 9am Eastern the next business day. Stripe's automatic retries don't create duplicates. When the invoice is paid or voided, the task is marked complete with a note saying why.

<img src="docs/screenshots/payment-failed-tasks.png" alt="Payment failed tasks on the company timeline" width="560">

### The Stripe Billing card

The top of the card comes from the **company fields above**. The tabs load **live from Stripe** each time the card opens; that history isn't stored in HubSpot.

| Card section | Source | Shows |
|---|---|---|
| Status tag, phase tag | Fields | Payment status (colored), commitment vs month to month |
| Buttons | Fields | **Open unpaid invoice** (or **Latest invoice**), **Open in Stripe** |
| Alerts | Fields | Payment failed (amount owed, attempts, retry date) · card expired / expiring within 60 days · commitment ending within 60 days · scheduled cancellation · first payment not yet made |
| MRR · Open balance · Next invoice | Fields | As in the table above |
| Lifetime net | Live | All paid invoices minus refunds |
| Overview tab | Both | Plan and price, current period, customer since, card on file, last payment, "X of Y charges succeeded", commitment progress bar |
| Invoices tab | Live | Last 12 invoices with status (Paid, Failed, Open, Void) and links |
| Payments tab | Live | Paid all time, refunded, net revenue, failed charges, monthly chart |
| Refunds tab | Live | Each credit note with date, reason and amount |

<table>
<tr>
<td><img src="docs/screenshots/card-overview.png" alt="Overview tab" width="400"></td>
<td><img src="docs/screenshots/card-invoices.png" alt="Invoices tab" width="400"></td>
</tr>
<tr>
<td align="center">Overview</td>
<td align="center">Invoices</td>
</tr>
<tr>
<td><img src="docs/screenshots/card-payments-totals.png" alt="Payments totals" width="400"><br><img src="docs/screenshots/card-payments-chart.png" alt="Payments chart" width="400"></td>
<td valign="top"><img src="docs/screenshots/card-refunds.png" alt="Refunds tab" width="400"></td>
</tr>
<tr>
<td align="center">Payments</td>
<td align="center">Refunds</td>
</tr>
</table>

## Setup

### What you need

- **Python 3.10+**
- **A Stripe account** (use test mode first) and the [Stripe CLI](https://docs.stripe.com/stripe-cli)
- **A HubSpot account** with a [private app](https://developers.hubspot.com/docs/api/private-apps) that can read and write companies, deals and tasks, and create company properties
- For the card only: **Node.js** and the [HubSpot CLI](https://developers.hubspot.com/docs/developer-tooling/local-development/hubspot-cli/install-the-cli) (`npm install -g @hubspot/cli`)

### 1. Download and install

```bash
git clone https://github.com/<your-username>/stripe-hubspot-sync.git
cd stripe-hubspot-sync
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Add your keys

```bash
cp .env.example .env
```

Open `.env` and fill in at least `STRIPE_SECRET_KEY` and `HUBSPOT_TOKEN`. Each setting is explained in the file.

### 3. Create the HubSpot fields

```bash
.venv/bin/python setup_hubspot.py
```

This adds the 18 **Stripe Billing** fields to companies. It's safe to run again. If `TEST_STRIPE_CUSTOMER_ID` is set, it also creates a sample company and deal linked to that Stripe test customer.

### 4. Start the app

```bash
.venv/bin/python app.py
```

Leave this running. It listens on `http://localhost:4242`.

### 5. Send Stripe events to the app

In a **second terminal**:

```bash
stripe listen --api-key "$(grep '^STRIPE_SECRET_KEY=' .env | cut -d= -f2)" \
  --events customer.subscription.created,customer.subscription.updated,customer.subscription.deleted,invoice.paid,invoice.payment_failed,credit_note.created,customer.updated,payment_method.updated,invoice.finalized,invoice.voided \
  --forward-to localhost:4242/webhook
```

It prints `Your webhook signing secret is whsec_...`. Put that in `.env` as `STRIPE_WEBHOOK_SECRET`, then restart the app (step 4).

> Passing `--api-key` keeps the CLI on your test key even if it defaults to live mode.

### 6. Check it works

In a **third terminal**, change something on a linked Stripe test customer, or run:

```bash
stripe trigger customer.updated --api-key "$(grep '^STRIPE_SECRET_KEY=' .env | cut -d= -f2)"
```

The `stripe listen` window should show `[200]`. A triggered customer isn't linked to HubSpot, so the app logs `No HubSpot company linked ... skipping`, which means everything is connected. For a linked customer, the company's Stripe Billing fields update within seconds.

### 7. Add the card (optional)

```bash
cd hubspot-card/src/app/cards && npm install && cd ../../..
hs init                 # first time only: connects the CLI to your HubSpot account
hs project upload       # first time, and after changing any *-hsmeta.json or local.json
hs project dev          # choose "Test on your project account"
```

Then open any company record → **Customize** → middle column → **+** → **Card library** → **App** → **Stripe Billing**.

The card's live tabs only load while `hs project dev` and the app are both running, because `local.json` points the card at `localhost:4242`. The top of the card works either way.

## Running it for real

Locally, everything stops when your laptop does. For an always-on setup:

1. **Host the app** on any service that runs Python (Render, Railway, Fly.io, Heroku...).
2. **Add a webhook endpoint** in Stripe → Developers → Webhooks: `https://<your-host>/webhook`, with the events listed above. Use its signing secret as `STRIPE_WEBHOOK_SECRET`.
3. **Point the card at your host.** Replace `https://stripe-sync-backend.example.com` in `StripeBillingCard.tsx` and `app-hsmeta.json` with your address, run `hs project upload`, and set `HUBSPOT_APP_CLIENT_SECRET` and `CARD_PUBLIC_BASE_URL` in the host's settings. Remove `CARD_ALLOW_UNSIGNED`.

## Project layout

| File | What it does |
|---|---|
| `app.py` | Receives Stripe notices and checks they're genuine |
| `sync.py` | Works out every field and writes it to HubSpot |
| `card_api.py` | Supplies live history to the card |
| `hubspot_client.py` | Talks to HubSpot, with automatic retries |
| `setup_hubspot.py` | Creates the fields (and optional sample data) |
| `hubspot-card/` | The Stripe Billing card |
| `architecture.html` | Diagram of how the pieces fit together |

## Good to know

- **Safe to repeat.** Every value is recalculated from Stripe, so duplicate or late notices never double-count.
- **Signed requests only.** Stripe notices without a valid signature are rejected. In production, card requests are checked with HubSpot's signature.
- **Retries.** If HubSpot is busy or down, the app tells Stripe to send the notice again later.
- **Limits:** one Stripe account and one HubSpot account per installation. MRR covers one active subscription per customer and assumes standard per-unit prices. Processed notices are remembered in memory only, so a restart forgets them (harmless, since updates are repeatable).
