# Final execution baseline (2026-08-10)

This file is the current owner and acceptance baseline. It supersedes older
disabled-state release wording, but does not authorize payment changes or
real provider writes.

## Fixed boundaries

- One Hong Kong WSGI/SSR service, one US YIKA CONNECT egress, one YIKA
  provider, one CAT provider, one execution loop, one polling coordinator,
  and one outbound WeCom integration.
- Exactly five business tables: `cdks`, `processing_orders`, `card_pools`,
  `cards`, and `yika_card_operations`.
- No SPA, webhook ingress, microservice, message bus, compatibility layer,
  extra history table, or duplicate order model.
- Payment code, payment databases/configuration, Android, Edge, real customer
  data, and Nginx payment routes remain forbidden.

## CDK and store

- Categories are `plus`, `pro_5x`, and `pro_20x`.
- Registration and processing status are independent. Registration is stored
  in issuance fields; it is never a processing status.
- A store reservation is a temporary five-minute property, not a processing
  status. Inventory is unregistered, unused, undeleted, and unreserved CDKs.
- Manual acquisition atomically registers before revealing/copying the code.
  Batch acquisition is all-or-nothing.
- One store order may reserve and receive multiple CDKs of one category.
  Repeated calls for the same store order return the same ordered batch.
- Store fulfilment registers each code to the store order with note
  `商城自动发货`. The control service accepts store facts and never interprets
  payment details.
- Active CDKs cannot be deleted. Unused CDKs use a normal confirmation; used
  CDKs require a second confirmation and physical deletion of their linked
  control processing order. Store/payment orders are never deleted.
- A failed submitted CDK is consumed and cannot be reused.

## Customer Session flow

- CDK precheck and Session preview do not consume a CDK.
- Preview calls the existing subscription-profile API and returns account
  name, email, plan, and a ten-minute proof bound to the Session payload.
- Only a canonical Free account may see and use the final submit action.
  Non-Free or unknown accounts receive a contact-support message and create
  no order or CDK state change.
- Final submit atomically consumes the CDK and creates the processing order.
- Raw Session JSON is retained unchanged with the processing order through
  `success`, `failed`, and `manual_required`, together with email, account
  name, plan, result summary, status, and timestamps. PAN, expiry, and CVV are
  never added to the processing-order database.

## CAT

- Automatic direct creation remains single-concurrency and create-once.
  Poll at 3 seconds initially, then 10 seconds, with five-minute manual review.
- CAT API Key configuration and points are shown in the console. Failed
  refresh keeps the last value and marks it stale rather than showing zero.
- The administrator manual CAT page is standalone and non-persistent. It
  accepts Session JSON, temporary PAN/expiry/CVV, and one fixed plan, and does
  not create/link a local order or CDK. Input and provider identifiers exist
  only in the open page/request memory and are not logged or stored.
- An uncertain manual CAT create is never retried automatically. The operator
  checks CAT externally. Manual CAT submission is initiated only by the
  administrator; valid queued customer orders are submitted automatically when
  the independent CAT-write switch and CAT credential switch are both enabled.

## YIKA and cards

- One YIKA account and USD cards only. Credentials are Key ID plus Secret,
  saved securely on Hong Kong, never echoed, logged, sent to the US, or stored
  in a business table.
- Provide account balance and real ledger, card list/status/available balance,
  open, recharge, refund, freeze, unfreeze, details, and limit adjustment.
- Card/status sync runs every 20 seconds; balance refreshes before/after an
  automatic order and on detail view. Unknown available balance makes a card
  ineligible without overwriting the prior value.
- New/synced cards enter `public` and are locally disabled. External freeze or
  cancellation disables locally. Freeze success disables locally; unfreeze
  never enables locally.
- Same-card writes serialize. Customer-occupied cards reject YIKA writes.
  Real YIKA writes are initiated only by the user.

## WeCom and credentials

- Port the old console's WeCom self-built application configuration and test
  notification: Corp ID, Agent ID, Secret, recipient, and necessary proxy.
- Linux credential storage must not reuse Windows DPAPI. Secrets never appear
  in HTML responses, logs, evidence, WeCom messages, or the US server.
- WeCom is disabled by default. Notifications contain only redacted exception
  metadata and are sent only after the user configures/enables the feature.

## Ownership and release

- 01 owns CDK domain and migration; 02 owns non-payment store handoff; 03 owns
  queue and CAT domain; 04 owns card/YIKA/WeCom/SSR application; 05 owns
  read-only production metadata and security; 06 exclusively owns the final
  candidate, manifest, and production deployment.
- Local implementation and tests run in parallel. Production is never edited
  by multiple groups. 06 backs up, atomically deploys, migrates, restarts only
  confirmed non-payment services, runs health/desktop/mobile checks, observes,
  and then pauses `automation-2`.
