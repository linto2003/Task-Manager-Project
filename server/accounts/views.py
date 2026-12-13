from django.conf import settings
from rest_framework import generics, permissions, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from accounts.permissions import HasValidSession
from accounts.serializers import UserSerializer, UserSessionSerializer
from accounts.services.session import SessionService


class CurrentUserView(generics.RetrieveUpdateAPIView):
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user


class UserSessionViewSet(viewsets.ViewSet):
    serializer_class = UserSessionSerializer

    def get_permissions(self):
        if self.action in ("create", "logout"):
            return [permissions.IsAuthenticated()]
        return [permissions.IsAuthenticated(), HasValidSession()]

    def create(self, request):
        session, session_token = SessionService(request).create_session(
            request.user,
            request.auth,
        )
        response = Response(UserSessionSerializer(session).data, status=201)
        response.set_cookie(
            key="session_token",
            value=session_token,
            httponly=True,
            secure=getattr(settings, "TEAMLINK_SESSION_COOKIE_SECURE", not settings.DEBUG),
            samesite="Lax",
            max_age=settings.SESSION_MAX_DURATION,
        )
        return response

    def list(self, request):
        sessions = SessionService(request).get_user_sessions(request.user)
        return Response(UserSessionSerializer(sessions, many=True).data)

    @action(detail=False, methods=["get"])
    def current(self, request):
        return Response(UserSessionSerializer(request.teamlink_session).data)

    @action(detail=False, methods=["post"])
    def activity(self, request):
        SessionService(request).update_activity(
            request.user,
            request.COOKIES.get("session_token"),
        )
        return Response({"detail": "Session activity updated."})

    @action(detail=False, methods=["post"])
    def logout(self, request):
        SessionService(request).revoke_session(
            request.user,
            request.COOKIES.get("session_token"),
        )
        response = Response({"detail": "Logged out successfully."})
        response.delete_cookie("session_token", samesite="Lax")
        return response

    @action(detail=False, methods=["post"], url_path="logout-all")
    def logout_all(self, request):
        SessionService(request).revoke_all_sessions(request.user)
        response = Response({"detail": "Logged out from all sessions successfully."})
        response.delete_cookie("session_token", samesite="Lax")
        return response
