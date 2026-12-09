# R2c findings: Google sign-in through Cognito, and account linking

Run 2026-12-09 against pool `cordin-r2` (Essentials, Managed Login v2, email as the sign-in
name). A Google OAuth client (Testing mode) is configured as the pool's `Google` provider,
with attribute mapping `username→sub`, `email→email`, `email_verified→email_verified`. It
is enabled on the BFF and Consent Portal clients. Scripts: `backend/spikes/r2c_set_google.py`
(owner enters the secret), `r2c_federation.py`, `r2_bff_login.py` (`/login?idp=Google`).
Raw results: [measurements.jsonl](measurements.jsonl). Records keep a short hash of the
Google account ID and never the email.

## Results

| # | Step | Cognito user | GitHub through the agent |
|---|---|---|---|
| G1 | First Google sign-in, no link | new profile `Google_<id>`, new sub `24488458-…` | consent link (not connected) |
| G2 | Delete the G1 profile, link Google to `r2-you`, sign in with Google | **`r2-you`**, sub `747824d8-…`, `identities` = Google | **login returned, no new consent** |
| — | Password sign-in as `r2-you@example.com` | **fails** | — |
| — | Password sign-in with the Gmail address and `r2-you`'s password | **succeeds** as `r2-you` | works |
| G3 | Unlink, sign in with Google | new profile `Google_<id>`, another new sub `54087448-…` | consent link |

## Findings

**F17. Google sign-in works through Cognito and the BFF, and identities stay separate.**
`/login?idp=Google` goes straight to Google. The first sign-in creates `Google_<id>` with
its own sub. That user has the gateway scope, so tools work, but cannot use `r2-you`'s
GitHub connection: the token vault keys tokens by Cognito sub (as in F13). A second login
provider does not leak connections between accounts.

**F18. Linking works, but only before the Google identity's first sign-in.** As the
`AdminLinkProviderForUser` docs say, the source identity must not exist in the pool yet. So
we deleted the G1 profile, then linked. The next Google sign-in returned `r2-you`'s sub and
username, with Google in the ID token's `identities` claim. Token exchange, Gateway and
vault then worked unchanged: the agent returned the GitHub login without new consent.
Linking is how one person keeps their connections across login methods.

**F19. Security: a linked Google sign-in renames the local account.** With
`email→email` mapped, the linked sign-in copied the Gmail address onto `r2-you` and marked
it verified. Email is the pool's sign-in name, so `r2-you@example.com` stopped working.
Password sign-in now uses the Gmail address with `r2-you`'s password. Whoever controls a
linked Google account can thus change the local account's sign-in name and the email used
for password resets. Unlinking does not restore it. Required for the product (ADR-0003):

- Do not map Google's `email` onto `email` for linkable accounts. Map it to a separate
  attribute (for example `custom:google_email`), or do not use email as the sign-in name.
- Never link accounts automatically by matching emails. Link only after the user has
  proven both sign-ins in one flow.

**F20. Unlinking leaves two accounts with the same verified email.** After unlinking, the
next Google sign-in created a fresh profile (new sub), while `r2-you` kept the Gmail address
as a verified email. Cognito allowed both. The new profile has none of the old one's
connections or data. Unlink in the product must define what happens to the email, the
data, and the person's next Google sign-in.

**F21. A Cognito sub is not stable for a Google identity.** The same Google account got
three subs: G1 `24488458-…`, then `r2-you`'s while linked, then G3 `54087448-…`. Deleting a
profile or unlinking changes which sub a Google sign-in maps to. Ownership records (tenant
membership, sessions, connections) key on the Cognito sub. Linking and unlinking are
explicit account events in our database, never guessed from emails.

## Linking flow options for ADR-0003 (not tested end to end)

1. **Delete then link, run by the backend** (the steps tested here).
   1. A user signed in with a password clicks "Link Google".
   2. The backend records a short-lived link intent bound to that session.
   3. The Google sign-in creates `Google_<id>`.
   4. The backend checks the intent, deletes the new profile, links it, and asks the user
      to sign in with Google once more.

   This needs no Lambda but takes two Google sign-ins.
2. **Pre sign-up Lambda trigger.** When a Google profile is about to be created and a valid
   link intent exists, the trigger links it. Whether the current sign-in then continues as
   the linked user or must be retried has not been tested. It adds a Lambda.

Both need the F19 attribute rule first.

## Not tested

- A deleted user's access token that has not expired yet. The harness checks only the JWT;
  token exchange checks that the user exists. Expected: the tool hop fails and plain chat
  still works until the token expires.
- Google sign-in on the Consent Portal (enabled, not exercised).
