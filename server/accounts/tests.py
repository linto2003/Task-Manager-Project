"""TeamLink accounts tests: original 27 regression tests and 44 session tests.

Place this single file at accounts/tests.py and run:
    python manage.py test accounts -v 2

Firebase is mocked; session service/API tests exercise the Django database.
"""

import hashlib
import itertools
import secrets
import threading
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APITestCase

from accounts.models import UserProfile, UserSession
from accounts.services.session import SessionService
from accounts.views import CurrentUserView

User = get_user_model()


# ============================================================
# Shared fixtures
# ============================================================


SESSION_TEST_SETTINGS = {
    "SESSION_IDLE_TIMEOUT": 900,
    "SESSION_MAX_DURATION": 28800,
    "SESSION_RECENT_AUTH_WINDOW": 300,
    "SESSION_CLOCK_SKEW_LEEWAY": 5,
}

_session_counter = itertools.count(1)


def make_session(user, **overrides):
    """Create a database fixture with a known raw cookie and its hash."""
    token = secrets.token_urlsafe(32)
    now = timezone.now()
    values = {
        "user": user,
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "authenticated_at": now - timedelta(microseconds=next(_session_counter)),
        "last_activity_at": now,
        "expires_at": now + timedelta(hours=8),
    }
    values.update(overrides)
    return UserSession.objects.create(**values), token


# ============================================================
# User model tests
# ============================================================


class UserModelTests(TestCase):

    def test_create_user_with_firebase_uid(self):
        """Verify user creation with email and Firebase UID."""

        user = User.objects.create_user(
            username="alice",
            email="alice@example.com",
            firebase_uid="firebase_uid_alice_123",
        )

        self.assertEqual(user.email, "alice@example.com")
        self.assertEqual(user.firebase_uid, "firebase_uid_alice_123")
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_staff)

    def test_user_profile_automatically_created_via_signal(self):
        """Verify automatic UserProfile creation."""

        user = User.objects.create_user(
            username="bob",
            email="bob@example.com",
            firebase_uid="firebase_uid_bob_456",
        )

        self.assertTrue(hasattr(user, "profile"))
        self.assertIsInstance(user.profile, UserProfile)
        self.assertEqual(user.profile.user, user)

    def test_duplicate_firebase_uid_raises_integrity_error(self):
        """Verify Firebase UID uniqueness."""

        User.objects.create_user(
            username="user1",
            email="user1@example.com",
            firebase_uid="duplicate_uid",
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    username="user2",
                    email="user2@example.com",
                    firebase_uid="duplicate_uid",
                )

    def test_duplicate_email_raises_integrity_error(self):
        """Verify email uniqueness."""

        User.objects.create_user(
            username="user_a",
            email="common@example.com",
            firebase_uid="uid_a",
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    username="user_b",
                    email="common@example.com",
                    firebase_uid="uid_b",
                )


# ============================================================
# Current user API tests
# ============================================================


@override_settings(**SESSION_TEST_SETTINGS)
class CurrentUserAPITests(APITestCase):

    def setUp(self):

        self.url = reverse("current-user")

        self.user = User.objects.create_user(
            username="alice",
            email="alice@example.com",
            firebase_uid="uid_alice",
            first_name="Alice",
        )

        self.session, self.session_token = make_session(self.user)
        self.client.cookies["session_token"] = self.session_token

    def test_unauthenticated_rejected(self):
        """Unauthenticated users must not access account details."""

        res = self.client.get(self.url)

        self.assertEqual(res.status_code, 401)

    def test_get_current_user_and_profile(self):
        """Authenticated users can retrieve their own profile."""

        self.client.force_authenticate(user=self.user)

        res = self.client.get(self.url)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["id"], self.user.id)
        self.assertEqual(res.data["email"], "alice@example.com")
        self.assertEqual(res.data["first_name"], "Alice")
        self.assertIn("profile", res.data)

    def test_patch_updates_user_profile_and_ignores_readonly_firebase_uid(self):
        """Update profile without allowing Firebase UID modification."""

        self.client.force_authenticate(user=self.user)

        res = self.client.patch(
            self.url,
            {
                "first_name": "Alicia",
                "last_name": "Thomas",
                "firebase_uid": "hacked_uid",
                "profile": {
                    "bio": "Backend developer",
                    "phone_number": "+15551234567",
                },
            },
            format="json",
        )

        self.assertEqual(res.status_code, 200)

        self.user.refresh_from_db()
        self.user.profile.refresh_from_db()

        self.assertEqual(self.user.first_name, "Alicia")
        self.assertEqual(self.user.last_name, "Thomas")
        self.assertEqual(self.user.firebase_uid, "uid_alice")

        self.assertEqual(
            self.user.profile.bio,
            "Backend developer",
        )

        self.assertEqual(
            self.user.profile.phone_number,
            "+15551234567",
        )

    def test_email_is_read_only(self):
        """Users cannot directly change their Firebase email."""

        self.client.force_authenticate(user=self.user)

        res = self.client.patch(
            self.url,
            {
                "email": "hacked@example.com",
            },
            format="json",
        )

        self.assertEqual(res.status_code, 200)

        self.user.refresh_from_db()

        self.assertEqual(
            self.user.email,
            "alice@example.com",
        )

    def test_username_is_read_only(self):
        """Users cannot modify their internal Django username."""

        self.client.force_authenticate(user=self.user)

        res = self.client.patch(
            self.url,
            {
                "username": "hacked_username",
            },
            format="json",
        )

        self.assertEqual(res.status_code, 200)

        self.user.refresh_from_db()

        self.assertEqual(self.user.username, "alice")

    def test_user_cannot_escalate_privileges(self):
        """Users cannot grant themselves administrative privileges."""

        self.client.force_authenticate(user=self.user)

        res = self.client.patch(
            self.url,
            {
                "is_staff": True,
                "is_superuser": True,
            },
            format="json",
        )

        self.assertEqual(res.status_code, 200)

        self.user.refresh_from_db()

        self.assertFalse(self.user.is_staff)
        self.assertFalse(self.user.is_superuser)

    def test_user_cannot_modify_another_user(self):
        """The current-user endpoint must only update the authenticated user."""

        another_user = User.objects.create_user(
            username="bob",
            email="bob@example.com",
            firebase_uid="uid_bob",
            first_name="Bob",
        )

        self.client.force_authenticate(user=self.user)

        res = self.client.patch(
            self.url,
            {
                "id": another_user.id,
                "first_name": "Modified",
            },
            format="json",
        )

        self.assertEqual(res.status_code, 200)

        another_user.refresh_from_db()
        self.user.refresh_from_db()

        self.assertEqual(another_user.first_name, "Bob")
        self.assertEqual(self.user.first_name, "Modified")
        self.assertEqual(res.data["id"], self.user.id)

    def test_openapi_schema_and_docs_available(self):
        """Verify OpenAPI schema and Swagger documentation."""

        self.assertEqual(
            self.client.get(reverse("schema")).status_code,
            200,
        )

        self.assertEqual(
            self.client.get(reverse("swagger-ui")).status_code,
            200,
        )


# ============================================================
# Firebase authentication tests
# ============================================================


class FirebaseAuthenticationTests(APITestCase):

    def setUp(self):

        self.url = reverse("current-user")

        # Isolate Firebase authentication for these original regression tests.
        # Real combined authentication is tested in SessionAPITests below.
        permission_patcher = patch.object(
            CurrentUserView, "permission_classes", [IsAuthenticated]
        )
        permission_patcher.start()
        self.addCleanup(permission_patcher.stop)

        # Mock Firebase Admin SDK initialization.

        app_patcher = patch(
            "accounts.authentication._ensure_firebase_app"
        )

        self.mock_app = app_patcher.start()
        self.addCleanup(app_patcher.stop)

        # Mock Firebase ID token verification.

        verify_patcher = patch(
            "accounts.authentication.firebase_auth.verify_id_token"
        )

        self.mock_verify = verify_patcher.start()
        self.addCleanup(verify_patcher.stop)

        # Mock Firebase user retrieval.

        user_patcher = patch(
            "accounts.authentication.firebase_auth.get_user"
        )

        self.mock_get_user = user_patcher.start()
        self.addCleanup(user_patcher.stop)

        # Default valid Firebase ID token.

        self.mock_verify.return_value = {
            "uid": "fb_new_123",
            "email": "new@example.com",
            "email_verified": True,
        }

        # Default current Firebase user record.

        self.mock_get_user.return_value = Mock(
            uid="fb_new_123",
            email="new@example.com",
            email_verified=True,
            disabled=False,
        )

    def authenticated_request(self):
        """Send an authenticated request using a mocked Firebase token."""

        return self.client.get(
            self.url,
            HTTP_AUTHORIZATION="Bearer valid-token",
        )

    # -----------------------------------------------------
    # 1. Valid token and automatic user provisioning
    # -----------------------------------------------------

    def test_valid_token_auto_provisions_user_and_profile(self):
        """A valid Firebase account creates a local user and profile."""

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["email"], "new@example.com")
        self.assertEqual(res.data["firebase_uid"], "fb_new_123")

        user = User.objects.get(firebase_uid="fb_new_123")

        self.assertTrue(user.is_active)
        self.assertTrue(hasattr(user, "profile"))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

        self.mock_verify.assert_called_once_with(
            "valid-token",
            check_revoked=True,
        )

        self.mock_get_user.assert_called_once_with(
            "fb_new_123"
        )

    # -----------------------------------------------------
    # 2. Invalid or expired token
    # -----------------------------------------------------

    def test_invalid_or_expired_token_returns_401(self):
        """Invalid or expired Firebase tokens must be rejected."""

        self.mock_verify.side_effect = ValueError(
            "Token expired"
        )

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        self.mock_get_user.assert_not_called()

        self.assertFalse(
            User.objects.filter(
                firebase_uid="fb_new_123"
            ).exists()
        )

    # -----------------------------------------------------
    # 3. Disabled local Django account
    # -----------------------------------------------------

    def test_inactive_user_returns_401(self):
        """A disabled Django account must not authenticate."""

        User.objects.create_user(
            username="disabled_user",
            email="new@example.com",
            firebase_uid="fb_new_123",
            is_active=False,
        )

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        user = User.objects.get(firebase_uid="fb_new_123")

        self.assertFalse(user.is_active)

    # -----------------------------------------------------
    # 4. Unverified Firebase email
    # -----------------------------------------------------

    def test_unverified_email_returns_401(self):
        """Unverified Firebase accounts must not be provisioned."""

        self.mock_get_user.return_value.email_verified = False

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        self.assertFalse(
            User.objects.filter(
                firebase_uid="fb_new_123"
            ).exists()
        )

    # -----------------------------------------------------
    # 5. Disabled Firebase account
    # -----------------------------------------------------

    def test_disabled_firebase_user_returns_401(self):
        """Disabled Firebase accounts must be rejected."""

        self.mock_get_user.return_value.disabled = True

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        self.assertFalse(
            User.objects.filter(
                firebase_uid="fb_new_123"
            ).exists()
        )

    # -----------------------------------------------------
    # 6. Missing or deleted Firebase account
    # -----------------------------------------------------

    def test_missing_firebase_user_returns_401(self):
        """Reject authentication when the Firebase user cannot be found."""

        self.mock_get_user.side_effect = ValueError(
            "Firebase user not found"
        )

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        self.assertFalse(
            User.objects.filter(
                firebase_uid="fb_new_123"
            ).exists()
        )

    # -----------------------------------------------------
    # 7. Firebase account without an email
    # -----------------------------------------------------

    def test_missing_email_returns_401(self):
        """Firebase accounts must have an email address."""

        self.mock_get_user.return_value.email = None

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        self.assertFalse(
            User.objects.filter(
                firebase_uid="fb_new_123"
            ).exists()
        )

    # -----------------------------------------------------
    # 8. Firebase token without a UID
    # -----------------------------------------------------

    def test_missing_uid_returns_401(self):
        """Reject tokens that do not contain a Firebase UID."""

        self.mock_verify.return_value = {
            "email": "new@example.com",
            "email_verified": True,
        }

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        self.mock_get_user.assert_not_called()

    # -----------------------------------------------------
    # 9. Firebase email synchronization
    # -----------------------------------------------------

    def test_changed_email_is_synchronized(self):
        """Django must synchronize the latest verified Firebase email."""

        user = User.objects.create_user(
            username="existing_user",
            email="old@example.com",
            firebase_uid="fb_new_123",
        )

        # Simulate an ID token containing an older email.

        self.mock_verify.return_value["email"] = (
            "old@example.com"
        )

        # Firebase contains the current verified email.

        self.mock_get_user.return_value.email = (
            "updated@example.com"
        )

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 200)

        user.refresh_from_db()

        self.assertEqual(
            user.email,
            "updated@example.com",
        )

        self.assertEqual(
            res.data["email"],
            "updated@example.com",
        )

    # -----------------------------------------------------
    # 10. Preserve identity after email change
    # -----------------------------------------------------

    def test_email_change_preserves_user_identity(self):
        """Changing email must not create a different Django identity."""

        user = User.objects.create_user(
            username="existing_user",
            email="old@example.com",
            firebase_uid="fb_new_123",
            first_name="Alice",
            last_name="Thomas",
        )

        user.profile.bio = "Backend developer"
        user.profile.save()

        original_id = user.pk
        original_profile_id = user.profile.pk

        self.mock_get_user.return_value.email = (
            "updated@example.com"
        )

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 200)

        user.refresh_from_db()

        self.assertEqual(user.pk, original_id)
        self.assertEqual(user.profile.pk, original_profile_id)
        self.assertEqual(user.firebase_uid, "fb_new_123")
        self.assertEqual(user.username, "existing_user")
        self.assertEqual(user.first_name, "Alice")
        self.assertEqual(user.last_name, "Thomas")
        self.assertEqual(user.profile.bio, "Backend developer")
        self.assertEqual(user.email, "updated@example.com")

    # -----------------------------------------------------
    # 11. Email conflict during synchronization
    # -----------------------------------------------------

    def test_email_conflict_returns_401(self):
        """An email change must not overwrite another user's identity."""

        user = User.objects.create_user(
            username="existing_user",
            email="old@example.com",
            firebase_uid="fb_new_123",
        )

        another_user = User.objects.create_user(
            username="another_user",
            email="occupied@example.com",
            firebase_uid="fb_another_456",
        )

        self.mock_get_user.return_value.email = (
            "occupied@example.com"
        )

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        user.refresh_from_db()
        another_user.refresh_from_db()

        self.assertEqual(
            user.email,
            "old@example.com",
        )

        self.assertEqual(
            another_user.email,
            "occupied@example.com",
        )

    # -----------------------------------------------------
    # 12. Email conflict during new user provisioning
    # -----------------------------------------------------

    def test_new_user_email_conflict_returns_401(self):
        """Do not create or merge accounts when an email is occupied."""

        User.objects.create_user(
            username="existing_user",
            email="new@example.com",
            firebase_uid="different_firebase_uid",
        )

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 401)

        self.assertFalse(
            User.objects.filter(
                firebase_uid="fb_new_123"
            ).exists()
        )

        self.assertEqual(
            User.objects.filter(
                email="new@example.com"
            ).count(),
            1,
        )

    # -----------------------------------------------------
    # 13. Firebase users must have unusable Django passwords
    # -----------------------------------------------------

    def test_firebase_user_has_unusable_password(self):
        """Firebase users must not have usable local Django passwords."""

        res = self.authenticated_request()

        self.assertEqual(res.status_code, 200)

        user = User.objects.get(
            firebase_uid="fb_new_123"
        )

        self.assertFalse(
            user.has_usable_password()
        )

    # -----------------------------------------------------
    # 14. Prevent duplicate users on repeated authentication
    # -----------------------------------------------------

    def test_repeated_login_does_not_create_duplicate_user(self):
        """Repeated authentication must resolve the same local user."""

        first_res = self.authenticated_request()
        second_res = self.authenticated_request()

        self.assertEqual(first_res.status_code, 200)
        self.assertEqual(second_res.status_code, 200)

        self.assertEqual(
            first_res.data["id"],
            second_res.data["id"],
        )

        self.assertEqual(
            first_res.data["username"],
            second_res.data["username"],
        )

        self.assertEqual(
            User.objects.filter(
                firebase_uid="fb_new_123"
            ).count(),
            1,
        )

        self.assertEqual(
            UserProfile.objects.filter(
                user__firebase_uid="fb_new_123"
            ).count(),
            1,
        )

    # -----------------------------------------------------
    # 15. Empty Bearer token
    # -----------------------------------------------------

    def test_empty_bearer_token_returns_401(self):
        """Reject malformed Bearer authentication headers."""

        res = self.client.get(
            self.url,
            HTTP_AUTHORIZATION="Bearer",
        )

        self.assertEqual(res.status_code, 401)

        self.mock_verify.assert_not_called()
        self.mock_get_user.assert_not_called()


# ============================================================
# Session service tests
# ============================================================


@override_settings(**SESSION_TEST_SETTINGS)
class SessionServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="alice", email="alice@example.com", firebase_uid="uid_alice"
        )
        self.other = User.objects.create_user(
            username="bob", email="bob@example.com", firebase_uid="uid_bob"
        )
        request = RequestFactory().post("/sessions/", HTTP_USER_AGENT="Test browser")
        request.user = self.user
        self.service = SessionService(request)
        self.claims = {
            "uid": self.user.firebase_uid,
            "auth_time": int(timezone.now().timestamp()) - 2,
        }

    def test_create_stores_hash_and_session_metadata(self):
        session, token = self.service.create_session(self.user, self.claims)
        session.refresh_from_db()
        self.assertEqual(session.user_id, self.user.pk)
        self.assertEqual(session.token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertNotEqual(session.token_hash, token)
        self.assertEqual(len(session.token_hash), 64)
        self.assertEqual(int(session.authenticated_at.timestamp()), self.claims["auth_time"])
        self.assertEqual(session.user_agent, "Test browser")
        self.assertIsNone(session.revoked_at)
        self.assertAlmostEqual(
            (session.expires_at - session.last_activity_at).total_seconds(),
            28800, delta=1,
        )

    def test_create_strips_forwarded_ip_whitespace(self):
        req = RequestFactory().post("/sessions/", HTTP_X_FORWARDED_FOR=" 203.0.113.10 , 10.0.0.1")
        req.user = self.user
        session, _ = SessionService(req).create_session(self.user, self.claims)
        self.assertEqual(session.ip_address, "203.0.113.10")

    def test_create_rejects_wrong_uid(self):
        with self.assertRaises(AuthenticationFailed):
            self.service.create_session(self.user, {**self.claims, "uid": "wrong"})
        self.assertFalse(UserSession.objects.exists())

    def test_create_rejects_disabled_user(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        with self.assertRaises(AuthenticationFailed):
            self.service.create_session(self.user, self.claims)
        self.assertFalse(UserSession.objects.exists())

    def test_create_rejects_missing_auth_time(self):
        with self.assertRaises(AuthenticationFailed):
            self.service.create_session(self.user, {"uid": self.user.firebase_uid})

    def test_create_rejects_invalid_auth_time_types(self):
        for value in (None, "123", 1.5, True):
            with self.subTest(value=value), self.assertRaises(AuthenticationFailed):
                self.service.create_session(self.user, {**self.claims, "auth_time": value})
        self.assertFalse(UserSession.objects.exists())

    def test_create_rejects_old_authentication(self):
        with self.assertRaises(AuthenticationFailed):
            self.service.create_session(self.user, {
                **self.claims, "auth_time": int(timezone.now().timestamp()) - 301,
            })

    def test_create_rejects_future_authentication(self):
        with self.assertRaises(AuthenticationFailed):
            self.service.create_session(self.user, {
                **self.claims, "auth_time": int(timezone.now().timestamp()) + 60,
            })

    def test_same_authentication_event_cannot_create_twice(self):
        self.service.create_session(self.user, self.claims)
        with self.assertRaises(AuthenticationFailed):
            self.service.create_session(self.user, self.claims)
        self.assertEqual(UserSession.objects.count(), 1)

    def test_revocation_does_not_allow_authentication_event_reuse(self):
        _, token = self.service.create_session(self.user, self.claims)
        self.service.revoke_session(self.user, token)
        with self.assertRaises(AuthenticationFailed):
            self.service.create_session(self.user, self.claims)
        self.assertEqual(UserSession.objects.count(), 1)

    def test_fresh_authentication_can_create_another_session(self):
        first, first_token = self.service.create_session(self.user, self.claims)
        second, second_token = self.service.create_session(self.user, {
            **self.claims, "auth_time": self.claims["auth_time"] + 1,
        })
        self.assertNotEqual(first.pk, second.pk)
        self.assertNotEqual(first_token, second_token)

    def test_validate_does_not_update_activity(self):
        session, token = make_session(self.user, last_activity_at=timezone.now()-timedelta(minutes=2))
        result = self.service.validate_session(self.user, token)
        session.refresh_from_db()
        self.assertEqual(result.pk, session.pk)
        self.assertEqual(session.last_activity_at, result.last_activity_at)
        self.assertLess(session.last_activity_at, timezone.now()-timedelta(minutes=1))

    def test_validate_rejects_missing_and_unknown_token(self):
        for token in (None, "", "not-a-valid-token"):
            with self.subTest(token=token), self.assertRaises(AuthenticationFailed):
                self.service.validate_session(self.user, token)

    def test_validate_rejects_another_users_token(self):
        _, token = make_session(self.other)
        with self.assertRaises(AuthenticationFailed):
            self.service.validate_session(self.user, token)

    def test_validate_rejects_disabled_user(self):
        _, token = make_session(self.user)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        with self.assertRaises(AuthenticationFailed):
            self.service.validate_session(self.user, token)

    def test_validate_rejects_revoked_session(self):
        _, token = make_session(self.user, revoked_at=timezone.now())
        with self.assertRaises(AuthenticationFailed):
            self.service.validate_session(self.user, token)

    def test_validate_rejects_absolute_expiry(self):
        _, token = make_session(self.user, expires_at=timezone.now())
        with self.assertRaises(AuthenticationFailed):
            self.service.validate_session(self.user, token)

    def test_validate_rejects_idle_expiry(self):
        _, token = make_session(self.user, last_activity_at=timezone.now()-timedelta(seconds=900))
        with self.assertRaises(AuthenticationFailed):
            self.service.validate_session(self.user, token)

    def test_activity_extends_idle_deadline_not_absolute_expiry(self):
        session, token = make_session(self.user, last_activity_at=timezone.now()-timedelta(minutes=10))
        original_activity, original_expiry = session.last_activity_at, session.expires_at
        self.service.update_activity(self.user, token)
        session.refresh_from_db()
        self.assertGreater(session.last_activity_at, original_activity)
        self.assertEqual(session.expires_at, original_expiry)

    def test_activity_cannot_revive_idle_expired_session(self):
        session, token = make_session(self.user, last_activity_at=timezone.now()-timedelta(minutes=16))
        original_activity = session.last_activity_at
        with self.assertRaises(AuthenticationFailed):
            self.service.update_activity(self.user, token)
        session.refresh_from_db()
        self.assertEqual(session.last_activity_at, original_activity)

    def test_activity_cannot_extend_absolute_expired_session(self):
        session, token = make_session(self.user, expires_at=timezone.now())
        original_activity = session.last_activity_at
        with self.assertRaises(AuthenticationFailed):
            self.service.update_activity(self.user, token)
        session.refresh_from_db()
        self.assertEqual(session.last_activity_at, original_activity)

    def test_activity_cannot_update_revoked_session(self):
        session, token = make_session(self.user, revoked_at=timezone.now())
        original_activity = session.last_activity_at
        with self.assertRaises(AuthenticationFailed):
            self.service.update_activity(self.user, token)
        session.refresh_from_db()
        self.assertEqual(session.last_activity_at, original_activity)

    def test_revoke_expired_session_is_allowed_and_idempotent(self):
        session, token = make_session(self.user, expires_at=timezone.now())
        self.service.revoke_session(self.user, token)
        session.refresh_from_db()
        revoked_at = session.revoked_at
        self.assertIsNotNone(revoked_at)
        self.service.revoke_session(self.user, token)
        session.refresh_from_db()
        self.assertEqual(session.revoked_at, revoked_at)

    def test_revoke_cannot_target_another_user(self):
        session, token = make_session(self.other)
        with self.assertRaises(AuthenticationFailed):
            self.service.revoke_session(self.user, token)
        session.refresh_from_db()
        self.assertIsNone(session.revoked_at)

    def test_revoke_all_only_affects_owned_unrevoked_sessions(self):
        first, _ = make_session(self.user)
        second, _ = make_session(self.user, expires_at=timezone.now())
        old, _ = make_session(self.user, revoked_at=timezone.now()-timedelta(minutes=2))
        other, _ = make_session(self.other)
        old_revoked_at = old.revoked_at
        self.assertEqual(self.service.revoke_all_sessions(self.user), 2)
        for session in (first, second, old, other):
            session.refresh_from_db()
        self.assertIsNotNone(first.revoked_at)
        self.assertIsNotNone(second.revoked_at)
        self.assertEqual(old.revoked_at, old_revoked_at)
        self.assertIsNone(other.revoked_at)
        self.assertEqual(self.service.revoke_all_sessions(self.user), 0)

    def test_list_returns_only_owned_active_sessions(self):
        active, _ = make_session(self.user)
        make_session(self.user, revoked_at=timezone.now())
        make_session(self.user, expires_at=timezone.now())
        make_session(self.user, last_activity_at=timezone.now()-timedelta(minutes=16))
        make_session(self.other)
        self.assertEqual(list(self.service.get_user_sessions(self.user)), [active])

    def test_duplicate_user_auth_event_raises_integrity_error(self):
        auth_ts = timezone.now()
        make_session(self.user, authenticated_at=auth_ts)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                make_session(self.user, authenticated_at=auth_ts)

    def test_create_allows_small_future_clock_skew(self):
        session, _ = self.service.create_session(
            self.user,
            {**self.claims, "auth_time": int(timezone.now().timestamp()) + 3},
        )
        self.assertEqual(session.user_id, self.user.pk)

    def test_cleanup_expired_sessions_preserves_active_and_replay_window(self):
        now = timezone.now()
        old_auth = now - timedelta(seconds=360)
        recent_auth = now - timedelta(seconds=30)

        active_old, _ = make_session(self.user, authenticated_at=old_auth - timedelta(seconds=1))
        recent_revoked, _ = make_session(
            self.user, authenticated_at=recent_auth, revoked_at=now
        )
        recent_expired, _ = make_session(
            self.user,
            authenticated_at=recent_auth - timedelta(seconds=1),
            expires_at=now - timedelta(seconds=1),
        )
        # These 3 are inactive AND outside the replay window -> must be deleted.
        make_session(self.user, authenticated_at=old_auth - timedelta(seconds=2), revoked_at=now)
        make_session(
            self.user,
            authenticated_at=old_auth - timedelta(seconds=3),
            expires_at=now - timedelta(seconds=1),
        )
        make_session(
            self.user,
            authenticated_at=old_auth - timedelta(seconds=4),
            last_activity_at=now - timedelta(minutes=16),
        )

        deleted = SessionService.cleanup_expired_sessions()
        self.assertEqual(deleted, 3)
        remaining_ids = set(UserSession.objects.values_list("pk", flat=True))
        self.assertEqual(remaining_ids, {active_old.pk, recent_revoked.pk, recent_expired.pk})

    def test_cleanup_sessions_management_command(self):
        now = timezone.now()
        make_session(
            self.user,
            authenticated_at=now - timedelta(seconds=400),
            expires_at=now - timedelta(seconds=1),
        )
        out = StringIO()
        call_command("cleanup_sessions", stdout=out)
        self.assertIn("Deleted 1 expired session(s).", out.getvalue())
        self.assertEqual(UserSession.objects.count(), 0)


# ============================================================
# Session API tests
# ============================================================


@override_settings(**SESSION_TEST_SETTINGS)
class SessionAPITests(APITestCase):
    """Exercise real views, session permissions and database with mocked Firebase."""

    def setUp(self):
        self.urls = {
            "list": reverse("sessions-list"),
            "current": reverse("sessions-current"),
            "activity": reverse("sessions-activity"),
            "logout": reverse("sessions-logout"),
            "logout_all": reverse("sessions-logout-all"),
            "me": reverse("current-user"),
        }
        self.headers = {"HTTP_AUTHORIZATION": "Bearer valid-token"}
        self.start_mock("accounts.authentication._ensure_firebase_app")
        self.mock_verify = self.start_mock("accounts.authentication.firebase_auth.verify_id_token")
        self.mock_get_user = self.start_mock("accounts.authentication.firebase_auth.get_user")
        self.mock_verify.return_value = {
            "uid": "uid_alice", "email": "alice@example.com",
            "email_verified": True, "auth_time": int(timezone.now().timestamp()) - 2,
        }
        self.mock_get_user.return_value = Mock(
            uid="uid_alice", email="alice@example.com", email_verified=True, disabled=False,
        )

    def start_mock(self, target):
        patcher = patch(target)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def create_session(self):
        return self.client.post(self.urls["list"], {}, format="json", **self.headers)

    def login(self):
        response = self.create_session()
        self.assertEqual(response.status_code, 201, response.data)
        session = UserSession.objects.get(pk=response.data["id"])
        token = response.cookies["session_token"].value
        return session, token

    def get(self, action):
        return self.client.get(self.urls[action], **self.headers)

    def post(self, action):
        return self.client.post(self.urls[action], {}, format="json", **self.headers)

    def assert_no_secret(self, data):
        self.assertNotIn("token_hash", data)
        self.assertNotIn("session_token", data)

    def test_create_without_existing_session_sets_secure_cookie(self):
        response = self.create_session()
        self.assertEqual(response.status_code, 201, response.data)
        cookie = response.cookies["session_token"]
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(int(cookie["max-age"]), 28800)
        self.assert_no_secret(response.data)
        session = UserSession.objects.get(pk=response.data["id"])
        self.assertEqual(session.token_hash, hashlib.sha256(cookie.value.encode()).hexdigest())
        self.assertEqual(session.user.firebase_uid, "uid_alice")
        self.assertTrue(hasattr(session.user, "profile"))

    def test_create_requires_firebase_bearer(self):
        response = self.client.post(self.urls["list"], {}, format="json")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(UserSession.objects.exists())

    def test_create_rejects_stale_authentication(self):
        self.mock_verify.return_value["auth_time"] = int(timezone.now().timestamp()) - 301
        self.assertEqual(self.create_session().status_code, 401)
        self.assertFalse(UserSession.objects.exists())

    def test_create_rejects_repeated_authentication_event(self):
        self.login()
        self.assertEqual(self.create_session().status_code, 401)
        self.assertEqual(UserSession.objects.count(), 1)

    def test_new_login_replaces_cookie(self):
        first, old_token = self.login()
        self.mock_verify.return_value["auth_time"] += 1
        second, new_token = self.login()
        self.assertNotEqual(first.pk, second.pk)
        self.assertNotEqual(old_token, new_token)
        self.assertEqual(self.client.cookies["session_token"].value, new_token)

    def test_profile_requires_bearer_and_session(self):
        self.login()
        response = self.get("me")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["email"], "alice@example.com")
        self.assertEqual(self.client.get(self.urls["me"]).status_code, 401)
        self.client.cookies.clear()
        self.assertEqual(self.get("me").status_code, 401)

    def test_protected_actions_reject_missing_cookie(self):
        self.login()
        self.client.cookies.clear()
        for method, action in ((self.get, "list"), (self.get, "current"),
                               (self.post, "activity"), (self.post, "logout_all")):
            with self.subTest(action=action):
                self.assertEqual(method(action).status_code, 401)

    def test_profile_rejects_unknown_cookie(self):
        self.login()
        self.client.cookies["session_token"] = "unknown-token"
        self.assertEqual(self.get("me").status_code, 401)

    def test_cookie_cannot_be_used_by_another_firebase_user(self):
        self.login()
        self.mock_verify.return_value.update(uid="uid_bob", email="bob@example.com")
        self.mock_get_user.return_value = Mock(
            uid="uid_bob", email="bob@example.com", email_verified=True, disabled=False,
        )
        self.assertEqual(self.get("me").status_code, 401)
        self.assertEqual(self.post("logout").status_code, 401)

    def test_current_returns_current_session_without_secrets(self):
        session, _ = self.login()
        response = self.get("current")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], session.pk)
        self.assert_no_secret(response.data)

    def test_list_only_returns_owned_active_sessions(self):
        session, _ = self.login()
        second, _ = make_session(session.user)
        make_session(session.user, revoked_at=timezone.now())
        make_session(session.user, expires_at=timezone.now())
        make_session(session.user, last_activity_at=timezone.now()-timedelta(minutes=16))
        other = User.objects.create_user(username="bob", email="bob@example.com", firebase_uid="uid_bob")
        make_session(other)
        response = self.get("list")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({item["id"] for item in response.data}, {session.pk, second.pk})
        for item in response.data:
            self.assert_no_secret(item)

    def test_read_requests_do_not_extend_idle_deadline(self):
        session, _ = self.login()
        before = timezone.now()-timedelta(minutes=5)
        UserSession.objects.filter(pk=session.pk).update(last_activity_at=before)
        for action in ("me", "list", "current"):
            self.assertEqual(self.get(action).status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.last_activity_at, before)

    def test_activity_updates_last_activity_only(self):
        session, _ = self.login()
        before = timezone.now()-timedelta(minutes=5)
        UserSession.objects.filter(pk=session.pk).update(last_activity_at=before)
        expires = session.expires_at
        self.assertEqual(self.post("activity").status_code, 200)
        session.refresh_from_db()
        self.assertGreater(session.last_activity_at, before)
        self.assertEqual(session.expires_at, expires)

    def test_idle_expired_session_cannot_access_or_revive(self):
        session, _ = self.login()
        before = timezone.now()-timedelta(minutes=16)
        UserSession.objects.filter(pk=session.pk).update(last_activity_at=before)
        self.assertEqual(self.get("me").status_code, 401)
        self.assertEqual(self.get("current").status_code, 401)
        self.assertEqual(self.post("activity").status_code, 401)
        session.refresh_from_db()
        self.assertEqual(session.last_activity_at, before)

    def test_absolute_expired_session_is_rejected(self):
        session, _ = self.login()
        UserSession.objects.filter(pk=session.pk).update(expires_at=timezone.now())
        self.assertEqual(self.get("me").status_code, 401)
        self.assertEqual(self.post("activity").status_code, 401)

    def test_logout_revokes_session_and_clears_cookie(self):
        session, token = self.login()
        response = self.post("logout")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(int(response.cookies["session_token"]["max-age"]), 0)
        session.refresh_from_db()
        self.assertIsNotNone(session.revoked_at)
        # Replaying a previously valid cookie must not grant access.
        self.client.cookies["session_token"] = token
        self.assertEqual(self.get("me").status_code, 401)
        self.assertEqual(self.post("activity").status_code, 401)

    def test_logout_allows_expired_session(self):
        session, _ = self.login()
        UserSession.objects.filter(pk=session.pk).update(expires_at=timezone.now())
        self.assertEqual(self.post("logout").status_code, 200)
        session.refresh_from_db()
        self.assertIsNotNone(session.revoked_at)

    def test_logout_all_revokes_own_sessions_only(self):
        first, _ = self.login()
        second, second_token = make_session(first.user)
        other = User.objects.create_user(username="bob", email="bob@example.com", firebase_uid="uid_bob")
        third, _ = make_session(other)
        response = self.post("logout_all")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(int(response.cookies["session_token"]["max-age"]), 0)
        for session in (first, second, third):
            session.refresh_from_db()
        self.assertIsNotNone(first.revoked_at)
        self.assertIsNotNone(second.revoked_at)
        self.assertIsNone(third.revoked_at)
        self.client.cookies["session_token"] = second_token
        self.assertEqual(self.get("me").status_code, 401)

    def test_firebase_rejection_overrides_valid_session(self):
        self.login()
        self.mock_verify.side_effect = ValueError("Token expired")
        self.assertEqual(self.get("me").status_code, 401)


@override_settings(**SESSION_TEST_SETTINGS)
class SessionConcurrencyTests(TransactionTestCase):
    def test_concurrent_create_session_same_auth_time_allows_only_one(self):
        user = User.objects.create_user(
            username="concurrent_alice",
            email="concurrent_alice@example.com",
            firebase_uid="uid_concurrent_alice",
        )
        claims = {
            "uid": user.firebase_uid,
            "auth_time": int(timezone.now().timestamp()) - 2,
        }
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait(timeout=5)
                SessionService().create_session(user, claims)
                with lock:
                    outcomes.append("ok")
            except AuthenticationFailed:
                with lock:
                    outcomes.append("rejected")
            except Exception as exc:
                with lock:
                    outcomes.append(f"error:{type(exc).__name__}:{exc}")
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(sorted(outcomes), ["ok", "rejected"])
        self.assertEqual(UserSession.objects.filter(user=user).count(), 1)

