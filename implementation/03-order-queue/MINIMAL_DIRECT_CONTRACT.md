# Minimal direct order contract

## Scope

This release owns one SQLite table, the customer two-step submission domain,
one caller-driven execution loop, one caller-driven polling loop, and one
standalone in-memory manual CAT operation. It does not start a background
thread or service.
It does not include the retired resource lifecycle, request rotation, leases,
legacy browser compatibility, or any remote execution entry point.

The real Cat HTTP client is disabled by default. Offline tests use synthetic
Sessions, CDKs, cards, responses, and an injected transport. This contract does
not authorize production connectivity, charging, migration, or deployment.

Production enablement requires exactly one process hosting one execution loop
and one polling loop. If the host starts multiple workers or independent timer
instances, the execution entry point must remain disabled. The shared mutex is
process-local by design; this release must not add a cross-process lease.

## Authority and immutable input

`processing_orders` is the only 03-owned table. A shared database may also
contain the four frozen tables owned by 01/04. Each order row permanently owns:

- one unique `processing_order_ref`;
- one consumed, case-sensitive `cdk_code`;
- one immutable `category`: `plus`, `pro_5x`, or `pro_20x`;
- one globally increasing immutable `dispatch_seq`;
- the exact submitted Session SHA-256 digest, account name, full email,
  canonical account plan, and safe result summary;
- creation, update, and optional completion times.

The exact raw Session JSON exists in this row only while automatic processing
is active. The same state update that enters `manual_review`, `succeeded`, or
`failed` clears it. SQL constraints reject replacement, early clearing,
restoration, or digest changes. Idempotent terminal replay compares the digest
because the raw value no longer exists.

The CDK is trimmed at its outer boundary and remains case-sensitive. Replaying
the same order with the same CDK, category, safe account projection, and
byte-for-byte Session digest is idempotent. Any replacement is rejected. SQL
triggers reject changes to those immutable values, order identity, sequence,
or creation time. Raw SQL deletion fails closed. After 01 has completed its
separate second-confirmation and eligibility checks, its same outer transaction
may call `delete_order_in_transaction(connection, processing_order_ref)` for a
`manual_review`, `succeeded`, or `failed` row. 03 does not grant the business
confirmation and never commits that transaction.

`dispatch_seq` is the SQLite `INTEGER PRIMARY KEY AUTOINCREMENT` authority.
Its internal `sqlite_sequence` high-water mark is not a business table and
prevents a deleted tail order's sequence from ever being reused.

Public and category queries never return Session JSON, API credentials, card
data, `card_key`, or provider response payloads. Exact CDK lookup returns only
the full email, category, customer status, and order timestamps.

## Customer two-step submission

`CustomerSubmissionService` depends on three injected host ports. The 01 CDK
precheck and the subscription-profile preview are read-only. They allocate no
sequence, consume no CDK, and create no order. Preview returns account name,
full email, canonical plan, immutable CDK category, and a stateless HMAC proof.

The proof is valid for exactly 600,000 milliseconds. It binds the trimmed but
case-sensitive CDK, category, exact UTF-8 Session digest, account name, email,
plan, issue time, and expiry time. It is neither logged nor persisted. A
changed CDK, category, or Session, a modified signature, a future issue time,
or `now >= expires_at` fails closed.

Only canonical `free` can invoke the final port. Non-Free and `unknown` return
the host's contact-support flow and make zero CDK/order writes. Finalization
calls `AtomicCdkOrderPort.consume_and_create(request)` once. The 01/host
adapter must revalidate and consume the CDK and call
`MinimalOrderQueue.insert_order_in_transaction(...)` using one SQLite
connection, one outer transaction, and one commit. 03 never queries or changes
the 01 `cdks` table and its insert method never commits.

## Statuses

The local statuses are:

```text
waiting_resource
ready_to_submit
submitting
provider_processing
manual_review
succeeded
failed
```

Customer status is only:

```text
waiting_resource / ready_to_submit / submitting /
provider_processing / manual_review -> processing
succeeded                              -> success
failed                                 -> failed
```

All nonterminal rows remain ordered by immutable `dispatch_seq`. The first
nonterminal row blocks later rows when no card is available, Cat points are
below 10, an account check fails, provider work is active, or manual review is
required. Both prepare and submit operations recheck this head rule inside a
SQLite `BEGIN IMMEDIATE` transaction, so a direct caller cannot advance a
later row. A partial unique index permits at most one row in `submitting`,
`provider_processing`, or `manual_review`.

## 04 card port

03 calls exactly two in-process port methods. There is no resource request ID,
lease, rotation, or lifecycle protocol.

```python
obtain_card(
    processing_order_ref: str,
    category: str,
    current_lock_ref: str | None,
) -> DirectCard | None

record_outcome(
    processing_order_ref: str,
    card_lock_ref: str,
    succeeded: bool,
    failure_category: str | None,
) -> None
```

`obtain_card` must be idempotent by `processing_order_ref`. When a lock already
exists it must return the same locked card and lock reference. `None` means no
eligible card; the head order remains `waiting_resource` or
`ready_to_submit`. PAN, expiry, and CVV exist only in the returned in-memory
object and are never written to the 03 database or logs.

`record_outcome` must be idempotent by `processing_order_ref`. If 04 accepts an
outcome but 03 cannot persist its local acknowledgement, 03 sends the exact
same outcome again until its local marker succeeds. A manual-review
order never calls it and keeps its card locked. The accepted failure classes
are `card`, `session`, `provider`, and `unknown`. Only explicit `card` permits
04 to increment a card failure count. `session`, `provider`, and `unknown` do
not increment card failure; `unknown` is the default.

If outcome reporting fails, the terminal row retains
`card_outcome_reported=0`; the single execution loop retries that exact outcome
before starting a later order.

## 04 exception notification port

03 optionally calls one disabled-by-default notification port:

```python
publish(
    event_code: str,
    processing_order_ref: str,
    category: str,
    occurred_at: str,
) -> None
```

The only event codes are `CREATE_UNCERTAIN` and `MANUAL_TIMEOUT`. The
`manual_review` transaction commits before one publish attempt. A notification
exception is isolated: it cannot roll back or alter the order and is never
retried automatically. There is no outbox, notification table, service, or
direct WeCom/network client in 03. The port never receives a Session, API key,
PAN, CVV, card object, `card_key`, or provider payload. Repeated provider
account/API health alerts belong to a host-level one-shot health check, not the
polling loop.

Without an outbox, a process loss between the committed state and the publish
call can omit the alert. This is the deliberate best-effort boundary of the
frozen one-attempt contract.

## Cat provider

Approved origin and paths from the supplied v1.2.0 document:

```text
GET  https://gptpayserve.catfree.me/api/v1/third-party/user
POST https://gptpayserve.catfree.me/api/v1/third-party/orders/direct
POST https://gptpayserve.catfree.me/api/v1/third-party/orders/status
```

Authentication is `X-API-Key`. A response succeeds only when the expected HTTP
status and JSON `code=0` both match. Category mapping is:

```text
plus    -> plus
pro_5x  -> pro5
pro_20x -> pro20
```

`CatHttpProvider` requires the literal boolean `enabled=True`, a nonempty API
key, the exact canonical HTTPS base URL, normal TLS verification, and no
redirects. It performs no automatic retries. Its optional first-response hook
receives only allowlisted key names and unknown-key counts, once per operation,
in memory; it never receives or stores response values.

An independent sensitive status audit hook is disabled by default. When
explicitly injected for the first controlled contract check, the create call
keeps only per-run keyed digests of the submitted PAN and parsed Session; raw
expected values are not retained. The first matching-`card_key` status response
is compared strictly against `bank_card_no` and `token`. Before the callback is
invoked, all digest state is cleared; the callback receives one boolean only.
It never receives or represents sensitive values. A mismatch or callback error
raises a value-free protocol error and moves the local order to
`manual_review`. Later status responses ignore these echo fields completely,
and no echo is persisted.

The provider response is projected immediately into points, `order_no`,
`card_key`, status, retry attempt, and an allowed failure class. Raw response
fields such as Session tokens, PAN, billing address, payment details, and debug
payloads are not persisted or exposed by 03.

The automatic path calls `create_direct(DirectCreateInput)`. The standalone
manual page calls the separate
`create_unlinked_direct(UnlinkedDirectCreateInput)` method, whose wire payload
contains no local order/CDK/lock identity. Both use the same disabled-by-default
HTTP implementation and response checks. The unlinked path does not stage a
future status-audit expectation because no local poller owns its result.

## Execution loop

`DirectExecutionLoop.run_once()` operates only on the first nonterminal row.
Execution, polling, and manual controls for the same database share a
process-local nonblocking mutex. An overlapping loop call returns `busy`
without reading or writing order state; an overlapping manual command fails
closed. A deployment must still satisfy the single-process prerequisite above.

1. Retry one pending 04 terminal outcome before looking at a new order.
2. If the row is already `submitting`, move it to `manual_review`; a prior
   create response is uncertain and creation must never be repeated.
3. Check the Cat account. An error or fewer than 10 points leaves the row first.
4. Ask 04 for a card. No card or a port error leaves the row first.
5. Persist the card lock and `ready_to_submit`.
6. Atomically set `submitting`, `create_attempted=1`, and the start time before
   the single Cat create call.
7. A valid creation response stores the initial `order_no`, `card_key`, and
   polling times, then enters `provider_processing`.
8. Any exception, rejection, malformed response, or persistence ambiguity
   after step 6 enters `manual_review`, then attempts one `CREATE_UNCERTAIN`
   notification. Creation is never submitted again.

The HTTP call occurs outside a SQLite transaction. The initial `order_no` and
`card_key`, once set, cannot be overwritten. The one-shot guard provides at
most one outbound create attempt: a crash after persisting `submitting` is
failed closed to `manual_review`, whether it happened just before the call or
after an unobserved provider response.

## Polling loop

The polling clock starts when the first successful create response returns and
its `card_key` is persisted:

- first poll at +3 seconds;
- through the first 30 seconds, the next poll is +3 seconds;
- after 30 seconds, the next poll is +10 seconds;
- at +5 minutes, polling stops before another query, the card remains locked,
  and the order enters `manual_review`.

Provider `pending` and `processing` continue polling. `success` finishes
immediately. The first `failed` schedules an internal recheck exactly 3 seconds
later. The same failed retry attempt on recheck confirms local failure. A
higher retry attempt or a return to `pending`/`processing` continues polling.
Query errors keep the same head order and continue on the schedule until the
five-minute deadline. After the timeout state commits, 03 attempts one
`MANUAL_TIMEOUT` notification.

The saved `card_key` is the provider-chain query identity. Cat can create up to
three internal attempts under that key, so later status responses may contain
a different `order_no` and a higher `retry_attempt`; that is valid and does not
replace the permanently stored initial `order_no`. A returned `card_key`, when
present, must equal the query key. `retry_attempt` is strictly limited to
integers `1..3`; any other value is a terminal protocol anomaly for local
automation and moves the order to `manual_review`.

## Manual operations

`query_provider_once` returns the provider projection and performs no database
write, status change, timer change, or 04 outcome call. While the optional
first sensitive-status audit is pending, this manual query fails before any CAT
request so it cannot consume or bypass the automatic audit.

An administrator may set any nonterminal order directly to `succeeded` or
`failed` without a provider confirmation. Failure classification is optional
and defaults to `unknown`. Terminal results are immutable. A manual terminal
result uses the same idempotent 04 outcome port when a card lock exists.
The only exception is `submitting`: it cannot be manually terminated while a
create may still be in flight. A restart must first fail that row closed to
`manual_review` under the operation mutex.

A timeout or protocol-manual transition discards the pending in-memory
sensitive audit expectation owned by that automatic order. An administrator
resolution discards it only when resolving that same provider-processing order,
or when no provider-processing order owns it. Resolving an unrelated waiting
order must preserve the expectation so the automatic order still performs its
one controlled comparison.

`ManualCatService.submit_once(PageAttemptGuard, ManualCatInput)` is a different,
unlinked domain operation. Its input is only the exact Session JSON, temporary
PAN/expiry/CVV, and one frozen category/plan. It calls no queue method, CDK
port, card port, notifier, or database. It reuses the same process-local
nonblocking mutex as automatic execution, polling, and order controls.

The page guard is consumed immediately before the provider create call. A
valid response returns `order_no` and `card_key` only in the in-memory result.
Any exception or ambiguous response returns `uncertain`; the same guard cannot
submit again. Inputs, provider identifiers, and the result are neither logged
nor persisted. With no provider idempotency key and no permitted persistence,
this guard cannot survive a page refresh or process restart. The operator must
check CAT externally instead of repeating an uncertain create.

## Sensitive-data rule

No code in this owner package prints or logs API keys, Session JSON, access or
session tokens, PAN, expiry, CVV, provider raw responses, `card_key`, or
`order_no`. Active automatic orders retain the original Session only in the
single access-controlled SQLite authority. Entering `manual_review`,
`succeeded`, or `failed` atomically removes the raw value and retains only its
digest and the frozen safe projection. Manual CAT keeps all input and provider
identity in the open request/page memory only. Tests use synthetic values only.
