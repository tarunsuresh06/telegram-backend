# telegram-backend

FastAPI project and owner of the shared PostgreSQL schema. Run the commands below from the root of this repository. The Alembic head is `0005` for both known physical schemas. The migration command leaves the historical archive tables and columns in place.

## Deploy or migrate from 0003

1. Confirm the existing shop database is at revision `0003` (either known physical variant), `0004`, or `0005`. Confirm its media bucket and legacy reference paths. Provision a migration login owning the dedicated database, schema, shop tables and sequences, and a separate ordinary backend runtime login with no owner membership or DDL privileges. Check inherited grants and ownership on both retired caller roles.
2. Stop the old poller, disable legacy senders and pause panel writes. Let in-flight send and review requests finish. Reconcile unsettled Telegram sends against sender logs and Telegram before cutover. Hold ambiguous results for manual review.
3. Supply `MIGRATION_DATABASE_URL` only to the one-off backend command and run `python -m telegram_backend.migrate`. From `0003` it applies `0004` (support jobs and pending delivery backfill) and `0005` (approval attempts). Existing archive tables and references are retained.
4. Apply both grant scripts as owner using the actual role names. The scripts assume a dedicated shop database. Check permissions through role memberships as well as direct grants, and retire the old credentials and terminate any remaining sessions.

   ```sh
   psql -X 'service=telegram_shop_owner' -v backend_role=telegram_backend_runtime -f read-api-grants.sql
   psql -X 'service=telegram_shop_owner' -v bot_role=telegram_bot_runtime -v panel_role=telegram_panel_runtime -f runtime-grants.sql
   ```

5. Start the API with `uvicorn telegram_backend.main:app --host 0.0.0.0 --port 8000`, then check authenticated readiness with both service tokens. Start `python -m telegram_backend.worker`, start the panel, then start exactly one updated `python -m bot` poller. Use a stop-before-start rollout for the bot, including any rollback. The API, worker and migration commands run from the same backend image.
6. Smoke test staff sign-in, plan and group visibility, authenticated QR/proof reads, support replies and delivery, and a controlled checkout through review and invite retrieval. Check worker and poller logs, inspect pending and ambiguous deliveries, and verify both retired database roles are denied access.
7. For application rollback, keep revision `0005` and its delivery and approval history. Use compatible builds that honor both delivery boundaries and the private API contract. Keep legacy senders disabled and caller database grants revoked.

## Optional content and SQLite imports

Run administrative imports explicitly with the migration login before starting the runtimes, or while writes are paused. On a new database run the migration first. Run seed from the backend root. Relative input paths resolve from that directory. The seed defaults to `seed/content.json` or the example file. Pass `--replace` to update existing plans and hide removed ones. Existing purchases remain locked, and UPI accounts are replaced only when `--replace` is combined with a UPI ID. Export the seed job's MinIO settings when importing content with object storage.

```sh
uv run --locked python -m telegram_backend.seed --file seed/content.json
uv run --locked python -m telegram_backend.legacy_sqlite /path/to/bot.db
```

The legacy importer skips a target with staff, groups or plans, copies rows in one transaction and advances the identity sequences. Use it only for an empty shop and retain the original legacy media path mapping.

## Private API

Set the backend's `DATABASE_URL` to that login. Set `ADMIN_USER_IDS` to the same reviewer list as the bot. Set distinct, randomly generated
`BOT_API_TOKEN` and `PANEL_API_TOKEN` values of at least 32 characters. Run
the API on a private listener or container network. Configure each client with
the backend origin in `BACKEND_API_URL` and only its own service token.

Both services can read `/v1/shop/config`, `/v1/shop/messages` and `/v1/plans`.
The panel service can also read plan details and groups. Panel writes to shop
configuration, message templates, plans and groups require `X-Staff-Id` from the
verified panel session. The backend confirms the actor still exists inside the
write transaction. Group membership and latest-invite updates require the bot
credential. The bot supplies membership from Telegram updates and records
invite metadata after an authorized payment review.

Staff count, lookup, login, and first-account setup require the panel credential.
Listing, creating, changing passwords, and deleting also require `X-Staff-Id`.
A password change applies to that actor and requires the current password.
A null new password checks the current password without a write.

Apply both grants scripts with the matching bot, panel and backend code. The
backend can edit staff, messages, plans, groups, UPI slots, proof images, screenshot references and settings columns
used by messages, onboarding and the primary UPI mirror. If a group has historical archive references,
PostgreSQL rejects deletion. Removing the last plan and its unused group is one
transaction, so that conflict also rolls back the plan deletion.

Bot and panel access shop data through the private API. The backend runtime role can
update purchases and attempts and insert reviewer mappings. The migration
owner and one-off administration commands retain separate database access.

Fetch the OpenAPI contract at `/v1/openapi.json` with either token.
`/health/live` is process liveness. Authenticated `/v1/ready` and `/health/ready`
check PostgreSQL revision `0005` and access to the configured MinIO bucket,
and return API version 1 and the authenticated service name. Allow HeadBucket (S3 ListBucket permission) for
readiness. The pool defaults to five connections per process with zero
overflow. Set `BACKEND_DB_POOL_SIZE` to an integer from 1 to 20.

Migrated calls surface API failures without retrying or using SQL. A timed-out
mutation may have committed before its response was lost. Check the resulting
state once the API is reachable.

## Media

The panel service manages UPI accounts at `/v1/upi` and payment proof images
at `/v1/proofs`. Writes use the staff ID from the signed panel session.
The backend mirrors the first active UPI account into settings in the same
transaction as each account change.

Panel uploads use raw image bytes at `POST /v1/media/qr` or
`POST /v1/media/proofs`. QR uploads return an object reference for the account
write. Proof uploads create the proof row. The bot archives screenshots at
`PUT /v1/media/screenshots/{purchase_id}` with `X-Telegram-File-Id`. The
backend attaches the object only while that file ID is pending on that purchase.
Both services read registered references through `GET /v1/media/{folder}?reference=...`.
Screenshot retrieval requires the panel credential. QR and proof uploads are
limited to 5 MiB and screenshots to 20 MiB. Accepted types are PNG, JPEG,
GIF and WebP, checked from the image signature.

Set `S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`
and optionally `S3_REGION` on the backend. Scope its runtime storage identity
to `s3:ListBucket` on the bucket for readiness and `s3:GetObject` and `s3:PutObject` for `qr/*`, `proofs/*` and
`screenshots/*` in the existing private bucket. Remove storage credentials
from the bot and panel and retire their old bucket grants at cutover.
Replacements retain prior objects, including shared or historical references.
An interrupted write can leave an unattached object. Keep seed administration
on its separate credentials if it needs object deletion.

When records still use legacy paths, mount the existing directory read-only on the backend API
and set `FILES_ROOT` and `DATA_DIR` to match the original references. Files must
resolve inside their category directory under `DATA_DIR`. Existing `s3:`
references keep their object keys.

For an explicitly authorized legacy migration, use the administration
environment with `MIGRATION_DATABASE_URL`, the legacy path settings and
storage credentials, then run `python -m telegram_backend.migrate_media`.
The command copies each distinct local reference in settings, UPI accounts,
proof images and purchases, reads back the exact bytes, then updates rows
that still point at the old reference. It keeps original files and existing
object references. Re-running skips converted rows. Resolve unreadable
references before retrying a failed run. Historical archive tables are
outside this command's scope.

## Support and delivery

Start the API with `uvicorn telegram_backend.main:app`. Run scheduled
inactivity closure and expired lease recovery with
`python -m telegram_backend.worker` from the same image. Run migrations as a
separate owner command with `python -m telegram_backend.migrate`. Build the backend image before starting the Compose worker. The worker
needs the backend PostgreSQL login and revision `0005`. Only one
`telegram-bot` process polls or delivers Telegram messages.

The panel sends the signed-session staff ID for ticket reads and changes.
The bot service supplies the Telegram user ID for user-scoped operations and
uses `X-Telegram-Admin-Id` for staff commands. Set the same `ADMIN_USER_IDS`
on the API and bot. The backend verifies ticket ownership inside writes and
derives panel reply labels from the staff table.

Replies and closure notices commit with their delivery jobs. The poller
claims a job for 60 seconds, starts it before sending and acknowledges only
after Telegram reports success. Each job has at most five claims.
An expired claim that never started can be reclaimed. Expiration after
sending starts, or a lost Telegram response, leaves an `ambiguous` job for
review. Confirmed throttling can retry with delay. Explicit recipient or
message rejections are recorded as `failed`. Inspect `state`, `attempts` and
`last_error` in `support_delivery_jobs`. A successful Telegram send with a lost
acknowledgement can also require reconciliation. The system makes no
exactly-once delivery guarantee.

Revision `0004` queues staff messages with a null `delivered_at` and tickets
with a non-null `pending_notice`. Legacy senders sometimes recorded delivery
before Telegram responded. Compare legacy records and logs before resending
any uncertain item. Inspect the new queue before letting the poller drain it.

## Manual UPI checkout and approval

Checkout uses the current plan price. The database locks the buyer and
serializes UPI assignment with UPI settings edits. A new purchase, its
screenshot target and its UPI assignment commit together. The Telegram bot
submits the screenshot file ID before trying object storage. A screenshot
whose reviewer delivery is uncertain stays available through `/pending`.

The API checks the Telegram reviewer ID against its configured
`ADMIN_USER_IDS`. Revision `0005` adds one approval-attempt table. Existing
purchase rows, including their statuses and media references, stay in place.

The reviewer claims a payment and confirms the send boundary through the
API before the bot asks Telegram for a one-member link with a one-hour
expiration. A claim that expires before this boundary can be replaced. A
send that might have reached Telegram becomes ambiguous. It stays blocked
from new automatic invites. Completion accepts a positively known link and
expiry for the current attempt and commits them with the approved purchase.
Repeating completion for the same attempt or claiming an approved purchase
returns the stored result.

If the buyer notification fails, the buyer can send `/invites` in a private
chat, including after a plan becomes inactive. The bot returns the saved
link and expiry and directs buyers with expired links to support. Payment
status messages retain their existing immediate Telegram edit/send path.
The support queue remains responsible for support messages. Invite creation
and message delivery have separate failure modes and give no exactly-once
external delivery guarantee.

For an ambiguous attempt, reconcile the link, group and expiry in
Telegram. The original reviewer can inspect their attempt at
`GET /v1/payments/{purchase_id}/approval` with the bot service credential and
`X-Telegram-Admin-Id`, and submit a positively identified result to
`POST /v1/payments/{purchase_id}/approval/complete`. Never guess a result or
create a replacement through this recovery operation. A legacy approving
row without an attempt remains held for manual reconciliation.

## Independent deployment

Build `telegram-backend`, `telegram-bot`, and `telegram-bot-web` from their
own checkout roots. Each Compose project loads its own `.env`. The backend
Compose project exposes port 8000 inside its network. To connect the three
projects on one host, attach their services to the same private Docker network
through deployment Compose overrides. For example, declare an existing private
network as follows and apply the override to each project, using its service
name (`backend`, `bot`, or `web`).

```yaml
services:
  backend:
    networks: [default, shop]
networks:
  shop:
    external: true
    name: telegram-shop
```

Set `BACKEND_API_URL=http://backend:8000` for both clients on that network.
For deployments on separate hosts, use the private routable HTTPS origin. Keep the API port unpublished and limit access to the two caller services and authorized health probes.


## Tests

Set `TEST_DATABASE_URL` to a disposable PostgreSQL database, then run
`uv run --locked pytest`. The tests use isolated schemas. Set `TEST_HISTORICAL_REVISION` to the
original `0003_archive.py` to run both physical histories. The panel browser
fixture uses the installed migration command via `TEST_MIGRATION_PYTHON`.
