
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from accounts.models import UserProfile


User = get_user_model()


# =========================================================
# 1. USER MODEL TESTS
# =========================================================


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


# =========================================================
# 2. CURRENT USER API TESTS
# =========================================================


class CurrentUserAPITests(APITestCase):

    def setUp(self):

        self.url = reverse("current-user")

        self.user = User.objects.create_user(
            username="alice",
            email="alice@example.com",
            firebase_uid="uid_alice",
            first_name="Alice",
        )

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


# =========================================================
# 3. FIREBASE AUTHENTICATION TESTS
# =========================================================


class FirebaseAuthenticationTests(APITestCase):

    def setUp(self):

        self.url = reverse("current-user")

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
