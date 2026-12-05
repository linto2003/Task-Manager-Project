from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from .models import User, UserProfile


class UserProfileInline(admin.StackedInline):
    model = UserProfile
    can_delete = False
    verbose_name_plural = "Profile Details"


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    inlines = [UserProfileInline]
    list_display = ["username", "email", "firebase_uid", "is_staff", "is_active"]
    search_fields = ["username", "email", "firebase_uid"]

    # Show firebase_uid in user edit fieldsets
    fieldsets = BaseUserAdmin.fieldsets + (
        ("Firebase Info", {"fields": ("firebase_uid",)}),
    )
    add_fieldsets = BaseUserAdmin.add_fieldsets + (
        ("Firebase Info", {"fields": ("firebase_uid",)}),
    )


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ["user", "phone_number", "avatar_url", "created_at"]
    search_fields = ["user__email", "user__username", "phone_number"]
