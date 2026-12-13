from rest_framework.permissions import BasePermission
from accounts.services.session import SessionService


class HasValidSession(BasePermission):

    def has_permission(self, request, view):

        session_token = request.COOKIES.get("session_token")

        request.teamlink_session = SessionService(
            request
        ).validate_session(request.user, session_token)

        return True