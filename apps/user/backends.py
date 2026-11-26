"""
Phone-as-login auth backend (todo.md 0.4): "Custom auth backend resolving
a submitted phone (via try_normalize_phone) -> User. Email stays usable
too." Doesn't touch a password at all -- OTP possession IS the
credential, same as allauth's social login bypasses one. Resolves a
verified apps.home.models.ProfileClaimVerification(purpose=LOGIN) row
back to the User it was issued for; apps.home.views.PhoneLoginRequestView/
PhoneLoginVerifyView own the two-step UI around it.
"""

from django.utils import timezone

from apps.home.models import ProfileClaimVerification
from apps.user.models import User


class PhoneOTPBackend:
    """authenticate(request, claim_id=..., code=...) -- claim_id (not a
    phone number) because by verify-time the request view already knows
    exactly which pending claim it's checking (stashed server-side in the
    session at request-time, same as ProfileClaimVerifyView), so there's
    no need to re-resolve a phone number here."""

    def authenticate(self, request, claim_id=None, code=None, **kwargs):
        if not claim_id or not code:
            return None

        claim = ProfileClaimVerification.objects.select_related("user").filter(
            pk=claim_id, purpose=ProfileClaimVerification.Purpose.LOGIN,
        ).first()
        if claim is None or claim.user_id is None:
            return None
        if claim.status != ProfileClaimVerification.Status.PENDING:
            return None  # a code is single-use
        if claim.is_expired or claim.is_locked_out:
            return None

        claim.attempts += 1
        claim.save(update_fields=["attempts"])
        if not claim.check_code(code):
            return None

        claim.status = ProfileClaimVerification.Status.CONSUMED
        claim.verified_at = timezone.now()
        claim.save(update_fields=["status", "verified_at"])

        user = claim.user
        if not user.phone_verified:
            user.phone_verified = True
            user.save(update_fields=["phone_verified"])
        return user

    def get_user(self, user_id):
        return User.objects.filter(pk=user_id).first()
