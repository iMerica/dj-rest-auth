import logging
import unicodedata

import pyotp
from django.core.signing import BadSignature, Signer
from django.db import router, transaction
from django.utils import timezone

from dj_rest_auth.app_settings import api_settings

from .audit import log_mfa_event
from .models import Authenticator

_signer = Signer(salt='dj-rest-auth-mfa-totp-secret')


def generate_totp_secret():
    return pyotp.random_base32()


def build_totp_uri(user, secret):
    issuer = api_settings.MFA_TOTP_ISSUER or None
    digits = api_settings.MFA_TOTP_DIGITS
    period = api_settings.MFA_TOTP_PERIOD
    totp = pyotp.TOTP(secret, digits=digits, interval=period)
    name = getattr(user, 'email', None) or str(user)
    return totp.provisioning_uri(name=name, issuer_name=issuer)


def _get_code_time(secret, code):
    """
    Return the Unix time at which the period of a currently valid code starts.

    Returns None if the code is not valid now. This is a time and not a period
    number, so stored values stay comparable if MFA_TOTP_PERIOD changes.
    """
    digits = api_settings.MFA_TOTP_DIGITS
    period = api_settings.MFA_TOTP_PERIOD
    totp = pyotp.TOTP(secret, digits=digits, interval=period)
    current = totp.timecode(timezone.now())
    # Newest first, so a code that is valid for two periods uses up both.
    for step in (current + 1, current, current - 1):
        if pyotp.utils.strings_equal(str(code), totp.generate_otp(step)):
            return step * period
    return None


def validate_totp_code(secret, code):
    return _get_code_time(secret, code) is not None


class TOTP:
    @staticmethod
    def activate(user, secret, code=None):
        """Enable TOTP. Pass the code that confirmed the secret to mark it as used."""
        data = {'secret': _signer.sign(secret)}
        code_time = _get_code_time(secret, code) if code else None
        if code_time is not None:
            data['last_code_time'] = code_time
        authenticator, _ = Authenticator.objects.update_or_create(
            user=user,
            type=Authenticator.Type.TOTP,
            defaults={'data': data},
        )
        return authenticator

    @staticmethod
    def deactivate(user):
        Authenticator.objects.filter(
            user=user, type=Authenticator.Type.TOTP,
        ).delete()

    @staticmethod
    def get_secret(user):
        try:
            auth = Authenticator.objects.get(
                user=user, type=Authenticator.Type.TOTP,
            )
        except Authenticator.DoesNotExist:
            return None
        return TOTP._read_secret(auth)

    @staticmethod
    def _read_secret(auth):
        signed = auth.data.get('secret')
        return _signer.unsign(signed) if signed else None

    @staticmethod
    def validate_code(user, code):
        """Check a code and mark it as used. Each code is accepted only once."""
        normalized = unicodedata.normalize('NFKC', str(code)).strip()
        # Lock the row, so that simultaneous requests cannot both use the same code.
        with transaction.atomic(using=router.db_for_write(Authenticator)):
            try:
                auth = Authenticator.objects.select_for_update().get(
                    user=user, type=Authenticator.Type.TOTP,
                )
            except Authenticator.DoesNotExist:
                return False

            try:
                secret = TOTP._read_secret(auth)
            except BadSignature:
                # For example, SECRET_KEY changed and the old key is not in SECRET_KEY_FALLBACKS.
                log_mfa_event('totp_secret_unreadable', user=user, level=logging.ERROR)
                return False
            if not secret:
                return False
            code_time = _get_code_time(secret, normalized)
            if code_time is None:
                return False

            # Reject this code and any older one that is still inside the accepted window.
            last_code_time = auth.data.get('last_code_time')
            if last_code_time is not None and code_time <= last_code_time:
                return False
            # Rows written by 7.3.1 and earlier only have last_code.
            if auth.data.get('last_code') == normalized:
                return False

            auth.data['last_code'] = normalized
            auth.data['last_code_time'] = code_time
            auth.last_used_at = timezone.now()
            auth.save(update_fields=['data', 'last_used_at'])
            return True
