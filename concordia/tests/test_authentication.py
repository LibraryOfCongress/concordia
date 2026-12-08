from django.test import RequestFactory, TestCase

from concordia.authentication_backends import EmailOrUsernameModelBackend
from concordia.models import ConcordiaUser

from .utils import CreateTestUsers


class AuthenticationBackendTests(TestCase, CreateTestUsers):
    def test_EmailOrUsernameModelBackend(self):
        backend = EmailOrUsernameModelBackend()
        request_factory = RequestFactory()
        test_user = self.create_user("tester")
        request = request_factory.get("/")

        # Fail to authenticate with no information
        user = backend.authenticate(request)
        self.assertEqual(user, None)

        # Fail to authenticate with no password, using username
        user = backend.authenticate(request, test_user.username)
        self.assertEqual(user, None)

        # Authenticate with correct password, using username
        user = backend.authenticate(request, test_user.username, test_user._password)
        self.assertEqual(user, test_user)

        # Fail to authenticate with no password, using email
        user = backend.authenticate(request, test_user.email)
        self.assertEqual(user, None)

        # Authenticate with correct password, using email
        user = backend.authenticate(request, test_user.email, test_user._password)
        self.assertEqual(user, test_user)

        # Fail to authenticate with incorrect password, using username
        user = backend.authenticate(request, test_user.username, "bad-password")
        self.assertEqual(user, None)

        # Fail to authenticate with incorrect password, using email
        user = backend.authenticate(request, test_user.email, "bad-password")
        self.assertEqual(user, None)

        # Same tests, with user with a username
        # the same as the first user's email address
        test_user2 = self.create_user(test_user.email)

        # Fail to authenticate with no password, using username
        user = backend.authenticate(request, test_user2.username)
        self.assertEqual(user, None)

        # Authenticate with correct password, using username
        user = backend.authenticate(request, test_user2.username, test_user2._password)
        self.assertEqual(user, test_user2)

        # Fail to authenticate with no password, using email
        user = backend.authenticate(request, test_user2.email)
        self.assertEqual(user, None)

        # Authenticate with correct password, using email
        user = backend.authenticate(request, test_user2.email, test_user2._password)
        self.assertEqual(user, test_user2)

        # Fail to authenticate with incorrect password, using username
        user = backend.authenticate(request, test_user2.username, "bad-password")
        self.assertEqual(user, None)

        # Fail to authenticate with incorrect password, using email
        user = backend.authenticate(request, test_user2.email, "bad-password")
        self.assertEqual(user, None)

    def _lock(self, user, reason="test lock"):
        ConcordiaUser.objects.get(pk=user.pk).lock(reason)

    def test_get_user_returns_user_without_lock_status(self):
        backend = EmailOrUsernameModelBackend()
        test_user = self.create_user("tester")

        self.assertEqual(backend.get_user(test_user.pk), test_user)

    def test_get_user_returns_none_for_unknown_id(self):
        backend = EmailOrUsernameModelBackend()

        self.assertIsNone(backend.get_user(999999))

    def test_get_user_returns_none_for_inactive_user(self):
        backend = EmailOrUsernameModelBackend()
        test_user = self.create_inactive_user("tester")

        self.assertIsNone(backend.get_user(test_user.pk))

    def test_get_user_returns_none_for_locked_user(self):
        backend = EmailOrUsernameModelBackend()
        test_user = self.create_user("tester")
        self._lock(test_user)

        self.assertIsNone(backend.get_user(test_user.pk))

    def test_get_user_returns_user_again_after_unlock(self):
        backend = EmailOrUsernameModelBackend()
        test_user = self.create_user("tester")
        self._lock(test_user)
        ConcordiaUser.objects.get(pk=test_user.pk).unlock()

        self.assertEqual(backend.get_user(test_user.pk), test_user)

    def test_get_user_uses_a_single_query(self):
        backend = EmailOrUsernameModelBackend()
        test_user = self.create_user("tester")
        self._lock(test_user)

        with self.assertNumQueries(1):
            backend.get_user(test_user.pk)

    def test_authenticate_still_returns_locked_user(self):
        # authenticate() still returns locked users;
        # UserLoginForm.confirm_login_allowed rejects them with a 'locked' message."
        backend = EmailOrUsernameModelBackend()
        test_user = self.create_user("tester")
        self._lock(test_user)

        user = backend.authenticate(
            RequestFactory().get("/"), test_user.username, test_user._password
        )
        self.assertEqual(user, test_user)
