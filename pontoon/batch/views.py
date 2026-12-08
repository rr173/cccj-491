import logging

from typing import cast

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_GET, require_POST

from pontoon.base.models import (
    Entity,
    Locale,
    Project,
    TranslatedResource,
    TranslationMemoryEntry,
)
from pontoon.base.models.translation import Translation, TranslationQuerySet
from pontoon.base.services import readonly_exists
from pontoon.base.user_utils import can_pretranslate, can_translate
from pontoon.base.utils import require_AJAX
from pontoon.batch import forms
from pontoon.batch.actions import (
    approve_translations,
    copy_translation_from_locale,
    reject_translations,
    replace_translations,
)
from pontoon.batch.models import ReplaceBatch, RollbackPreview
from pontoon.batch.rollback import (
    RollbackSelectionError,
    create_rollback_preview,
    execute_rollback,
    preview_payload,
    record_replace_batch,
)
from pontoon.batch.tasks import batch_pretranslate_task


log = logging.getLogger(__name__)


def update_translation_memory(changed_translation_pks, project, locale):
    """Update translation memory for a list of translations."""
    memory_entries = [
        TranslationMemoryEntry(
            source=t.tm_source,
            target=t.tm_target,
            locale=locale,
            entity=t.entity,
            translation=t,
            project=project,
        )
        for t in (
            Translation.objects.filter(pk__in=changed_translation_pks).prefetch_related(
                "entity__resource"
            )
        )
    ]
    TranslationMemoryEntry.objects.bulk_create(memory_entries)


@login_required(redirect_field_name="", login_url="/403")
@require_POST
@require_AJAX
@transaction.atomic
def batch_edit_translations(request):
    """Perform an action on a list of translations.

    Available actions are defined in `ACTIONS_FN_MAP`. Arguments to this view
    are defined in `models.BatchActionsForm`.

    """
    form = forms.BatchActionsForm(request.POST)
    if not form.is_valid():
        return JsonResponse(
            {
                "status": False,
                "message": f"{form.errors.as_json(escape_html=True)}",
            },
            status=400,
        )

    locale = get_object_or_404(Locale, code=form.cleaned_data["locale"])
    entities = Entity.objects.filter(pk__in=form.cleaned_data["entities"])

    if not entities.exists():
        return JsonResponse({"count": 0})

    # Batch editing is only available to translators. Check if user has
    # translate permissions for all of the projects in passed entities.
    # Also make sure projects are not enabled in read-only mode for a locale.
    projects_pk = entities.values_list("resource__project__pk", flat=True)
    projects = list(Project.objects.filter(pk__in=projects_pk.distinct()))
    user = request.user

    for project in projects:
        if not can_translate(request.user, project, locale) or readonly_exists(
            projects, locale
        ):
            return JsonResponse(
                {
                    "status": False,
                    "message": "Forbidden: You don't have permission for batch editing.",
                },
                status=403,
            )

    # Reversible replace batches are scoped to one project + one locale and
    # to the explicitly selected entries. The batch UI always operates in
    # that scope; reject mixed-project replace calls instead of recording a
    # batch that cannot be rolled back as a unit.
    is_replace = form.cleaned_data["action"] == "replace"
    if is_replace and len(projects) != 1:
        return JsonResponse(
            {
                "status": False,
                "message": (
                    "Replace batches support explicitly selected entries from a "
                    "single project and locale."
                ),
            },
            status=400,
        )
    batch_project = projects[0] if len(projects) == 1 else None

    translations = cast(
        TranslationQuerySet,
        Translation.objects.filter(active=True, locale=locale, entity__in=entities),
    )

    # Execute the actual action.
    replace_batch = None
    match form.cleaned_data["action"]:
        case "approve":
            action_status = approve_translations(user, locale, translations)
        case "copy_from_locale":
            action_status = copy_translation_from_locale(
                user, locale, entities, form.cleaned_data["other_locale"]
            )
        case "pretranslate":
            if not can_pretranslate(user):
                return JsonResponse(
                    {
                        "status": False,
                        "message": "Forbidden: You don't have permission for batch pretranslation.",
                    },
                    status=403,
                )
            if not locale.google_translate_code:
                return JsonResponse(
                    {
                        "status": False,
                        "message": "Pretranslation is not supported for this locale.",
                    },
                    status=400,
                )
            lock_name = f"batch_pretranslate_{locale.pk}"
            if not cache.add(lock_name, True, timeout=settings.SYNC_TASK_TIMEOUT):
                return JsonResponse(
                    {
                        "status": False,
                        "message": "Pretranslation is already running for this locale.",
                    },
                    status=409,
                )
            cache.delete(f"{lock_name}_result")
            batch_pretranslate_task.delay(
                user.pk, locale.pk, list(entities.values_list("pk", flat=True))
            )
            return JsonResponse({"status": "started"})
        case "reject":
            action_status = reject_translations(user, locale, entities)
        case "replace":
            action_status = replace_translations(
                user,
                locale,
                translations,
                form.cleaned_data["find"],
                form.cleaned_data["replace"],
            )
            # Record the reversible batch and every selected entry's outcome
            # (applied / unchanged / check-failed). This is the only place
            # batches are created; historical replacements are not inferred.
            replace_batch = record_replace_batch(
                user=user,
                locale=locale,
                project=batch_project,
                entity_pks=form.cleaned_data["entities"],
                find=form.cleaned_data["find"],
                replace=form.cleaned_data["replace"],
                records=action_status.get("replace_records", []),
            )
            action_status["batch_id"] = replace_batch.pk
            action_status["batch_uuid"] = str(replace_batch.uuid)
        case _:
            return JsonResponse(
                {"status": False, "message": "Unsupported action"},
                status=400,
            )

    if action_status.get("error"):
        return JsonResponse(action_status)

    invalid_translation_count = len(action_status.get("invalid_translation_pks", []))
    batch_response = (
        {
            "batch_id": action_status.get("batch_id"),
            "batch_uuid": action_status.get("batch_uuid"),
        }
        if replace_batch is not None
        else {}
    )

    if action_status["count"] == 0:
        return JsonResponse(
            {
                "count": 0,
                "invalid_translation_count": invalid_translation_count,
                "badge_update": action_status["badge_update"],
                **batch_response,
            }
        )

    tr_pks = [tr.pk for tr in action_status["translated_resources"]]
    TranslatedResource.objects.filter(pk__in=tr_pks).calculate_stats()

    # Mark translations as changed
    translations.bulk_mark_changed()

    # Reset term translations for entities belonging to the Terminology project
    changed_entity_pks = [entity.pk for entity in action_status["changed_entities"]]
    terminology_entities = Entity.objects.filter(
        pk__in=changed_entity_pks,
        resource__project__slug="terminology",
    )

    for e in terminology_entities:
        e.reset_term_translation(locale)

    # Update latest translation.
    if action_status["latest_translation_pk"]:
        Translation.objects.get(
            pk=action_status["latest_translation_pk"]
        ).update_latest_translation()

    update_translation_memory(action_status["changed_translation_pks"], project, locale)

    return JsonResponse(
        {
            "count": action_status["count"],
            "invalid_translation_count": invalid_translation_count,
            "badge_update": action_status["badge_update"],
            **batch_response,
        }
    )


def _check_rollback_permission(request, batch: ReplaceBatch):
    """Return a 403 JsonResponse when the user may not roll this batch back."""
    user = request.user
    if not can_translate(user, batch.project, batch.locale) or readonly_exists(
        [batch.project], batch.locale
    ):
        return JsonResponse(
            {
                "status": False,
                "message": "Forbidden: You don't have permission to roll back this batch.",
            },
            status=403,
        )
    return None


@login_required(redirect_field_name="", login_url="/403")
@require_POST
@require_AJAX
def batch_rollback_preview(request):
    """Compute a rollback preview for a recorded replace batch.

    POST parameters:
        batch: id of the ReplaceBatch
        entities: optional comma-separated entity ids to narrow the
            rollback to an explicit subset of the batch

    Returns a fingerprinted preview token plus per-item eligibility and
    skip reasons. The token is consumed by ``batch_rollback_execute``.
    """
    form = forms.RollbackPreviewForm(request.POST)
    if not form.is_valid():
        return JsonResponse(
            {
                "status": False,
                "message": f"{form.errors.as_json(escape_html=True)}",
            },
            status=400,
        )

    batch = get_object_or_404(ReplaceBatch, pk=form.cleaned_data["batch"])
    forbidden = _check_rollback_permission(request, batch)
    if forbidden is not None:
        return forbidden

    try:
        preview = create_rollback_preview(
            batch,
            request.user,
            entity_pks=form.cleaned_data["entities"] or None,
        )
    except RollbackSelectionError as error:
        return JsonResponse(
            {
                "status": False,
                "code": "selection_invalid",
                "message": (
                    "Some selected entries do not belong to this batch: "
                    f"{', '.join(str(pk) for pk in error.missing_entity_pks)}"
                ),
            },
            status=400,
        )

    return JsonResponse(preview_payload(preview))


@login_required(redirect_field_name="", login_url="/403")
@require_POST
@require_AJAX
@transaction.atomic
def batch_rollback_execute(request):
    """Execute a rollback preview.

    POST parameters:
        preview_token: UUID token returned by the preview endpoint

    A plan that drifted since preview is rejected with 409 and a fresh
    preview payload (``preview``) so the caller can re-preview. Repeating
    the same successful token replays the original result.
    """
    form = forms.RollbackExecuteForm(request.POST)
    if not form.is_valid():
        return JsonResponse(
            {
                "status": False,
                "message": f"{form.errors.as_json(escape_html=True)}",
            },
            status=400,
        )

    # UUIDField validation guarantees a valid uuid; look up the token.
    preview = get_object_or_404(
        RollbackPreview, token=form.cleaned_data["preview_token"]
    )
    forbidden = _check_rollback_permission(request, preview.batch)
    if forbidden is not None:
        return forbidden

    result = execute_rollback(request.user, preview)
    if result.get("stale"):
        return JsonResponse(
            {
                "status": False,
                "code": "preview_stale",
                "message": (
                    "The batch entries changed after the preview. "
                    "Please review the new preview and confirm again."
                ),
                "preview": result["preview"],
            },
            status=409,
        )

    return JsonResponse(result)


@login_required(redirect_field_name="", login_url="/403")
@require_GET
@require_AJAX
def batch_replace_batches(request):
    """List recent replace batches for a project + locale.

    Query parameters:
        project: Project id
        locale: Locale code

    Only batches the current user can translate in the project/locale are
    returned. This is the discovery endpoint for the rollback UI.
    """
    project_pk = request.GET.get("project")
    locale_code = request.GET.get("locale")
    if not project_pk or not locale_code:
        return JsonResponse(
            {"status": False, "message": "Both 'project' and 'locale' are required."},
            status=400,
        )

    project = get_object_or_404(Project, pk=project_pk)
    locale = get_object_or_404(Locale, code=locale_code)
    permission_error = _check_rollback_permission(
        request, ReplaceBatch(project=project, locale=locale)
    )
    if permission_error is not None:
        return permission_error

    batches = (
        ReplaceBatch.objects.filter(project=project, locale=locale)
        .select_related("user", "rollback_user")
        .prefetch_related("items")[:50]
    )
    data = []
    for batch in batches:
        items = batch.items.all()
        counts = {"applied": 0, "unchanged": 0, "check_failed": 0}
        rollback_counts = {"pending": 0, "rolled_back": 0, "skipped": 0}
        for item in items:
            counts[item.outcome] = counts.get(item.outcome, 0) + 1
            rollback_counts[item.rollback_status] = (
                rollback_counts.get(item.rollback_status, 0) + 1
            )
        data.append(
            {
                "id": batch.pk,
                "uuid": str(batch.uuid),
                "find": batch.find,
                "replace": batch.replace,
                "status": batch.status,
                "created_at": batch.created_at.isoformat(),
                "user": batch.user.username if batch.user else None,
                "item_counts": counts,
                "rollback_counts": rollback_counts,
            }
        )
    return JsonResponse({"status": True, "batches": data})


@login_required(redirect_field_name="", login_url="/403")
@require_GET
@require_AJAX
def batch_pretranslate_status(request):
    """Report whether batch pretranslation is running for a locale."""
    locale = get_object_or_404(Locale, code=request.GET.get("locale"))
    lock_name = f"batch_pretranslate_{locale.pk}"
    return JsonResponse(
        {
            "in_progress": cache.get(lock_name) is not None,
            "result": cache.get(f"{lock_name}_result"),
        }
    )
