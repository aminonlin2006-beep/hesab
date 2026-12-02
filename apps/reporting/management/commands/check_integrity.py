"""Management command: python manage.py check_integrity."""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from apps.core.models import Business
from apps.reporting.integrity import check_integrity


class Command(BaseCommand):
    help = "Verify all 7 Fix-00 financial invariants across businesses."

    def add_arguments(self, parser):
        parser.add_argument(
            "--business-id",
            type=int,
            default=None,
            help="Optional Business ID to check only a single business.",
        )

    def handle(self, *args, **options):
        qs = Business.objects.all().order_by("id")
        if options["business_id"] is not None:
            qs = qs.filter(pk=options["business_id"])

        total_errors = 0
        businesses = list(qs)
        for biz in businesses:
            errs = check_integrity(biz)
            if errs:
                total_errors += len(errs)
                self.stderr.write(self.style.ERROR(f"Business #{biz.id} ({biz.name}): {len(errs)} error(s)"))
                for e in errs:
                    self.stderr.write(f"  - {e}")
            else:
                self.stdout.write(self.style.SUCCESS(f"Business #{biz.id} ({biz.name}): OK"))

        if total_errors:
            raise CommandError(f"Integrity check failed with {total_errors} error(s).")
        self.stdout.write(self.style.SUCCESS(f"All {len(businesses)} business(es) passed integrity checks."))
