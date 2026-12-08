"""Tests for reversible replace batches and their rollback endpoints/service."""

import uuid

import pytest

from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pontoon.actionlog.models import ActionLog
from pontoon.base.models import (
    Entity,
    Project,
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
from pontoon.terminology.models import Term, TermTranslation
from pontoon.test.factories import (
    EntityFactory,
    LocaleFactory,
    ProjectFactory,
    ProjectLocaleFactory,
    ResourceFactory,
    TranslationFactory,
    UserFactory,
)


AJAX = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}


class RollbackScenario:
    """Builds a project/locale with selected entries and authenticated clients."""

    def __init__(self, tmp_name="rb"):
        self.locale = LocaleFactory(code=f"{tmp_name}-lc", name=f"Rollback {tmp_name}")
        self.project = ProjectFactory(slug=f"{tmp_name}-project", name=f"RB {tmp_name}")
        ProjectLocaleFactory(project=self.project, locale=self.locale)
        self.resource = ResourceFactory(
            project=self.project, path=f"{tmp_name}.dtd", format="dtd"
        )
        self.lead = UserFactory(username=f"{tmp_name}-lead", is_superuser=True)
        self.translator = UserFactory(username=f"{tmp_name}-translator")
        self.reviewer = UserFactory(username=f"{tmp_name}-reviewer")
        self.locale.translators_group.user_set.add(self.translator)
        self.locale.managers_group.user_set.add(self.reviewer)

        self.lead_client = Client()
        self.lead_client.force_login(self.lead)
        self.translator_client = Client()
        self.translator_client.force_login(self.translator)
        self.reviewer_client = Client()
        self.reviewer_client.force_login(self.reviewer)
        self.anonymous_client = Client()

    def entry(self, key, old_string, *, approved=True, author=None):
        """Create a source entity with its pre-batch current translation."""
        entity = EntityFactory(
            resource=self.resource, key=[key], string=f"source {key}"
        )
        now = timezone.now()
        translation = TranslationFactory(
            entity=entity,
            locale=self.locale,
            user=author or self.lead,
            string=old_string,
            value=[old_string],
            active=True,
            approved=approved,
            approved_user=self.lead if approved else None,
            approved_date=now if approved else None,
        )
        return entity, translation

    def post_replace(self, entities, find, replace, client=None):
        client = client or self.lead_client
        return client.post(
            reverse("pontoon.batch.edit.translations"),
            {
                "locale": self.locale.code,
                "action": "replace",
                "entities": ",".join(str(e.pk) for e in entities),
                "find": find,
                "replace": replace,
            },
            **AJAX,
        )

    def preview(self, batch_id, entities=None, client=None):
        client = client or self.lead_client
        data = {"batch": batch_id}
        if entities is not None:
            data["entities"] = ",".join(str(e.pk) for e in entities)
        return client.post(reverse("pontoon.batch.rollback.preview"), data, **AJAX)

    def execute(self, token, client=None):
        client = client or self.lead_client
        return client.post(
            reverse("pontoon.batch.rollback.execute"),
            {"preview_token": str(token)},
            **AJAX,
        )

    def batches_list(self, client=None):
        client = client or self.lead_client
        return client.get(
            reverse("pontoon.batch.replace.batches"),
            {"project": self.project.pk, "locale": self.locale.code},
            **AJAX,
        )

    def later_finalize(self, entity, string, *, author=None, reviewer=None):
        """Simulate a translator's later individual finalization.

        Creates a new suggestion with the given literal, then approves it
        through the normal review path (``Translation.approve`` + action log
        + active reset), exactly like the translate/review views do.
        """
        author = author or self.translator
        reviewer = reviewer or self.reviewer
        suggestion = Translation(
            entity=entity,
            locale=self.locale,
            user=author,
            string=string,
            value=[string],
            active=False,
            approved=False,
        )
        suggestion.save()
        suggestion.approve(reviewer)
        ActionLog.objects.create(
            action_type=ActionLog.ActionType.TRANSLATION_APPROVED,
            performed_by=reviewer,
            translation=suggestion,
        )
        entity.reset_active_translation(locale=self.locale)
        suggestion.refresh_from_db()
        return suggestion


@pytest.fixture
def scenario():
    return RollbackScenario()


@pytest.mark.django_db
def test_replace_creates_recorded_batch_with_applied_and_unchanged(scenario):
    entity_applied, old_applied = scenario.entry("a", "Download file")
    entity_unchanged, old_unchanged = scenario.entry("b", "Upload file")

    response = scenario.post_replace(
        [entity_applied, entity_unchanged],
        find="Download",
        replace="Downloader",
    )
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["invalid_translation_count"] == 0
    assert data["batch_id"]
    assert uuid.UUID(data["batch_uuid"])

    batch = ReplaceBatch.objects.get(pk=data["batch_id"])
    assert batch.project_id == scenario.project.pk
    assert batch.locale_id == scenario.locale.pk
    assert batch.user_id == scenario.lead.pk
    assert (batch.find, batch.replace) == ("Download", "Downloader")

    items = {item.entity_id_snapshot: item for item in batch.items.all()}
    assert set(items) == {entity_applied.pk, entity_unchanged.pk}
    assert items[entity_applied.pk].outcome == ReplaceBatchItem.Outcome.APPLIED
    assert items[entity_unchanged.pk].outcome == ReplaceBatchItem.Outcome.UNCHANGED

    applied_item = items[entity_applied.pk]
    assert applied_item.old_translation_id == old_applied.pk
    assert applied_item.new_translation is not None
    assert applied_item.new_translation.string == "Downloader file"
    assert applied_item.before_state["string"] == "Download file"
    assert applied_item.before_state["approved"] is True
    assert applied_item.after_state["approved"] is True
    assert len(applied_item.batch_action_log_ids) == 2

    # The unchanged entry was left untouched.
    old_unchanged.refresh_from_db()
    assert old_unchanged.string == "Upload file"
    assert old_unchanged.active is True

    # The batch is discoverable via the list endpoint with counts.
    list_response = scenario.batches_list()
    assert list_response.status_code == 200
    batches = list_response.json()["batches"]
    assert len(batches) == 1
    assert batches[0]["id"] == batch.pk
    assert batches[0]["item_counts"] == {
        "applied": 1,
        "unchanged": 1,
        "check_failed": 0,
    }


@pytest.mark.django_db
def test_replace_records_check_failed_item_without_changing_entry(scenario):
    entity_invalid, old_invalid = scenario.entry("c", "Test Translation")

    response = scenario.post_replace(
        [entity_invalid],
        find="Translation",
        replace="%$#%>",
    )
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 0
    assert data["invalid_translation_count"] == 1
    # The batch is still recorded even though nothing was applied.
    assert data["batch_id"]

    batch = ReplaceBatch.objects.get(pk=data["batch_id"])
    item = batch.items.get()
    assert item.outcome == ReplaceBatchItem.Outcome.CHECK_FAILED
    assert item.new_translation_id is None
    assert item.old_translation_id == old_invalid.pk

    old_invalid.refresh_from_db()
    assert old_invalid.string == "Test Translation"
    assert old_invalid.active is True
    assert old_invalid.approved is True

    # A preview of a check-failed item reports the informational reason and
    # never offers a restoration.
    preview = scenario.preview(batch.pk).json()
    assert preview["summary"]["rollbackable"] == 0
    assert preview["items"][0]["reason"] == "item_check_failed"


@pytest.mark.django_db
def test_preview_and_full_rollback_restores_content_and_review_state(scenario):
    entity, old = scenario.entry("a", "Download file")

    response = scenario.post_replace([entity], "Download", "Downloader")
    batch_id = response.json()["batch_id"]

    # Batch result is active/approved with the replaced literal.
    batch_tx = entity.translation_set.get(active=True)
    assert batch_tx.string == "Downloader file"
    assert batch_tx.approved is True
    old.refresh_from_db()
    assert old.active is False
    assert old.rejected is True

    preview_response = scenario.preview(batch_id)
    assert preview_response.status_code == 200
    preview = preview_response.json()
    assert preview["summary"] == {
        "total": 1,
        "rollbackable": 1,
        "skipped": 0,
        "by_reason": {},
    }
    item_preview = preview["items"][0]
    assert item_preview["eligible"] is True
    assert item_preview["reason"] is None
    token = preview["token"]

    execute_response = scenario.execute(token)
    assert execute_response.status_code == 200
    result = execute_response.json()
    assert result["status"] is True
    assert result["replayed"] is False
    assert result["counts"] == {"total": 1, "rolled_back": 1, "skipped": 0}
    assert result["items"][0]["disposition"] == "rolled_back"
    restored_pk = result["items"][0]["restored_translation_id"]

    # The restored revision carries the old literal and approved state and
    # is the active translation.
    restored = Translation.objects.get(pk=restored_pk)
    assert restored.string == "Download file"
    assert restored.value == ["Download file"]
    assert restored.active is True
    assert restored.approved is True
    assert restored.approved_user_id == scenario.lead.pk
    assert restored.user_id == scenario.lead.pk  # actor performing rollback

    active = entity.translation_set.get(active=True)
    assert active.pk == restored.pk

    # The batch-created translation is superseded and kept in history.
    batch_tx.refresh_from_db()
    assert batch_tx.active is False
    assert batch_tx.rejected is True
    assert batch_tx.approved is False

    # The original pre-batch row is retained with the batch's rejection.
    old.refresh_from_db()
    assert old.pk in {t.pk for t in entity.translation_set.all()}

    # Batch aggregate status and rollback records.
    batch = ReplaceBatch.objects.get(pk=batch_id)
    assert batch.status == ReplaceBatch.Status.ROLLED_BACK
    assert batch.rolled_back_at is not None
    assert BatchRollback.objects.filter(batch=batch).count() == 1
    rb_item = BatchRollbackItem.objects.get(rollback__batch=batch)
    assert rb_item.status == BatchRollbackItem.Status.ROLLED_BACK
    assert rb_item.restored_translation_id == restored.pk

    # TM now points at the restored translation; the batch value's TM entry
    # was removed by the normal approval supersession path.
    tm_targets = set(
        TranslationMemoryEntry.objects.filter(
            entity=entity, locale=scenario.locale
        ).values_list("target", flat=True)
    )
    assert "Download file" in tm_targets
    assert "Downloader file" not in tm_targets

    # Completion stats are consistent.
    tr = TranslatedResource.objects.get(
        resource=scenario.resource, locale=scenario.locale
    )
    tr.calculate_stats()
    assert tr.approved_strings == 1
    assert tr.total_strings == 1


@pytest.mark.django_db
def test_partial_rollback_selection_only_touches_chosen_items(scenario):
    entity_a, _ = scenario.entry("a", "Download file")
    entity_b, _ = scenario.entry("b", "Download settings")
    entity_c, _ = scenario.entry("c", "Upload report")

    response = scenario.post_replace(
        [entity_a, entity_b, entity_c], "Download", "Downloader"
    )
    batch_id = response.json()["batch_id"]

    # Only select entity_a for rollback (partial).
    preview = scenario.preview(batch_id, entities=[entity_a]).json()
    assert preview["summary"]["total"] == 1
    assert preview["items"][0]["entity_id"] == entity_a.pk

    result = scenario.execute(preview["token"]).json()
    assert result["counts"] == {"total": 1, "rolled_back": 1, "skipped": 0}

    assert entity_a.translation_set.get(active=True).string == "Download file"
    assert entity_b.translation_set.get(active=True).string == "Downloader settings"
    assert entity_c.translation_set.get(active=True).string == "Upload report"

    batch = ReplaceBatch.objects.get(pk=batch_id)
    assert batch.status == ReplaceBatch.Status.PARTIALLY_ROLLED_BACK
    assert batch.items.get(entity_id_snapshot=entity_a.pk).rollback_status == (
        ReplaceBatchItem.RollbackStatus.ROLLED_BACK
    )
    assert batch.items.get(entity_id_snapshot=entity_b.pk).rollback_status == (
        ReplaceBatchItem.RollbackStatus.PENDING
    )


@pytest.mark.django_db
def test_same_literal_separately_reviewed_translation_is_preserved(scenario):
    """The key safety case: later work reproduces the old literal and status."""
    entity, old = scenario.entry("a", "Download settings")
    batch_id = scenario.post_replace([entity], "Download", "Downloader").json()[
        "batch_id"
    ]

    # After the batch synced/reviewed, a translator individually finalizes
    # the entry back to the same literal the rollback would restore, and a
    # reviewer approves that new revision.
    later = scenario.later_finalize(entity, "Download settings")
    assert later.pk != old.pk
    assert later.string == "Download settings"
    assert later.approved is True
    assert later.approved_user_id == scenario.reviewer.pk
    assert entity.translation_set.get(active=True).pk == later.pk

    preview = scenario.preview(batch_id).json()
    item = preview["items"][0]
    assert item["eligible"] is False
    assert item["reason"] == "later_edit"
    assert item["detail"]["same_literal_as_before"] is True
    token = preview["token"]

    result = scenario.execute(token).json()
    assert result["counts"] == {"total": 1, "rolled_back": 0, "skipped": 1}
    rolled_item = result["items"][0]
    assert rolled_item["disposition"] == "skipped"
    assert rolled_item["reason"] == "later_edit"
    assert rolled_item["restored_translation_id"] is None

    # The separately reviewed translation is untouched and remains active.
    later.refresh_from_db()
    assert later.active is True
    assert later.approved is True
    assert later.approved_user_id == scenario.reviewer.pk
    assert entity.translation_set.get(active=True).pk == later.pk

    # No restoration revision was created for this item.
    batch_item = ReplaceBatchItem.objects.get(batch_id=batch_id, entity=entity)
    assert batch_item.rollback_status == ReplaceBatchItem.RollbackStatus.SKIPPED
    assert batch_item.last_skip_reason == "later_edit"
    assert not Translation.objects.filter(
        entity=entity,
        user=scenario.lead,
        string="Download settings",
        pk__gt=later.pk,
    ).exists()

    batch = ReplaceBatch.objects.get(pk=batch_id)
    assert batch.status == ReplaceBatch.Status.COMPLETED


@pytest.mark.django_db
def test_later_review_of_batch_translation_blocks_rollback(scenario):
    entity, _ = scenario.entry("a", "Download file")
    batch_id = scenario.post_replace([entity], "Download", "Downloader").json()[
        "batch_id"
    ]
    batch_tx = entity.translation_set.get(active=True)

    # A reviewer changes the review state of the batch translation
    # (unapprove then re-approve), even though the literal stays the same.
    batch_tx.approve(scenario.reviewer)
    ActionLog.objects.create(
        action_type=ActionLog.ActionType.TRANSLATION_APPROVED,
        performed_by=scenario.reviewer,
        translation=batch_tx,
    )

    preview = scenario.preview(batch_id).json()
    assert preview["items"][0]["reason"] == "later_review"

    result = scenario.execute(preview["token"]).json()
    assert result["counts"]["rolled_back"] == 0
    assert result["items"][0]["reason"] == "later_review"
    batch_tx.refresh_from_db()
    assert batch_tx.active is True
    assert batch_tx.approved_user_id == scenario.reviewer.pk


@pytest.mark.django_db
def test_source_changed_blocks_rollback(scenario):
    entity, _ = scenario.entry("a", "Download file")
    batch_id = scenario.post_replace([entity], "Download", "Downloader").json()[
        "batch_id"
    ]

    # Source string changes via a source sync / edit after the batch.
    entity.string = "Download files now"
    entity.value = ["Download files now"]
    entity.save()

    preview = scenario.preview(batch_id).json()
    assert preview["items"][0]["reason"] == "source_changed"
    result = scenario.execute(preview["token"]).json()
    assert result["counts"]["rolled_back"] == 0
    assert entity.translation_set.get(active=True).string == "Downloader file"


@pytest.mark.django_db
def test_deleted_and_rebuilt_source_entries_are_not_restored(scenario):
    entity_deleted, _ = scenario.entry("d", "Download deleted")
    entity_rebuilt, _ = scenario.entry("r", "Download rebuilt")
    response = scenario.post_replace(
        [entity_deleted, entity_rebuilt], "Download", "Downloader"
    )
    batch_id = response.json()["batch_id"]

    # Hard-delete the first source entity (cascades its translations and
    # nulls the batch item's entity FK via SET_NULL).
    deleted_pk = entity_deleted.pk
    Entity.objects.filter(pk=deleted_pk).delete()

    # Remove the second entity and recreate the same key (a rebuild).
    rebuilt_pk = entity_rebuilt.pk
    Entity.objects.filter(pk=rebuilt_pk).delete()
    new_entity = EntityFactory(
        resource=scenario.resource, key=["r"], string="source r rebuilt"
    )

    preview = scenario.preview(batch_id).json()
    by_entity = {item["entity_id"]: item for item in preview["items"]}
    assert by_entity[deleted_pk]["reason"] == "source_deleted"
    assert by_entity[rebuilt_pk]["reason"] == "source_rebuilt"

    result = scenario.execute(preview["token"]).json()
    assert result["counts"]["rolled_back"] == 0
    assert {item["reason"] for item in result["items"]} == {
        "source_deleted",
        "source_rebuilt",
    }
    # The rebuilt entity has no rollback translation attached.
    assert not Translation.objects.filter(entity=new_entity).exists()


@pytest.mark.django_db
def test_stale_preview_is_rejected_and_allows_repreview(scenario):
    entity_a, _ = scenario.entry("a", "Download file")
    entity_b, _ = scenario.entry("b", "Download settings")
    batch_id = scenario.post_replace(
        [entity_a, entity_b], "Download", "Downloader"
    ).json()["batch_id"]

    preview = scenario.preview(batch_id).json()
    old_token = preview["token"]

    # Between preview and execute, entry B gets later finalized.
    scenario.later_finalize(entity_b, "Download settings")

    stale_response = scenario.execute(old_token)
    assert stale_response.status_code == 409
    stale = stale_response.json()
    assert stale["code"] == "preview_stale"
    assert stale["preview"]["token"] != old_token
    reasons = {i["entity_id"]: i["reason"] for i in stale["preview"]["items"]}
    assert reasons[entity_a.pk] is None  # still rollbackable
    assert reasons[entity_b.pk] == "later_edit"

    # Re-preview through the endpoint and execute the fresh token.
    reproview_response = scenario.preview(batch_id)
    assert reproview_response.status_code == 200
    reproview = reproview_response.json()
    assert reproview["token"] != old_token
    reasons = {i["entity_id"]: i["reason"] for i in reproview["items"]}
    assert reasons[entity_a.pk] is None  # still rollbackable
    assert reasons[entity_b.pk] == "later_edit"

    result = scenario.execute(reproview["token"]).json()
    assert result["counts"] == {"total": 2, "rolled_back": 1, "skipped": 1}
    assert entity_a.translation_set.get(active=True).string == "Download file"
    assert entity_b.translation_set.get(active=True).string == "Download settings"


@pytest.mark.django_db
def test_repeated_confirmation_replays_original_result(scenario):
    entity, _ = scenario.entry("a", "Download file")
    batch_id = scenario.post_replace([entity], "Download", "Downloader").json()[
        "batch_id"
    ]
    token = scenario.preview(batch_id).json()["token"]

    first = scenario.execute(token).json()
    assert first["replayed"] is False
    first_rollback_id = first["rollback_id"]
    restored_pk = first["items"][0]["restored_translation_id"]

    # Repeat the exact same confirmation.
    second_response = scenario.execute(token)
    assert second_response.status_code == 200
    second = second_response.json()
    assert second["replayed"] is True
    assert second["rollback_id"] == first_rollback_id
    assert second["counts"] == first["counts"]
    assert second["items"][0]["restored_translation_id"] == restored_pk

    assert BatchRollback.objects.filter(batch_id=batch_id).count() == 1
    assert BatchRollbackItem.objects.filter(rollback_id=first_rollback_id).count() == 1
    # Only one restoration revision exists.
    assert Translation.objects.filter(pk=restored_pk).count() == 1


@pytest.mark.django_db
def test_rollback_permissions(scenario, client, user_a):
    entity, _ = scenario.entry("a", "Download file")
    batch_id = scenario.post_replace([entity], "Download", "Downloader").json()[
        "batch_id"
    ]
    preview = scenario.preview(batch_id).json()

    # Anonymous users are redirected to login.
    response = scenario.anonymous_client.post(
        reverse("pontoon.batch.rollback.preview"),
        {"batch": batch_id},
        **AJAX,
    )
    assert response.status_code == 302

    # A logged-in user without translate permission for the project/locale
    # gets 403 on both preview and execute.
    client.force_login(user_a)
    response = client.post(
        reverse("pontoon.batch.rollback.preview"),
        {"batch": batch_id},
        **AJAX,
    )
    assert response.status_code == 403
    assert b"Forbidden" in response.content

    response = client.post(
        reverse("pontoon.batch.rollback.execute"),
        {"preview_token": preview["token"]},
        **AJAX,
    )
    assert response.status_code == 403

    # The unauthorized execute did not consume the preview.
    assert RollbackPreview.objects.get(token=preview["token"]).consumed_at is None
    assert BatchRollback.objects.count() == 0


@pytest.mark.django_db
def test_rollback_requires_ajax(scenario):
    response = scenario.lead_client.post(
        reverse("pontoon.batch.rollback.preview"), {"batch": 1}
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_preview_rejects_entities_outside_batch(scenario):
    entity, _ = scenario.entry("a", "Download file")
    other = EntityFactory(resource=scenario.resource, key=["other"], string="other")
    batch_id = scenario.post_replace([entity], "Download", "Downloader").json()[
        "batch_id"
    ]

    response = scenario.preview(batch_id, entities=[other])
    assert response.status_code == 400
    assert response.json()["code"] == "selection_invalid"


@pytest.mark.django_db
def test_no_batch_is_inferred_from_historical_actions(scenario):
    entity, translation = scenario.entry("a", "Hello")
    # A normal approve batch action creates no ReplaceBatch.
    response = scenario.lead_client.post(
        reverse("pontoon.batch.edit.translations"),
        {
            "locale": scenario.locale.code,
            "action": "approve",
            "entities": str(entity.pk),
        },
        **AJAX,
    )
    assert response.status_code == 200
    assert ReplaceBatch.objects.count() == 0
    translation.refresh_from_db()
    assert translation.approved is True


@pytest.mark.django_db
def test_rollback_keeps_terminology_term_translation_consistent(scenario):
    """Rollback of a terminology-project batch restores TermTranslation."""
    terminology_project = Project.objects.get(slug="terminology")
    term_resource = ResourceFactory(
        project=terminology_project, path="rb-terms.dtd", format="dtd"
    )
    entity = EntityFactory(resource=term_resource, key=["rb-term"], string="BadTerm")
    # An empty definition makes the Term non-localizable, so its save()
    # signal does not auto-create an entity in the seeded "common" resource;
    # the explicit OneToOne link to our entity is preserved.
    term = Term.objects.create(
        text="BadTerm",
        entity=entity,
        part_of_speech=Term.PartOfSpeech.NOUN,
        definition="",
    )
    TermTranslation.objects.create(term=term, locale=scenario.locale, text="OldTerm")

    now = timezone.now()
    old_translation = TranslationFactory(
        entity=entity,
        locale=scenario.locale,
        user=scenario.lead,
        string="BadTerm",
        value=["BadTerm"],
        active=True,
        approved=True,
        approved_user=scenario.lead,
        approved_date=now,
    )

    # The bad terminology rule rewrites the term.
    response = scenario.post_replace([entity], "BadTerm", "GoodTerm")
    assert response.status_code == 200
    batch_id = response.json()["batch_id"]

    batch_translation = entity.translation_set.get(active=True)
    assert batch_translation.string == "GoodTerm"
    # The batch's terminology reset followed the applied translation.
    assert TermTranslation.objects.get(term=term, locale=scenario.locale).text == (
        "GoodTerm"
    )

    preview = scenario.preview(batch_id).json()
    assert preview["items"][0]["eligible"] is True
    result = scenario.execute(preview["token"]).json()
    assert result["counts"]["rolled_back"] == 1

    active = entity.translation_set.get(active=True)
    assert active.string == "BadTerm"
    assert active.approved is True
    assert active.pk != old_translation.pk  # restored as a new revision

    # Terminology translation follows the restored translation.
    assert TermTranslation.objects.get(term=term, locale=scenario.locale).text == (
        "BadTerm"
    )


@pytest.mark.django_db
def test_rollback_forbidden_in_readonly_locale(scenario):
    from pontoon.base.models import ProjectLocale

    project_locale = ProjectLocale.objects.get(
        project=scenario.project, locale=scenario.locale
    )
    project_locale.readonly = True
    project_locale.save()

    entity, _ = scenario.entry("a", "Download file")
    batch_id = scenario.post_replace(
        [entity], "Download", "Downloader", client=scenario.lead_client
    )
    # The replace entry itself refuses read-only locales.
    assert batch_id.status_code == 403

    # Even with a batch present (created before the locale went read-only),
    # rollback preview/execute are refused.
    ProjectLocale.objects.filter(pk=project_locale.pk).update(readonly=False)
    batch_id = scenario.post_replace([entity], "Download", "Downloader").json()[
        "batch_id"
    ]
    ProjectLocale.objects.filter(pk=project_locale.pk).update(readonly=True)

    preview_response = scenario.preview(batch_id)
    assert preview_response.status_code == 403
    assert b"Forbidden" in preview_response.content


@pytest.mark.django_db
def test_preview_and_execute_end_to_end_via_service_selection(scenario):
    """Direct service call path used by the view, with explicit item subset."""
    from pontoon.batch.rollback import create_rollback_preview, execute_rollback

    entity_a, _ = scenario.entry("a", "Download a")
    entity_b, _ = scenario.entry("b", "Download b")
    batch_id = scenario.post_replace(
        [entity_a, entity_b], "Download", "Downloader"
    ).json()["batch_id"]
    batch = ReplaceBatch.objects.get(pk=batch_id)

    preview = create_rollback_preview(batch, scenario.lead, entity_pks=[entity_a.pk])
    assert len(preview.selection) == 1
    result = execute_rollback(scenario.lead, preview)
    assert result["counts"]["rolled_back"] == 1
