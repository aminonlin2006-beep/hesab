from django.apps import AppConfig


class AssistantConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.assistant"
    verbose_name = "دستیار هوشمند"

    def ready(self) -> None:
        from apps.core.modules import ModuleSpec, register_module

        register_module(
            ModuleSpec(
                id="ai_assistant",
                label="دستیار هوشمند",
                nav_sections=[
                    {
                        "id": "ai_assistant",
                        "label": "دستیار هوشمند",
                        "color": "#4F46E5",
                        "tint": "#E0E7FF",
                        "dark": "#4338CA",
                        "icon": "sparkle",
                        "items": [
                            {"label": "پیش‌فاکتور از متن", "url_name": "assistant:draft_create", "query": "", "perm": "post_document", "icon": "doc"},
                            {"label": "پیش‌نویس‌ها", "url_name": "assistant:draft_list", "query": "", "perm": "post_document", "icon": "list"},
                        ],
                    }
                ],
            )
        )
