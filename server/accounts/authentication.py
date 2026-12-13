import logging
import uuid
from pathlib import Path

import firebase_admin
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.db import IntegrityError, transaction
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from firebase_admin import auth as firebase_auth
from firebase_admin import credentials
from rest_framework import authentication, exceptions

logger = logging.getLogger(__name__)
User = get_user_model()


def _ensure_firebase_app():
    try:
        return firebase_admin.get_app()
    except ValueError:
        pass

    cred_path = getattr(settings, "FIREBASE_CREDENTIALS_PATH", "")
    if not cred_path:
        raise exceptions.AuthenticationFailed("Firebase credentials are not configured.")

    resolved = Path(cred_path)
    if not resolved.is_absolute():
        resolved = Path(settings.BASE_DIR) / resolved
    if not resolved.is_file():
        raise exceptions.AuthenticationFailed("Firebase credentials file not found.")

    try:
        return firebase_admin.initialize_app(credentials.Certificate(str(resolved)))
    except ValueError:
        return firebase_admin.get_app()


class FirebaseAuthentication(authentication.BaseAuthentication):
    """Verify Firebase tokens and synchronize local user identity."""

    keyword = "Bearer"

    def authenticate_header(self, request):
        return self.keyword

    def authenticate(self, request):
        auth_header = authentication.get_authorization_header(request).split()
        if not auth_header or auth_header[0].lower() != b"bearer":
            return None
        if len(auth_header) != 2:
            raise exceptions.AuthenticationFailed("Invalid authorization header.")

        try:
            id_token = auth_header[1].decode("ascii")
        except UnicodeDecodeError:
            raise exceptions.AuthenticationFailed("Invalid authorization token.")

        try:
            _ensure_firebase_app()
            decoded = firebase_auth.verify_id_token(id_token, check_revoked=True)
            uid = decoded["uid"]
            # ponytail: per-request get_user() keeps email/disabled instant; drop to decoded claims if Firebase rate limits hit
            firebase_user = firebase_auth.get_user(uid)
        except Exception:
            logger.exception("Firebase authentication failed.")
            raise exceptions.AuthenticationFailed("Authentication failed.")

        email = firebase_user.email
        if firebase_user.disabled:
            raise exceptions.AuthenticationFailed("Firebase account is disabled.")
        if not email:
            raise exceptions.AuthenticationFailed("Firebase account has no email address.")
        if not firebase_user.email_verified:
            raise exceptions.AuthenticationFailed("Firebase email is not verified.")

        try:
            with transaction.atomic():
                # ponytail: row lock on every auth request; fast-path read before locking if concurrent user throughput matters
                user, _ = User.objects.select_for_update().get_or_create(
                    firebase_uid=uid,
                    defaults={
                        "email": email,
                        "username": f"user_{uuid.uuid4().hex}",
                        "password": make_password(None),
                        "is_active": True,
                    },
                )
                if not user.is_active:
                    raise exceptions.AuthenticationFailed("User account is disabled.")
                if user.email != email:
                    user.email = email
                    user.save(update_fields=["email"])
        except IntegrityError:
            logger.warning("Local identity conflict during Firebase authentication.")
            raise exceptions.AuthenticationFailed("Account identity conflict. Contact support.")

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
