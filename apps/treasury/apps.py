from django.apps import AppConfig


class TreasuryConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.treasury"
    verbose_name = "خزانه‌داری"

    def ready(self) -> None:
        from apps.commerce.services import register_pre_reverse_validator
        from apps.treasury.allocations import ensure_no_active_allocations_on_invoice

        register_pre_reverse_validator(ensure_no_active_allocations_on_invoice)
