# Remove phone-as-login; Google is the one authenticator

**Date:** 2026-12-04
**Branch:** `remove/phone-login`

## What this reverses

`docs/phone-login-apply-2026-09-07.md` shipped a direct phone-number login
path (merged to `main` at `0e9296e`, 2026-12-03): a visitor typed a phone
number on `templates/account/login.html`, got a 6-digit code via
WhatsApp, and a correct code logged them straight in via a new
`apps.user.backends.PhoneOTPBackend` -- no Google involved anywhere.

This change removes that path entirely. Google OAuth is now the only way
to establish a session. The pre-existing "find my profile" flow (search
by email or phone, email a code, then sign in with Google) stays exactly
as it was -- it was never phone-as-login, and it already covers the one
real gap phone-login was trying to solve.

## Why

**The motivating case for phone-login never actually existed in this
database.** `docs/todo.md` 0.4 justified it with *"the legacy register
import found 396 people with a phone on file but no email at all --
unreachable by this app today."* Checking
`apps/home/management/commands/import_legacy_memberships.py:208-212`
shows those 396 rows were never imported -- every row with no email is
explicitly **skipped**, logged as `skipped_no_email`, with the comment
*"No Email -- skipped (User.email is required+unique)."* `User.email`
has no `null=True`/`blank=True`/default; it's required for every row in
the database, no exceptions. There is no `User` in this system, today,
that lacks an email. The 396 figure describes spreadsheet rows that were
never brought in, not existing accounts that need an alternate login.

**The OTP channel never worked for real anyway.** `apps/home/sms.py`'s
`WhatsAppGateway` has never sent an actual message -- it's a logging
stub, blocked on a Meta Business Account and template approval that
don't exist yet, and an Association cost conversation that hasn't
happened. Phone-login's entire value proposition (*"a real alternate
login path... no Google involved at any point"*) depended on a delivery
channel that was never live.

**Collapsing it onto email-OTP instead would have been a weaker
authenticator, not a fix.** The first approach considered here was
switching phone-login's OTP delivery from WhatsApp to the email already
on the matched account (email sending is real -- `EMAIL_BACKEND` is a
live SMTP backend in production, already used for registration/payment-
confirmation mail). That work was built, tested, and discarded
mid-session once the premise above surfaced: since every account already
authenticates via Google, and phone-login's own backend never touches a
password (OTP possession is the sole credential --
`PhoneOTPBackend.authenticate()`'s own docstring: *"Doesn't touch a
password at all"*), keeping it around would mean two single-factor,
possession-based login paths into the same account -- Google's assertion,
or a 6-digit code -- for a problem ("people with no email") that doesn't
exist in this data. One authenticator, not two, is the simpler and
stronger position.

**"Find my profile" already does the one real job.** It exists for
alumni whose *Google* login email doesn't match what's on file from the
legacy import -- a genuine gap, since
`SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT` only auto-matches when
the emails agree. A visitor can still search by email or phone there; a
match still gets a code emailed to the address on file; they then sign in
with Google to actually establish the session. Nothing about that flow
depended on phone-login existing alongside it.

## What changed

- **Removed:** `PhoneLoginRequestView`/`PhoneLoginVerifyView`
  (`apps/home/views.py`), `PhoneLoginRequestForm` (`apps/home/forms.py`),
  `apps/user/backends.py` (only ever held `PhoneOTPBackend`, deleted
  outright), its entry in `AUTHENTICATION_BACKENDS`
  (`main/settings.py`), the `login/phone/` and `login/phone/verify/`
  URLs (`apps/home/urls.py`), `templates/home/phone_login_verify.html`,
  and `apps/home/tests_phone_login.py` (19 tests, all specific to the
  removed code).
- **`templates/account/login.html`:** the "Sign in with your email or
  phone number" section is gone. Google is the only button; copy
  changed from "Sign in with Google or your phone number" to "Sign in
  with your Google account."
- **`ProfileClaimSearchView._send_code`** (the claim flow) **no longer
  offers a channel choice.** It always creates an `EMAIL`-channel claim
  and always dispatches `send_profile_claim_otp_email`, regardless of
  whether the visitor searched by email, phone, or both, and regardless
  of a stray `"channel": "phone"` POST value. `templates/home/
  uon_alumni_claim_search.html`'s email/WhatsApp radio buttons are
  removed -- there was never a real second option to offer.
- **`apps/home/models.py`'s `ProfileClaimVerification`:** docstring and
  `Purpose`/`Channel` choice comments updated to describe current
  reality. **No field or migration changed** -- `Purpose.LOGIN` and
  `Channel.PHONE` stay in the schema (every new row is `Purpose.CLAIM`/
  `Channel.EMAIL` going forward; historical rows are untouched). Rolling
  back a migration for an enum value nothing writes anymore wasn't worth
  the risk for zero behavioural gain.
- **`apps/home/tests.py`:** one existing test
  (`ProfileClaimSendCodeChannelTests`) updated --
  `test_phone_channel_is_used_when_requested_and_on_file` renamed to
  `test_a_phone_channel_request_is_ignored_even_when_on_file` and its
  assertion flipped to match the new always-email behaviour. The other
  two tests in that class already asserted email-fallback behaviour and
  needed no change.
- **Left alone, deliberately:** `apps/home/sms.py` (`WhatsAppGateway`,
  `send_sms`), `apps/home/tasks.py`'s `send_profile_claim_otp_phone` and
  `dispatch_sms`, and their own tests in `apps/home/tests.py`
  (`SendProfileClaimOtpPhoneTaskTests` and the gateway tests). These are
  general-purpose infrastructure the module's own docstring already
  describes as "ready the moment [Meta approval and the cost
  conversation] resolve" -- unrelated in scope to phone-as-login, and
  removing still-documented, still-tested infrastructure nobody asked to
  remove would be scope creep.
- **Also fixed in passing (unrelated bug, found while on this page):**
  the navbar's "Sign In" link (`templates/snippets/navbar.html`, both
  desktop and mobile) and a "Sign In" CTA on `templates/home/
  standing_page.html` were hardcoded to `/accounts/google/login/`,
  skipping the login page (and therefore "find my profile") entirely.
  Both now point at `{% url 'account_login' %}`.

## Verified

- `python manage.py check` -- clean.
- `python manage.py makemigrations --check --dry-run` -- no changes
  detected (confirms the model-file edits are docstring/comment-only).
- `python manage.py test apps.home apps.user` -- 226 tests, all passing.
- Manual smoke test against a local `runserver`: `/accounts/login/`,
  the claim-search page, and the home page all render (200); the old
  `/uon-alumni-login/phone/` URL now 404s; the navbar's Sign In link on
  the rendered home page resolves to `/accounts/login/`.

## Also fixed in passing: auth-card uniformity

While on these pages anyway, the four single-card auth screens (login,
claim-search, claim-verify, claim-continue) were inconsistent with each
other -- login.html centered its card both ways (`flex items-center
justify-center`) and carried the UONAA crest above its heading; the
three claim-flow pages did neither (just `mx-auto`, top-aligned, no
crest), and claim-search's stale copy still promised a code "via email
or WhatsApp." All four now share the same structure: centered in the
viewport, `max-w-xl` card width, and the same crest-image-then-org-name
header block above each page's own subheading. `uon_alumni_claim_search
.html`'s copy and its email/WhatsApp radio-button choice (now gone, see
above) got the same "always email" correction as the rest of this
change.

## Not done here

`docs/phone-login-apply-2026-09-07.md` and `docs/todo.md`'s 0.4 section
still describe the removed feature as shipped -- left as a historical
record of what was built and why it was undone, not rewritten to pretend
it never happened. Worth a follow-up note in `todo.md` itself if the
Association wants that section marked reverted rather than done.
