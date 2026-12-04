"""
Tests for user registration-related views
"""

from logging import getLogger
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.test import TestCase, override_settings, tag
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from concordia.models import ConcordiaUser

from .utils import CacheControlAssertions, CreateTestUsers, JSONAssertMixin

User = get_user_model()


logger = getLogger(__name__)


INTERNAL_RESET_URL_TOKEN = "set-password"  # nosec
INTERNAL_RESET_SESSION_TOKEN = "_password_reset_token"  # nosec


@override_settings(RATELIMIT_ENABLE=False)
@tag("registration")
class ConcordiaViewTests(
    JSONAssertMixin, CacheControlAssertions, TestCase, CreateTestUsers
):
    def test_send_activation_email_on_inactive_login(self):
        self.user = self.create_inactive_user("tester")

        response = self.client.post(
            reverse("registration_login"),
            {"username": self.user.username, "password": self.user._password},
        )

        self.assertContains(response, "This account has not yet been activated.")

        self.assertEqual(len(mail.outbox), 1)

    def test_inactive_user_can_password_reset(self):
        self.user = self.create_inactive_user("tester")

        self.client.post(reverse("password_reset"), {"email": self.user.email})

        self.assertEqual(len(mail.outbox), 1)

    @mock.patch("concordia.forms.user_activated.send")
    def test_password_reset_will_activate_user(self, signal_mock):
        self.user = self.create_inactive_user("tester2")
        fake_pw = "ASdf12&&"
        new_password_data = {"new_password1": fake_pw, "new_password2": fake_pw}
        password_reset_token = default_token_generator.make_token(self.user)
        uidb64 = urlsafe_base64_encode(force_bytes(self.user.pk))

        session = self.client.session
        session[INTERNAL_RESET_SESSION_TOKEN] = password_reset_token
        session.save()

        confirm_response = self.client.post(
            reverse(
                "password_reset_confirm",
                kwargs={"uidb64": uidb64, "token": INTERNAL_RESET_URL_TOKEN},
            ),
            new_password_data,
        )

        self.assertRedirects(confirm_response, "/account/reset/done/")
        self.assertUncacheable(confirm_response)

        # Verify the User was correctly activated
        updated_user = User.objects.get(pk=self.user.pk)
        self.assertEqual(updated_user.is_active, True)

        # Verify activation signal was sent
        self.assertTrue(signal_mock.called)

    @mock.patch("concordia.forms.user_activated.send")
    def test_password_reset_with_activate_user(self, signal_mock):
        self.user = self.create_user("tester")
        fake_pw = "ASdf12&&"
        new_password_data = {"new_password1": fake_pw, "new_password2": fake_pw}
        password_reset_token = default_token_generator.make_token(self.user)
        uidb64 = urlsafe_base64_encode(force_bytes(self.user.pk))

        session = self.client.session
        session[INTERNAL_RESET_SESSION_TOKEN] = password_reset_token
        session.save()

        confirm_response = self.client.post(
            reverse(
                "password_reset_confirm",
                kwargs={"uidb64": uidb64, "token": INTERNAL_RESET_URL_TOKEN},
            ),
            new_password_data,
        )

        self.assertRedirects(confirm_response, "/account/reset/done/")
        self.assertUncacheable(confirm_response)

        # Verify the User is still activated
        updated_user = User.objects.get(pk=self.user.pk)
        self.assertEqual(updated_user.is_active, True)

        # Verify activation signal was not sent
        self.assertFalse(signal_mock.called)

    def _lock(self, user, reason="test lock"):
        ConcordiaUser.objects.get(pk=user.pk).lock(reason)

    def test_locked_user_cannot_log_in(self):
        self.user = self.create_user("tester")
        self._lock(self.user)

        response = self.client.post(
            reverse("registration_login"),
            {"username": self.user.username, "password": self.user._password},
        )

        self.assertContains(response, "This account has been locked.")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_locked_inactive_user_gets_no_activation_email_on_login(self):
        self.user = self.create_inactive_user("tester")
        self._lock(self.user)

        response = self.client.post(
            reverse("registration_login"),
            {"username": self.user.username, "password": self.user._password},
        )

        self.assertContains(response, "This account has been locked.")
        self.assertNotContains(response, "has not yet been activated")
        self.assertEqual(len(mail.outbox), 0)

    def test_locked_user_password_reset_request_sends_no_email(self):
        self.user = self.create_user("tester")
        self._lock(self.user)

        self.client.post(reverse("password_reset"), {"email": self.user.email})

        self.assertEqual(len(mail.outbox), 0)

    def test_unlocked_user_password_reset_request_sends_email(self):
        self.user = self.create_user("tester")
        self._lock(self.user)
        ConcordiaUser.objects.get(pk=self.user.pk).unlock()

        self.client.post(reverse("password_reset"), {"email": self.user.email})

        self.assertEqual(len(mail.outbox), 1)

    @mock.patch("concordia.forms.user_activated.send")
    def test_locked_user_cannot_complete_password_reset(self, signal_mock):
        self.user = self.create_inactive_user("tester")
        self._lock(self.user)
        fake_pw = "ASdf12&&"
        new_password_data = {"new_password1": fake_pw, "new_password2": fake_pw}
        password_reset_token = default_token_generator.make_token(self.user)
        uidb64 = urlsafe_base64_encode(force_bytes(self.user.pk))

        session = self.client.session
        session[INTERNAL_RESET_SESSION_TOKEN] = password_reset_token
        session.save()

        response = self.client.post(
            reverse(
                "password_reset_confirm",
                kwargs={"uidb64": uidb64, "token": INTERNAL_RESET_URL_TOKEN},
            ),
            new_password_data,
        )

        # Form re-renders with an error instead of redirecting to "done"
        self.assertEqual(response.status_code, 200)
        errors = response.context["form"].non_field_errors()
        self.assertEqual(errors.as_data()[0].code, "locked")

        # Password unchanged, user not activated, no welcome email signal
        updated_user = User.objects.get(pk=self.user.pk)
        self.assertTrue(updated_user.check_password(self.user._password))
        self.assertFalse(updated_user.is_active)
        self.assertFalse(signal_mock.called)
