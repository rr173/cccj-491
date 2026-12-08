from django.urls import path

from . import views


urlpatterns = [
    path(
        "batch-edit-translations/",
        views.batch_edit_translations,
        name="pontoon.batch.edit.translations",
    ),
    path(
        "batch-pretranslate-status/",
        views.batch_pretranslate_status,
        name="pontoon.batch.pretranslate.status",
    ),
    path(
        "batch-rollback-preview/",
        views.batch_rollback_preview,
        name="pontoon.batch.rollback.preview",
    ),
    path(
        "batch-rollback-execute/",
        views.batch_rollback_execute,
        name="pontoon.batch.rollback.execute",
    ),
    path(
        "batch-replace-batches/",
        views.batch_replace_batches,
        name="pontoon.batch.replace.batches",
    ),
]
