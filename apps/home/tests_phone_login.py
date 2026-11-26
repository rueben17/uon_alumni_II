# apps/home/tests_phone_login.py
"""
Phone-as-login (todo.md 0.4, 2026-09-07): apps.user.backends.PhoneOTPBackend
and apps.home.views' PhoneLoginRequestView/PhoneLoginVerifyView.

Self-contained: local fixture helpers rather than importing from
apps/home/tests.py, matching tests_membership_crm.py's precedent.
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.home.models import ProfileClaimVerification
from apps.home.tasks import send_profile_claim_otp_phone
from apps.user.backends import PhoneOTPBackend

User = get_user_model()
PUBLIC_HOST = "lvh.me"


def _make_user(email, phone=None, **extra):
    user = User.objects.create_user(email=email, phone=phone, **extra)
    profile = user.profile
    profile.given_name = "Test"
    profile.family_name = "Alumna"
    profile.save(update_fields=["given_name", "family_name"])
    return user


def _pending_login_claim(user, code="483920"):
    claim = ProfileClaimVerification.objects.create(
        user=user, channel=ProfileClaimVerification.Channel.PHONE,
        purpose=ProfileClaimVerification.Purpose.LOGIN,
    )
    claim.set_code(code)
    claim.save(update_fields=["code_hash"])
    return claim


class PhoneOTPBackendTests(TestCase):
    """apps/user/backends.py's PhoneOTPBackend.authenticate -- the actual
    OTP-verification logic lives here, not in the view."""

    def test_correct_code_authenticates_and_consumes_the_claim(self):
        user = _make_user("login1@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)

        result = PhoneOTPBackend().authenticate(None, claim_id=str(claim.pk), code="483920")

        self.assertEqual(result, user)
        claim.refresh_from_db()
        self.assertEqual(claim.status, ProfileClaimVerification.Status.CONSUMED)

    def test_correct_code_sets_phone_verified(self):
        user = _make_user("login2@example.com", phone="+254712345678")
        self.assertFalse(user.phone_verified)
        claim = _pending_login_claim(user)

        PhoneOTPBackend().authenticate(None, claim_id=str(claim.pk), code="483920")

        user.refresh_from_db()
        self.assertTrue(user.phone_verified)

    def test_wrong_code_returns_none_and_still_counts_the_attempt(self):
        user = _make_user("login3@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)

        result = PhoneOTPBackend().authenticate(None, claim_id=str(claim.pk), code="000000")

        self.assertIsNone(result)
        claim.refresh_from_db()
        self.assertEqual(claim.attempts, 1)
        self.assertEqual(claim.status, ProfileClaimVerification.Status.PENDING)

    def test_expired_claim_fails(self):
        user = _make_user("login4@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)
        claim.expires_at = timezone.now() - timedelta(minutes=1)
        claim.save(update_fields=["expires_at"])

        result = PhoneOTPBackend().authenticate(None, claim_id=str(claim.pk), code="483920")
        self.assertIsNone(result)

    def test_locked_out_claim_fails(self):
        user = _make_user("login5@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)
        claim.attempts = ProfileClaimVerification.MAX_ATTEMPTS
        claim.save(update_fields=["attempts"])

        result = PhoneOTPBackend().authenticate(None, claim_id=str(claim.pk), code="483920")
        self.assertIsNone(result)

    def test_a_claim_purpose_login_is_required_not_a_claim_purpose_row(self):
        """A CLAIM-purpose row (the "find my profile" flow) must never be
        usable to log straight in -- the two flows share a table, not a
        security boundary."""
        user = _make_user("login6@example.com", phone="+254712345678")
        claim = ProfileClaimVerification.objects.create(
            user=user, channel=ProfileClaimVerification.Channel.PHONE,
            purpose=ProfileClaimVerification.Purpose.CLAIM,
        )
        claim.set_code("483920")
        claim.save(update_fields=["code_hash"])

        result = PhoneOTPBackend().authenticate(None, claim_id=str(claim.pk), code="483920")
        self.assertIsNone(result)

    def test_a_consumed_claim_cannot_be_reused(self):
        user = _make_user("login7@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)
        PhoneOTPBackend().authenticate(None, claim_id=str(claim.pk), code="483920")

        result = PhoneOTPBackend().authenticate(None, claim_id=str(claim.pk), code="483920")
        self.assertIsNone(result)

    def test_missing_claim_id_or_code_returns_none(self):
        backend = PhoneOTPBackend()
        self.assertIsNone(backend.authenticate(None, claim_id=None, code="483920"))
        self.assertIsNone(backend.authenticate(None, claim_id="not-a-real-id", code=None))


class PhoneLoginRequestViewTests(TestCase):
    """views.py's PhoneLoginRequestView -- request step. Never discloses
    match/no-match (stricter than the claim search's masked preview: this
    flow logs someone straight in)."""

    def test_matching_phone_creates_a_login_purpose_claim_with_a_code(self):
        """The actual send (transaction.on_commit -> async_task) never
        fires inside TestCase's wrapped-and-rolled-back transaction, same
        as ProfileClaimSendCodeChannelTests in tests.py -- proved instead
        by SendProfileClaimOtpPhoneReusedForLoginTests below, which calls
        the task directly."""
        user = _make_user("request1@example.com", phone="+254712345678")

        self.client.post(
            reverse("home:phone_login_request"), {"phone": "0712345678"}, HTTP_HOST=PUBLIC_HOST,
        )

        claim = ProfileClaimVerification.objects.get(user=user)
        self.assertEqual(claim.purpose, ProfileClaimVerification.Purpose.LOGIN)
        self.assertEqual(claim.channel, ProfileClaimVerification.Channel.PHONE)
        self.assertTrue(claim.code_hash)

    def test_non_matching_phone_still_redirects_to_verify_with_no_send(self):
        """No user enumeration: an unmatched number gets the exact same
        redirect as a matched one, just no dispatch underneath."""
        with mock.patch("apps.home.sms.send_sms") as mock_send:
            response = self.client.post(
                reverse("home:phone_login_request"), {"phone": "0700000000"}, HTTP_HOST=PUBLIC_HOST,
            )

        self.assertRedirects(
            response, reverse("home:phone_login_verify"), fetch_redirect_response=False,
        )
        mock_send.assert_not_called()
        claim = ProfileClaimVerification.objects.get()
        self.assertIsNone(claim.user_id)

    def test_invalid_phone_redirects_back_to_login_with_no_claim_created(self):
        response = self.client.post(
            reverse("home:phone_login_request"), {"phone": "not-a-number"}, HTTP_HOST=PUBLIC_HOST,
        )
        self.assertRedirects(response, reverse("account_login"), fetch_redirect_response=False)
        self.assertEqual(ProfileClaimVerification.objects.count(), 0)

    def test_ip_throttle_blocks_after_the_limit(self):
        from apps.home.views import PhoneLoginRequestView

        user = _make_user("throttled@example.com", phone="+254712345678")
        for _ in range(PhoneLoginRequestView.IP_THROTTLE_MAX_REQUESTS):
            ProfileClaimVerification.objects.create(
                user=user, ip_address="127.0.0.1",
                purpose=ProfileClaimVerification.Purpose.LOGIN,
            )

        with mock.patch("apps.home.sms.send_sms") as mock_send:
            self.client.post(
                reverse("home:phone_login_request"), {"phone": "0712345678"}, HTTP_HOST=PUBLIC_HOST,
                REMOTE_ADDR="127.0.0.1",
            )
        mock_send.assert_not_called()


class PhoneLoginVerifyViewTests(TestCase):
    """views.py's PhoneLoginVerifyView -- verify step. A correct code logs
    the visitor in directly, no Google redirect anywhere in this path."""

    def _pending_session(self, claim, next_url=""):
        session = self.client.session
        session["phone_login_claim_id"] = str(claim.pk)
        session["phone_login_next"] = next_url
        session.save()

    def test_get_without_a_pending_claim_redirects_to_login(self):
        response = self.client.get(reverse("home:phone_login_verify"), HTTP_HOST=PUBLIC_HOST)
        self.assertRedirects(response, reverse("account_login"), fetch_redirect_response=False)

    def test_correct_code_logs_the_user_in(self):
        user = _make_user("verify1@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)
        self._pending_session(claim)

        self.client.post(
            reverse("home:phone_login_verify"), {"code": "483920"}, HTTP_HOST=PUBLIC_HOST,
        )

        response = self.client.get(reverse("home:uon_alumni_home"), HTTP_HOST=PUBLIC_HOST)
        self.assertEqual(response.wsgi_request.user, user)

    def test_correct_code_clears_the_session_claim_id(self):
        user = _make_user("verify2@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)
        self._pending_session(claim)

        self.client.post(reverse("home:phone_login_verify"), {"code": "483920"}, HTTP_HOST=PUBLIC_HOST)

        self.assertNotIn("phone_login_claim_id", self.client.session)

    def test_wrong_code_does_not_log_in(self):
        user = _make_user("verify3@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)
        self._pending_session(claim)

        self.client.post(reverse("home:phone_login_verify"), {"code": "000000"}, HTTP_HOST=PUBLIC_HOST)

        response = self.client.get(reverse("home:uon_alumni_home"), HTTP_HOST=PUBLIC_HOST)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_safe_next_url_is_honored_on_success(self):
        user = _make_user("verify4@example.com", phone="+254712345678")
        # An alumni_profile so the adapter's own onboarding gate doesn't
        # override next -- this test is about next-handling, not that gate.
        from apps.home.models import AlumniProfile
        AlumniProfile.objects.create(user=user)
        claim = _pending_login_claim(user)
        self._pending_session(claim, next_url="/uon-alumni-donate/")

        response = self.client.post(
            reverse("home:phone_login_verify"), {"code": "483920"}, HTTP_HOST=PUBLIC_HOST,
        )
        self.assertIn("uon-alumni-donate", response.url)


class SendProfileClaimOtpPhoneReusedForLoginTests(TestCase):
    """The existing tasks.send_profile_claim_otp_phone already sends a
    purpose-neutral "your verification code is..." message -- confirms it
    needs no changes to serve the LOGIN purpose too."""

    def test_sends_to_the_number_on_file(self):
        user = _make_user("taskreuse@example.com", phone="+254712345678")
        claim = _pending_login_claim(user)

        with mock.patch("apps.home.sms.send_sms") as mock_send:
            send_profile_claim_otp_phone(str(claim.pk), "483920")

        mock_send.assert_called_once()
        sent_phone, sent_message = mock_send.call_args[0]
        self.assertEqual(sent_phone, "+254712345678")
        self.assertIn("483920", sent_message)
