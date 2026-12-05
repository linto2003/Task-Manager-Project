from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver
from commons.models import TimestampedModel


class User(AbstractUser):
    """
    Core User model extending AbstractUser.
    Responsible for identity, authentication, and tenant relationships.
    """
    firebase_uid = models.CharField(
        max_length=128,
        unique=True,
        db_index=True,
        help_text="Unique UID from Firebase Authentication",
    )
    email = models.EmailField(
        max_length=254,
        unique=True,
        db_index=True,
        help_text="Primary email address used for contact and login",
    )

    # Email is mandatory when creating superusers via CLI
    REQUIRED_FIELDS = ["email"]

    def __str__(self):
        return self.email or self.username


class UserProfile(TimestampedModel):
    """
    Auxiliary presentation metadata.
    Separated from the auth model to keep User lean.
    """
    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="profile",
    )
    avatar_url = models.URLField(
        max_length=500,
        blank=True,
        null=True,
        help_text="Direct URL to avatar image (e.g., from Firebase / Google OAuth photoURL)",
    )
    phone_number = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        help_text="Contact phone number (supports international format with country code)",
    )
    bio = models.TextField(
        blank=True,
        default="",
        help_text="Short user biography or headline",
    )

    def __str__(self):
        return f"Profile of {self.user.email}"


@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.create(user=instance)