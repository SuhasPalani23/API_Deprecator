# API Deprecation Watcher

Weekly checker across OpenAI, Anthropic (Claude), Google (Gemini), and Perplexity.
Flags cataloged models that disappear from the provider's live models list and
emails every **subscriber** (stored in MongoDB, *not* `.env`) via the Brevo SDK.

## Stack
- Flask (admin UI + subscribe endpoint)
- MongoDB via `pymongo` (providers, models, subscribers, check_log)
- APScheduler (weekly cron: default Mon 09:00 UTC)
- Brevo `sib-api-v3-sdk` for transactional email

## Setup

```bash
cp .env.example .env
# fill in BREVO_API_KEY, SENDER_EMAIL, provider API keys, ADMIN_TOKEN, MONGO_URI
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open http://localhost:5000.

On first boot the catalog is seeded from `seed_data.py` (the four dicts you
provided). Seeding is idempotent — editing `seed_data.py` adds new models but
does not resurrect deletions.

## Features

- **Provider tiles** on `/` showing each cataloged model with a color-coded
  status badge (`active` / `deprecated` / `unreachable` / `unknown`).
- **Admin delete** per model (enter token once; stored in browser localStorage).
- **Admin add model** and **Run check now** buttons.
- **Subscribe** form — anyone can subscribe, they land in Mongo, they get the
  weekly email. No `.env` recipient list.
- **Brevo SDK** send with exponential backoff retries.

## Check strategy

For each provider we hit the public models listing endpoint:
- OpenAI: `GET /v1/models`
- Anthropic: `GET /v1/models`
- Gemini: `GET /v1beta/models`
- Perplexity: no listing endpoint — we do an auth probe against
  `/chat/completions`; the key just proves reachability.

Any cataloged model not found in the live list is marked `deprecated`. Network
errors mark all models for that provider `unreachable`. Response bodies are
also scanned for the literal word `deprecated`.

## Scheduling

Default: every **Monday 09:00 UTC**. Override with `CHECK_CRON_*` in `.env`.
Set `ENABLE_SCHEDULER=0` to disable the in-process scheduler (e.g. if you run
the weekly job from an external cron calling `/admin/run-now`).

## Manual run

```bash
curl -XPOST -H "X-Admin-Token: $ADMIN_TOKEN" http://localhost:5000/admin/run-now
```
