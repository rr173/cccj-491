from django.apps import AppConfig


class BatchConfig(AppConfig):
    name = "pontoon.batch"
    label = "batch"
    verbose_name = "Batch actions"
    default_auto_field = "django.db.models.AutoField"
