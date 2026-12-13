from django.apps import AppConfig


class ProductionConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.production"
    verbose_name = "تولید و بهای تمام‌شده"

    def ready(self) -> None:
        from apps.core.modules import ModuleSpec, register_module

        register_module(
            ModuleSpec(
                id="production",
                label="تولید و بهای تمام‌شده",
                nav_sections=[
                    {
                        "id": "production",
                        "label": "تولید و بهای تمام‌شده",
                        "color": "#4F46E5",
                        "tint": "#E0E7FF",
                        "dark": "#4338CA",
                        "icon": "factory",
                        "items": [
                            {"label": "کارت‌های تولید", "url_name": "production:order_list", "query": "", "perm": "manage_settings", "icon": "list"},
                            {"label": "کارت تولید جدید", "url_name": "production:order_create", "query": "", "perm": "manage_settings", "icon": "doc"},
                            {"label": "فرمول‌های ساخت", "url_name": "production:bom_list", "query": "", "perm": "manage_settings", "icon": "list"},
                            {"label": "فرمول ساخت جدید", "url_name": "production:bom_create", "query": "", "perm": "manage_settings", "icon": "doc"},
                            {"label": "ایستگاه‌های کاری", "url_name": "production:workstation_list", "query": "", "perm": "manage_settings", "icon": "list"},
                            {"label": "برنامه‌ریزی مواد", "url_name": "production:mrp", "query": "", "perm": "manage_settings", "icon": "list"},
                        ],
                    }
                ],
                doc_types=[("production_order", "کارت تولید", "production:order_detail")],
            )
        )
