from django.urls import path, include
from rest_framework.routers import DefaultRouter

from .views import CurrentUserView, UserSessionViewSet

router = DefaultRouter()

router.register(
    "sessions",
    UserSessionViewSet,
    basename="sessions",
)

urlpatterns = [
    path("me/", CurrentUserView.as_view(), name="current-user"),
    path("", include(router.urls)),
]