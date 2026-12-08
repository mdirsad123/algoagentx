# Credential rotation checklist

This list contains key **names** only. Never paste values into this file, tickets or chat.

## Why rotate

- `.env.prod` and `.env.dev` were shared inside a project archive. Treat every secret in them as
  exposed.
- Three production values were also committed to Git in `.env.prod.example`. They appear in all 13
  commits of that file, and the repository has a GitHub remote. The working copy now has
  placeholders, but **history still contains the values**.

## Priority 1: in Git history (rotate first)

| Key | Where to rotate | After rotating |
|---|---|---|
| `GOOGLE_CLIENT_SECRET` / `GOOGLE_OAUTH_CLIENT_SECRET` | Google Cloud Console → Credentials → OAuth client → reset secret | Update `.env.prod`, recreate `api` |
| `RAZORPAY_WEBHOOK_SECRET` | Razorpay Dashboard → Webhooks → edit → new secret | Update `.env.prod`, recreate `api`, send a test webhook |

Then decide whether to purge history (`git filter-repo` plus a coordinated force-push). Rotation
is still required either way, because clones and forks keep the old values.

## Priority 2: production secrets in the archived `.env.prod`

| Key | Notes |
|---|---|
| `JWT_SECRET_KEY`, `JWT_REFRESH_TOKEN_KEY` | Rotating signs every user out. Choose a quiet time. Use at least 32 random characters. |
| `SECRET_KEY` | Encrypts **stored broker credentials**. Do **not** change it on its own: re-encrypt stored broker credentials first, or ask every user to reconnect their brokers. |
| `POSTGRES_PASSWORD` (and `DATABASE_URL`) | Run `ALTER ROLE ... PASSWORD`, then update both variables, then recreate the app services. The volume is kept. |
| `RAZORPAY_KEY_SECRET` (and `RAZORPAY_KEY_ID` if regenerated) | Razorpay Dashboard → API keys → regenerate. |
| `SMTP_PASSWORD` | Mail provider: create a new app password and revoke the old one. |
| `TELEGRAM_BOT_TOKEN` | BotFather `/revoke`. |
| `TWILIO_AUTH_TOKEN` (`TWILIO_ACCOUNT_SID` is an identifier) | Twilio Console → promote the secondary auth token. |
| `NEXT_PUBLIC_SECRET_KEY` | `NEXT_PUBLIC_*` values are shipped to the browser, so this is not secret by design. Confirm nothing server-side relies on it as a secret. |

## Priority 3: development secrets in the archived `.env.dev`

`JWT_SECRET_KEY`, `RAZORPAY_KEY_SECRET`, `SMTP_PASSWORD`, `EMAIL_PASSWORD`, `TELEGRAM_BOT_TOKEN`,
`TWILIO_AUTH_TOKEN`, `COHERE_API_KEY`, `LINKEDIN_PASSWORD`.

`LINKEDIN_PASSWORD` and `EMAIL_PASSWORD` look like **personal account** passwords. Change them at
the provider and enable 2FA. They do not belong in a project env file.

## After rotation

1. Update `.env.prod` and `.env.dev` locally. Never commit them; `.gitignore` already ignores
   `.env.*`, except the example files.
2. `docker compose --env-file .env.prod -f docker-compose.yml --profile backtest --profile worker up -d`
   recreates the services with the new values. Never use `down -v`.
3. Check: admin login, Google login, a Razorpay test payment and its webhook, a test email, and a
   Telegram test alert.
4. Exclude `.env*` (except `*.example`) from any future project archive.
