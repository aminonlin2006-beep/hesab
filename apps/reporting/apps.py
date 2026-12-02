from django.apps import AppConfig


class ReportingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.reporting"
    verbose_name = "گزارش‌ها"

    def ready(self) -> None:
        from apps.ledger.services import register_source_parity_checker
        from apps.reporting.integrity import assert_source_parity

        register_source_parity_checker(assert_source_parity)
