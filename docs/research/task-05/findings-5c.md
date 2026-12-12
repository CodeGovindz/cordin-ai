# Task 5c live findings: Google sign-in and linking on the product pool

Run 2026-12-12 against `cordin-dev-auth` (Google provider deployed, email mapped only to
`custom:google_email`) with the backend on `http://localhost:8000`.

## What the owner did

1. Signed in with email and password (the account created in 5b, sub `84f84478-…`).
2. Linked Google from `/docs` (`POST /v1/me/identities/google`), completed Google's
   consent and landed on `/v1/me/identities`: `{"password": true, "google": true}`.
3. Signed out (`POST /auth/logout`), then signed in with Google.
4. `/v1/me` showed the same user ID and the password account's email.

## What Cognito held afterwards (read with AdminGetUser equivalents)

| Check | Result |
|---|---|
| Profile | One profile, `CONFIRMED`, the original sub; no `google_<id>` profile left over |
| `identities` | `["Google"]` |
| `email` | Unchanged (the password account's address), `email_verified=true` |
| `custom:google_email` | Set, to a different address than `email` |

So the linked Google sign-in reached the same account and did not rename it. **R2c F19
is fixed** by mapping Google's email to `custom:google_email` only.

## Found while testing

- **Sign-out landed on a 404.** Cognito's logout redirect is `http://localhost:8000/`
  (AuthStack logout URL), which had no route. Fixed: `GET /` now returns where to sign
  in; a test pins it. The frontend replaces it later.
- **Linking needs a frontend button.** Done here through `/docs`. The flow returns a URL
  for the browser to open, which a frontend does in one click.

## Not yet confirmed live

- Password sign-in with the original email after the linked Google sign-in. Expected to
  work because `email` is unchanged; the owner is asked to confirm.
- Unlinking (`DELETE /v1/me/identities/google`). Covered offline
  (`tests/db/test_google_linking.py`).
