"""Persistent records for reversible batch replace operations.

A :class:`ReplaceBatch` is created by the existing batch find-and-replace
entry point (``pontoon.batch.views.batch_edit_translations`` with
``action=replace``). It records the exact rule, scope (one project + one
locale), the explicitly selected entries and the outcome of every entry
(``applied`` / ``unchanged`` / ``check_failed``).

Only batches created by the new code path are recorded. Historical
replacements are never inferred from action logs or translation history.

A rollback is a separate, audited operation (:class:`BatchRollback`) with a
preview token (:class:`RollbackPreview`) and per-entry results
(:class:`BatchRollbackItem`).
"""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class ReplaceBatch(models.Model):
    """A single find-and-replace batch that can be rolled back."""

    class Status(models.TextChoices):
        # The replace ran; no rollback has been executed for any applied item.
        COMPLETED = "completed"
        # At least one applied item was rolled back, but not all of them
        # (either an explicit subset was selected or some entries became
        # ineligible because of later work).
        PARTIALLY_ROLLED_BACK = "partially_rolled_back"
        # Every applied item of the batch was restored.
        ROLLED_BACK = "rolled_back"

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    # The batch always targets exactly one project and one locale, matching
    # the scope of the batch UI.
    project = models.ForeignKey(
        "base.Project",
        on_delete=models.PROTECT,
        related_name="replace_batches",
    )
    locale = models.ForeignKey(
        "base.Locale",
        on_delete=models.PROTECT,
        related_name="replace_batches",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replace_batches",
        verbose_name="user that ran the replacement",
    )

    # The original replacement rule, preserved so rollback history is
    # self-describing and the same rule/checks/permissions remain the
    # reference for the batch.
    find = models.TextField()
    replace = models.TextField()

    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.COMPLETED,
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    rollback_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replace_batches_rolled_back",
    )
    rolled_back_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["project", "locale", "-created_at"]),
        ]

    def __str__(self):
        return (
            f"ReplaceBatch #{self.pk} {self.project.slug}/{self.locale.code} "
            f"{self.find!r} -> {self.replace!r}"
        )


class ReplaceBatchItem(models.Model):
    """One explicitly selected entry (Entity) within a :class:`ReplaceBatch`."""

    class Outcome(models.TextChoices):
        # The replacement produced a new translation and the old active
        # translation was deactivated/rejected by the batch.
        APPLIED = "applied"
        # The entry did not change: no match for `find`, or the replacement
        # yielded the same string (e.g. find == replace).
        UNCHANGED = "unchanged"
        # The replacement result failed the format checks; the original
        # translation was left untouched.
        CHECK_FAILED = "check_failed"

    class RollbackStatus(models.TextChoices):
        PENDING = "pending"
        ROLLED_BACK = "rolled_back"
        SKIPPED = "skipped"

    batch = models.ForeignKey(
        ReplaceBatch,
        on_delete=models.CASCADE,
        related_name="items",
    )

    # Live reference. SET_NULL keeps the batch history when the source
    # entity is hard-deleted; ``entity_id_snapshot`` always retains the id
    # of the selected entry and drives deletion/rebuild detection.
    entity = models.ForeignKey(
        "base.Entity",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replace_batch_items",
    )
    entity_id_snapshot = models.PositiveIntegerField(db_index=True)
    entity_key = models.JSONField(default=list, blank=True)

    # Source state at batch time. A later change of the source string marks
    # the entry as non-restorable.
    entity_string_snapshot = models.TextField(blank=True, default="")
    entity_value_snapshot = models.JSONField(null=True, blank=True)

    outcome = models.CharField(max_length=32, choices=Outcome.choices)

    # O: the translation that was current before the batch (deactivated and
    # rejected by the replace action for applied items).
    old_translation = models.ForeignKey(
        "base.Translation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replace_batch_old_items",
    )
    # N: the translation created by the batch (active + approved).
    new_translation = models.ForeignKey(
        "base.Translation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replace_batch_new_items",
    )

    # JSON snapshots of the full content/review state of O before the batch
    # and of N right after the batch. Datetimes are stored as ISO strings.
    before_state = models.JSONField(default=dict, blank=True)
    after_state = models.JSONField(default=dict, blank=True)

    # ActionLog ids created by the batch for this item (implicit rejection
    # of O and creation of N). Later-activity detection excludes exactly
    # these ids so the batch's own audit records are not mistaken for work
    # that happened afterwards.
    batch_action_log_ids = models.JSONField(default=list, blank=True)

    rollback_status = models.CharField(
        max_length=32,
        choices=RollbackStatus.choices,
        default=RollbackStatus.PENDING,
    )
    last_skip_reason = models.CharField(max_length=64, blank=True, default="")
    last_rollback = models.ForeignKey(
        "BatchRollback",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="batch_items_touched",
    )

    applied_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["batch", "entity_id_snapshot"],
                name="uniq_replace_batch_item_entity",
            ),
        ]

    def __str__(self):
        return (
            f"ReplaceBatchItem #{self.pk} batch={self.batch_id} "
            f"entity={self.entity_id_snapshot} outcome={self.outcome}"
        )


class RollbackPreview(models.Model):
    """A computed rollback plan with an opaque, single-use confirmation token.

    The stored ``fingerprint`` covers every eligibility-relevant piece of
    state at preview time. Executing the token recomputes the plan; any
    mismatch (later edit/review/source change) is rejected with HTTP 409 so
    the caller has to re-preview.
    """

    token = models.UUIDField(
        default=uuid.uuid4, unique=True, editable=False, db_index=True
    )
    batch = models.ForeignKey(
        ReplaceBatch,
        on_delete=models.CASCADE,
        related_name="previews",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rollback_previews",
    )
    # ReplaceBatchItem primary keys in the explicitly selected subset
    # (all items when the caller did not narrow the selection).
    selection = models.JSONField(default=list, blank=True)
    plan = models.JSONField(default=dict, blank=True)
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(default=timezone.now)
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"RollbackPreview {self.token} for batch #{self.batch_id}"


class BatchRollback(models.Model):
    """One executed (possibly partial) rollback confirmation."""

    class Status(models.TextChoices):
        SUCCEEDED = "succeeded"

    batch = models.ForeignKey(
        ReplaceBatch,
        on_delete=models.CASCADE,
        related_name="rollbacks",
    )
    # One token can only produce one execution; repeating the same
    # confirmation replays the stored result instead of applying twice.
    preview = models.OneToOneField(
        RollbackPreview,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="execution",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="batch_rollbacks",
    )
    selection = models.JSONField(default=list, blank=True)
    # The exact JSON response returned by the execute endpoint, used for
    # idempotent replay of a repeated confirmation.
    result = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.SUCCEEDED,
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"BatchRollback #{self.pk} of batch #{self.batch_id} by {self.user_id}"


class BatchRollbackItem(models.Model):
    """Per-entry result of a :class:`BatchRollback`."""

    class Status(models.TextChoices):
        ROLLED_BACK = "rolled_back"
        SKIPPED = "skipped"

    rollback = models.ForeignKey(
        BatchRollback,
        on_delete=models.CASCADE,
        related_name="items",
    )
    batch_item = models.ForeignKey(
        ReplaceBatchItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rollback_results",
    )
    entity_id = models.PositiveIntegerField()
    entity_key = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=32, choices=Status.choices)
    # Stable machine-readable skip reason code; empty for rolled-back items.
    reason = models.CharField(max_length=64, blank=True, default="")
    detail = models.JSONField(default=dict, blank=True)
    # The new revision carrying the restored content/review state.
    restored_translation = models.ForeignKey(
        "base.Translation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rollback_restorations",
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return (
            f"BatchRollbackItem #{self.pk} rollback={self.rollback_id} "
            f"entity={self.entity_id} {self.status}/{self.reason}"
        )
