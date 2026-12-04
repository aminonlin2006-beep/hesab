from django.apps import AppConfig


class TreasuryConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.treasury"
    verbose_name = "دریافت و پرداخت"

    def ready(self) -> None:
        from apps.commerce.services import (
            register_post_return_hook,
            register_post_return_reverse_hook,
            register_pre_reverse_validator,
        )
        from apps.commerce.views import register_invoice_detail_context_hook
        from apps.treasury.allocations import (
            auto_allocate_return,
            ensure_no_active_allocations_on_invoice,
            release_return_self_allocation,
        )
        from apps.treasury.views import build_invoice_settlement_context, build_return_invoice_detail_context

        register_pre_reverse_validator(ensure_no_active_allocations_on_invoice)
        register_post_return_hook(auto_allocate_return)
        register_post_return_reverse_hook(release_return_self_allocation)
        register_invoice_detail_context_hook(build_return_invoice_detail_context)
        register_invoice_detail_context_hook(build_invoice_settlement_context)

        # Batch 3: FIFO auto-settlement listens to document events (apps.core.events).
        from apps.treasury.autosettle import connect as connect_autosettle

        connect_autosettle()
