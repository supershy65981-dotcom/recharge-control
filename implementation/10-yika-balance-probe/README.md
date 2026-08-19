# YIKA balance contract probe

This is an isolated, offline probe. It does not make HTTP requests, implement
YIKA signing, load credentials, retain card numbers, or connect to the Hong
Kong console.

The directory now also contains a separate, one-shot live probe. The offline
probe remains network-free. The live probe is not connected to any service and
does nothing unless its explicit execution switch and interactive confirmation
are both supplied.

## Current contract finding

The supplied structured contract defines `data.cardId`,
`data.maskedCardNumber`, `data.status`, and `data.currency`. It does not define
a numeric balance field, so the contract alone cannot reveal a card balance.

## Supported checks

- `--contract`: reports whether a balance-like field is declared in a JSON
  contract.
- `--response`: reports numeric values found under an explicit balance-like
  field in a supplied JSON response. It does not print card identifiers or card
  numbers.

The probe never treats documentation examples or synthetic test values as a
real account balance. A real balance can only be confirmed from an authorized
YIKA response or a corrected official contract containing the numeric field,
precision, currency semantics, and update time.

## One-shot live probe

`live_balance_probe.py` implements the documented HMAC-SHA256 v1 signature for
exactly one request to one of two fixed operations:

- `GET https://api.yikahk.com/partner-api/v1/ping` with `--ping`;
- `POST https://api.yikahk.com/partner-api/v1/cards/balance-inquiries`
- no redirects and no retries;
- IPv4-only resolution so the request uses the explicitly allowlisted fixed
  egress address instead of an unlisted IPv6 address;
- Key ID and Secret only through hidden prompts; balance mode also prompts for
  the full test-card number;
- refuses execution when a controlled interactive terminal is unavailable;
- no configuration, response, credential, or card-number file writes;
- output limited to HTTP status, safe business metadata, response field types,
  and values under an explicit balance-field allowlist.

The first live run must use an authorized test application, the
`partner.card.balance.read` scope, an allowlisted egress IP, and a controlled
test card whose balance can be checked independently in PartnerView. The live
probe must not be mounted in the Hong Kong console until that comparison is
complete.

## Signing evidence

The signing implementation is anchored to the official export supplied for
this project:

- source: `E:\chrome downloads\yika-partner-api-docs.json`
- source SHA-256:
  `2240894D173E58F879DC2D42101048A14F2609769A61A4CCA44BB6E23DD47A11`
- signing text: `sections.documents`, entry with `slug = authentication`
- Ping operation: `sections.openapi.paths[/partner-api/v1/ping].get`
- operation: `sections.openapi.paths[/partner-api/v1/cards/balance-inquiries].post`
- security scheme: `sections.openapi.components.securitySchemes.PartnerHmac`

The fixed synthetic signature vectors for Ping and balance in
`tests/test_live_balance_probe.py` were calculated independently with .NET
`HMACSHA256` from each documented six-line canonical request. They are local
regression vectors, not vendor-issued test credentials or production
responses. The Ping vector uses the documented empty-body SHA-256 and no query.
