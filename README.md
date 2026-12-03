# Ofertix AI shopping backend

Python API for the Ofertix app. The Flutter client lives in [ofertix-app](https://github.com/saidouabid3-crypto/ofertix-app) and talks to this service over HTTPS. The app expects JSON either as a bare object or wrapped as `{ "success": true, "data": ..., "error": null }`. Most routes are wrapped. `/health` is already in that shape. Routes under `/api/ai` stay unwrapped so the AI client can read provider fields directly.

The API is FastAPI. It stores products, marketplace listings, messages, and the rest of the app data in Cloud Firestore, verifies users with Firebase ID tokens, and calls an LLM provider for search and deal analysis.

## What it serves

| Area | Base path | Auth |
| --- | --- | --- |
| Product catalog, search, deal verdict | `/products`, `/api/products` | Public |
| Home feed | `/home-feed` | Public |
| Countries, languages, market | `/i18n`, `/market` | Public |
| Barcode scan | `/api/scan` | Public |
| AI search and deal brain | `/api/ai`, `/ai-deal-brain`, `/ai/brain` | Optional Firebase token. Daily free limit, then HTTP 402 |
| Marketplace, messages, profiles, reels | `/marketplace`, `/messages`, `/profiles`, `/smart-reels` | Firebase token on writes |
| Local stores and offers | `/api/local`, `/api/merchant`, `/api/admin/local` | Public reads. Merchant and admin writes need a token |
| Coupons, community votes, user deals, mystery box | `/coupons`, `/community`, `/user-deals`, `/mystery-box` | Public reads. Writes need a Firebase token |
| Ads and analytics events | `/ads`, `/events` | Public |
| Admin | `/admin` | Admin token |
| Scheduled jobs | `/api/jobs` | `X-Job-Secret` header |

`GET /health` reports whether the process is up and whether Firebase and Redis are configured.

## Local setup

Use Python 3.11.

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env`. The API will not boot in production mode until Firebase is configured.

Minimum to boot:

- `FIREBASE_CREDENTIALS_JSON`: the Firebase service-account JSON on one line, or
- `FIREBASE_KEY_PATH`: path to that JSON file. The file must stay out of git.

For a local process with no database, set `FIREBASE_REQUIRED=false`. Catalog routes then return HTTP 503 instead of crashing. Do not use that mode for a real deployment.

Run the API from the `backend` directory so imports resolve:

```bash
cd backend
uvicorn main:app --host 0.0.0.0 --port 8000
```

Open `http://127.0.0.1:8000/health` and `http://127.0.0.1:8000/docs`.

Tests:

```bash
cd backend
pytest
```

Tests do not need Firebase or Redis. They set `FIREBASE_REQUIRED=false` and leave the background sync worker off.

## Configuration

See `backend/.env.example` for every variable. The important ones:

- `FIREBASE_CREDENTIALS_JSON` or `FIREBASE_KEY_PATH` — Firestore and token checks.
- `OFERTIX_ADMIN_EMAILS` — comma-separated emails treated as admins. Firestore `users/{uid}` can also set `isAdmin: true` or `role: admin`.
- `JOB_SECRET` — required before `POST /api/jobs/check-price-alerts` or `POST /api/jobs/backfill-price-history`. Send it as `X-Job-Secret`.
- `REDIS_URL` — shared rate-limit store. Without it, AI quotas are counted in process memory and reset on restart.
- `GROQ_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY` — AI providers. `AI_PROVIDER` defaults to `groq`. Photo search needs `GEMINI_API_KEY` or a vision-capable `OPENAI_API_KEY` (`gpt-4o-mini` works). The default Groq text model does not read photos.
- `ONESIGNAL_APP_ID` and `ONESIGNAL_REST_API_KEY` — price-drop pushes. The REST key stays on the server. If either value is missing, the price checker still writes an in-app notification and falls back to the existing FCM send.
- `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` — marketplace images, avatars, and reel video.
- `CORS_ALLOW_ORIGINS` — browser origins. The mobile app does not use browser CORS. Do not set credentials together with `*`.
- `ENABLE_API_DOCS` — set `false` to hide `/docs` in production.
- `ENABLE_PRODUCT_SYNC_WORKER` — background price check. Default on, every 12 hours.
- `ENABLE_PRICE_ALERT_SCHEDULER` — in-process price alerts. Default off. Prefer the `/api/jobs` endpoint from an external cron so multiple servers do not all run it.

## Deploy

The process is a standard ASGI app. From the `backend` directory the start command is:

```bash
uvicorn main:app --host 0.0.0.0 --port $PORT
```

On Render (the host the Flutter app uses by default, `https://ofertix-api.onrender.com`):

1. Create a Web Service from this repo. Set the root directory to `backend` if the service builds from the repository root.
2. Build command: `pip install -r requirements.txt`
3. Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
4. Python 3.11. Add the environment variables from `.env.example`. Paste the Firebase service account into `FIREBASE_CREDENTIALS_JSON`. Set `FIREBASE_REQUIRED=true`.
5. Set `JOB_SECRET` and `OFERTIX_ADMIN_EMAILS`.
6. Add the AI and Cloudinary keys before those features are used.
7. Optional: a Redis instance, then set `REDIS_URL`.
8. Optional cron: `POST /api/jobs/check-price-alerts` with header `X-Job-Secret` every few hours.

Point the Flutter app at the service with its `API_URL` setting. The fallback in the app is `https://ofertix-api.onrender.com`.

Catalog import scripts live in `backend/scripts` and `backend/importers`. They are operator tools, not part of the web process. They need the same Firebase credentials. Amazon import does not scrape pages. Set `IMPACT_FEED_PATH` before an Impact import. There is no default feed file.

## New endpoints

These were added for the app. Older routes are unchanged. Responses are wrapped as `{ "success": true, "data": <body>, "error": null }` unless noted.

### Photo search

`POST /api/visual-search`

Multipart form:

| Field | Required | Notes |
| --- | --- | --- |
| `image` | yes | JPEG, PNG, or WebP. Maximum 5 MB. The bytes must match the content type. |
| `country` | no | Market code, default `es`. |
| `limit` | no | 1–40, default 20. |

Send `X-Device-Id` or `Authorization: Bearer <Firebase ID token>` so the daily AI limit can follow the shopper. The same free daily cap as `/api/ai` applies. A premium Firestore user is not counted.

Success `data`:

```json
{
  "query": "Samsung Galaxy S24",
  "brand": "Samsung",
  "name": "Galaxy S24",
  "category": "phones",
  "country": "es",
  "currency": "EUR",
  "count": 1,
  "products": []
}
```

`products` uses the same object shape as `GET /products`. `count` is the number of products in this response. An unreadable photo still returns 200 with an empty `query` and `products`.

Errors:

| Status | When |
| --- | --- |
| 400 | Empty file, over 5 MB, or not a JPEG/PNG/WebP. |
| 402 | Daily AI limit reached. `error` is the shopper-facing sentence. |
| 503 | Catalog is down, no vision key is configured, or the vision provider failed. The missing-key message is: `Visual search is not configured. Set GEMINI_API_KEY or OPENAI_API_KEY to a vision-capable model.` A missing key does not use up the daily limit. |

### Price alerts

All three routes require `Authorization: Bearer <Firebase ID token>`. The user id is taken from the token. Alerts are stored in Firestore `price_alerts`, which is the collection the app already reads.

`POST /api/price-alerts`

```json
{
  "productId": "product-1",
  "targetPrice": 79.9,
  "currency": "EUR",
  "countryCode": "es"
}
```

`targetPrice` may be omitted. With a target, the checker notifies when the catalog price is at or below it. Without a target, it notifies when the price falls below the catalog price saved at creation (`baselinePrice`). One active alert is kept per user and product. Sending again updates that alert.

Success `data`:

```json
{
  "created": true,
  "alert": {
    "id": "alert_abc",
    "userId": "firebase-uid",
    "productId": "product-1",
    "productName": "Wireless charger",
    "productImage": "https://example.com/charger.jpg",
    "store": "Example",
    "currentPrice": 99.0,
    "baselinePrice": 99.0,
    "targetPrice": 79.9,
    "currency": "EUR",
    "countryCode": "es",
    "active": true,
    "triggered": false,
    "source": "api",
    "createdAt": "2026-12-03T12:00:00+00:00",
    "updatedAt": "2026-12-03T12:00:00+00:00"
  }
}
```

`targetPrice` is `null` when the shopper did not set one. Unknown products return 404. A product with no price returns 422.

`GET /api/price-alerts?limit=50`

```json
{ "items": [ { "id": "alert_abc" } ], "count": 1 }
```

Only the signed-in user's alerts are returned, newest first.

`DELETE /api/price-alerts/{alert_id}`

```json
{ "ok": true, "deleted": true, "id": "alert_abc" }
```

Another user's alert returns 404.

### Price check job

`POST /api/jobs/check-price-alerts` with header `X-Job-Secret: <JOB_SECRET>` was already the scheduler entry point. It now also handles alerts that have no target price. Set `ENABLE_PRICE_ALERT_SCHEDULER=true` to run the same check inside the API process, or call the job from Render cron.

When it fires, it writes a `notifications` document (`type: price_drop`) for the in-app notification center. If `ONESIGNAL_APP_ID` and `ONESIGNAL_REST_API_KEY` are set, it also sends a OneSignal push to external id = Firebase uid. The app must call OneSignal login with that uid. If OneSignal is not configured, it keeps the previous FCM send and still stores the notification.

The job body gains a `push` object and keeps the old counters:

```json
{
  "checked": 1,
  "triggered": 1,
  "skipped": 0,
  "errors": 0,
  "push": { "provider": "onesignal", "sent": 1, "recorded": 1 }
}
```

`provider` is `record_only` when OneSignal is not configured.

## Launch endpoints added for the app

The phone should stop writing these collections itself. The API is the writer. Firestore rules deny client writes.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET/POST | `/api/favorites` | Bearer | List or save a favorite. Body: `{"productId":"..."}` |
| DELETE | `/api/favorites/{productId}` | Bearer | Remove a favorite |
| GET/POST | `/api/watchlist` | Bearer | List or save a watchlist row. Same body |
| DELETE | `/api/watchlist/{productId}` | Bearer | Remove a watchlist row |
| POST | `/api/devices/fcm-token` | Bearer | `{"token":"...","platform":"android"}` |
| GET | `/api/account/export` | Bearer | JSON copy of that person's stored rows |
| POST | `/api/account/delete` | Bearer | Deletes that person's rows and user document |
| POST | `/api/premium/google` | Bearer | `{"productId","purchaseToken"}`. 503 until Google Play credentials exist |
| POST | `/api/premium/apple` | Bearer | `{"productId","receiptData"}`. 503 until Apple credentials exist |
| GET | `/api/cashback` | no | Always 503 until a real payout provider exists. Do not compute cashback on the phone |
| GET | `/admin/review?queue=coupons\|stores\|user-deals` | admin | Pending items |
| POST | `/admin/review/{queue}/{id}` | admin | `{"action":"approve"}` or `reject` |
| GET | `/health/ready` | no | Firebase, Redis, and Sentry status |
| POST | `/api/moderation/blocks` | Bearer | Block a person. Body: `{"userId":"...","reason":"reel"}` |
| GET | `/api/moderation/blocks` | Bearer | List people you blocked |
| GET | `/api/moderation/blocks/{userId}` | Bearer | One block, or 404 |
| DELETE | `/api/moderation/blocks/{userId}` | Bearer | Unblock |
| GET | `/ads/banners` | no | Active banners. Query: `placement`, `country`, `limit` |
| GET | `/admin/ads` | admin | Every banner. Query: `placement`, `active`, `limit` |
| POST | `/admin/ads` | admin | Create a banner |
| PATCH | `/admin/ads/{id}` | admin | Update a banner. Send `startAt` or `endAt` as `null` to clear it |
| DELETE | `/admin/ads/{id}` | admin | Delete a banner |

`POST /events/offer-click` with `{"url","store","productId"}` now also returns `affiliateUrl` when `AMAZON_TAG` or `ALIEXPRESS_TRACKING_ID` is set. Coupons and new local stores stay pending until an admin approves them. Mystery box routes return 503 unless `ENABLE_MYSTERY_BOX_REWARDS=true`.

Profile edits stay on `PUT /profiles/me`. The same safe fields can also be written by the signed-in owner directly to `users/{uid}` (`display_name`, `username`, `username_lower`, `bio`, `country`, `city`, `currency`, `is_creator`, `updated_at`). The rules reject `premium`, `role`, `isAdmin`, `banned`, verification, and `photo_url`. Avatars stay on `POST /profiles/me/avatar`.

`GET /profiles/{uid}/reels` and `GET /profiles/{uid}/sell-items` return approved public rows to everyone. The same calls with that person's Firebase token also return their unpublished reels and marketplace items. A direct Firestore read of someone else's unpublished reel or listing stays denied.

Follows, conversations, and messages can still be written from the phone. A follow document id must be `{followerUid}_{creatorUid}` and `follower_id` must be the signed-in user. A conversation id must be `{buyerUid}_{creatorUid}_{reelId}`, both ids must be in `participants`, and only those two can read it. A message's `sender_id` must be the signed-in user and `receiver_id` must be the other participant. The server follow routes `POST /profiles/{uid}/follow` and `DELETE /profiles/{uid}/follow` remain available.

Jobs, all with `X-Job-Secret`:

- `POST /api/jobs/refresh-prices?limit=50`
- `POST /api/jobs/import-catalog`
- `POST /api/jobs/backup-firestore` (503 until `BACKUP_GCS_BUCKET` is set)
- `POST /api/jobs/purge-catalog` with body `{"confirm":"DELETE-ALL-PRODUCTS"}` starts a background delete of `products` and `marketplace_items`. It does not copy them. `GET /api/jobs/purge-catalog/status` returns progress from `jobs_status/catalog_purge`. The CLI is `python scripts/purge_catalog.py --dry-run` then `--apply`.

Barcode scan falls back to Open Food Facts when the code is not in the catalog. That record has no store price.

## API notes for the Flutter app

No path the app calls was removed or renamed. Response envelopes are unchanged.

These behaviors are tighter than before:

- `GET /user-deals` returns only deals with status `approved`. The public deals screen already calls this without a status, so it now shows moderated deals only. Asking for `pending` or `rejected` requires an admin Firebase token.
- `POST /api/merchant/stores` and `POST /api/merchant/offers` ignore a client attempt to set `verified` or `featured`, and they cannot overwrite another merchant's id. New offers stay `pending` until an admin approves them. `GET /api/merchant/stores` and `GET /api/merchant/offers` now require the same Firebase token the app already sends.
- `GET /api/local/stores/nearby` and `GET /api/local/offers/nearby` search every country. They used to look only at Spain, so users outside Spain saw no nearby places.
- `POST /api/products/search` rejects a query longer than 200 characters, a limit outside 1–40, or a price outside 0–1,000,000. Normal app searches are inside those bounds.
- Coupon `source_url` and user-deal `media_url`, when present, must start with `http://` or `https://`.
- Reel upload `POST /smart-reels/upload` rejects videos over 80 MB.
- Failed AI, scan, job, and avatar calls no longer put the raw Python exception in the JSON. The app should keep using `error`, `safeMessage`, or `message`.

The app already needs `Authorization: Bearer <Firebase ID token>` on protected writes. These Flutter calls currently omit `authorized: true`, so they receive HTTP 401 until the app sends the signed-in token:

- `CouponService.createCoupon` and `verifyCoupon`
- `UserDealService.createDeal`
- `CommunityService.vote`

The legacy path `/api/reels/upload-video` is not implemented. The app's `ReelsUploadService` already tells callers to use `POST /smart-reels/upload`.

## Owner setup before launch

Set these on the host. The API will not invent them.

- `REDIS_URL` so AI limits survive a restart.
- `SENTRY_DSN` so crashes leave the process log.
- `BACKUP_GCS_BUCKET` plus a scheduled `POST /api/jobs/backup-firestore`.
- `GOOGLE_PLAY_PACKAGE_NAME` and `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON`, and `APPLE_SHARED_SECRET` plus `APPLE_BUNDLE_ID`, before anyone can buy premium.
- `AMAZON_TAG` so product opens keep the affiliate tag.
- `JOB_SECRET`, then cron for `/api/jobs/refresh-prices`, `/api/jobs/import-catalog`, `/api/jobs/check-price-alerts`, and `/api/jobs/backup-firestore`.
- Deploy `firestore.rules` with `firebase deploy --only firestore:rules`. The phone must stop writing favorites, watchlist, device tokens, ads, and price alerts itself. Banners are `GET /ads/banners` for the app and `/admin/ads` for the admin form.

## Security notes

- Do not commit `.env`, `firebase_key.json`, or Cloudinary secrets.
- Admin access is the email allow-list plus the Firestore user document. A banned user (`isBanned`, `banned`, or `status: banned`) cannot post.
- Job routes compare the secret in constant time and stay disabled until `JOB_SECRET` is set.
- Analytics events drop token-like fields and cap how much text is stored.
