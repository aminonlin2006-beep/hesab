from django.contrib import admin

from apps.reporting.models import ImportBatch


@admin.register(ImportBatch)
class ImportBatchAdmin(admin.ModelAdmin):
    list_display = ("file_name", "business", "import_type", "status", "created_by", "created_at")
    list_filter = ("business", "import_type", "status")
    readonly_fields = ("file_sha256", "preview_summary", "result_report", "created_at", "committed_at")
