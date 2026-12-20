# Accounts and sign-in

Sign-up, sign-in, email verification, password reset and social sign-in all run inside this API
(`appointment_app/routes/auth.py`, mounted at `/api/auth`). n8n is no longer part of the flow:
emails go straight out over SMTP.

## Endpoints

| Method | Path | What it does |
|---|---|---|
| POST | `/api/auth/signup` | Creates the business, its default hours and language, and the admin user. Sends a verification email. No session until the email is verified. |
| POST | `/api/auth/login` | Email and password. Returns `{token, user, business}` (plus the old `access_token` / `admin` fields). |
| GET | `/api/auth/me` | The signed-in user and business. |
| POST | `/api/auth/logout` | Stateless; the client drops its token. |
| POST | `/api/auth/verify-email` | `{token}` from the emailed link. Activates the account and signs the user in. |
| POST | `/api/auth/resend-verification` | `{email}` |
| POST | `/api/auth/forgot-password` | `{email}`. Always answers the same way, so it can't be used to find accounts. |
| POST | `/api/auth/reset-password` | `{token, password}`. Each link works once and expires after 30 minutes. |
| GET | `/api/auth/oauth/providers` | Social sign-in buttons to show (only providers with keys set). |
| POST | `/api/auth/oauth/<provider>/start` | `{redirect_uri, allow_signup}` → `{authorization_url, state}` |
| POST | `/api/auth/oauth/<provider>/callback` | `{code, state}` → session. `is_new_user` is true when it created the account. |

The old paths `/request-password-reset`, `/resend_verify_email`, `GET /verify-email` with a Bearer
header, and the old signup field names (`businessName`, `adminFirstName`, …) still work.

### How social sign-in picks the account

1. A Google/LinkedIn/Microsoft account that was linked before signs in to the same user.
2. Otherwise, if a PolyDial user has the same email **and the provider confirms the email**, the
   provider is linked to that user. If that user had never verified their email, their password is
   removed (anyone could have typed that address) and the account becomes social-only.
3. Otherwise a new business named "<first name>'s business" and an admin user are created
   (they can rename it in Settings). The restaurant portal passes `allow_signup: false`, so it only
   signs in existing users.

Links are stored in the new `user_identities` table, so one user can have a password, Google and LinkedIn.

## Deploying

1. **Run the migration** once against the production database (safe to re-run):
   ```bash
   mysql -h $DB_HOST -u $DB_USER -p appointment_db < db/migrations/2026-12-20_social_login.sql
   ```
   It adds `user_identities`, lets `users.auth_provider` hold `linkedin` and `microsoft`, and
   copies existing Google users into `user_identities`.
2. **Add these keys to the AWS Secrets Manager secret** that `create_env_file.py` reads.

   Email (any SMTP provider: Google Workspace with an app password, Amazon SES SMTP, SendGrid…):
   ```
   SMTP_HOST=smtp.gmail.com          # or email-smtp.us-east-1.amazonaws.com for SES
   SMTP_PORT=587
   SMTP_USERNAME=...
   SMTP_PASSWORD=...
   FROM_EMAIL=no-reply@polydial.com
   FROM_NAME=PolyDial
   FRONTEND_URL=https://admin.polydial.com
   ```
   Social sign-in (leave a pair empty to hide that button):
   ```
   GOOGLE_CLIENT_ID=...       GOOGLE_CLIENT_SECRET=...
   LINKEDIN_CLIENT_ID=...     LINKEDIN_CLIENT_SECRET=...
   MICROSOFT_CLIENT_ID=...    MICROSOFT_CLIENT_SECRET=...   MICROSOFT_TENANT=common
   OAUTH_REDIRECT_ORIGINS=https://admin.polydial.com,https://restaurant.polydial.com
   ```
3. Restart the API.

### Creating the provider apps

Every provider needs these redirect URIs registered exactly:
`https://admin.polydial.com/auth/<provider>/callback` and
`https://restaurant.polydial.com/auth/<provider>/callback` (where `<provider>` is `google`,
`linkedin` or `microsoft`).

- **Google**: Google Cloud Console → APIs & Services → Credentials → Create OAuth client ID →
  Web application. Configure the OAuth consent screen with scopes `openid`, `email`, `profile`.
- **LinkedIn**: linkedin.com/developers → Create app (needs a LinkedIn company page) → Products →
  add **Sign In with LinkedIn using OpenID Connect** → Auth tab: copy the client id/secret and add
  the redirect URLs. Scopes used: `openid profile email`.
- **Microsoft** (optional): Azure portal → App registrations → New registration → "Accounts in any
  organizational directory and personal Microsoft accounts" → Web redirect URIs → Certificates &
  secrets → New client secret.

## Retiring n8n

Nothing in the API calls n8n any more (`SEND_EMAIL_WEBHOOK` is unused). Once a sign-up email has
gone out over SMTP in production, the n8n container, `n8n/` folder and the `n8n.polydial.com`
block in `aws/polydial.com.conf` can be removed.

## Tests

`appointment_app/tests/test_auth_api.py` runs the whole flow against a real MySQL database with
fake email and fake providers:
```bash
RUN_DB_TESTS=1 DB_HOST=localhost DB_USER=... DB_PASSWORD=... DB_NAME=appointment_db \
  pytest appointment_app/tests/test_auth_api.py
```
