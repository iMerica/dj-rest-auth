from django.test import TestCase, override_settings


@override_settings(ROOT_URLCONF='tests.urls')
class RegistrationURLTests(TestCase):
    def test_account_email_verification_sent_is_served(self):
        for path in (
            '/rest-registration/account-email-verification-sent/',
            '/rest-registration/account-email-verification-sent',
        ):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, 'account/verification_sent.html')
