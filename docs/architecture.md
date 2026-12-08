# Architecture

Technical reference for the Local Marketplace Order Synchronization
Platform - what each piece does, why it's built the way it is, and
every undocumented API quirk discovered while building it. Written for
whoever maintains this next (including a future version of whoever
wrote it).

## 1. Overview

A single Windows background service polls five order sources every
`POLL_INTERVAL_SECONDS` (default 120s) and creates a matching
Contact + Deal in Didar CRM for every new order, exactly once each.

```
Tapsi Shop, Digikala, Basalam,        Didar CRM
SnappShop, Faraz Honar (WooCommerce)
        │                                  ▲
        ▼                                  │
┌───────────────────┐   NormalizedOrder   ┌┴──────────────────┐
│  Adapter (per      │────────────────────▶│   Sync Engine     │
│  source)            │                     │  - dedupe          │
│  auth + fetch +     │                     │  - retry            │
│  normalize          │                     │  - per-source       │
└───────────────────┘                     │    watermark        │
                                            └──────┬─────────────┘
                                                    │
                                            ┌───────▼───────────┐
                                            │  DidarSyncService  │
                                            │  Contact upsert →  │
                                            │  Deal create        │
                                            └────────────────────┘
```

Every adapter implements one interface
(`src/marketplaces/base.py::MarketplaceAdapter`, two methods:
`fetch_new_orders(since)`, `fetch_order_detail(id)`), and produces the
same `NormalizedOrder` shape regardless of source. The Sync Engine and
Didar module never know which marketplace an order came from - adding
a sixth source later is one new adapter class, nothing else changes.

## 2. Why polling, not webhooks

Tapsi Shop, Digikala, and SnappShop all offer webhooks. This project
deliberately uses polling instead, because the original proposal's
core requirement was **local-only deployment with no cloud
dependency** - the client's server sits behind a router with no public
IP or port forwarding. A webhook requires the reverse: the marketplace
needs to reach *us*, which means exposing the server to the internet
(port forwarding, dynamic DNS, a TLS certificate to maintain). Polling
keeps the server as a pure outbound client, matching the proposal's
security posture.

This is a real trade-off, not a free win: polling means up to
`POLL_INTERVAL_SECONDS` of latency, and (as documented per-source
below) some data that's only available in webhook payloads - notably
customer name/mobile for Tapsi Shop - simply isn't available via
polling. If low-latency sync or fuller customer data ever becomes a
priority, webhooks are worth revisiting, but that's a deliberate
architecture change, not a bug.

## 3. Per-source integration notes

Everything below was confirmed either from official documentation or,
more often, from live testing against the real API - several
constraints were **not** in any vendor documentation and were only
discovered by hitting a real 400/401/429 and reading the response body
(which is why `raise_for_status_with_body()` exists in
`http_utils.py` - the default `httpx.raise_for_status()` throws away
the response body, which hid the actual reason for every failure until
that was fixed).

### Tapsi Shop (`marketplaces/tapsishop.py`)

- Auth: `Tapsi-Shop-Hub-Authorization` header, vendor-panel token
  (renamed from `TapsiShop.Hub.Authorization`; the old name is no longer
  accepted - 401 "هویت کاربر احراز نشد", seen 2026-11-08).
- `POST /v1/orders` (list) + `GET /v1/orders/{id}` (detail, has line
  items - list doesn't).
- **Not in the docs, confirmed live:**
  - `dateFilterTypeCode` is required whenever `fromDate`/`toDate` are
    sent. The PDF's example value of `0` is a placeholder, not valid -
    `1` is confirmed to work.
  - The `[fromDate, toDate]` window is capped at **7 days** - a longer
    span is rejected with a 400. `fetch_new_orders` chunks any longer
    requested range into ≤7-day windows automatically.
  - Rate limit: **1 request per 5 seconds**, confirmed via a live 429.
    `_throttle()` enforces this proactively before every request.
  - `orderStatusId: [4]` filter (client requirement) - only fetches
    orders with status 4 (تایید سفارش), excluding 6 (لغو سفارش) and 9
    (تحویل کامل). Already-delivered orders were previously handled
    manually in Didar and must not be re-created by this sync.
- Customer name/mobile are **not** present in either REST response -
  only in the webhook payload (see Section 2). Orders from this source
  therefore use a synthetic Didar `CustomerCode`
  (`tapsishop-{order_id}`), not the customer's phone number.

### Digikala (`marketplaces/digikala.py`)

- Auth: OAuth-style. `GET /open-api/v1/ship-by-seller-orders` for the
  list (2026-09 migration off `/orders/history` - see the adapter's own
  module docstring for the full history/rationale). One row = one
  shipment = one Didar Deal; a persistent `shipmentId` watermark
  (`uses_id_based_watermark = True`) defines "new", not a date window.
- **Token lifecycle** (confirmed via a real token exchange):
  - `access_token`: ~2 hours in practice (every refresh in the 2026-09-23/24
    production logs returned an expiry of exactly +2h; earlier notes said
    ~24h). Refreshed proactively `DIGIKALA_TOKEN_REFRESH_LEAD_SECONDS`
    (default 900) before expiry, and on a 401 as a fallback.
  - `refresh_token`: ~1 year (matches the ~360-day figure shown in the
    seller panel's own token screen - that panel figure is the
    refresh-token/client grant, not the short-lived access token).
  - The adapter refreshes `access_token` automatically on a 401 via
    `POST /open-api/v1/auth/refresh-token`, and persists the refreshed
    pair to `data/digikala_tokens.json` so a service restart doesn't
    need a fresh manual authorization.
  - Roughly once a year, `refresh_token` itself expires and a **manual**
    step is needed: the seller panel issues an RSA-encrypted
    `authorization_code`, decrypted locally with a private key
    (`openssl pkeyutl`), then exchanged via `POST /auth/token`. The
    private key should never be on the server - it's only needed for
    this yearly bootstrap, done from a laptop, with the resulting
    tokens copied into `.env` / the token cache file.
- Customer name/mobile/address ARE requested and populated for this
  source directly from every `/ship-by-seller-orders` row - the old
  "intentionally not requested" note above is stale.
- **Auto-confirm of pending orders** (2026-09, client request): a
  brand-new shipment (`status.text == "pending"`, "سفارش جدید" in the
  panel) has null customer fields until the seller confirms it - the
  panel only reveals full customer/item detail once the shipment moves
  to `"processing"` ("در حال پردازش"). Since this service has no human
  to click "confirm" in the panel, `fetch_new_orders()`/
  `fetch_order_detail()` do that automatically for every pending row via
  `PUT /open-api/v1/ship-by-seller-orders/update-status` (using the
  row's own `nextStatus`/`verificationCode`), then re-fetch the shipment
  before normalizing. See `_confirm_if_pending()` in the adapter for the
  full behavior and failure fallback (a confirm failure never blocks the
  sync - it just proceeds with whatever data the pending row already
  had, same as the existing SBS-customer-endpoint fallback below).

### Basalam (`marketplaces/basalam.py`)

- Official developer platform: **Salam API** (`developers.basalam.com`),
  discovered mid-project after an earlier draft of this adapter was
  built against an *unofficial* internal endpoint
  (`services.basalam.com/...`) found via browser network inspection.
  That draft was fully replaced once the official API was found -
  worth knowing if `git log` looks like the integration was rebuilt,
  because it was.
- `GET /v3/vendor-parcels` (list, cursor pagination) +
  `GET /v3/vendor-parcels/{id}` (detail).
- Basalam's unit is the **parcel**, not the order directly - a
  platform order can span multiple vendors' parcels; since this API is
  vendor-scoped, each parcel already represents exactly this vendor's
  share, which is the natural sync unit.
- Auth: Bearer Personal Access Token (scope `vendor.parcel.read`) from
  `developers.basalam.com/panel`. No confirmed refresh-token endpoint
  for this project yet - a 401 requires manually issuing a fresh PAT.
- Customer name/mobile/address/postal code ARE available, but nested
  one level deeper than the adapter originally assumed: they live at
  `order.customer.recipient.{name,mobile,postal_address,postal_code}`,
  not directly on `order.customer` (confirmed 2026-09 against Basalam's
  own OpenAPI Gateway doc). The earlier "comes back empty" note was a
  parsing bug, not an API/data limitation - fixed; `CustomerCode` now
  uses the real mobile number when present, same as Faraz Honar,
  falling back to `basalam-{parcel_id}` only when a given order truly
  has no recipient mobile.
- **Confirmed via live testing, undocumented:**
  - `per_page` max is **30**, not the 50 assumed from other adapters -
    rejected with a 422 otherwise.
  - `sort` only accepts `estimate_send_at:desc` (the documented
    default) - `created_at:desc` and `id:desc` are both rejected with a
    422 ("مرتب سازی معتبر نمی باشد"). Date-based order discovery still
    works via the `created_at[gte]` filter, which the API does accept.

### SnappShop (`marketplaces/snappshop.py`)

- Source: SnappShop's own official vendor API doc ("پیوست فنی یکپارچه
  سازی فروشندگان اسنپ شاپ", v2.1.2, PDF), which superseded the two
  vendor-onboarding blog posts this adapter was originally (and only
  partially) built from - the PDF gives full worked JSON examples for
  every endpoint, resolving the field-name gaps the blog posts left.
- Auth: `Authorization: Bearer {token}` + `Agent-User: {vendor_identifier}`
  header (a unique caller-chosen id, not a per-endpoint value) on
  every request.
- `GET /vendors/{vendor_id}/orders` (history, cursor pagination via
  `meta.pagination.{has_more,next_cursor,links.next}`, 20/page, first
  call with no filters returns the last **14** days) +
  `GET /vendors/{vendor_id}/orders/{order_number}` (detail) - both
  confirmed to return an identical per-order/per-item shape, so both
  go through one shared `_normalize_order()`/`_normalize_items()` path.
- `_SCHEMA_CONFIRMED = True` in the module as of 2026-09:
  `_normalize_order()`/`_normalize_items()` are rewritten against the
  PDF's confirmed field names, `tests/test_snappshop.py` locks in the
  PDF's own worked samples, and the client independently cross-checked
  a real order against the vendor panel - which also confirmed the
  item currency unit is **Toman** (`SNAPPSHOP_PRICE_UNIT=toman`) and
  that there is **no order-level total-price field** on either
  endpoint (summed from per-item `final_price` instead). See the
  module docstring for the full confirmation trail. Confirmed
  `order_status` values (e.g. `CONFIRMED`/`CANCELED`) are now also
  used in `sync_engine.py`'s per-source `CANCELLED_OR_FAILED_STATUSES`
  filter, so a cancelled SnappShop order is excluded the same way a
  cancelled Basalam/Digikala order already was.
- Base URL (`https://apix.snappshop.ir/automation/v1`) is now stated
  explicitly in the official doc, no longer an inference from Snapp's
  public bug-bounty domain scope as an earlier draft assumed.
- Remaining known gap (not a blocker, tracked in the module docstring):
  neither orders endpoint returns an item title/name field - only
  `product_number`/`parent_product_number`/`sku`/`vendor_product_info_id`.
  A human-readable title would need a separate
  `GET /vendors/{vendor_id}/products/{id}` lookup, not yet implemented.
- Still disabled by default (`SNAPPSHOP_ENABLED=false`) - purely
  because the client hasn't been granted API access yet, unrelated to
  the schema confirmation above.

### Faraz Honar (`marketplaces/farazhonar.py`)

- The one source that's the client's own WordPress/WooCommerce site
  (admin access), not a third-party marketplace - uses WooCommerce's
  public, stable, officially documented REST API v3
  (`/wp-json/wc/v3/`). Confidence here is high; this is the only
  adapter *not* built from partial docs or discovery.
- Auth: HTTP Basic Auth via Consumer Key/Secret
  (WooCommerce → Settings → Advanced → REST API, Read permission).
- `GET /wp-json/wc/v3/orders` already returns full `line_items[]` per
  order - unlike every other adapter, no separate detail call is
  needed to sync an order end to end.
- Uses `date_created_gmt` (UTC) throughout, not the site-local
  `date_created`, to avoid timezone bugs.

### Digikala "ارسال به انبار" / FBD (`marketplaces/digikala_warehouse.py`)

- A **separate source** from the Digikala adapter above, not a mode of
  it: `GET /open-api/v1/orders` ("active order items") returns items
  Digikala itself is buying from the seller for its own warehouse - not
  customer orders. Read-only; `DELETE /open-api/v1/orders/{id}` is
  never called.
- No customer data exists on this endpoint at all, so these items are
  **not** `NormalizedOrder`s. They use their own frozen dataclass
  (`marketplaces/warehouse_base.py`), their own dedupe table
  (`synced_warehouse_shipments`), their own Didar service
  (`didar/warehouse_service.py`) and their own loop in the Sync Engine
  (`_sync_warehouse_source`). `base.py`, `digikala.py`, `service.py`
  and the customer-order path are untouched.
- Credentials, base URL and **token cache file** are shared with the
  first Digikala store deliberately (`data/digikala_tokens.json`) - a
  separate cache would let one adapter's refresh invalidate the other's
  rotated `refresh_token`. The auth block itself is a copy, per this
  project's per-source isolation rule: **a bugfix in `digikala.py`'s
  auth must be re-applied by hand here.**
- "New" is defined by a persisted **created-at floor** (`sync_state`,
  key `digikala_warehouse`), because this endpoint exposes no monotonic
  cursor like SBS's `min_shipment_id`. The first run records the floor
  and syncs nothing - the currently active list is pre-existing
  backlog. The floor never advances afterwards; the dedupe table is
  what prevents re-syncing an item that stays active across polls.
- In Didar: one Deal per item, **no Contact/PersonId**, fixed title
  ("معامله ارسال به انبار دیجی کالا"), the existing pipeline/stage and
  the existing "دیجی کالا" Deal Label, one DealItem, and exactly one
  "ارسال محصول" Activity with the product photo attached (not the
  six-item post-sale checklist - there is no customer to follow up
  with). `supplier_code` is Description text only, never a Didar
  product `Code` (2026-09 wrong-product incident).
- Not in `engine.adapter_names`, so it never appears in
  `check_health()` or the Telegram daily/weekly reports.
  `mark_deal_notified()` is deliberately not called, so these deals get
  the generic "a new deal was registered" Telegram message from
  `didar/deal_poller.py`.
- Opt-in via `DIGIKALA_WAREHOUSE_ENABLED=true` (off by default); no
  other new setting - everything else reuses existing `DIDAR_*` values.

## 4. Didar CRM integration

Three-step process per order (`src/didar/service.py`):

1. **Upsert Contact** (`src/didar/contact_client.py`) - keyed on
   `CustomerCode`. Didar finds-and-updates if a match exists,
   otherwise creates. `CustomerCode` is the customer's mobile number
   when the source provides one, otherwise a synthetic
   `{source}-{order_id}`. Returns both the Contact's `Id` and the
   `DisplayName` Didar computed - the latter feeds the Deal's Title.
2. **Upsert one Product per order line item** (`src/didar/product_client.py`)
   - keyed on `Code` (the marketplace SKU, or the item title as a
   fallback). The existing Didar catalog uses internal manual codes
   unrelated to marketplace SKUs, so matching by SKU would almost
   never hit - instead, a product is auto-created with the exact
   marketplace title whenever no match exists, mirroring the same
   upsert-by-code pattern already proven for Contact.
3. **Create Deal** (`src/didar/deal_client.py`) - linked to the
   Contact via `PersonId`, placed in the confirmed `PipelineStageId`
   (pipeline "سفارشات", stage "مشتری جدید"), with structured
   `DealItems` (`ProductId`, `Quantity`, `UnitPrice`, `Discount`) - not
   text. `Title` follows Didar's own default convention for
   manually-created deals: `"معامله {display_name}"`. `LabelIds` is set
   per source (see the table below) so the originating marketplace
   shows as a proper Didar **Deal Label** (not a Tag - corrected 2026-09,
   see below).

Both `contact/save`, `product/save`, and `deal/save` use `POST` with
the API key as a **query parameter** (`?apikey=...`), confirmed from
`didar.me/api-help` - not an `Authorization` header.

**Source → Deal Label mapping**: confirmed 2026-09 directly from
Didar's own support agent that this is a **Deal Label**, not a Tag -
an earlier version of this doc/implementation had it wrong (hardcoded
Tag GUIDs fetched from `GET /Tag/GetTagList`). The corrected flow:
`GET /Label/GetDealLabels` returns every Deal Label as
`{Id, Title, Code, Type}`; the code matches by `Title` (configured per
source via `.env`, `DIDAR_DEAL_LABEL_TITLE_*`) and sends the resulting
Id(s) as a list in `Deal.save`'s `LabelIds` field - see
`DidarDealClient._label_id_for_source()`. Resolving by Title instead of
a hardcoded GUID means a label being deleted/recreated in Didar doesn't
require a code or `.env` change.

| Source | Deal Label Title |
|---|---|
| Tapsi Shop | تپسی |
| Digikala | دیجی کالا |
| SnappShop | اسنپ |
| Basalam | باسلام |
| Faraz Honar | سایت فرامرزی (confirmed from a live screenshot) |

A source with no configured Title, or whose Title doesn't match any
live Deal Label, simply omits `LabelIds` from the request (logged as a
warning) rather than failing - partial rollout is safe.

**Description** also carries the source label (Persian display name)
and an order link, per a later client request - separate from the
pricing/product data that moved to structured fields above. Only Faraz
Honar gets a real per-order deep link (standard WooCommerce
`wp-admin` edit-order URL); the four marketplaces link to their vendor
panel's home page only (confirmed URLs, from the original proposal),
since none of them has a confirmed per-order URL pattern - inventing
one risked a broken/misleading link. See `deal_client.py`'s
`_order_link()` / `_PANEL_URLS` if a real per-order pattern is ever
confirmed for one of the four.

**Confirmed the hard way, via live 400s:**

- `Deal.save` expects **`PersonId`**, not `ContactId` - sending
  `ContactId` fails with `"person and company both are empty"`.
- `Contact.save` rejects an **empty `LastName`** - any source without
  a customer name (Tapsi Shop, Digikala) needs a non-empty fallback;
  `contact_client.py` falls back to `customer_code` itself.
- Didar rejects a duplicate `MobilePhone` across different
  `CustomerCode`s (`"Duplicate contacts is not allowed"`) - encountered
  when testing against a manually-entered admin contact that already
  existed under a different code. Not currently handled automatically;
  such orders land in `sync_failures` for manual review rather than
  silently succeeding or crashing the whole cycle.

**NOT YET CONFIRMED (pending a live test of the DealItems rewrite):**

- Whether `product/save` actually upserts by `Code` the same way
  `contact/save` upserts by `CustomerCode` - assumed by analogy, not
  yet directly observed. If it instead always creates a new product,
  re-syncing the same SKU across runs will accumulate duplicate
  catalog products - the first thing to check if the Didar product
  catalog looks cluttered after go-live.
- Whether `DealItems` is a top-level key sibling to `"Deal"` in the
  request body (assumed) or nested some other way.

**Response envelope:** Contact.save's shape
(`{"Response": {"Contact": {"Id": ..., "DisplayName": ...}}}`) is
confirmed correct via live testing; Product.save and Deal.save are
assumed to follow the same shape pending live confirmation of this
rewrite specifically (the underlying save/response pattern was already
confirmed for Deal in the prior PersonId fix, just not with DealItems
attached).

## 5. Sync Engine (`src/sync_engine.py`)

One `run_once()` call = one full poll cycle:

```
for each adapter:
    since = repository.get_last_sync_time(source) or cycle_started_at
    try: orders = adapter.fetch_new_orders(since)
    except: log + skip this source this cycle, watermark NOT advanced
    for each order:
        if already synced (repository): skip
        if order has no line items: adapter.fetch_order_detail(id)
        try: didar_service.sync_order(order); repository.mark_synced(...)
        except: repository.record_failure(...)
    repository.set_last_sync_time(source, cycle_start - 10min overlap)
retry_pending_failures()  # runs every cycle too - see below
```

Key properties, each backed by a dedicated test in
`tests/test_sync_engine.py`:

- **First run never backfills history**: a source with no prior
  watermark starts counting from the moment the poll cycle began, not
  some lookback window into the past. This used to default to
  `now - 1 day`, which caused a real production incident: the first
  time the service ran on the client's server, it flooded Didar with
  every order created in the prior 24 hours regardless of status -
  including ones already fully delivered and already entered into
  Didar manually beforehand. Fixed by removing the lookback fallback
  entirely (see git history: `fix: first run should never backfill...`).
- **Isolation**: one source failing to fetch does not block the
  others, and does *not* advance that source's watermark - the full
  window is retried next cycle rather than silently skipped.
- **Watermark overlap**: advances by `now - 10 minutes` rather than
  exactly `now`, as a safety margin against clock skew / API latency
  right at the boundary. Any resulting duplicate fetch is absorbed for
  free by `Repository.is_already_synced()` - the overlap costs nothing
  but a few redundant API calls.
- **Self-healing within a cycle**: `run_once()` ends with a retry pass
  over previously-failed orders, so a transient Didar failure (e.g. a
  momentary 503) can resolve itself before the cycle even finishes,
  without waiting for the next poll.

## 6. Persistence (`src/db/repository.py`)

SQLite, three tables:

- `synced_orders (source, source_order_id) PRIMARY KEY` - dedupe. This
  is the source of truth for "has this order already been synced" -
  nothing else should be trusted for that check.
- `sync_failures (source, source_order_id) PRIMARY KEY` - retry
  tracking, with an `attempt_count` cap (default 5) so a permanently
  broken order doesn't retry forever.
- `sync_state (source) PRIMARY KEY` - the per-source watermark
  described above.

Deliberately no ORM, one file - matches the scale of a single-server
background service. `data/sync.db` (path from `DB_PATH` in `.env`) and
`data/digikala_tokens.json` are the only files that need backing up to
preserve sync history across a server rebuild; everything else is
either in `.env` or reconstructible from source.

## 7. Reporting and health checks (`src/reporting.py`)

No HTTP endpoint, by design - the whole point of this deployment is
staying off the network (Section 2). Instead:

- `check_health()` runs after **every** poll cycle (cheap - a handful
  of indexed SQLite lookups) and logs a `WARNING` for any source that
  hasn't completed a successful sync within `STALE_AFTER` (2 hours) or
  has orders stuck in retry. Shows up in the normal log file - no
  separate monitoring surface to maintain.
- `generate_daily_report()` runs once a day (00:05 UTC) and writes a
  plain-text summary to `reports/YYYY-MM-DD.txt`: per-source order
  counts for the last 24h, last successful poll time, pending failure
  counts.

## 7a. Telegram notifications (`src/telegram.py`)

A separate, Persian/RTL-facing channel - distinct from the English
ops-facing file report above, and deliberately not built on top of it
(different audience, different data shape: money breakdown per order
vs. "is polling still healthy?").

- **Per-order alert**: `SyncEngine` calls `notify_new_order()` from the
  single point an order is confirmed synced to Didar (no per-platform
  trigger logic - see `sync_engine.py`). No-ops safely if
  `TELEGRAM_BOT_TOKEN` or every recipient env var is unset. Recipients
  fan out: `TELEGRAM_CHAT_ID` (legacy, single) plus
  `TELEGRAM_CHAT_ID_1`..`TELEGRAM_CHAT_ID_10` are merged into one list,
  and every notification/report is sent to all of them independently -
  one bad recipient never blocks the others (see `telegram.py`'s
  `_send()`).
- **Daily/weekly/monthly reports**: `main.py`'s poll cycle calls
  `check_and_send_reports()` every cycle. This is a rollover check
  (Iran-local day / Saturday-Friday week / Jalali month), not a cron
  job - a Gregorian cron trigger doesn't line up with Jalali month
  boundaries. Markers persisted in `Repository.report_progress` make
  this idempotent across restarts.
- Money breakdown (`products_amount`/`shipping_amount`/`total_amount`)
  is stored directly on `synced_orders` (see `src/db/repository.py`)
  rather than a second tracking table, so reports aggregate from the
  same dedup rows.
- Iran time is a fixed UTC+03:30 offset (`IRAN_TZ` in `telegram.py`),
  not `zoneinfo`/`tzdata` - Iran hasn't observed DST since 2022, and
  this avoids a Windows-only dependency (`tzdata`) for a fixed offset.

## 8. Testing strategy

`pytest` + `respx` (HTTP mocking) throughout - no test hits a real
network endpoint. 49 tests at time of writing. A few patterns worth
knowing:

- Every adapter has at least one test locking in a *previously real*
  bug (e.g. `test_pagination_continues_even_when_total_pages_is_wrong`,
  `test_client_errors_are_not_retried`) - these exist because the bug
  actually happened once, not speculatively.
- `tests/test_sync_engine.py` and `tests/test_repository.py` use
  pytest's `tmp_path` fixture for a real (file-backed) SQLite database
  per test, not `tempfile.NamedTemporaryFile` - the latter holds its
  own file handle open, which blocks `sqlite3.connect()` on Windows
  (worked fine on Linux, failed on a real Windows test run - see git
  history for `fix: use pytest tmp_path...`).
- `tests/test_tapsishop.py` mocks `time.sleep` (autouse fixture) so
  the confirmed 5-second rate limit doesn't make the suite itself slow
  - the throttle logic is verified separately with mocked timing.

## 9. Deployment

See [`installation.md`](installation.md) for the full Windows setup
guide. Summary: NSSM-managed Windows Service (`deploy/*.bat`),
auto-start, restart-on-crash, `src/main.py` as the entrypoint
(APScheduler-driven polling loop).

## 10. Known limitations (consolidated)

Also listed in `README.md`; repeated here with more context:

| Limitation | Where | Impact |
|---|---|---|
| SnappShop disabled pending API access | `snappshop.py` | Schema confirmed (doc + real order); nothing syncs from this source until the client gets credentials and `SNAPPSHOP_ENABLED=true` is set |
| SnappShop item titles unavailable | `snappshop.py` | Neither orders endpoint returns an item title - synced items carry identifiers only, no human-readable name, until a per-item `GET /products/{id}` lookup is added |
| Product upsert-by-Code behavior unconfirmed | `product_client.py` | If `product/save` doesn't upsert by `Code` in practice, duplicate catalog products may accumulate on re-sync |
| Basalam has no confirmed token-refresh endpoint | `basalam.py` | A 401 needs a manual PAT renewal from the developer panel |
| Digikala `refresh_token` needs yearly manual renewal | `digikala.py` | Requires the private-key bootstrap process, off-server |
| Duplicate-mobile-number Contacts aren't auto-resolved | `contact_client.py` / Didar | Such orders land in `sync_failures` for manual handling |
| FBD has no server-side time filter or ID cursor | `digikala_warehouse.py` | "New" rests on a locally persisted created-at floor plus the dedupe table; deleting `data/sync.db` re-arms the floor (syncs nothing) rather than replaying history |
| No webhook support | adapters generally | Sync latency bounded by `POLL_INTERVAL_SECONDS`, not instant |