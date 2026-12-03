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
- `GROQ_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY` — AI providers. `AI_PROVIDER` defaults to `groq`.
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

Catalog import scripts live in `backend/scripts` and `backend/importers`. They are operator tools, not part of the web process. They need the same Firebase credentials and, for Amazon pages, `ZENROWS_API_KEY`.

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

## Security notes

- Do not commit `.env`, `firebase_key.json`, or Cloudinary secrets.
- Admin access is the email allow-list plus the Firestore user document. A banned user (`isBanned`, `banned`, or `status: banned`) cannot post.
- Job routes compare the secret in constant time and stay disabled until `JOB_SECRET` is set.
- Analytics events drop token-like fields and cap how much text is stored.
