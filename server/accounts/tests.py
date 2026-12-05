from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from accounts.models import UserProfile

User = get_user_model()


class UserModelTests(TestCase):
    def test_create_user_with_firebase_uid(self):
        """Verify user creation with email and firebase_uid."""
        user = User.objects.create_user(
            username="alice",
            email="alice@example.com",
            firebase_uid="firebase_uid_alice_123",
            password="securepassword123",
        )
        self.assertEqual(user.email, "alice@example.com")
        self.assertEqual(user.firebase_uid, "firebase_uid_alice_123")
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_staff)

    def test_user_profile_automatically_created_via_signal(self):
        """Verify post_save signal auto-creates UserProfile."""
        user = User.objects.create_user(
            username="bob",
            email="bob@example.com",
            firebase_uid="firebase_uid_bob_456",
        )
        self.assertTrue(hasattr(user, "profile"))
        self.assertIsInstance(user.profile, UserProfile)
        self.assertEqual(user.profile.user, user)

    def test_duplicate_firebase_uid_raises_integrity_error(self):
        """Verify firebase_uid uniqueness is enforced."""
        User.objects.create_user(
            username="user1",
            email="user1@example.com",
            firebase_uid="duplicate_uid",
        )
        with self.assertRaises(IntegrityError):
            User.objects.create_user(
                username="user2",
                email="user2@example.com",
                firebase_uid="duplicate_uid",
            )

    def test_duplicate_email_raises_integrity_error(self):
        """Verify email uniqueness is enforced."""
        User.objects.create_user(
            username="user_a",
            email="common@example.com",
            firebase_uid="uid_a",
        )
        with self.assertRaises(IntegrityError):
            User.objects.create_user(
                username="user_b",
                email="common@example.com",
                firebase_uid="uid_b",
            )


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
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 401)

    def test_get_current_user_and_profile(self):
        self.client.force_authenticate(user=self.user)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["email"], "alice@example.com")
        self.assertIn("profile", res.data)

    def test_patch_updates_user_profile_and_ignores_readonly_firebase_uid(self):
        self.client.force_authenticate(user=self.user)
        res = self.client.patch(
            self.url,
            {
                "first_name": "Alicia",
                "firebase_uid": "hacked_uid",
                "profile": {"bio": "Backend developer", "phone_number": "+15551234567"},
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.user.refresh_from_db()
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.first_name, "Alicia")
        self.assertEqual(self.user.firebase_uid, "uid_alice")
        self.assertEqual(self.user.profile.bio, "Backend developer")
        self.assertEqual(self.user.profile.phone_number, "+15551234567")

    def test_openapi_schema_and_docs_available(self):
        self.assertEqual(self.client.get(reverse("schema")).status_code, 200)
        self.assertEqual(self.client.get(reverse("swagger-ui")).status_code, 200)


class FirebaseAuthenticationTests(APITestCase):
    def setUp(self):
        self.url = reverse("current-user")

    @patch("accounts.authentication._ensure_firebase_app")
    @patch("accounts.authentication.firebase_auth.verify_id_token")
    def test_valid_token_auto_provisions_user_and_profile(self, mock_verify, _mock_app):
        mock_verify.return_value = {"uid": "fb_new_123", "email": "new@example.com"}
        res = self.client.get(self.url, HTTP_AUTHORIZATION="Bearer valid-token")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["email"], "new@example.com")
        self.assertEqual(res.data["firebase_uid"], "fb_new_123")
        user = User.objects.get(firebase_uid="fb_new_123")
        self.assertTrue(hasattr(user, "profile"))
        mock_verify.assert_called_once_with("valid-token", check_revoked=True)

    @patch("accounts.authentication._ensure_firebase_app")
    @patch("accounts.authentication.firebase_auth.verify_id_token")
    def test_invalid_or_expired_token_returns_401(self, mock_verify, _mock_app):
        mock_verify.side_effect = ValueError("Token expired")
        res = self.client.get(self.url, HTTP_AUTHORIZATION="Bearer bad-token")
        self.assertEqual(res.status_code, 401)

    @patch("accounts.authentication._ensure_firebase_app")
    @patch("accounts.authentication.firebase_auth.verify_id_token")
    def test_inactive_user_returns_401(self, mock_verify, _mock_app):
        User.objects.create_user(
            username="disabled@example.com",
            email="disabled@example.com",
            firebase_uid="fb_disabled",
            is_active=False,
        )
        mock_verify.return_value = {"uid": "fb_disabled", "email": "disabled@example.com"}
        res = self.client.get(self.url, HTTP_AUTHORIZATION="Bearer valid-token")
        self.assertEqual(res.status_code, 401)
