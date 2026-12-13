from datetime import datetime, timedelta, timezone as dt_timezone
import hashlib
import secrets

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from accounts.models import User, UserSession


class SessionService:
    def __init__(self, request=None):
        self.request = request

    def get_client_ip(self):
        if self.request is None:
            return None
        xff = self.request.META.get("HTTP_X_FORWARDED_FOR")
        return xff.split(",")[0].strip() if xff else self.request.META.get("REMOTE_ADDR")

    def get_user_agent(self):
        if self.request is None:
            return ""
        return self.request.META.get("HTTP_USER_AGENT", "")

    @transaction.atomic
    def create_session(self, user, decoded_token):
        session_user = User.objects.select_for_update().get(pk=user.pk)

        if session_user.firebase_uid != decoded_token.get("uid"):
            raise AuthenticationFailed("Firebase UID mismatch.")

        if not session_user.is_active:
            raise AuthenticationFailed("User account is disabled.")

        auth_time = decoded_token.get("auth_time")
        if auth_time is None:
            raise AuthenticationFailed("Authentication time not found in token.")
        if type(auth_time) is not int:
            raise AuthenticationFailed("Invalid authentication time.")

        now = timezone.now()
        leeway = getattr(settings, "SESSION_CLOCK_SKEW_LEEWAY", 5)
        time_difference = now.timestamp() - auth_time
        if time_difference < -leeway or time_difference > settings.SESSION_RECENT_AUTH_WINDOW:
            raise AuthenticationFailed("Authentication token is expired.")

        authenticated_at = datetime.fromtimestamp(auth_time, tz=dt_timezone.utc)
        if UserSession.objects.filter(
            user=session_user,
            authenticated_at=authenticated_at,
        ).exists():
            raise AuthenticationFailed(
                "Reauthentication is required. Please log in again."
            )

        session_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(session_token.encode()).hexdigest()
        try:
            new_session = UserSession.objects.create(
                user=session_user,
                token_hash=token_hash,
                authenticated_at=authenticated_at,
                last_activity_at=now,
                ip_address=self.get_client_ip(),
                user_agent=self.get_user_agent(),
                expires_at=now + timedelta(seconds=settings.SESSION_MAX_DURATION),
            )
        except IntegrityError:
            raise AuthenticationFailed(
                "Reauthentication is required. Please log in again."
            )
        return new_session, session_token

    def get_session(self, user, session_token, lock=False):
        if not session_token:
            raise AuthenticationFailed("Session token is required.")

        token_hash = hashlib.sha256(session_token.encode()).hexdigest()
        qs = UserSession.objects.select_for_update() if lock else UserSession.objects
        try:
            return qs.get(user=user, token_hash=token_hash)
        except UserSession.DoesNotExist:
            raise AuthenticationFailed("Invalid session token.")

    def validate_session(self, user, session_token, lock=False):
        session = self.get_session(user, session_token, lock=lock)

        if not user.is_active:
            raise AuthenticationFailed("User account is disabled.")
        if session.revoked_at is not None:
            raise AuthenticationFailed("Session has been revoked.")

        now = timezone.now()
        if now >= session.expires_at:
            raise AuthenticationFailed("Session has expired.")
        if now - session.last_activity_at >= timedelta(seconds=settings.SESSION_IDLE_TIMEOUT):
            raise AuthenticationFailed("Session has expired due to inactivity.")

        return session

    @transaction.atomic
    def update_activity(self, user, session_token):
        session = self.validate_session(user, session_token, lock=True)
        session.last_activity_at = timezone.now()
        session.save(update_fields=["last_activity_at"])
        return session

    @transaction.atomic
    def revoke_session(self, user, session_token):
        session = self.get_session(user, session_token, lock=True)
        if session.revoked_at is None:
            session.revoked_at = timezone.now()
            session.save(update_fields=["revoked_at"])
        return session

    def get_user_sessions(self, user):
        now = timezone.now()
        time_threshold = now - timedelta(seconds=settings.SESSION_IDLE_TIMEOUT)
        return UserSession.objects.filter(
            user=user,
            revoked_at__isnull=True,
            expires_at__gt=now,
            last_activity_at__gt=time_threshold,
        ).order_by("-created_at")

    @transaction.atomic
    def revoke_all_sessions(self, user):
        return UserSession.objects.filter(
            user=user,
            revoked_at__isnull=True,
        ).update(revoked_at=timezone.now())

    @classmethod
    def cleanup_expired_sessions(cls):
        """Delete inactive sessions old enough that replay-window protection no longer needs them."""
        now = timezone.now()
        idle_cutoff = now - timedelta(seconds=settings.SESSION_IDLE_TIMEOUT)
        replay_cutoff = now - timedelta(seconds=settings.SESSION_RECENT_AUTH_WINDOW)
        deleted, _ = UserSession.objects.filter(
            Q(revoked_at__isnull=False)
            | Q(expires_at__lte=now)
            | Q(last_activity_at__lte=idle_cutoff),
            authenticated_at__lt=replay_cutoff,
        ).delete()
        return deleted
