from django.apps import AppConfig


class PayrollConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.payroll"
    verbose_name = "حقوق و دستمزد"

    def ready(self) -> None:
        from apps.core.modules import ModuleSpec, register_module

        register_module(
            ModuleSpec(
                id="payroll",
                label="حقوق و دستمزد",
                nav_sections=[
                    {
                        "id": "payroll",
                        "label": "حقوق و دستمزد",
                        "color": "#4F46E5",
                        "tint": "#E0E7FF",
                        "dark": "#4338CA",
                        "icon": "wallet",
                        "items": [
                            {"label": "لیست حقوق ماهانه", "url_name": "payroll:run_list", "query": "", "perm": "manage_settings", "icon": "list"},
                            {"label": "کارمندان", "url_name": "payroll:employee_list", "query": "", "perm": "manage_settings", "icon": "users"},
                            {"label": "کارمند جدید", "url_name": "payroll:employee_create", "query": "", "perm": "manage_settings", "icon": "doc"},
                        ],
                    }
                ],
                doc_types=[("payroll_run", "لیست حقوق", "payroll:run_detail")],
            )
        )
