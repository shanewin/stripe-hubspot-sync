import { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  BarChart,
  Box,
  Button,
  DescriptionList,
  DescriptionListItem,
  Divider,
  EmptyState,
  ErrorState,
  Flex,
  Link,
  LoadingSpinner,
  ProgressBar,
  Statistics,
  StatisticsItem,
  StatusTag,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
  Tag,
  Text,
  hubspot,
} from '@hubspot/ui-extensions';
import type { CrmContext } from '@hubspot/ui-extensions';
import { useRecordPropertiesCurrent } from '@hubspot/ui-extensions/crm';

// Public HTTPS address of the sync app (app.py). During `hs project dev`, local.json
// proxies it to http://localhost:4242. Must match permittedUrls.fetch in app-hsmeta.json.
const BACKEND_URL = 'https://stripe-sync-backend.example.com';

const PROPERTIES = [
  'stripe_customer_id',
  'stripe_payment_status',
  'stripe_mrr',
  'stripe_open_balance',
  'stripe_failed_attempts',
  'stripe_next_retry_date',
  'stripe_next_invoice_date',
  'stripe_next_invoice_amount',
  'stripe_card',
  'stripe_card_expires',
  'stripe_last_payment_date',
  'stripe_commitment_end_date',
  'stripe_phase',
  'stripe_total_refunded',
  'stripe_invoice_number',
  'stripe_invoice_url',
  'stripe_dashboard_url',
];

// ---------- Live data from the backend (card_api.py) ----------
interface LiveInvoice {
  id: string;
  number: string | null;
  date: string | null;
  paidDate: string | null;
  amount: number;
  amountDue: number;
  status: string;
  attempts: number;
  url: string | null;
}
interface LiveData {
  linked: boolean;
  asOf: string;
  customer: {
    since: string;
    email: string | null;
    currency: string;
    creditBalance: number;
  };
  subscription: null | {
    status: string;
    startDate: string | null;
    periodStart: string | null;
    periodEnd: string | null;
    cancelAtPeriodEnd: boolean;
    cancelAt: string | null;
    items: {
      name: string;
      quantity: number;
      unitAmount: number;
      interval: string | null;
      intervalCount: number;
    }[];
  };
  invoices: LiveInvoice[];
  monthly: { month: string; paid: number; refunded: number }[];
  creditNotes: {
    number: string;
    date: string;
    amount: number;
    reason: string;
  }[];
  totals: {
    lifetimePaid: number;
    refunded: number;
    net: number;
    paidInvoices: number;
    successfulPayments: number;
    failedPayments: number;
    lastFailure: string | null;
  };
}

// ---------- Formatting helpers ----------
const MONTHS = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
];

/** HubSpot date values arrive as epoch-ms strings or YYYY-MM-DD; normalise to YYYY-MM-DD. */
function toDay(value: string | null | undefined): string | null {
  if (!value) return null;
  if (/^\d+$/.test(value))
    return new Date(Number(value)).toISOString().slice(0, 10);
  return value.slice(0, 10);
}

function dayNumber(day: string): number {
  const [y, m, d] = day.split('-').map(Number);
  return Date.UTC(y, m - 1, d) / 86_400_000;
}

function daysBetween(from: string, to: string): number {
  return Math.round(dayNumber(to) - dayNumber(from));
}

function fmtDate(day: string | null | undefined): string {
  if (!day) return '—';
  const [y, m, d] = day.split('-').map(Number);
  return `${MONTHS[m - 1]} ${d}, ${y}`;
}

function fmtMonth(key: string): string {
  const [y, m] = key.split('-').map(Number);
  return `${MONTHS[m - 1]} '${String(y).slice(2)}`;
}

function money(
  value: number | string | null | undefined,
  currency = 'USD',
): string {
  const n = typeof value === 'string' ? Number(value) : value;
  if (n === null || n === undefined || Number.isNaN(n)) return '—';
  try {
    return new Intl.NumberFormat('en-US', {
      style: 'currency',
      currency,
    }).format(n);
  } catch {
    return `$${n.toFixed(2)}`;
  }
}

function num(value: string | null | undefined): number | null {
  if (value === null || value === undefined || value === '') return null;
  const n = Number(value);
  return Number.isNaN(n) ? null : n;
}

function intervalLabel(interval: string | null, count: number): string {
  if (!interval) return 'one-time';
  const short: Record<string, string> = {
    day: 'day',
    week: 'wk',
    month: 'mo',
    year: 'yr',
  };
  return count > 1
    ? `every ${count} ${interval}s`
    : `/${short[interval] ?? interval}`;
}

type TagVariant = 'danger' | 'warning' | 'info' | 'success' | 'default';

const STATUS: Record<string, { label: string; variant: TagVariant }> = {
  current: { label: 'Current', variant: 'success' },
  past_due: { label: 'Past due', variant: 'danger' },
  unpaid: { label: 'Unpaid', variant: 'danger' },
  incomplete: { label: 'Incomplete', variant: 'warning' },
  paused: { label: 'Paused', variant: 'info' },
  canceled: { label: 'Canceled', variant: 'default' },
};

function invoiceTag(inv: LiveInvoice): { label: string; variant: TagVariant } {
  switch (inv.status) {
    case 'paid':
      return { label: 'Paid', variant: 'success' };
    case 'open':
      return inv.attempts > 0
        ? { label: 'Failed', variant: 'danger' }
        : { label: 'Open', variant: 'warning' };
    case 'void':
      return { label: 'Void', variant: 'default' };
    case 'uncollectible':
      return { label: 'Uncollectible', variant: 'danger' };
    default:
      return { label: inv.status, variant: 'info' };
  }
}

type Section = 'overview' | 'invoices' | 'payments' | 'refunds';

// ---------- Card ----------
hubspot.extend<'crm.record.tab'>(({ context }) => (
  <StripeBillingCard context={context} />
));

function StripeBillingCard({ context }: { context: CrmContext }) {
  const companyId = context.crm.objectId;
  const {
    properties: p,
    isLoading,
    error: propsError,
  } = useRecordPropertiesCurrent({ properties: PROPERTIES });

  const [live, setLive] = useState<LiveData | null>(null);
  const [liveError, setLiveError] = useState<string | null>(null);
  const [liveLoading, setLiveLoading] = useState(true);
  const [reloadKey, setReloadKey] = useState(0);
  const [section, setSection] = useState<Section>('overview');

  // Load live Stripe history from the sync app; reruns when Refresh/Try again bumps reloadKey.
  useEffect(() => {
    let cancelled = false;
    hubspot
      .fetch(`${BACKEND_URL}/hubspot/card?companyId=${companyId}`, {
        method: 'GET',
        timeout: 20000,
      })
      .then(async (res) => {
        const body = await res.json();
        if (!res.ok) throw new Error(body?.error ?? `HTTP ${res.status}`);
        if (!cancelled) setLive(body as LiveData);
      })
      .catch((e: unknown) => {
        if (!cancelled)
          setLiveError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (!cancelled) setLiveLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [companyId, reloadKey]);

  const loadLive = useCallback(() => {
    setLiveLoading(true);
    setLiveError(null);
    setReloadKey((k) => k + 1);
  }, []);

  if (isLoading)
    return <LoadingSpinner label="Loading billing data" layout="centered" />;
  if (propsError)
    return (
      <ErrorState title="Couldn't read this company's billing fields">
        {propsError.message}
      </ErrorState>
    );
  if (!p.stripe_customer_id) {
    return (
      <EmptyState
        title="Not linked to Stripe"
        imageName="integrations"
        layout="horizontal"
      >
        <Text>
          This company has no Stripe customer yet. Add the HubSpot company ID to
          the Stripe customer&apos;s metadata (hubspot_company_id) or set the
          Stripe Customer ID field, and billing will appear here after the next
          Stripe event.
        </Text>
      </EmptyState>
    );
  }

  const today = live?.asOf ?? new Date().toISOString().slice(0, 10);
  const status = STATUS[p.stripe_payment_status ?? ''] ?? {
    label: p.stripe_payment_status ?? 'Unknown',
    variant: 'default',
  };
  const openBalance = num(p.stripe_open_balance) ?? 0;
  const failedAttempts = num(p.stripe_failed_attempts) ?? 0;
  const cardExpires = toDay(p.stripe_card_expires);
  const commitmentEnd = toDay(p.stripe_commitment_end_date);
  const nextInvoiceDate = toDay(p.stripe_next_invoice_date);
  const currency = live?.customer.currency ?? 'USD';

  return (
    <Flex direction="column" gap="medium">
      {/* Header */}
      <Flex justify="between" align="center" wrap gap="small">
        <Flex gap="small" align="center">
          <StatusTag variant={status.variant}>{status.label}</StatusTag>
          {p.stripe_phase && (
            <Tag variant={p.stripe_phase === 'commitment' ? 'info' : 'default'}>
              {p.stripe_phase === 'commitment'
                ? 'In commitment'
                : 'Month to month'}
            </Tag>
          )}
        </Flex>
        <Flex gap="small">
          {p.stripe_invoice_url && (
            <Button
              size="sm"
              variant="secondary"
              href={{ url: p.stripe_invoice_url, external: true }}
            >
              {openBalance > 0
                ? `Open unpaid invoice ${p.stripe_invoice_number ?? ''}`
                : 'Latest invoice'}
            </Button>
          )}
          {p.stripe_dashboard_url && (
            <Button
              size="sm"
              variant="secondary"
              href={{ url: p.stripe_dashboard_url, external: true }}
            >
              Open in Stripe
            </Button>
          )}
        </Flex>
      </Flex>

      <Alerts
        today={today}
        status={p.stripe_payment_status}
        openBalance={openBalance}
        failedAttempts={failedAttempts}
        nextRetry={toDay(p.stripe_next_retry_date)}
        card={p.stripe_card}
        cardExpires={cardExpires}
        commitmentEnd={commitmentEnd}
        live={live}
        currency={currency}
      />

      {/* Key numbers */}
      <Statistics>
        <StatisticsItem label="MRR" number={money(p.stripe_mrr, currency)} />
        <StatisticsItem
          label="Open balance"
          number={money(openBalance, currency)}
        />
        <StatisticsItem
          label="Next invoice"
          number={
            nextInvoiceDate
              ? money(p.stripe_next_invoice_amount, currency)
              : '—'
          }
        >
          <Text variant="microcopy">
            {nextInvoiceDate ? fmtDate(nextInvoiceDate) : 'None scheduled'}
          </Text>
        </StatisticsItem>
        <StatisticsItem
          label="Lifetime net"
          number={
            live ? money(live.totals.net, currency) : liveLoading ? '…' : '—'
          }
        >
          <Text variant="microcopy">Paid minus refunds</Text>
        </StatisticsItem>
      </Statistics>

      <Divider />

      {/* Section switcher (plain buttons: HubSpot's Tabs didn't re-render when live data arrived) */}
      <Flex gap="small" wrap align="center">
        {(
          [
            ['overview', 'Overview'],
            [
              'invoices',
              live ? `Invoices (${live.invoices.length})` : 'Invoices',
            ],
            ['payments', 'Payments'],
            [
              'refunds',
              live ? `Refunds (${live.creditNotes.length})` : 'Refunds',
            ],
          ] as [Section, string][]
        ).map(([id, label]) => (
          <Button
            key={id}
            size="sm"
            variant={section === id ? 'primary' : 'secondary'}
            onClick={() => setSection(id)}
          >
            {label}
          </Button>
        ))}
      </Flex>

      {section === 'overview' && (
        <Overview
          p={p}
          live={live}
          today={today}
          cardExpires={cardExpires}
          commitmentEnd={commitmentEnd}
          currency={currency}
        />
      )}
      {section !== 'overview' && (
        <LiveSection loading={liveLoading} error={liveError} onRetry={loadLive}>
          {live && section === 'invoices' && (
            <InvoicesTable invoices={live.invoices} currency={currency} />
          )}
          {live && section === 'payments' && (
            <Payments live={live} currency={currency} />
          )}
          {live && section === 'refunds' && (
            <Refunds live={live} currency={currency} />
          )}
        </LiveSection>
      )}

      <Divider />
      <Flex justify="between" align="center" wrap gap="small">
        <Text variant="microcopy">
          Summary syncs on every Stripe event; details load live from Stripe
          {live && live.asOf !== new Date().toISOString().slice(0, 10)
            ? ` (test clock: ${fmtDate(live.asOf)})`
            : ''}
          .
        </Text>
        <Button
          size="xs"
          variant="secondary"
          onClick={loadLive}
          disabled={liveLoading}
        >
          {liveLoading ? 'Loading…' : 'Refresh'}
        </Button>
      </Flex>
    </Flex>
  );
}

// ---------- Alerts: only what someone should act on ----------
function Alerts(props: {
  today: string;
  status: string | null;
  openBalance: number;
  failedAttempts: number;
  nextRetry: string | null;
  card: string | null;
  cardExpires: string | null;
  commitmentEnd: string | null;
  live: LiveData | null;
  currency: string;
}) {
  const {
    today,
    status,
    openBalance,
    failedAttempts,
    nextRetry,
    card,
    cardExpires,
    commitmentEnd,
    live,
    currency,
  } = props;
  const alerts = [];

  if (status === 'past_due' || status === 'unpaid') {
    alerts.push(
      <Alert
        key="pastdue"
        variant="danger"
        title={`Payment failed — ${money(openBalance, currency)} outstanding`}
      >
        {failedAttempts} failed attempt{failedAttempts === 1 ? '' : 's'}
        {nextRetry
          ? `. Stripe retries automatically on ${fmtDate(nextRetry)}`
          : ''}
        . Ask the client to update their card
        {card && card !== 'None on file' ? ` (currently ${card})` : ''}, or send
        them the unpaid invoice link above.
      </Alert>,
    );
  } else if (status === 'incomplete') {
    alerts.push(
      <Alert
        key="incomplete"
        variant="warning"
        title="First payment hasn't gone through"
      >
        The subscription starts once the first invoice is paid.
      </Alert>,
    );
  } else if (status === 'canceled') {
    alerts.push(
      <Alert key="canceled" variant="info" title="Subscription canceled">
        No recurring revenue. Check the deal and lifecycle stage are up to date.
      </Alert>,
    );
  }

  if (live?.subscription?.cancelAtPeriodEnd && status !== 'canceled') {
    alerts.push(
      <Alert
        key="cancelling"
        variant="warning"
        title={`Cancels on ${fmtDate(live.subscription.periodEnd)}`}
      >
        The client has scheduled cancellation at the end of the current period.
      </Alert>,
    );
  }

  if (cardExpires) {
    const days = daysBetween(today, cardExpires);
    if (days < 0) {
      alerts.push(
        <Alert
          key="cardexpired"
          variant="danger"
          title="Card on file has expired"
        >
          {card} expired {fmtDate(cardExpires)}. The next charge will fail
          unless the client updates it.
        </Alert>,
      );
    } else if (days <= 60) {
      alerts.push(
        <Alert
          key="cardexpiring"
          variant="warning"
          title={`Card on file expires in ${days} days`}
        >
          {card} expires {fmtDate(cardExpires)}. Ask the client to update it
          before the next invoice.
        </Alert>,
      );
    }
  }

  if (commitmentEnd) {
    const days = daysBetween(today, commitmentEnd);
    if (days >= 0 && days <= 60) {
      alerts.push(
        <Alert
          key="renewal"
          variant="tip"
          title={`Commitment ends in ${days} days`}
        >
          Ends {fmtDate(commitmentEnd)}. Good time for a renewal conversation.
        </Alert>,
      );
    }
  }

  return alerts.length ? (
    <Flex direction="column" gap="small">
      {alerts}
    </Flex>
  ) : null;
}

// ---------- Overview tab ----------
function Overview(props: {
  p: Record<string, string | null>;
  live: LiveData | null;
  today: string;
  cardExpires: string | null;
  commitmentEnd: string | null;
  currency: string;
}) {
  const { p, live, today, cardExpires, commitmentEnd, currency } = props;
  const sub = live?.subscription;
  const plan = sub?.items.length
    ? sub.items
        .map(
          (i) =>
            `${i.quantity > 1 ? `${i.quantity} × ` : ''}${i.name} · ${money(i.unitAmount, currency)}${intervalLabel(i.interval, i.intervalCount)}`,
        )
        .join(', ')
    : null;
  const t = live?.totals;
  const attempts = t ? t.successfulPayments + t.failedPayments : 0;

  // Commitment progress: from subscription start to commitment end
  let commitment = null;
  if (commitmentEnd && sub?.startDate) {
    const total = Math.max(1, daysBetween(sub.startDate, commitmentEnd));
    const elapsed = Math.min(
      total,
      Math.max(0, daysBetween(sub.startDate, today)),
    );
    const left = daysBetween(today, commitmentEnd);
    commitment = (
      <ProgressBar
        title="Commitment"
        value={elapsed}
        maxValue={total}
        showPercentage
        variant={left < 0 ? 'success' : left <= 60 ? 'warning' : 'success'}
        valueDescription={
          left < 0
            ? `Completed ${fmtDate(commitmentEnd)} · now ${p.stripe_phase === 'month_to_month' ? 'month to month' : 'past commitment'}`
            : `${fmtDate(sub.startDate)} → ${fmtDate(commitmentEnd)} · ${left} days left`
        }
      />
    );
  }

  return (
    <Flex direction="column" gap="medium">
      <Flex gap="large" wrap>
        <Box flex={1}>
          <DescriptionList direction="column">
            <DescriptionListItem label="Plan">
              <Text>{plan ?? (live ? 'No active subscription' : '…')}</Text>
            </DescriptionListItem>
            <DescriptionListItem label="Current period">
              <Text>
                {sub?.periodStart
                  ? `${fmtDate(sub.periodStart)} → ${fmtDate(sub.periodEnd)}`
                  : '—'}
              </Text>
            </DescriptionListItem>
            <DescriptionListItem label="Customer since">
              <Text>{live ? fmtDate(live.customer.since) : '…'}</Text>
            </DescriptionListItem>
          </DescriptionList>
        </Box>
        <Box flex={1}>
          <DescriptionList direction="column">
            <DescriptionListItem label="Card on file">
              <Text>
                {p.stripe_card ?? '—'}
                {cardExpires
                  ? ` · exp ${cardExpires.slice(5, 7)}/${cardExpires.slice(0, 4)}`
                  : ''}
              </Text>
            </DescriptionListItem>
            <DescriptionListItem label="Last payment">
              <Text>{fmtDate(toDay(p.stripe_last_payment_date))}</Text>
            </DescriptionListItem>
            <DescriptionListItem label="Payment record">
              <Text>
                {t
                  ? `${t.successfulPayments} of ${attempts} charges succeeded${t.failedPayments ? ` · last failure ${fmtDate(t.lastFailure)}` : ''}`
                  : '…'}
              </Text>
            </DescriptionListItem>
          </DescriptionList>
        </Box>
      </Flex>
      {commitment}
      {live && live.customer.creditBalance > 0 && (
        <Text>
          <Text inline format={{ fontWeight: 'demibold' }}>
            Account credit:{' '}
          </Text>
          {money(live.customer.creditBalance, currency)} will be applied to
          upcoming invoices.
        </Text>
      )}
    </Flex>
  );
}

// ---------- Live tabs ----------
function LiveSection(props: {
  loading: boolean;
  error: string | null;
  onRetry: () => void;
  children: React.ReactNode;
}) {
  if (props.loading)
    return <LoadingSpinner label="Loading from Stripe" layout="centered" />;
  if (props.error) {
    return (
      <ErrorState title="Couldn't load live Stripe data" type="support">
        <Text>{props.error}</Text>
        <Text variant="microcopy">
          The summary above still works. Live tabs need the sync app (app.py) to
          be running and reachable.
        </Text>
        <Button size="sm" onClick={props.onRetry}>
          Try again
        </Button>
      </ErrorState>
    );
  }
  return <>{props.children}</>;
}

function InvoicesTable({
  invoices,
  currency,
}: {
  invoices: LiveInvoice[];
  currency: string;
}) {
  if (!invoices.length)
    return (
      <EmptyState
        title="No invoices yet"
        imageName="productsShoppingCart"
        layout="horizontal"
      >
        <Text>Invoices appear once Stripe finalizes one.</Text>
      </EmptyState>
    );
  return (
    <Table bordered density="condensed">
      <TableHead>
        <TableRow>
          <TableHeader>Invoice</TableHeader>
          <TableHeader>Date</TableHeader>
          <TableHeader align="right">Amount</TableHeader>
          <TableHeader>Status</TableHeader>
          <TableHeader>Paid</TableHeader>
        </TableRow>
      </TableHead>
      <TableBody>
        {invoices.map((inv) => {
          const tag = invoiceTag(inv);
          return (
            <TableRow key={inv.id}>
              <TableCell>
                {inv.url ? (
                  <Link href={{ url: inv.url, external: true }}>
                    {inv.number ?? inv.id}
                  </Link>
                ) : (
                  (inv.number ?? inv.id)
                )}
              </TableCell>
              <TableCell>{fmtDate(inv.date)}</TableCell>
              <TableCell align="right">
                {money(inv.amount, currency)}
                {inv.status === 'open' && inv.amountDue !== inv.amount
                  ? ` (${money(inv.amountDue, currency)} due)`
                  : ''}
              </TableCell>
              <TableCell>
                <StatusTag variant={tag.variant}>{tag.label}</StatusTag>
              </TableCell>
              <TableCell>
                {inv.paidDate
                  ? fmtDate(inv.paidDate)
                  : inv.attempts
                    ? `${inv.attempts} failed attempt${inv.attempts === 1 ? '' : 's'}`
                    : '—'}
              </TableCell>
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}

function Payments({ live, currency }: { live: LiveData; currency: string }) {
  const rows = live.monthly.flatMap((m) => [
    { month: fmtMonth(m.month), amount: m.paid, type: 'Paid' },
    { month: fmtMonth(m.month), amount: m.refunded, type: 'Refunded' },
  ]);
  const t = live.totals;
  return (
    <Flex direction="column" gap="medium">
      <Statistics>
        <StatisticsItem
          label="Paid (all time)"
          number={money(t.lifetimePaid, currency)}
        />
        <StatisticsItem
          label="Refunded / credited"
          number={money(t.refunded, currency)}
        />
        <StatisticsItem label="Net revenue" number={money(t.net, currency)} />
        <StatisticsItem
          label="Failed charges"
          number={String(t.failedPayments)}
        />
      </Statistics>
      <BarChart
        data={rows}
        axes={{
          x: { field: 'month', fieldType: 'category', label: 'Month' },
          y: {
            field: 'amount',
            fieldType: 'linear',
            label: 'Amount',
            format: { type: 'currency', currencyCode: currency },
          },
          options: { groupFieldByColor: 'type' },
        }}
        options={{
          title: 'Last 12 months',
          showLegend: true,
          showTooltips: true,
        }}
      />
    </Flex>
  );
}

function Refunds({ live, currency }: { live: LiveData; currency: string }) {
  if (!live.creditNotes.length) {
    return (
      <EmptyState
        title="No refunds or credits"
        imageName="customerExperience"
        layout="horizontal"
      >
        <Text>Nothing has been refunded or credited to this client.</Text>
      </EmptyState>
    );
  }
  return (
    <Flex direction="column" gap="small">
      <Table bordered density="condensed">
        <TableHead>
          <TableRow>
            <TableHeader>Credit note</TableHeader>
            <TableHeader>Date</TableHeader>
            <TableHeader>Reason</TableHeader>
            <TableHeader align="right">Amount</TableHeader>
          </TableRow>
        </TableHead>
        <TableBody>
          {live.creditNotes.map((n) => (
            <TableRow key={n.number}>
              <TableCell>{n.number}</TableCell>
              <TableCell>{fmtDate(n.date)}</TableCell>
              <TableCell>
                {n.reason.charAt(0).toUpperCase() + n.reason.slice(1)}
              </TableCell>
              <TableCell align="right">{money(n.amount, currency)}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Text format={{ fontWeight: 'demibold' }}>
        Total refunded / credited: {money(live.totals.refunded, currency)}
      </Text>
    </Flex>
  );
}
