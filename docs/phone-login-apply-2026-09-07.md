# Phone-as-login (todo.md 0.4)

**Date:** 2026-09-07

## What shipped

A phone number is now a real, parallel login credential on
`templates/account/login.html`, shown alongside "Continue with Google" so a
visitor picks either — not an account-recovery detour (that's the separate,
pre-existing "find my profile" claim flow, unchanged). Matches todo.md 0.4's
spec exactly: *"Custom auth backend resolving a submitted phone (via
`try_normalize_phone`) → User. Email stays usable too."*

Flow: type a phone number → a 6-digit code is sent via WhatsApp (the same
`WhatsAppGateway`/`send_profile_claim_otp_phone` task already built for the
claim flow on 2026-09-04 — its message text was already purpose-neutral, so
it needed zero changes) → enter the code on `templates/home/
phone_login_verify.html` → signed in directly. No Google involved at any
point in this path.

## Design decision: one model, two purposes

`ProfileClaimVerification` gained a `purpose` field (`CLAIM` / `LOGIN`,
default `CLAIM`) rather than a second model. Explicit user direction
2026-09-07: *"This isn't for claiming profiles only, it's supposed to serve
for logging in as well."* Same OTP mechanics (generate/hash/throttle/lock
out) serve both; only the ending differs — CLAIM continues to a Google
sign-in, LOGIN authenticates and logs in directly. `PhoneOTPBackend.
authenticate()` filters strictly on `purpose=LOGIN`, so a CLAIM-purpose row
can never be used to sign straight in (`tests_phone_login.py`'s
`test_a_claim_purpose_login_is_required_not_a_claim_purpose_row`).

## New pieces

- **Migration** `home.0045_profileclaimverification_purpose` — pure
  `AddField`, defaults existing rows to `CLAIM` (their only prior meaning).
- **`apps/user/backends.py`** (new) — `PhoneOTPBackend`, registered in
  `AUTHENTICATION_BACKENDS`. `authenticate(request, claim_id=..., code=...)`
  owns all OTP verification (expiry/lock-out/attempt-counting/consumption),
  not the view — the todo.md item literally asked for "a custom auth
  backend."
- **`apps/home/views.py`** — `PhoneLoginRequestView` (step 1, mirrors
  `ProfileClaimSearchView`'s IP-throttle shape but never discloses
  match/no-match — stricter than the claim flow's masked-preview relaxation,
  since this one logs someone in) and `PhoneLoginVerifyView` (step 2, reuses
  `ProfileClaimCodeForm` as-is). On success, reuses `apps.user.adapter`'s own
  `get_login_redirect_url()` for the destination — same
  staff-onboarding/alumni-registration/student-registration gates a Google
  login would hit, since this path bypasses allauth's pipeline entirely and
  nothing else runs that logic for it.
- **`apps/home/forms.py`** — `PhoneLoginRequestForm`.
- **URLs** — `home:phone_login_request` / `home:phone_login_verify`
  (`/uon-alumni-login/phone/`, `/uon-alumni-login/phone/verify/`).
- **`apps/home/tests_phone_login.py`** (new, 18 tests) — backend
  verification logic, request-view throttling/generic-response, verify-view
  login/next-url handling. Self-contained, matching `tests_membership_crm.py`'s
  precedent.

## Verified

- 306 tests, OK (full suite). `makemigrations --check`: no changes detected.
- Rendered `/accounts/login/` via Playwright — both options visible in the
  same white card, brand styling intact.
- **Caught and fixed during verification:** the phone-login block's
  `{# ... #}` Django comment spanned three lines, which that tag does not
  support (only `{% comment %}...{% endcomment %}` does) — the comment text
  leaked onto the rendered page as literal content. Switched to
  `{% comment %}`; re-screenshotted clean.

## Deliberately not done in this pass

Registration (`AlumniRegisterView`) does not yet require+verify phone at
signup — todo.md 1.1's still-open item. `phone_mobile` is already a required
field there; only OTP *verification* at signup is missing. That view's
`form_valid()` is wrapped in a hard-won `transaction.atomic()` (2026-08-27
fix for a real partial-commit incident), so inserting a verification step
needs its own careful design rather than being bundled in here. Scoped as a
separate follow-up.
