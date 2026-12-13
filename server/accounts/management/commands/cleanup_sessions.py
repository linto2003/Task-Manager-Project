from django.core.management.base import BaseCommand

from accounts.services.session import SessionService


class Command(BaseCommand):
    help = "Delete expired, idle, and revoked sessions outside the replay-protection window."

    def handle(self, *args, **options):
        deleted = SessionService.cleanup_expired_sessions()
        self.stdout.write(self.style.SUCCESS(f"Deleted {deleted} expired session(s)."))
