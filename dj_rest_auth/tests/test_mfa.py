import importlib
import sys
from unittest.mock import patch

import pyotp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import (SimpleTestCase, TestCase, modify_settings,
                         override_settings)
from django.urls import clear_url_caches

from dj_rest_auth.mfa.recovery_codes import RecoveryCodes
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
        from dj_rest_auth.mfa.models import Authenticator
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

        response = self.post(self.recovery_codes_url, status_code=200)
        self.assertEqual(len(response.json['codes']), 10)

    def test_recovery_codes_regenerate(self):
        """Should regenerate new recovery codes."""
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        old_codes = RecoveryCodes.activate(self.user)
        self._mfa_login_get_token(secret)

        with patch('dj_rest_auth.mfa.audit.logger.log') as log_mock:
            response = self.post(self.recovery_codes_regenerate_url, status_code=200)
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
        response = self.post(self.recovery_codes_url, status_code=200)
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
        response = self.post(self.recovery_codes_url, status_code=200)
        self.assertEqual(len(response.json['codes']), 8)
        self.assertNotIn(recovery_codes[0], response.json['codes'])
        self.assertNotIn(recovery_codes[9], response.json['codes'])

        # 12. Regenerate recovery codes
        response = self.post(self.recovery_codes_regenerate_url, status_code=200)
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

        # 17. Deactivate TOTP (requires valid code — fresh since we used recovery above)
        code = totp.now()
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
