"""Delete the OAuth clients that nobody approved (SPEC.md section 8).

Registration is open to anyone, so `McpClient` rows with no grant collect over
time: a client that registered and never came back, a user who closed the
consent page, a stranger who tried the endpoint. This command deletes them.

A client with a grant is never deleted, not even when the grant is revoked or
expired, because the grant is the audit record of who approved what.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from django_admin_fastmcp.models import McpClient


class Command(BaseCommand):
    help = "Delete the OAuth clients that have no grant and are older than --days."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=30,
            help=(
                "Delete clients registered more than this number of days ago. Default 30. "
                "A client that registered and was not approved yet must register again "
                "after it is deleted, so keep a margin."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List the clients and delete nothing.",
        )

    def handle(self, *args, **options):
        days = options["days"]
        if days < 0:
            raise CommandError("--days must be 0 or more")

        cutoff = timezone.now() - timedelta(days=days)
        stale = McpClient.objects.filter(tokens__isnull=True, created_at__lt=cutoff)

        if options["dry_run"]:
            for client in stale.order_by("created_at"):
                # repr, because the name and the addresses are a stranger's text.
                self.stdout.write(
                    f"{client.created_at:%Y-%m-%d %H:%M} {client.client_id} "
                    f"{client.name!r} {client.redirect_uris!r}"
                )
            self.stdout.write(f"{stale.count()} client(s) with no grant, nothing deleted.")
            return

        count = stale.count()
        stale.delete()
        self.stdout.write(f"Deleted {count} client(s) with no grant.")
