"""Rollback planning and execution for reversible replace batches.

The service implements the safety rules of the rollback feature:

* Only batches recorded by the new replace entry are rollback candidates;
  historical replacements are never inferred.
* Rollback is scoped to one project + one locale and to the explicitly
  selected batch items (a subset is a partial rollback).
* An applied item is restored only when nothing after the batch changed the
  current translation's content or review state. Later edits/reviews count
  as later work even if they reproduce the old literal and status exactly;
  such items are skipped with a per-item reason.
* Deleted/rebuilt source entries and changed source strings are never
  restored. Routine outbound Git sync (DB -> repo) does not change
  translation state and therefore does not affect eligibility.
* Preview produces a fingerprinted token; execution recomputes the plan and
  refuses (HTTP 409) when the live state drifted from the preview.
* A successful confirmation is idempotent: repeating the same token
  returns the stored result.
* Restoration creates a new Translation revision (append-only history)
  carrying the pre-batch content and review state, goes through the normal
  Translation save side effects (stats, TM, ChangedEntityLocale, latest
  translation, terminology), so subsequent queries, TM, stats and Git sync
  stay consistent with the retained translations.
"""

import hashlib
import json
import logging

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from pontoon.actionlog.models import ActionLog
from pontoon.actionlog.utils import log_action
from pontoon.base.models import (
    Entity,
    TranslatedResource,
    Translation,
    TranslationMemoryEntry,
)
from pontoon.batch.models import (
    BatchRollback,
    BatchRollbackItem,
    ReplaceBatch,
    ReplaceBatchItem,
    RollbackPreview,
)
from pontoon.batch.snapshots import (
    parse_snapshot_datetime,
    review_state_fingerprint,
    translation_snapshot,
)


logger = logging.getLogger(__name__)


# Stable, API-facing skip reason codes.
REASON_ITEM_UNCHANGED = "item_unchanged"
REASON_ITEM_CHECK_FAILED = "item_check_failed"
REASON_ALREADY_ROLLED_BACK = "already_rolled_back"
REASON_SOURCE_DELETED = "source_deleted"
REASON_SOURCE_REBUILT = "source_rebuilt"
REASON_SOURCE_CHANGED = "source_changed"
REASON_LATER_EDIT = "later_edit"
REASON_LATER_REVIEW = "later_review"
REASON_CURRENT_MISSING = "current_missing"
REASON_CONCURRENT_CHANGE = "concurrent_change"
REASON_SELECTION_INVALID = "selection_invalid"

REASON_MESSAGES = {
    REASON_ITEM_UNCHANGED: "该条目在批次替换中未发生变化，无需撤回。",
    REASON_ITEM_CHECK_FAILED: "该条目当时未通过格式检查，批次未修改它，无需撤回。",
    REASON_ALREADY_ROLLED_BACK: "该条目已由之前的撤回恢复。",
    REASON_SOURCE_DELETED: "源条目已删除或已作废，不能恢复。",
    REASON_SOURCE_REBUILT: "源条目被删除后以相同键重建，不能恢复旧译文。",
    REASON_SOURCE_CHANGED: "源文在批次之后发生了变化，不能恢复旧译文。",
    REASON_LATER_EDIT: "批次之后有新的译文定稿；保留后来的结果，不覆盖。",
    REASON_LATER_REVIEW: "批次之后该译文的评审状态被修改；保留后来的评审结果。",
    REASON_CURRENT_MISSING: "当前译文已不存在，无法核对撤回资格。",
    REASON_CONCURRENT_CHANGE: "执行期间条目发生了变化，已跳过；请重新预览。",
    REASON_SELECTION_INVALID: "选择的条目不属于该批次。",
}


# Action log types that represent a change of translation content or review
# state. The batch's own log ids are excluded per item.
LIFECYCLE_LOG_TYPES = (
    ActionLog.ActionType.TRANSLATION_CREATED,
    ActionLog.ActionType.TRANSLATION_DELETED,
    ActionLog.ActionType.TRANSLATION_APPROVED,
    ActionLog.ActionType.TRANSLATION_UNAPPROVED,
    ActionLog.ActionType.TRANSLATION_REJECTED,
    ActionLog.ActionType.TRANSLATION_UNREJECTED,
)


class RollbackSelectionError(ValueError):
    """Raised when requested entity pks are not part of the batch."""

    def __init__(self, missing_entity_pks):
        self.missing_entity_pks = list(missing_entity_pks)
        super().__init__(
            f"Entities not in batch {missing_entity_pks}: {self.missing_entity_pks}"
        )


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def fingerprint_plan(evaluations: list[dict]) -> str:
    """Hash the eligibility-relevant state of a plan."""
    payload = canonical_json([item["fingerprint_input"] for item in evaluations])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def dedupe_ints(values) -> list[int]:
    seen = set()
    result = []
    for value in values or []:
        if value is None:
            continue
        pk = int(value)
        if pk not in seen:
            seen.add(pk)
            result.append(pk)
    return result


# ---------------------------------------------------------------------------
# Batch recording (called by the replace view inside its transaction)
# ---------------------------------------------------------------------------


def record_replace_batch(
    *,
    user,
    locale,
    project,
    entity_pks,
    find: str,
    replace: str,
    records: list[dict],
) -> ReplaceBatch:
    """Persist a reversible batch and one item per explicitly selected entry.

    ``records`` are the per-entry dicts produced by
    :func:`pontoon.batch.utils.collect_find_and_replace`, enriched by
    :func:`pontoon.batch.actions.replace_translations` with created
    translation pks, post-state snapshots and batch action-log ids.
    """
    selected_pks = dedupe_ints(entity_pks)
    records_by_entity = {record["entity_pk"]: record for record in records}
    entities_by_pk = {
        entity.pk: entity for entity in Entity.objects.filter(pk__in=selected_pks)
    }

    batch = ReplaceBatch.objects.create(
        project=project,
        locale=locale,
        user=user,
        find=find,
        replace=replace,
    )

    items = []
    for entity_pk in selected_pks:
        entity = entities_by_pk.get(entity_pk)
        record = records_by_entity.get(entity_pk)

        if record is None:
            # The selected entry has no processed match: no active
            # translation containing `find`, or the entity disappeared.
            item = ReplaceBatchItem(
                batch=batch,
                entity=entity,
                entity_id_snapshot=entity_pk,
                entity_key=list(entity.key or []) if entity else [],
                entity_string_snapshot=(entity.string or "") if entity else "",
                entity_value_snapshot=(entity.value if entity else None),
                outcome=ReplaceBatchItem.Outcome.UNCHANGED,
                before_state={},
                after_state={},
            )
            items.append(item)
            continue

        outcome = record["outcome"]
        item = ReplaceBatchItem(
            batch=batch,
            entity=entity,
            entity_id_snapshot=entity_pk,
            entity_key=list(entity.key or []) if entity else [],
            entity_string_snapshot=(entity.string or "") if entity else "",
            entity_value_snapshot=entity.value if entity else None,
            outcome=outcome,
            old_translation_id=record.get("old_translation_pk"),
            new_translation_id=record.get("new_translation_pk"),
            before_state=record.get("before_state") or {},
            after_state=record.get("after_state") or {},
            batch_action_log_ids=record.get("batch_action_log_ids") or [],
        )
        items.append(item)

    ReplaceBatchItem.objects.bulk_create(items)
    logger.info(
        "Recorded replace batch %s for %s/%s with %s entries (%s applied)",
        batch.pk,
        project.slug,
        locale.code,
        len(items),
        sum(1 for item in items if item.outcome == ReplaceBatchItem.Outcome.APPLIED),
    )
    return batch


# ---------------------------------------------------------------------------
# Preview / plan evaluation
# ---------------------------------------------------------------------------


def select_batch_items(batch: ReplaceBatch, entity_pks=None) -> list[ReplaceBatchItem]:
    """Return the batch items for the explicit entity selection.

    When ``entity_pks`` is falsy, every item of the batch is selected.
    Requested entity pks that are not part of the batch raise
    :class:`RollbackSelectionError`.
    """
    all_items = list(batch.items.order_by("pk"))
    if not entity_pks:
        return all_items

    requested = dedupe_ints(entity_pks)
    items_by_entity = {item.entity_id_snapshot: item for item in all_items}
    missing = [pk for pk in requested if pk not in items_by_entity]
    if missing:
        raise RollbackSelectionError(missing)
    return [items_by_entity[pk] for pk in requested]


def _later_log_ids(item: ReplaceBatchItem, entity_pk: int, locale_id: int) -> list[int]:
    batch_log_ids = set(item.batch_action_log_ids or [])
    return list(
        ActionLog.objects.filter(
            Q(translation__entity_id=entity_pk, translation__locale_id=locale_id)
            | Q(entity_id=entity_pk, locale_id=locale_id),
            action_type__in=LIFECYCLE_LOG_TYPES,
        )
        .exclude(pk__in=batch_log_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def evaluate_item(item: ReplaceBatchItem) -> dict:
    """Evaluate rollback eligibility for a single batch item.

    Returns a JSON-serializable evaluation dict with the decision, a stable
    reason code and the fingerprint input used for preview/execute drift
    detection.
    """
    batch = item.batch
    locale_id = batch.locale_id
    entity_pk = item.entity_id_snapshot

    evaluation: dict = {
        "item_id": item.pk,
        "entity_id": entity_pk,
        "entity_key": list(item.entity_key or []),
        "outcome": item.outcome,
        "eligible": False,
        "reason": None,
        "reason_message": None,
        "same_literal_as_before": False,
        "current_translation_id": None,
        "restored_string": (item.before_state or {}).get("string"),
        "detail": {},
        "fingerprint_input": {},
    }

    def finish(
        code: str | None,
        *,
        entity=None,
        current=None,
        later_log_ids=None,
        **detail,
    ) -> dict:
        evaluation["reason"] = code
        evaluation["reason_message"] = REASON_MESSAGES.get(code) if code else None
        evaluation["detail"] = detail
        evaluation["fingerprint_input"] = _fingerprint_input(
            item,
            entity=entity,
            current=current,
            later_log_ids=later_log_ids or [],
            reason=code,
        )
        return evaluation

    # Non-applied outcomes have nothing to undo.
    if item.outcome == ReplaceBatchItem.Outcome.UNCHANGED:
        return finish(REASON_ITEM_UNCHANGED)
    if item.outcome == ReplaceBatchItem.Outcome.CHECK_FAILED:
        return finish(REASON_ITEM_CHECK_FAILED)

    # Already restored by an earlier rollback execution.
    if item.rollback_status == ReplaceBatchItem.RollbackStatus.ROLLED_BACK:
        return finish(REASON_ALREADY_ROLLED_BACK)

    # Resolve the live source entity (the FK may be SET_NULL after deletion).
    entity = item.entity
    if entity is None:
        entity = Entity.objects.filter(pk=entity_pk).first()

    if entity is None:
        # Distinguish a rebuild (same key, new row) from a plain deletion.
        rebuilt = Entity.objects.filter(
            resource__project_id=batch.project_id,
            key=list(item.entity_key or []),
        )
        if item.entity_key:
            rebuilt = rebuilt.exclude(pk=entity_pk).first()
        else:
            rebuilt = None
        return finish(
            REASON_SOURCE_REBUILT if rebuilt is not None else REASON_SOURCE_DELETED,
            rebuilt_entity_id=getattr(rebuilt, "pk", None),
        )

    if entity.obsolete:
        return finish(REASON_SOURCE_DELETED, entity=entity, live_entity_id=entity.pk)

    # Source text changed since the batch (e.g. a source sync).
    source_changed = (entity.string or "") != (
        item.entity_string_snapshot or ""
    ) or canonical_json(entity.value) != canonical_json(item.entity_value_snapshot)
    if source_changed:
        return finish(
            REASON_SOURCE_CHANGED,
            entity=entity,
            source_string_now=entity.string,
            source_string_at_batch=item.entity_string_snapshot,
        )

    current = (
        Translation.objects.filter(
            entity=entity,
            locale_id=locale_id,
            active=True,
        )
        .select_related("locale")
        .first()
    )
    evaluation["current_translation_id"] = current.pk if current else None

    later_log_ids = _later_log_ids(item, entity.pk, locale_id)

    if current is None:
        return finish(
            REASON_CURRENT_MISSING,
            entity=entity,
            later_log_ids=later_log_ids,
        )

    before_string = (item.before_state or {}).get("string")
    evaluation["same_literal_as_before"] = current.string == before_string

    # The batch's applied change is represented by N. Any different active
    # translation means later content work produced a new revision (this is
    # also where the "same literal but separately reviewed" case lands).
    if current.pk != item.new_translation_id:
        return finish(
            REASON_LATER_EDIT,
            entity=entity,
            current=current,
            later_log_ids=later_log_ids,
            current_translation_id=current.pk,
            current_string=current.string,
            batch_new_translation_id=item.new_translation_id,
            same_literal_as_before=evaluation["same_literal_as_before"],
        )

    # N is still the active translation: verify its content/review state is
    # exactly what the batch left. A review that changed status (even if a
    # later action restored the same values, the updated audit/date fields
    # or the extra action log are part of the fingerprint) blocks restore.
    current_fp = review_state_fingerprint(translation_snapshot(current))
    after_fp = review_state_fingerprint(item.after_state or {})
    if current_fp != after_fp:
        return finish(
            REASON_LATER_REVIEW,
            entity=entity,
            current=current,
            later_log_ids=later_log_ids,
            current_state=translation_snapshot(current),
            batch_after_state=item.after_state,
        )

    # Eligible: no later action changed the current content or review state.
    evaluation["eligible"] = True
    return finish(
        None,
        entity=entity,
        current=current,
        later_log_ids=later_log_ids,
        batch_new_translation_id=item.new_translation_id,
    )


def _fingerprint_input(item, *, entity, current, later_log_ids, reason):
    return {
        "item_id": item.pk,
        "rollback_status": item.rollback_status,
        "outcome": item.outcome,
        "decision_reason": reason,
        "live_entity_id": entity.pk if entity is not None else None,
        "entity_obsolete": entity.obsolete if entity is not None else None,
        "entity_string": (entity.string if entity is not None else None),
        "entity_value": canonical_json(entity.value) if entity is not None else None,
        "current_active_id": current.pk if current is not None else None,
        "current_state_fp": (
            list(review_state_fingerprint(translation_snapshot(current)))
            if current is not None
            else None
        ),
        "batch_after_state_fp": list(review_state_fingerprint(item.after_state or {})),
        "later_log_ids": list(later_log_ids),
    }


def build_plan_payload(
    batch: ReplaceBatch, items: list[ReplaceBatchItem], evaluations: list[dict]
) -> dict:
    by_reason: dict[str, int] = {}
    rollbackable = 0
    for evaluation in evaluations:
        if evaluation["eligible"]:
            rollbackable += 1
        else:
            code = evaluation["reason"] or "unknown"
            by_reason[code] = by_reason.get(code, 0) + 1
    return {
        "batch": serialize_batch(batch),
        "items": evaluations,
        "summary": {
            "total": len(evaluations),
            "rollbackable": rollbackable,
            "skipped": len(evaluations) - rollbackable,
            "by_reason": by_reason,
        },
    }


def serialize_batch(batch: ReplaceBatch) -> dict:
    return {
        "id": batch.pk,
        "uuid": str(batch.uuid),
        "project": {
            "id": batch.project_id,
            "slug": batch.project.slug,
            "name": batch.project.name,
        },
        "locale": {
            "code": batch.locale.code,
            "name": batch.locale.name,
        },
        "find": batch.find,
        "replace": batch.replace,
        "status": batch.status,
        "created_at": batch.created_at.isoformat(),
        "user_id": batch.user_id,
    }


def create_rollback_preview(
    batch: ReplaceBatch, user, entity_pks=None
) -> RollbackPreview:
    items = select_batch_items(batch, entity_pks)
    evaluations = [evaluate_item(item) for item in items]
    fingerprint = fingerprint_plan(evaluations)
    plan = build_plan_payload(batch, items, evaluations)
    preview = RollbackPreview.objects.create(
        batch=batch,
        user=user if getattr(user, "pk", None) else None,
        selection=[item.pk for item in items],
        plan=plan,
        fingerprint=fingerprint,
    )
    return preview


def preview_payload(preview: RollbackPreview) -> dict:
    return {
        "status": True,
        "token": str(preview.token),
        "fingerprint": preview.fingerprint,
        "batch": preview.plan.get("batch", serialize_batch(preview.batch)),
        "selection": list(preview.selection or []),
        "items": preview.plan.get("items", []),
        "summary": preview.plan.get("summary", {}),
        "created_at": preview.created_at.isoformat(),
    }


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def execute_rollback(user, preview: RollbackPreview) -> dict:
    """Execute a confirmed preview.

    Returns the response payload dict. When the live plan no longer matches
    the preview, returns ``{"stale": True, "preview": <fresh payload>}`` and
    performs no rollback. Repeated execution of a consumed token returns the
    original stored result with ``replayed=True``.
    """
    existing = BatchRollback.objects.filter(preview=preview).first()
    if existing is not None:
        result = dict(existing.result or {})
        result["replayed"] = True
        return result

    selection_pks = list(preview.selection or [])

    with transaction.atomic():
        batch = ReplaceBatch.objects.select_for_update().get(pk=preview.batch_id)
        # Lock only the item rows: select_related on the nullable entity FK
        # would add an outer join that PostgreSQL cannot combine with
        # FOR UPDATE. Related objects are lazy-loaded (and cached) below.
        items_by_pk = {
            item.pk: item
            for item in ReplaceBatchItem.objects.select_for_update().filter(
                pk__in=selection_pks
            )
        }
        items = [items_by_pk[pk] for pk in selection_pks if pk in items_by_pk]

        evaluations = [evaluate_item(item) for item in items]
        current_fingerprint = fingerprint_plan(evaluations)
        if current_fingerprint != preview.fingerprint:
            # Drift since preview: refuse and hand the caller a fresh preview.
            fresh = create_rollback_preview(
                batch,
                user,
                entity_pks=[item.entity_id_snapshot for item in items],
            )
            logger.info(
                "Rollback preview %s stale for batch %s; refusing execution",
                preview.token,
                batch.pk,
            )
            return {"stale": True, "preview": preview_payload(fresh)}

        try:
            with transaction.atomic():
                rollback = BatchRollback.objects.create(
                    batch=batch,
                    preview=preview,
                    user=user if getattr(user, "pk", None) else None,
                    selection=selection_pks,
                )
        except IntegrityError:
            # Concurrent confirmation of the same token won the race.
            existing = BatchRollback.objects.get(preview=preview)
            result = dict(existing.result or {})
            result["replayed"] = True
            return result

        result_items = []
        rolled_back_count = 0
        skipped_count = 0

        for item, evaluation in zip(items, evaluations, strict=True):
            if evaluation["eligible"]:
                restored, conflict_reason = _restore_item(user, item)
                if restored is None:
                    disposition = BatchRollbackItem.Status.SKIPPED
                    reason = conflict_reason or REASON_CONCURRENT_CHANGE
                    restored_pk = None
                    detail = {"recheck": True}
                else:
                    disposition = BatchRollbackItem.Status.ROLLED_BACK
                    reason = ""
                    restored_pk = restored.pk
                    rolled_back_count += 1
                    detail = {
                        "restored_string": restored.string,
                        "restored_status": restored.status,
                    }
            else:
                disposition = BatchRollbackItem.Status.SKIPPED
                reason = evaluation["reason"] or REASON_SELECTION_INVALID
                restored_pk = None
                detail = evaluation.get("detail") or {}
                skipped_count += 1

            BatchRollbackItem.objects.create(
                rollback=rollback,
                batch_item=item,
                entity_id=item.entity_id_snapshot,
                entity_key=list(item.entity_key or []),
                status=disposition,
                reason=reason,
                detail=detail,
                restored_translation_id=restored_pk,
            )

            if disposition == BatchRollbackItem.Status.ROLLED_BACK:
                item.rollback_status = ReplaceBatchItem.RollbackStatus.ROLLED_BACK
                item.last_skip_reason = ""
            else:
                item.rollback_status = ReplaceBatchItem.RollbackStatus.SKIPPED
                item.last_skip_reason = reason
            item.last_rollback = rollback
            item.save(
                update_fields=[
                    "rollback_status",
                    "last_skip_reason",
                    "last_rollback",
                ]
            )

            result_items.append(
                {
                    "item_id": item.pk,
                    "entity_id": item.entity_id_snapshot,
                    "entity_key": list(item.entity_key or []),
                    "outcome": item.outcome,
                    "disposition": disposition,
                    "reason": reason,
                    "reason_message": REASON_MESSAGES.get(reason, ""),
                    "restored_translation_id": restored_pk,
                    "restored_string": (
                        restored.string
                        if disposition == BatchRollbackItem.Status.ROLLED_BACK
                        and restored is not None
                        else None
                    ),
                    "same_literal_as_before": evaluation.get(
                        "same_literal_as_before", False
                    ),
                    "detail": detail,
                }
            )

        preview.consumed_at = timezone.now()
        preview.save(update_fields=["consumed_at"])

        _update_batch_status(batch, user)

        result = {
            "status": True,
            "replayed": False,
            "token": str(preview.token),
            "rollback_id": rollback.pk,
            "batch_id": batch.pk,
            "batch_uuid": str(batch.uuid),
            "batch_status": batch.status,
            "counts": {
                "total": len(result_items),
                "rolled_back": rolled_back_count,
                "skipped": skipped_count,
            },
            "items": result_items,
        }
        rollback.result = result
        rollback.save(update_fields=["result"])
        return result


def _update_batch_status(batch: ReplaceBatch, user) -> None:
    applied_items = batch.items.filter(outcome=ReplaceBatchItem.Outcome.APPLIED)
    applied_total = applied_items.count()
    rolled_total = applied_items.filter(
        rollback_status=ReplaceBatchItem.RollbackStatus.ROLLED_BACK
    ).count()

    if applied_total and rolled_total == applied_total:
        batch.status = ReplaceBatch.Status.ROLLED_BACK
        batch.rolled_back_at = timezone.now()
        batch.rollback_user = user if getattr(user, "pk", None) else None
    elif rolled_total:
        batch.status = ReplaceBatch.Status.PARTIALLY_ROLLED_BACK
        if batch.rolled_back_at is None:
            batch.rolled_back_at = timezone.now()
            batch.rollback_user = user if getattr(user, "pk", None) else None
    batch.save(update_fields=["status", "rolled_back_at", "rollback_user"])


def _restore_item(user, item: ReplaceBatchItem):
    """Restore the pre-batch translation as a new active revision.

    Returns ``(Translation, None)`` on success or ``(None, reason_code)``
    if a locked re-check reveals later work that appeared after preview.
    """
    batch = item.batch
    before = item.before_state or {}
    now = timezone.now()

    entity = item.entity
    if entity is None:
        entity = Entity.objects.get(pk=item.entity_id_snapshot)

    # Lock the current active row and re-verify it is still the batch N in
    # the expected state. This serializes against concurrent edits/reviews.
    current = (
        Translation.objects.select_for_update()
        .filter(entity=entity, locale_id=batch.locale_id, active=True)
        .first()
    )
    if current is None:
        return None, REASON_CURRENT_MISSING
    if current.pk != item.new_translation_id:
        return None, REASON_LATER_EDIT
    if review_state_fingerprint(
        translation_snapshot(current)
    ) != review_state_fingerprint(item.after_state or {}):
        return None, REASON_LATER_REVIEW

    # Deactivate every active row for this entity/locale (there is at most
    # one due to the partial unique constraint).
    Translation.objects.filter(
        entity=entity, locale_id=batch.locale_id, active=True
    ).update(active=False)

    # Supersede the batch-created N exactly like the batch superseded O:
    # remove its TM entries and mark it rejected by the rollback actor.
    new_translation = item.new_translation
    if new_translation is not None:
        TranslationMemoryEntry.objects.filter(
            translation_id=new_translation.pk
        ).delete()
        Translation.objects.filter(pk=new_translation.pk).update(
            active=False,
            approved=False,
            approved_user=None,
            approved_date=None,
            rejected=True,
            rejected_user=user,
            rejected_date=now,
            pretranslated=False,
            fuzzy=False,
        )

    # Build the restored revision from the pre-batch snapshot. Content is
    # the old literal/value/properties; review fields are restored too.
    restored = Translation(
        entity=entity,
        locale_id=batch.locale_id,
        string=before.get("string", ""),
        value=before.get("value") if before.get("value") is not None else [],
        properties=before.get("properties"),
        user=user,
        date=now,
        active=True,
        approved=bool(before.get("approved", False)),
        rejected=bool(before.get("rejected", False)),
        pretranslated=bool(before.get("pretranslated", False)),
        fuzzy=bool(before.get("fuzzy", False)),
    )
    if restored.approved:
        restored.approved_user_id = before.get("approved_user_id") or user.pk
        restored.approved_date = (
            parse_snapshot_datetime(before.get("approved_date")) or now
        )
    if restored.rejected:
        restored.rejected_user_id = before.get("rejected_user_id")
        restored.rejected_date = (
            parse_snapshot_datetime(before.get("rejected_date")) or now
        )

    # save() runs the standard side effects: stats delta, one-approved
    # handling (N is already rejected), TM entry creation for approved
    # translations, ChangedEntityLocale marking when approved, latest
    # translation update and terminology reset.
    restored.save()

    # An unapproved restoration still represents a Pontoon change that the
    # next sync must account for (the repo entry may be cleared).
    restored.mark_changed()

    # Defensive full stats recalculation, matching the batch view.
    translated_resource = TranslatedResource.objects.filter(
        resource=entity.resource, locale_id=batch.locale_id
    ).first()
    if translated_resource is not None:
        translated_resource.calculate_stats()

    # Audit history for the rollback itself.
    log_action(
        ActionLog.ActionType.TRANSLATION_CREATED,
        user,
        translation=restored,
    )
    if restored.approved:
        log_action(
            ActionLog.ActionType.TRANSLATION_APPROVED,
            user,
            translation=restored,
            is_implicit_action=True,
        )

    logger.info(
        "Rolled back batch item %s (entity %s, batch %s) -> restored translation %s",
        item.pk,
        entity.pk,
        batch.pk,
        restored.pk,
    )
    return restored, None
