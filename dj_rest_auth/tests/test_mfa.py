import datetime
import importlib
import logging
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.signing import BadSignature, Signer
from django.db import transaction
from django.db.models import QuerySet
from django.test import (SimpleTestCase, TestCase, modify_settings,
                         override_settings)
from django.urls import clear_url_caches, resolve
from rest_framework import serializers
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework_simplejwt.tokens import AccessToken

from dj_rest_auth.mfa.models import Authenticator
from dj_rest_auth.mfa.recovery_codes import RecoveryCodes
from dj_rest_auth.mfa.serializers import (RecoveryCodesRequestSerializer,
                                          TOTPActivateConfirmSerializer)
from dj_rest_auth.mfa.totp import (TOTP, generate_totp_secret,
                                   validate_totp_code)
from dj_rest_auth.mfa.utils import (create_ephemeral_token,
                                    create_totp_activation_token,
                                    is_mfa_enabled, verify_ephemeral_token,
                                    verify_totp_activation_token)
from dj_rest_auth.mfa.views import MFALoginView
from dj_rest_auth.views import LoginView

from .mixins import APIClient, TestsMixin
from .utils import override_api_settings

try:
    from django.urls import reverse
except ImportError:
    from django.core.urlresolvers import reverse

User = get_user_model()


class TOTPClock:
    """Replaces the clock used for TOTP codes, so each test controls which are current."""

    def __init__(self, test_case, timestamp=1800000000):
        self.timestamp = timestamp
        clock = self

        class ClockDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(clock.timestamp, tz)

        def now():
            tz = datetime.timezone.utc if settings.USE_TZ else None
            return datetime.datetime.fromtimestamp(clock.timestamp, tz)

        for target, replacement in (
            ('pyotp.totp.datetime', SimpleNamespace(datetime=ClockDatetime)),
            ('dj_rest_auth.mfa.totp.timezone', SimpleNamespace(now=now)),
        ):
            patcher = patch(target, replacement)
            patcher.start()
            test_case.addCleanup(patcher.stop)

    def next_code(self, secret):
        """Move to the next TOTP period and return its code."""
        totp = pyotp.TOTP(secret)
        previous = totp.now()
        self.timestamp += totp.interval
        while totp.now() == previous:
            self.timestamp += totp.interval
        return totp.now()

    def invalid_code(self, secret):
        """Return a well-formed code that is outside the accepted window."""
        return next(
            code for code in (f'{n:06d}' for n in range(10))
            if not validate_totp_code(secret, code)
        )


class SecretOnlyConfirmSerializer(TOTPActivateConfirmSerializer):
    """A project's activation serializer that returns only the secret."""

    def validate(self, attrs):
        return {'secret': super().validate(attrs)['secret']}


class CodesOnlySerializer(serializers.Serializer):
    """A project's MFA_RECOVERY_CODES_SERIALIZER override with no `code` field."""
    codes = serializers.ListField(child=serializers.CharField(), read_only=True)


@override_settings(ROOT_URLCONF='dj_rest_auth.tests.mfa_urls')
@modify_settings(INSTALLED_APPS={'append': 'dj_rest_auth.mfa'})
class MFAUnitTests(TestCase):
    """Unit tests for MFA utilities, TOTP, and recovery codes."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='testuser', password='testpass123', email='test@example.com',
        )

    def test_generate_totp_secret(self):
        secret = generate_totp_secret()
        self.assertGreater(len(secret), 0)

    def test_validate_totp_code(self):
        secret = generate_totp_secret()
        totp = pyotp.TOTP(secret)
        code = totp.now()
        self.assertTrue(validate_totp_code(secret, code))
        self.assertFalse(validate_totp_code(secret, '000000'))

    def test_totp_activate_deactivate(self):
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        self.assertTrue(is_mfa_enabled(self.user))
        TOTP.deactivate(self.user)
        self.assertFalse(is_mfa_enabled(self.user))

    def test_totp_validate_code(self):
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        totp = pyotp.TOTP(secret)
        code = totp.now()
        self.assertTrue(TOTP.validate_code(self.user, code))
        self.assertFalse(TOTP.validate_code(self.user, '000000'))

    def test_totp_get_secret(self):
        self.assertIsNone(TOTP.get_secret(self.user))
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        self.assertEqual(TOTP.get_secret(self.user), secret)

    def test_recovery_codes_activate(self):
        codes = RecoveryCodes.activate(self.user)
        self.assertEqual(len(codes), 10)
        for code in codes:
            self.assertRegex(code, r'^[0-9a-f]{4}-[0-9a-f]{4}$')

    def test_recovery_codes_validate(self):
        codes = RecoveryCodes.activate(self.user)
        first_code = codes[0]
        self.assertTrue(RecoveryCodes.validate_code(self.user, first_code))
        # Same code should not work twice
        self.assertFalse(RecoveryCodes.validate_code(self.user, first_code))

    def test_recovery_codes_get_unused(self):
        codes = RecoveryCodes.activate(self.user)
        unused = RecoveryCodes.get_unused_codes(self.user)
        self.assertEqual(len(unused), 10)
        RecoveryCodes.validate_code(self.user, codes[0])
        unused = RecoveryCodes.get_unused_codes(self.user)
        self.assertEqual(len(unused), 9)

    def test_recovery_codes_deactivate(self):
        RecoveryCodes.activate(self.user)
        RecoveryCodes.deactivate(self.user)
        self.assertEqual(RecoveryCodes.get_unused_codes(self.user), [])

    def test_ephemeral_token(self):
        token = create_ephemeral_token(self.user)
        user = verify_ephemeral_token(token)
        self.assertEqual(user.pk, self.user.pk)

    def test_ephemeral_token_expired(self):
        from django.core.signing import SignatureExpired
        token = create_ephemeral_token(self.user)
        with self.assertRaises(SignatureExpired):
            verify_ephemeral_token(token, max_age=0)

    def test_totp_activation_token(self):
        secret = generate_totp_secret()
        token = create_totp_activation_token(self.user, secret)
        payload = verify_totp_activation_token(token)
        self.assertEqual(payload['uid'], self.user.pk)
        self.assertEqual(payload['secret'], secret)

    def test_totp_activate_signs_secret(self):
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        auth = Authenticator.objects.get(
            user=self.user, type=Authenticator.Type.TOTP,
        )
        self.assertNotEqual(auth.data['secret'], secret)
        self.assertIn(':', auth.data['secret'])

    def test_totp_validate_code_rejects_replay(self):
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        code = pyotp.TOTP(secret).now()
        self.assertTrue(TOTP.validate_code(self.user, code))
        self.assertFalse(TOTP.validate_code(self.user, code))

    def test_totp_rejects_older_code_after_newer_one(self):
        clock = TOTPClock(self)
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        older = clock.next_code(secret)
        self.assertTrue(TOTP.validate_code(self.user, older))
        self.assertTrue(TOTP.validate_code(self.user, clock.next_code(secret)))
        # The older code is still inside the accepted window.
        self.assertTrue(validate_totp_code(secret, older))
        self.assertFalse(TOTP.validate_code(self.user, older))

    def test_totp_rejects_replay_in_full_width_digits(self):
        clock = TOTPClock(self)
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        code = clock.next_code(secret)
        full_width = ''.join(chr(ord(digit) + 0xFEE0) for digit in code)
        self.assertTrue(TOTP.validate_code(self.user, code))
        self.assertFalse(TOTP.validate_code(self.user, full_width))
        # Full-width input still works the first time.
        code = clock.next_code(secret)
        full_width = ''.join(chr(ord(digit) + 0xFEE0) for digit in code)
        self.assertTrue(TOTP.validate_code(self.user, full_width))
        self.assertFalse(TOTP.validate_code(self.user, code))

    def test_totp_rejects_replay_recorded_before_upgrade(self):
        """Rows written by older versions only have `last_code`."""
        clock = TOTPClock(self)
        secret = generate_totp_secret()
        auth = TOTP.activate(self.user, secret)
        code = clock.next_code(secret)
        auth.data['last_code'] = code
        auth.save()
        self.assertFalse(TOTP.validate_code(self.user, code))
        self.assertTrue(TOTP.validate_code(self.user, clock.next_code(secret)))

    def test_totp_works_after_period_setting_changes(self):
        """A longer period must not make new codes look older than the last one."""
        clock = TOTPClock(self)
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        self.assertTrue(TOTP.validate_code(self.user, clock.next_code(secret)))
        clock.timestamp += 120
        with override_api_settings(MFA_TOTP_PERIOD=60):
            code = pyotp.TOTP(secret, interval=60).now()
            self.assertTrue(TOTP.validate_code(self.user, code))

    def test_totp_validate_code_locks_row(self):
        """
        The replay check must read the row under a lock.

        SQLite ignores row locks, so check that one is requested.
        """
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        with patch.object(
            QuerySet, 'select_for_update', autospec=True, side_effect=lambda queryset, **kwargs: queryset,
        ) as lock_mock:
            self.assertTrue(TOTP.validate_code(self.user, pyotp.TOTP(secret).now()))
        lock_mock.assert_called_once()

    def test_code_checks_lock_on_routed_database(self):
        """The transaction must be on the database that holds the locked row."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        codes = RecoveryCodes.activate(self.user)
        for validate, code in (
            (TOTP.validate_code, pyotp.TOTP(secret).now()),
            (RecoveryCodes.validate_code, codes[0]),
        ):
            with self.subTest(validate=validate), patch(
                'django.db.router.db_for_write', return_value='default',
            ), patch('django.db.transaction.atomic', wraps=transaction.atomic) as atomic_mock:
                self.assertTrue(validate(self.user, code))
                self.assertEqual(atomic_mock.call_args_list[0].kwargs, {'using': 'default'})

    def test_recovery_code_check_accepts_non_ascii_input(self):
        codes = RecoveryCodes.activate(self.user)
        self.assertFalse(RecoveryCodes.validate_code(self.user, '\uff11\uff12\uff13\uff14\uff15\uff16'))
        self.assertFalse(RecoveryCodes.validate_code(self.user, '\u00e9'))
        self.assertTrue(RecoveryCodes.validate_code(self.user, codes[0].upper()))

    def test_totp_unreadable_secret(self):
        """
        A secret signed with a lost SECRET_KEY is logged and matches no code.

        get_secret() still raises, so callers cannot mistake it for MFA being off.
        """
        secret = generate_totp_secret()
        with override_settings(SECRET_KEY='retired-key'):
            signed = Signer(salt='dj-rest-auth-mfa-totp-secret').sign(secret)
        auth = TOTP.activate(self.user, secret)
        auth.data['secret'] = signed
        auth.save()
        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            with self.assertRaises(BadSignature):
                TOTP.get_secret(self.user)
            self.assertFalse(TOTP.validate_code(self.user, pyotp.TOTP(secret).now()))
        level, _, event = log_mock.call_args.args
        self.assertEqual((level, event), (logging.ERROR, 'totp_secret_unreadable'))
        self.assertNotIn(secret, str(log_mock.call_args_list))
        self.assertTrue(is_mfa_enabled(self.user))

    def test_is_mfa_enabled(self):
        self.assertFalse(is_mfa_enabled(self.user))
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        self.assertTrue(is_mfa_enabled(self.user))


@override_settings(ROOT_URLCONF='dj_rest_auth.tests.mfa_urls')
@modify_settings(INSTALLED_APPS={'append': 'dj_rest_auth.mfa'})
class MFALoginFlowTests(TestsMixin, TestCase):
    """Integration tests for MFA login flow."""

    USERNAME = 'testuser'
    PASS = 'testpass123'
    EMAIL = 'test@example.com'

    def setUp(self):
        self.init_mfa()

    def init_mfa(self):
        self.clock = TOTPClock(self)
        from django.conf import settings
        settings.DEBUG = True
        self.client = APIClient()
        self.user = User.objects.create_user(
            username=self.USERNAME, password=self.PASS, email=self.EMAIL,
        )
        self.login_url = reverse('rest_login')
        self.mfa_verify_url = reverse('mfa_verify')
        self.mfa_status_url = reverse('mfa_status')
        self.totp_activate_url = reverse('mfa_totp_activate')
        self.totp_deactivate_url = reverse('mfa_totp_deactivate')
        self.recovery_codes_url = reverse('mfa_recovery_codes')
        self.recovery_codes_regenerate_url = reverse('mfa_recovery_codes_regenerate')

    def _login_get_token(self):
        """Login without MFA and get auth token."""
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        self.token = response.json.get('key')
        return response

    def _mfa_login_get_token(self, secret):
        """Login with MFA: get ephemeral token, verify with TOTP, return auth token."""
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']
        totp = pyotp.TOTP(secret)
        code = totp.now()
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': code},
            status_code=200,
        )
        self.token = response.json.get('key')
        return response

    def test_login_without_mfa(self):
        """Login without MFA should return normal token response."""
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        self.assertIn('key', response.json)
        self.assertNotIn('ephemeral_token', response.json)

    def test_login_with_mfa_returns_ephemeral_token(self):
        """Login with MFA enabled should return ephemeral_token."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        self.assertIn('ephemeral_token', response.json)
        self.assertTrue(response.json['mfa_required'])
        self.assertNotIn('key', response.json)

    def test_mfa_verify_with_totp(self):
        """Verify MFA with valid TOTP code should return auth token."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        RecoveryCodes.activate(self.user)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        totp = pyotp.TOTP(secret)
        code = totp.now()
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': code},
            status_code=200,
        )
        self.assertIn('key', response.json)

    @override_api_settings(USE_JWT=True)
    def test_mfa_verify_with_totp_jwt_response(self):
        """Verify MFA with TOTP should return JWT response when enabled."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        RecoveryCodes.activate(self.user)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        code = pyotp.TOTP(secret).now()
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': code},
            status_code=200,
        )
        self.assertIn('access', response.json)
        self.assertIn('refresh', response.json)
        self.assertNotIn('key', response.json)

    @override_api_settings(USE_JWT=True)
    @override_api_settings(SESSION_LOGIN=False)
    @override_settings(SIMPLE_JWT={'UPDATE_LAST_LOGIN': True})
    def test_mfa_verify_jwt_updates_last_login(self):
        """Only the completed MFA login should update last_login."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)

        self.post(
            self.mfa_verify_url,
            data={
                'ephemeral_token': response.json['ephemeral_token'],
                'code': pyotp.TOTP(secret).now(),
            },
            status_code=200,
        )
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.last_login)

    @override_api_settings(USE_JWT=True)
    @override_api_settings(JWT_AUTH_COOKIE='jwt-auth')
    @override_api_settings(JWT_AUTH_REFRESH_COOKIE='jwt-auth-refresh')
    def test_mfa_verify_with_totp_jwt_sets_cookies(self):
        """Verify MFA with TOTP should set configured JWT cookies."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        RecoveryCodes.activate(self.user)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        code = pyotp.TOTP(secret).now()
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': code},
            status_code=200,
        )
        self.assertIn('jwt-auth', response.cookies.keys())
        self.assertIn('jwt-auth-refresh', response.cookies.keys())

    def test_mfa_verify_with_recovery_code(self):
        """Verify MFA with a valid recovery code should return auth token."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        codes = RecoveryCodes.activate(self.user)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': codes[0]},
            status_code=200,
        )
        self.assertIn('key', response.json)

    def test_mfa_verify_with_recovery_code_logs_usage(self):
        """Using a recovery code should emit an MFA audit event."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        codes = RecoveryCodes.activate(self.user)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            self.post(
                self.mfa_verify_url,
                data={'ephemeral_token': ephemeral_token, 'code': codes[0]},
                status_code=200,
            )

        log_mock.assert_called()
        event_names = [call.args[2] for call in log_mock.call_args_list]
        self.assertIn('recovery_code_used', event_names)

    def test_mfa_verify_invalid_code(self):
        """Verify MFA with invalid code should fail."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            self.post(
                self.mfa_verify_url,
                data={'ephemeral_token': ephemeral_token, 'code': '000000'},
                status_code=400,
            )

        log_mock.assert_called()
        self.assertTrue(any(call.args[2] == 'verify_failed' for call in log_mock.call_args_list))

    def test_mfa_verify_invalid_token(self):
        """Verify MFA with invalid ephemeral token should fail."""
        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            self.post(
                self.mfa_verify_url,
                data={'ephemeral_token': 'invalid-token', 'code': '123456'},
                status_code=400,
            )

        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[2], 'verify_failed')

    def test_mfa_verify_inactive_user(self):
        """Verify MFA should fail if user is deactivated after first step."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        RecoveryCodes.activate(self.user)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        self.user.is_active = False
        self.user.save(update_fields=['is_active'])

        code = pyotp.TOTP(secret).now()
        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            response = self.post(
                self.mfa_verify_url,
                data={'ephemeral_token': ephemeral_token, 'code': code},
                status_code=400,
            )
        self.assertEqual(response.json['detail'][0], 'User account is disabled.')
        self.assertTrue(any(call.args[2] == 'verify_failed' for call in log_mock.call_args_list))

    def test_mfa_status_not_enabled(self):
        """MFA status should indicate not enabled."""
        self._login_get_token()
        response = self.get(self.mfa_status_url, status_code=200)
        self.assertFalse(response.json['mfa_enabled'])

    def test_mfa_status_enabled(self):
        """MFA status should indicate enabled after activation."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        # Must do full MFA login to get a token
        self._mfa_login_get_token(secret)
        response = self.get(self.mfa_status_url, status_code=200)
        self.assertTrue(response.json['mfa_enabled'])

    def test_mfa_status_last_used_at_updated_by_recovery_code(self):
        """MFA status should reflect recovery-code usage as last used."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        codes = RecoveryCodes.activate(self.user)

        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': codes[0]},
            status_code=200,
        )
        self.token = response.json.get('key') or response.json.get('access')

        response = self.get(self.mfa_status_url, status_code=200)
        self.assertTrue(response.json['mfa_enabled'])
        self.assertIsNotNone(response.json['last_used_at'])

    def test_totp_activate_get(self):
        """GET TOTP activate should return secret and totp_url."""
        self._login_get_token()
        response = self.get(self.totp_activate_url, status_code=200)
        self.assertIn('secret', response.json)
        self.assertIn('totp_url', response.json)
        self.assertIn('activation_token', response.json)

    def test_totp_activate_post(self):
        """POST TOTP activate should activate TOTP and return recovery codes."""
        self._login_get_token()
        response = self.get(self.totp_activate_url, status_code=200)
        secret = response.json['secret']
        activation_token = response.json['activation_token']

        totp = pyotp.TOTP(secret)
        code = totp.now()

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            response = self.post(
                self.totp_activate_url,
                data={'activation_token': activation_token, 'code': code},
                status_code=200,
            )
        self.assertIn('recovery_codes', response.json)
        self.assertEqual(len(response.json['recovery_codes']), 10)
        self.assertTrue(is_mfa_enabled(self.user))
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[2], 'activated')

    def test_activation_code_cannot_be_reused(self):
        """The code that confirms activation counts as used."""
        self._login_get_token()
        response = self.get(self.totp_activate_url, status_code=200)
        secret = response.json['secret']
        code = pyotp.TOTP(secret).now()
        response = self.post(
            self.totp_activate_url,
            data={'activation_token': response.json['activation_token'], 'code': code},
            status_code=200,
        )
        codes = response.json['recovery_codes']
        response = self.post(
            self.recovery_codes_regenerate_url, data={'code': code}, status_code=400,
        )
        self.assertEqual(response.json, {'code': ['Invalid code.']})
        self.assertEqual(RecoveryCodes.get_unused_codes(self.user), codes)
        self.post(
            self.recovery_codes_url, data={'code': self.clock.next_code(secret)}, status_code=200,
        )

    def test_activation_code_is_recorded_with_custom_serializer(self):
        """A serializer that returns only the secret must not leave the code reusable."""
        self._login_get_token()
        response = self.get(self.totp_activate_url, status_code=200)
        secret = response.json['secret']
        code = pyotp.TOTP(secret).now()
        with override_api_settings(
            MFA_TOTP_ACTIVATE_CONFIRM_SERIALIZER=f'{__name__}.SecretOnlyConfirmSerializer',
        ):
            self.post(
                self.totp_activate_url,
                data={'activation_token': response.json['activation_token'], 'code': code},
                status_code=200,
            )
        self.assertFalse(TOTP.validate_code(self.user, code))

    def test_full_width_replay_at_login_is_rejected(self):
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        RecoveryCodes.activate(self.user)
        self._mfa_login_get_token(secret)
        full_width = ''.join(chr(ord(digit) + 0xFEE0) for digit in pyotp.TOTP(secret).now())
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': create_ephemeral_token(self.user), 'code': full_width},
            status_code=400,
        )
        self.assertEqual(response.json, {'code': ['Invalid code.']})

    def test_recovery_code_login_with_unreadable_secret(self):
        """An unreadable TOTP secret must not stop a recovery code login."""
        TOTP.activate(self.user, generate_totp_secret())
        Authenticator.objects.filter(
            user=self.user, type=Authenticator.Type.TOTP,
        ).update(data={'secret': 'value:bad-signature'})
        codes = RecoveryCodes.activate(self.user)
        response = self.post(
            self.login_url, data={'username': self.USERNAME, 'password': self.PASS}, status_code=200,
        )
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': response.json['ephemeral_token'], 'code': codes[0]},
            status_code=200,
        )
        self.assertIn('key', response.json)

    def test_totp_activate_post_with_invalid_activation_token(self):
        """POST TOTP activate should reject invalid activation tokens."""
        self._login_get_token()

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            response = self.post(
                self.totp_activate_url,
                data={'activation_token': 'invalid-token', 'code': '123456'},
                status_code=400,
            )

        self.assertIn('activation_token', response.json)
        self.assertFalse(is_mfa_enabled(self.user))
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[2], 'activation_failed')

    def test_totp_activate_post_when_already_enabled(self):
        """POST TOTP activate should not overwrite an existing MFA secret."""
        initial_secret = generate_totp_secret()
        TOTP.activate(self.user, initial_secret)
        self._mfa_login_get_token(initial_secret)

        replacement_secret = generate_totp_secret()
        replacement_activation_token = create_totp_activation_token(
            self.user, replacement_secret,
        )
        replacement_code = pyotp.TOTP(replacement_secret).now()

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            response = self.post(
                self.totp_activate_url,
                data={
                    'activation_token': replacement_activation_token,
                    'code': replacement_code,
                },
                status_code=400,
            )

        self.assertEqual(
            response.json['detail'],
            'MFA is already enabled. Deactivate it before activating again.',
        )
        self.assertEqual(TOTP.get_secret(self.user), initial_secret)
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[2], 'activation_failed')

    def test_totp_deactivate(self):
        """Deactivating TOTP should remove MFA."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        codes = RecoveryCodes.activate(self.user)

        # Login with a recovery code so the TOTP code stays fresh for deactivation
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': codes[0]},
            status_code=200,
        )
        self.token = response.json.get('key')

        totp = pyotp.TOTP(secret)
        code = totp.now()
        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            self.post(
                self.totp_deactivate_url,
                data={'code': code},
                status_code=200,
            )
        self.assertFalse(is_mfa_enabled(self.user))
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[2], 'deactivated')

    def test_totp_deactivate_invalid_code(self):
        """Deactivating TOTP with invalid code should fail."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        self._mfa_login_get_token(secret)

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            self.post(
                self.totp_deactivate_url,
                data={'code': '000000'},
                status_code=400,
            )
        self.assertTrue(is_mfa_enabled(self.user))
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[2], 'deactivation_failed')

    def test_totp_deactivate_when_not_enabled(self):
        """Deactivating TOTP when disabled should return clear error."""
        self._login_get_token()

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            response = self.post(
                self.totp_deactivate_url,
                data={'code': '000000'},
                status_code=400,
            )

        self.assertEqual(response.json['detail'], 'MFA is not enabled.')
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[2], 'deactivation_failed')

    def test_recovery_codes_view(self):
        """Should list unused recovery codes."""
        self._login_get_token()
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        RecoveryCodes.activate(self.user)

        response = self.post(
            self.recovery_codes_url,
            data={'code': self.clock.next_code(secret)},
            status_code=200,
        )
        self.assertEqual(len(response.json['codes']), 10)

    def test_recovery_codes_regenerate(self):
        """Should regenerate new recovery codes."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        old_codes = RecoveryCodes.activate(self.user)
        self._mfa_login_get_token(secret)

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            response = self.post(
                self.recovery_codes_regenerate_url,
                data={'code': self.clock.next_code(secret)},
                status_code=200,
            )
        self.assertEqual(len(response.json['codes']), 10)
        self.assertNotEqual(response.json['codes'], old_codes)
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[2], 'recovery_codes_regenerated')

    def test_recovery_codes_regenerate_without_mfa(self):
        """Should fail to regenerate when MFA is not enabled."""
        self._login_get_token()
        self.post(self.recovery_codes_regenerate_url, status_code=400)

    def test_full_mfa_flow(self):
        """End-to-end: activate MFA, login with TOTP, login with recovery code,
        regenerate recovery codes, deactivate MFA, login normally."""
        # 1. Login normally
        self._login_get_token()

        # 2. Check MFA status - not enabled
        response = self.get(self.mfa_status_url, status_code=200)
        self.assertFalse(response.json['mfa_enabled'])

        # 3. Get TOTP activation secret
        response = self.get(self.totp_activate_url, status_code=200)
        secret = response.json['secret']
        activation_token = response.json['activation_token']
        self.assertIn('totp_url', response.json)
        self.assertIn('qr_code_data_uri', response.json)

        # 4. Activate TOTP with valid code
        totp = pyotp.TOTP(secret)
        code = totp.now()
        response = self.post(
            self.totp_activate_url,
            data={'activation_token': activation_token, 'code': code},
            status_code=200,
        )
        recovery_codes = response.json['recovery_codes']
        self.assertEqual(len(recovery_codes), 10)

        # 5. Check MFA status - enabled
        response = self.get(self.mfa_status_url, status_code=200)
        self.assertTrue(response.json['mfa_enabled'])
        self.assertIsNotNone(response.json['created_at'])

        # 6. View recovery codes
        response = self.post(
            self.recovery_codes_url,
            data={'code': self.clock.next_code(secret)},
            status_code=200,
        )
        self.assertEqual(len(response.json['codes']), 10)

        # 7. Clear token, login again - should get ephemeral token
        del self.token
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        self.assertTrue(response.json['mfa_required'])
        self.assertNotIn('key', response.json)
        ephemeral_token = response.json['ephemeral_token']

        # 8. Verify with a recovery code (reserve TOTP code for deactivation later)
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': recovery_codes[9]},
            status_code=200,
        )
        self.assertIn('key', response.json)
        self.token = response.json['key']

        # 9. Check MFA status - last_used_at should now be set
        response = self.get(self.mfa_status_url, status_code=200)
        self.assertTrue(response.json['mfa_enabled'])
        self.assertIsNotNone(response.json['last_used_at'])

        # 10. Clear token, login again - this time use a recovery code
        del self.token
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': recovery_codes[0]},
            status_code=200,
        )
        self.assertIn('key', response.json)
        self.token = response.json['key']

        # 11. Verify the used recovery codes are consumed
        response = self.post(
            self.recovery_codes_url,
            data={'code': self.clock.next_code(secret)},
            status_code=200,
        )
        self.assertEqual(len(response.json['codes']), 8)
        self.assertNotIn(recovery_codes[0], response.json['codes'])
        self.assertNotIn(recovery_codes[9], response.json['codes'])

        # 12. Regenerate recovery codes
        response = self.post(
            self.recovery_codes_regenerate_url,
            data={'code': self.clock.next_code(secret)},
            status_code=200,
        )
        new_codes = response.json['codes']
        self.assertEqual(len(new_codes), 10)
        self.assertNotEqual(new_codes, recovery_codes)

        # 13. Verify old recovery codes no longer work
        del self.token
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': recovery_codes[1]},
            status_code=400,
        )

        # 14. New recovery codes work
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': new_codes[0]},
            status_code=200,
        )
        self.token = response.json['key']

        # 15. Invalid TOTP code is rejected
        del self.token
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        ephemeral_token = response.json['ephemeral_token']

        self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': '000000'},
            status_code=400,
        )

        # 16. Login with recovery code to get token for deactivation
        response = self.post(
            self.mfa_verify_url,
            data={'ephemeral_token': ephemeral_token, 'code': new_codes[1]},
            status_code=200,
        )
        self.token = response.json['key']

        # 17. Deactivate TOTP (requires a fresh code, the last one was used to regenerate)
        code = self.clock.next_code(secret)
        self.post(
            self.totp_deactivate_url,
            data={'code': code},
            status_code=200,
        )

        # 18. Check MFA status - disabled
        response = self.get(self.mfa_status_url, status_code=200)
        self.assertFalse(response.json['mfa_enabled'])

        # 19. Login normally again - no MFA challenge
        del self.token
        payload = {'username': self.USERNAME, 'password': self.PASS}
        response = self.post(self.login_url, data=payload, status_code=200)
        self.assertIn('key', response.json)
        self.assertNotIn('ephemeral_token', response.json)


class RecoveryCodesConfirmationTestsMixin(TestsMixin):
    """
    Both recovery code endpoints need a current TOTP code, not just a login.

    The session and token are created before MFA is enabled, as they would be
    for an attacker holding an older stolen session.
    """

    USERNAME = 'testuser'
    PASS = 'testpass123'
    URL_NAME = None
    SUCCESS_EVENT = None
    FAILURE_EVENT = None

    def setUp(self):
        self.clock = TOTPClock(self)
        self.client = APIClient()
        self.user = User.objects.create_user(
            username=self.USERNAME, password=self.PASS, email='test@example.com',
        )
        self.url = reverse(self.URL_NAME)
        response = self.post(
            reverse('rest_login'),
            data={'username': self.USERNAME, 'password': self.PASS},
            status_code=200,
        )
        self.assertIn('key', response.json)
        self.assertIn(settings.SESSION_COOKIE_NAME, self.client.cookies)
        self.secret = generate_totp_secret()
        TOTP.activate(self.user, self.secret)
        self.codes = RecoveryCodes.activate(self.user)

    def _stored_data(self):
        return Authenticator.objects.get(
            user=self.user, type=Authenticator.Type.RECOVERY_CODES,
        ).data

    def _submit(self, data, **kwargs):
        """POST to the endpoint and return the response with its audit log calls."""
        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            response = self.post(self.url, data=data, **kwargs)
        return response, log_mock.call_args_list

    def _assert_no_codes(self, value, codes):
        for code in codes:
            self.assertNotIn(code, str(value))

    def _assert_rejected(self, data, error, **kwargs):
        before = self._stored_data()
        response, log_calls = self._submit(data, **kwargs)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json, {'code': [error]})
        self._assert_no_codes(response.content.decode(), self.codes)
        self.assertEqual(self._stored_data(), before)

        self.assertEqual(len(log_calls), 1)
        level, _, event = log_calls[0].args
        self.assertEqual(level, logging.WARNING)
        self.assertEqual(event, self.FAILURE_EVENT)
        payload = log_calls[0].kwargs['extra']['mfa_event']
        self.assertEqual(payload['user_id'], self.user.pk)
        self.assertEqual(payload['reason'], 'invalid_totp_code')
        self.assertNotIn('code', payload)
        self._assert_no_codes(log_calls, self.codes)
        if data.get('code'):
            self._assert_no_codes(log_calls, [data['code']])

    def test_missing_code(self):
        self._assert_rejected({}, 'This field is required.')

    def test_blank_code(self):
        for code in ('', '   '):
            with self.subTest(code=code):
                self._assert_rejected({'code': code}, 'This field may not be blank.')

    def test_null_code(self):
        self._assert_rejected({'code': None}, 'This field may not be null.')

    def test_invalid_code(self):
        for code in ('invalid-code', self.clock.invalid_code(self.secret)):
            with self.subTest(code=code):
                self._assert_rejected({'code': code}, 'Invalid code.')

    def test_recovery_code_is_rejected_and_not_consumed(self):
        self._assert_rejected({'code': self.codes[0]}, 'Invalid code.')
        self.assertTrue(RecoveryCodes.validate_code(self.user, self.codes[0]))

    def test_replayed_code(self):
        code = self.clock.next_code(self.secret)
        self.assertTrue(TOTP.validate_code(self.user, code))
        self._assert_rejected({'code': code}, 'Invalid code.')

    def test_unreadable_totp_secret(self):
        """Return a 400, not a server error, when the TOTP secret cannot be read."""
        Authenticator.objects.filter(
            user=self.user, type=Authenticator.Type.TOTP,
        ).update(data={'secret': 'value:bad-signature'})
        before = self._stored_data()
        response, log_calls = self._submit({'code': '123456'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json, {'code': ['Invalid code.']})
        self.assertEqual(self._stored_data(), before)
        self.assertEqual(
            [call.args[2] for call in log_calls],
            ['totp_secret_unreadable', self.FAILURE_EVENT],
        )

    def test_code_cannot_be_reused_after_success(self):
        code = self.clock.next_code(self.secret)
        response, _ = self._submit({'code': code}, status_code=200)
        self.codes = response.json['codes']
        self._assert_rejected({'code': code}, 'Invalid code.')

    def test_session_from_before_mfa_without_code(self):
        # setUp keeps only the session cookie, so no token header is sent.
        self.assertFalse(hasattr(self, 'token'))
        self._assert_rejected({}, 'This field is required.')

    def test_token_from_before_mfa_without_code(self):
        self.client = APIClient()
        self._assert_rejected(
            {}, 'This field is required.',
            HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.user)}',
        )

    def test_mfa_not_enabled(self):
        # Recovery codes are left in place to show they are not returned.
        TOTP.deactivate(self.user)
        before = self._stored_data()
        for data in ({}, {'code': 'invalid-code'}):
            with self.subTest(data=data):
                response, log_calls = self._submit(data)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json, {'detail': 'MFA is not enabled.'})
                self.assertEqual(self._stored_data(), before)
                self.assertEqual(len(log_calls), 1)
                self.assertEqual(log_calls[0].args[0], logging.WARNING)
                self.assertEqual(log_calls[0].args[2], self.FAILURE_EVENT)
                self.assertEqual(
                    log_calls[0].kwargs['extra']['mfa_event']['reason'], 'not_enabled',
                )

    def test_unauthenticated(self):
        self.client = APIClient()
        before = self._stored_data()
        totp_before = Authenticator.objects.get(
            user=self.user, type=Authenticator.Type.TOTP,
        ).data
        for data in ({}, {'code': self.clock.next_code(self.secret)}):
            with self.subTest(data=data):
                response, _ = self._submit(data)
                self.assertIn(response.status_code, (401, 403))
                self._assert_no_codes(response.content.decode(), self.codes)
                self.assertEqual(self._stored_data(), before)
        # The code was never checked, so it is still usable.
        self.assertEqual(
            Authenticator.objects.get(user=self.user, type=Authenticator.Type.TOTP).data,
            totp_before,
        )

    def test_get_not_allowed(self):
        self.get(self.url, status_code=405)

    def _assert_success(self, response):
        """Check the codes in a successful response against what is now stored."""
        self.assertEqual(response.json, {'codes': RecoveryCodes.get_unused_codes(self.user)})
        self.assertEqual(len(response.json['codes']), 10)

    def test_valid_code(self):
        code = self.clock.next_code(self.secret)
        response, log_calls = self._submit({'code': code}, status_code=200)
        self._assert_success(response)

        self.assertEqual(len(log_calls), 1)
        level, _, event = log_calls[0].args
        self.assertEqual(level, logging.INFO)
        self.assertEqual(event, self.SUCCESS_EVENT)
        self.assertEqual(
            log_calls[0].kwargs['extra']['mfa_event']['recovery_codes_count'], 10,
        )
        self._assert_no_codes(log_calls, self.codes + response.json['codes'] + [code])

    def test_output_serializer_override_keeps_check(self):
        with override_api_settings(MFA_RECOVERY_CODES_SERIALIZER=f'{__name__}.CodesOnlySerializer'):
            self._assert_rejected({}, 'This field is required.')
            self._assert_rejected({'code': 'invalid-code'}, 'Invalid code.')
            response, _ = self._submit(
                {'code': self.clock.next_code(self.secret)}, status_code=200,
            )
        self._assert_success(response)

    def test_view_subclass_returning_output_serializer_keeps_check(self):
        """A subclass that still selects its output serializer must not skip the check."""
        class CustomView(resolve(self.url).func.view_class):
            def get_serializer_class(self):
                return CodesOnlySerializer

        request = APIRequestFactory().post(self.url, {}, format='json')
        force_authenticate(request, user=self.user)
        before = self._stored_data()
        response = CustomView.as_view()(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn('code', response.data)
        self.assertEqual(self._stored_data(), before)

    def test_view_subclass_with_stricter_request_serializer(self):
        """Extra checks in a subclass's own request serializer must run."""
        class StrictSerializer(RecoveryCodesRequestSerializer):
            password = serializers.CharField()

        class CustomView(resolve(self.url).func.view_class):
            def get_serializer_class(self):
                return StrictSerializer

        before = self._stored_data()
        request = APIRequestFactory().post(
            self.url, {'code': self.clock.next_code(self.secret)}, format='json',
        )
        force_authenticate(request, user=self.user)
        response = CustomView.as_view()(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.data), {'password'})
        self.assertEqual(self._stored_data(), before)

    def test_request_serializer_describes_input(self):
        response = self.client.options(self.url)
        self.assertEqual(set(response.json()['actions']['POST']), {'code'})

    def test_browsable_api(self):
        response = self.client.get(self.url, HTTP_ACCEPT='text/html')
        self.assertContains(response, 'name="code"', status_code=405)
        before = self._stored_data()
        response = self.client.post(self.url, {}, HTTP_ACCEPT='text/html')
        self.assertContains(response, 'This field is required.', status_code=400)
        self._assert_no_codes(response.content.decode(), self.codes)
        self.assertEqual(self._stored_data(), before)
        response = self.client.post(
            self.url, {'code': self.clock.next_code(self.secret)}, HTTP_ACCEPT='text/html',
        )
        self.assertContains(response, RecoveryCodes.get_unused_codes(self.user)[0])

    def test_code_is_marked_sensitive(self):
        """Error reports must not include the submitted code."""
        request = APIRequestFactory().post(self.url, {'code': '123456'})
        resolve(self.url).func(request)
        self.assertEqual(request.sensitive_post_parameters, ('code',))


@override_settings(ROOT_URLCONF='dj_rest_auth.tests.mfa_urls')
@modify_settings(INSTALLED_APPS={'append': 'dj_rest_auth.mfa'})
class RecoveryCodesViewConfirmationTests(RecoveryCodesConfirmationTestsMixin, TestCase):
    URL_NAME = 'mfa_recovery_codes'
    SUCCESS_EVENT = 'recovery_codes_viewed'
    FAILURE_EVENT = 'recovery_codes_view_failed'

    def _assert_success(self, response):
        super()._assert_success(response)
        self.assertEqual(response.json['codes'], self.codes)


@override_settings(ROOT_URLCONF='dj_rest_auth.tests.mfa_urls')
@modify_settings(INSTALLED_APPS={'append': 'dj_rest_auth.mfa'})
class RecoveryCodesRegenerateConfirmationTests(RecoveryCodesConfirmationTestsMixin, TestCase):
    URL_NAME = 'mfa_recovery_codes_regenerate'
    SUCCESS_EVENT = 'recovery_codes_regenerated'
    FAILURE_EVENT = 'recovery_codes_regeneration_failed'

    def _assert_success(self, response):
        super()._assert_success(response)
        self.assertFalse(set(response.json['codes']) & set(self.codes))


def import_fresh_urls(test_case, *module_names):
    """
    Import new copies of URL modules under the currently active settings.

    dj_rest_auth.urls picks the login view when it is imported. The original
    module objects are put back on cleanup, so other tests are unaffected.
    """
    def restore(name, module, parent, attr, parent_value):
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module
        if parent_value is None:
            parent.__dict__.pop(attr, None)
        else:
            setattr(parent, attr, parent_value)

    test_case.addCleanup(clear_url_caches)
    for name in module_names:
        parent_name, attr = name.rsplit('.', 1)
        parent = importlib.import_module(parent_name)
        test_case.addCleanup(
            restore, name, sys.modules.pop(name, None), parent, attr, getattr(parent, attr, None),
        )
    clear_url_caches()
    return [importlib.import_module(name) for name in module_names]


def get_login_view_class(urls_module):
    pattern = next(p for p in urls_module.urlpatterns if p.name == 'rest_login')
    return pattern.callback.view_class


@override_settings(ROOT_URLCONF='dj_rest_auth.tests.mfa_include_urls')
@modify_settings(INSTALLED_APPS={'append': 'dj_rest_auth.mfa'})
class MFALoginIncludedUrlsTests(TestsMixin, TestCase):
    """MFA login through include('dj_rest_auth.urls'), as set up in the docs."""

    USERNAME = 'testuser'
    PASS = 'testpass123'
    LOGIN_URLS = ('/dj-rest-auth/login/', '/dj-rest-auth/login')
    JWT_SETTINGS = {
        'USE_JWT': True,
        'JWT_AUTH_HTTPONLY': False,
        'JWT_AUTH_COOKIE': 'jwt-auth',
        'JWT_AUTH_REFRESH_COOKIE': 'jwt-refresh',
    }
    SESSION_SETTINGS = {'TOKEN_MODEL': None, 'SESSION_LOGIN': True}

    def setUp(self):
        import_fresh_urls(self, 'dj_rest_auth.urls', 'dj_rest_auth.tests.mfa_include_urls')
        self.user = User.objects.create_user(username=self.USERNAME, password=self.PASS)

    def _login_at(self, url, status_code=200):
        self.client = APIClient()
        return self.post(
            url,
            data={'username': self.USERNAME, 'password': self.PASS},
            status_code=status_code,
        )

    def _assert_mfa_challenge(self):
        TOTP.activate(self.user, generate_totp_secret())
        for url in self.LOGIN_URLS:
            with self.subTest(url=url):
                response = self._login_at(url)
                self.assertEqual(set(response.json), {'mfa_required', 'ephemeral_token'})
                self.assertIs(response.json['mfa_required'], True)
                self.assertTrue(response.json['ephemeral_token'])
                self.assertEqual(dict(response.cookies), {})

    def test_mfa_user_is_challenged_token(self):
        self._assert_mfa_challenge()

    @override_api_settings(**JWT_SETTINGS)
    def test_mfa_user_is_challenged_jwt(self):
        self._assert_mfa_challenge()

    @override_api_settings(**SESSION_SETTINGS)
    def test_mfa_user_is_challenged_session(self):
        self._assert_mfa_challenge()

    def test_user_without_mfa_logs_in_token(self):
        for url in self.LOGIN_URLS:
            with self.subTest(url=url):
                response = self._login_at(url)
                self.assertTrue(response.json['key'])
                self.assertNotIn('mfa_required', response.json)
                self.assertIn(settings.SESSION_COOKIE_NAME, response.cookies)

    @override_api_settings(**JWT_SETTINGS)
    def test_user_without_mfa_logs_in_jwt(self):
        for url in self.LOGIN_URLS:
            with self.subTest(url=url):
                response = self._login_at(url)
                self.assertTrue(response.json['access'])
                self.assertTrue(response.json['refresh'])
                self.assertNotIn('mfa_required', response.json)
                self.assertIn('jwt-auth', response.cookies)
                self.assertIn('jwt-refresh', response.cookies)

    @override_api_settings(**SESSION_SETTINGS)
    def test_user_without_mfa_logs_in_session(self):
        for url in self.LOGIN_URLS:
            with self.subTest(url=url):
                response = self._login_at(url, status_code=204)
                self.assertIn(settings.SESSION_COOKIE_NAME, response.cookies)


class LoginViewSelectionTests(SimpleTestCase):
    """dj_rest_auth.urls picks the login view based on INSTALLED_APPS."""

    @modify_settings(INSTALLED_APPS={'append': 'dj_rest_auth.mfa'})
    def test_mfa_login_view_used_when_mfa_installed(self):
        urls, = import_fresh_urls(self, 'dj_rest_auth.urls')
        self.assertIs(get_login_view_class(urls), MFALoginView)

    def test_login_view_used_when_mfa_not_installed(self):
        # A None entry makes the import fail, as it would without pyotp.
        with patch.dict(sys.modules, {'pyotp': None, 'dj_rest_auth.mfa.views': None}):
            urls, = import_fresh_urls(self, 'dj_rest_auth.urls')
        self.assertIs(get_login_view_class(urls), LoginView)

    def test_fresh_import_does_not_leak(self):
        original = importlib.import_module('dj_rest_auth.urls')

        class Inner(SimpleTestCase):
            @modify_settings(INSTALLED_APPS={'append': 'dj_rest_auth.mfa'})
            def runTest(self):
                urls, = import_fresh_urls(self, 'dj_rest_auth.urls')
                self.assertIsNot(urls, original)

        result = Inner().run()
        self.assertTrue(result.wasSuccessful())
        self.assertIs(sys.modules['dj_rest_auth.urls'], original)
        self.assertIs(sys.modules['dj_rest_auth'].urls, original)
