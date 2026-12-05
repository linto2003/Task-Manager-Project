from pathlib import Path

import firebase_admin
from django.conf import settings
from django.contrib.auth import get_user_model
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from firebase_admin import auth as firebase_auth
from firebase_admin import credentials
from rest_framework import authentication, exceptions

User = get_user_model()


def _ensure_firebase_app():
    if firebase_admin._apps:
        return
    cred_path = getattr(settings, "FIREBASE_CREDENTIALS_PATH", "")
    if not cred_path:
        raise exceptions.AuthenticationFailed("Firebase credentials are not configured.")
    resolved = Path(cred_path)
    if not resolved.is_absolute():
        resolved = Path(settings.BASE_DIR) / resolved
    if not resolved.exists():
        raise exceptions.AuthenticationFailed("Firebase credentials file not found.")
    firebase_admin.initialize_app(credentials.Certificate(str(resolved)))


class FirebaseAuthentication(authentication.BaseAuthentication):
    """Verify Firebase Bearer ID token and resolve or auto-provision the local User."""

    keyword = "Bearer"

    def authenticate_header(self, request):
        return self.keyword

    def authenticate(self, request):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith(f"{self.keyword} "):
            return None

        id_token = auth_header[len(self.keyword) + 1:].strip()
        if not id_token:
            raise exceptions.AuthenticationFailed("Empty Firebase token.")

        _ensure_firebase_app()
        try:
            decoded = firebase_auth.verify_id_token(id_token, check_revoked=True)
        except Exception as exc:
            raise exceptions.AuthenticationFailed(f"Invalid Firebase token: {exc}")

        uid = decoded.get("uid")
        email = decoded.get("email")
        if not uid or not email:
            raise exceptions.AuthenticationFailed("Firebase token missing uid or email.")

        user, _ = User.objects.get_or_create(
            firebase_uid=uid,
            defaults={"email": email, "username": email, "is_active": True},
        )
        if not user.is_active:
            raise exceptions.AuthenticationFailed("User account is disabled.")

        return (user, decoded)


class FirebaseAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = "accounts.authentication.FirebaseAuthentication"
    name = "FirebaseBearerAuth"

    def get_security_definition(self, auto_schema):
        return {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "Firebase JWT",
        }
