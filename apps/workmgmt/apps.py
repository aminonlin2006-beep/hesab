from django.apps import AppConfig


class WorkmgmtConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.workmgmt"
    verbose_name = "مدیریت کار و کارگر"

    def ready(self) -> None:
        from apps.core.modules import ModuleSpec, register_module

        register_module(
            ModuleSpec(
                id="work_management",
                label="مدیریت کار و کارگر",
                permissions={
                    "work_manage": "مدیریت برنامهٔ کار و تأیید کارکرد",
                    "work_supervise": "سرکارگری و ثبت انجام کارهای خودش",
                },
                nav_sections=[
                    {
                        "id": "work_management",
                        "after": "people",
                        "label": "کار و کارگر",
                        "color": "#4F46E5",
                        "tint": "#E0E7FF",
                        "dark": "#4338CA",
                        "icon": "clipboard",
                        "items": [
                            {"label": "کارهای امروز", "url_name": "workmgmt:plan_list", "query": "", "perm": "work_supervise", "perm_any": ["work_manage", "manage_settings"], "icon": "list"},
                            {"label": "برنامهٔ کار جدید", "url_name": "workmgmt:plan_create", "query": "", "perm": "manage_settings", "icon": "doc"},
                            {"label": "گزارش هزینهٔ دستمزد", "url_name": "workmgmt:cost_report", "query": "", "perm": "manage_settings", "icon": "list"},
                        ],
                    }
                ],
            )
        )
