"""End-to-end demonstration of reversible batch rollback with a real local
Git repository.

These tests shell out to the ``git`` binary and use Pontoon's real Git VCS
backend (``pontoon.sync.repositories.git``) against a temporary bare remote,
exercising the normal sync pipeline (``sync_project_task``) and new rollback
endpoints.

The showcase scenario (``test_batch_partial_rollback_with_real_git``):

* A terminology-correction replace batch changes two Fluent entries
  (``Download`` -> ``Downloader``) plus one unaffected entry.
* The batch is synced to the temporary Git repo via a normal Pontoon commit.
* A translator later finalizes the second entry individually, reproducing the
  original literal (``Download settings``), and a reviewer approves that new
  revision; the next normal sync commits it.
* The lead previews and executes a rollback of the batch: the first entry is
  restored through a *new* Git commit; the second entry is skipped with
  ``later_edit`` (same literal, separately reviewed) and its translation and
  review state are preserved untouched.
* Git history remains append-only and every expected value is present in the
  working file after the final sync.

Run with:

    DATABASE_URL=postgres://pontoon@127.0.0.1:5433/pontoon \\
    pytest pontoon/batch/tests/test_rollback_git_demo.py -s
"""

import os
import subprocess

import pytest

from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pontoon.actionlog.models import ActionLog
from pontoon.base.models import Entity, Repository, Translation
from pontoon.batch.models import ReplaceBatch, ReplaceBatchItem
from pontoon.sync.models import Sync
from pontoon.sync.tasks import sync_project_task
from pontoon.test.factories import LocaleFactory, ProjectFactory, UserFactory


AJAX = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

SOURCE_FTL = """\
term_a = Download
term_b = Download settings
term_c = Upload report
"""

INITIAL_TARGET_FTL = "# kg localization (empty initially)\n"


def git(args, cwd=None, check=True):
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Demo Author")
    env.setdefault("GIT_AUTHOR_EMAIL", "demo@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Demo Author")
    env.setdefault("GIT_COMMITTER_EMAIL", "demo@example.com")
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {args} failed in {cwd}:\n{proc.stdout}\n{proc.stderr}"
        )
    return proc


def build_local_git_remote(root):
    """Create a bare remote and a seeded clone with source + locale files."""
    seed = root / "seed"
    seed.mkdir()
    git(["init", "-b", "main"], cwd=seed)
    git(["config", "user.name", "Demo Author"], cwd=seed)
    git(["config", "user.email", "demo@example.com"], cwd=seed)

    (seed / "en-US").mkdir()
    (seed / "en-US" / "messages.ftl").write_text(SOURCE_FTL, encoding="utf-8")
    (seed / "kg").mkdir()
    (seed / "kg" / "messages.ftl").write_text(INITIAL_TARGET_FTL, encoding="utf-8")

    git(["add", "-A"], cwd=seed)
    git(["commit", "-m", "Seed source and empty kg locale"], cwd=seed)

    bare = root / "remote.git"
    git(["init", "--bare", "-b", "main", "remote.git"], cwd=root)
    assert bare.exists()
    git(["remote", "add", "origin", str(bare)], cwd=seed)
    git(["push", "-u", "origin", "main"], cwd=seed)
    return bare


class GitDemoWorld:
    def __init__(self, tmp_path):
        self.root = tmp_path
        self.media = tmp_path / "media"
        self.media.mkdir()
        self._media_root = settings.MEDIA_ROOT
        settings.MEDIA_ROOT = str(self.media)

        self.bare = build_local_git_remote(tmp_path)

        self.locale = LocaleFactory(code="kg", name="Klingon")
        self.lead = UserFactory(username="git-demo-lead", is_superuser=True)
        self.translator = UserFactory(username="git-demo-translator")
        self.reviewer = UserFactory(username="git-demo-reviewer")
        self.locale.translators_group.user_set.add(self.translator)
        self.locale.managers_group.user_set.add(self.reviewer)

        self.project = ProjectFactory(
            slug="git-rollback-demo",
            name="Git Rollback Demo",
            locales=[self.locale],
            repositories=[],
        )
        self.repo = Repository.objects.create(
            project=self.project,
            type=Repository.Type.GIT,
            url=str(self.bare),
            branch="",
        )

        self.lead_client = Client()
        self.lead_client.force_login(self.lead)
        self.translator_client = Client()
        self.translator_client.force_login(self.translator)
        self.reviewer_client = Client()
        self.reviewer_client.force_login(self.reviewer)

    def restore_media_root(self):
        settings.MEDIA_ROOT = self._media_root

    @property
    def checkout_path(self):
        return self.repo.checkout_path

    def sync(self):
        sync_project_task(self.project.pk)
        latest = Sync.objects.filter(project=self.project).latest("start_time")
        assert latest.status == Sync.Status.DONE, (
            f"Git sync failed: status={latest.status} error={latest.error!r}"
        )

    def file_text(self, locale_code="kg", path="messages.ftl"):
        target = os.path.join(self.checkout_path, locale_code, path)
        with open(target, encoding="utf-8") as handle:
            return handle.read()

    def git_log(self):
        proc = git(["log", "--oneline", "--decorate"], cwd=self.checkout_path)
        return proc.stdout.strip()

    def git_show_file(self, revision, locale_code="kg", path="messages.ftl"):
        proc = git(
            ["show", f"{revision}:{locale_code}/{path}"],
            cwd=self.checkout_path,
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else None

    def head_revision(self):
        return git(["rev-parse", "HEAD"], cwd=self.checkout_path).stdout.strip()

    def entity(self, key):
        return Entity.objects.get(
            resource__project=self.project,
            resource__path="messages.ftl",
            key=[key],
        )

    def seed_translation(self, key, literal, *, approved=True):
        entity = self.entity(key)
        now = timezone.now()
        translation = Translation(
            entity=entity,
            locale=self.locale,
            user=self.lead,
            string=f"{key} = {literal}",
            value=[literal],
            active=True,
            approved=approved,
            approved_user=self.lead if approved else None,
            approved_date=now if approved else None,
        )
        translation.save()
        return translation

    def replace(self, entity_pks, find, replace):
        response = self.lead_client.post(
            reverse("pontoon.batch.edit.translations"),
            {
                "locale": self.locale.code,
                "action": "replace",
                "entities": ",".join(str(pk) for pk in entity_pks),
                "find": find,
                "replace": replace,
            },
            **AJAX,
        )
        assert response.status_code == 200, response.content
        return response.json()

    def preview(self, batch_id, entity_pks=None):
        data = {"batch": batch_id}
        if entity_pks is not None:
            data["entities"] = ",".join(str(pk) for pk in entity_pks)
        response = self.lead_client.post(
            reverse("pontoon.batch.rollback.preview"), data, **AJAX
        )
        assert response.status_code == 200, response.content
        return response.json()

    def execute(self, token):
        response = self.lead_client.post(
            reverse("pontoon.batch.rollback.execute"),
            {"preview_token": str(token)},
            **AJAX,
        )
        assert response.status_code == 200, response.content
        return response.json()

    def later_finalize_separately_reviewed(self, key, literal):
        """Translator's own later revision + reviewer approval for one entry."""
        entity = self.entity(key)
        suggestion = Translation(
            entity=entity,
            locale=self.locale,
            user=self.translator,
            string=f"{key} = {literal}",
            value=[literal],
            active=False,
            approved=False,
        )
        suggestion.save()
        suggestion.approve(self.reviewer)
        ActionLog.objects.create(
            action_type=ActionLog.ActionType.TRANSLATION_APPROVED,
            performed_by=self.reviewer,
            translation=suggestion,
        )
        entity.reset_active_translation(locale=self.locale)
        suggestion.refresh_from_db()
        return suggestion


@pytest.mark.django_db
def test_batch_partial_rollback_with_real_git_and_separate_review(tmp_path):
    world = GitDemoWorld(tmp_path)
    try:
        # Initial sync imports the source entities from the seeded Git repo.
        world.sync()
        assert {
            e.key[0] for e in Entity.objects.filter(resource__path="messages.ftl")
        } == {
            "term_a",
            "term_b",
            "term_c",
        }

        # Pre-batch current translations use the correct terminology.
        world.seed_translation("term_a", "Download file")
        world.seed_translation("term_b", "Download settings")
        world.seed_translation("term_c", "Upload report")

        # --- The bad terminology batch: Download -> Downloader -------------
        entities = [world.entity(k) for k in ("term_a", "term_b", "term_c")]
        replace_result = world.replace(
            [e.pk for e in entities], "Download", "Downloader"
        )
        batch_id = replace_result["batch_id"]
        assert replace_result["count"] == 2  # term_c has no "Download" match
        assert replace_result["invalid_translation_count"] == 0

        # Batch changes are synced to the temporary Git repo via a new commit.
        world.sync()
        batch_commit = world.head_revision()
        batch_file = world.file_text()
        assert "term_a = Downloader file" in batch_file
        assert "term_b = Downloader settings" in batch_file
        assert "term_c = Upload report" in batch_file
        assert "Download file" not in batch_file

        # --- Translator later finalizes term_b individually, back to the same
        # literal as the pre-batch translation; a reviewer approves it. ------
        later_b = world.later_finalize_separately_reviewed(
            "term_b", "Download settings"
        )
        assert later_b.approved is True
        assert later_b.approved_user_id == world.reviewer.pk

        # The normal next Git sync commits the translator's finalized result.
        world.sync()
        translator_commit = world.head_revision()
        assert translator_commit != batch_commit
        assert "term_b = Download settings" in world.file_text()
        assert "term_a = Downloader file" in world.file_text()

        # --- Lead previews the batch rollback ------------------------------
        preview = world.preview(batch_id)
        by_entity = {item["entity_id"]: item for item in preview["items"]}
        item_a = by_entity[world.entity("term_a").pk]
        item_b = by_entity[world.entity("term_b").pk]
        item_c = by_entity[world.entity("term_c").pk]
        assert item_a["eligible"] is True
        assert item_b["eligible"] is False
        assert item_b["reason"] == "later_edit"
        assert item_b["detail"]["same_literal_as_before"] is True
        assert item_c["reason"] == "item_unchanged"

        # Execute the rollback for the whole recorded selection.
        rollback_result = world.execute(preview["token"])
        assert rollback_result["counts"] == {
            "total": 3,
            "rolled_back": 1,
            "skipped": 2,
        }
        dispositions = {item["entity_id"]: item for item in rollback_result["items"]}
        assert dispositions[world.entity("term_a").pk]["disposition"] == "rolled_back"
        assert dispositions[world.entity("term_b").pk]["reason"] == "later_edit"

        # The rollback is reflected in Git through a NEW normal sync commit.
        world.sync()
        rollback_commit = world.head_revision()
        assert rollback_commit not in (batch_commit, translator_commit)

        final_file = world.file_text()
        assert "term_a = Download file" in final_file
        assert "term_b = Download settings" in final_file
        assert "term_c = Upload report" in final_file
        assert "Downloader" not in final_file

        # Git history is append-only: the batch commit still contains the
        # batch value, and the rollback change is a separate later commit.
        assert "term_a = Downloader file" in world.git_show_file(batch_commit)
        assert "term_b = Downloader settings" in world.git_show_file(batch_commit)
        assert "term_a = Download file" in world.git_show_file(rollback_commit)

        log = world.git_log()
        print("\n=== Temporary local Git repository log ===")
        print(log)
        print("=== Final kg/messages.ftl ===")
        print(final_file)
        assert log.count("\n") >= 3  # seed + batch + translator + rollback

        # --- Database state matches the retained translations ---------------
        active_a = world.entity("term_a").translation_set.get(active=True)
        assert active_a.string == "term_a = Download file"
        assert active_a.approved is True

        active_b = world.entity("term_b").translation_set.get(active=True)
        assert active_b.pk == later_b.pk
        assert active_b.string == "term_b = Download settings"
        assert active_b.approved_user_id == world.reviewer.pk

        batch = ReplaceBatch.objects.get(pk=batch_id)
        assert batch.status == ReplaceBatch.Status.PARTIALLY_ROLLED_BACK
        item_b_record = ReplaceBatchItem.objects.get(
            batch=batch, entity_id_snapshot=world.entity("term_b").pk
        )
        assert item_b_record.rollback_status == ReplaceBatchItem.RollbackStatus.SKIPPED
        assert item_b_record.last_skip_reason == "later_edit"

        # Repeating the same confirmation replays the original result.
        repeat = world.execute(preview["token"])
        assert repeat["replayed"] is True
        assert repeat["rollback_id"] == rollback_result["rollback_id"]

        # The Git working tree is clean after the final sync (no uncommitted
        # Pontoon output left behind).
        status_proc = git(["status", "--porcelain"], cwd=world.checkout_path)
        assert status_proc.stdout.strip() == ""
    finally:
        world.restore_media_root()


@pytest.mark.django_db
def test_rollback_before_sync_never_rewrites_rolled_back_value(tmp_path):
    """Batch values that were never synced must not be written after rollback."""
    world = GitDemoWorld(tmp_path)
    try:
        world.sync()  # import source entities only
        world.seed_translation("term_a", "Download file")
        world.seed_translation("term_b", "Download settings")

        entities = [world.entity("term_a"), world.entity("term_b")]
        batch_id = world.replace([e.pk for e in entities], "Download", "Downloader")[
            "batch_id"
        ]

        # Roll back term_a BEFORE any sync of the batch.
        preview = world.preview(batch_id, entity_pks=[entities[0].pk])
        result = world.execute(preview["token"])
        assert result["counts"] == {"total": 1, "rolled_back": 1, "skipped": 0}

        # One normal sync now writes the restored A and the still-batch B.
        world.sync()
        content = world.file_text()
        assert "term_a = Download file" in content
        assert "term_a = Downloader file" not in content
        assert "term_b = Downloader settings" in content

        # The sync created a normal Pontoon commit.
        assert "Pontoon/" in world.git_log()
        status_proc = git(["status", "--porcelain"], cwd=world.checkout_path)
        assert status_proc.stdout.strip() == ""
    finally:
        world.restore_media_root()


@pytest.mark.django_db
def test_rollback_and_later_edit_coexist_in_one_sync(tmp_path):
    """Interleaving: partial rollback plus a later edit on another entry."""
    world = GitDemoWorld(tmp_path)
    try:
        world.sync()
        world.seed_translation("term_a", "Download file")
        world.seed_translation("term_b", "Download settings")
        world.seed_translation("term_c", "Upload report")

        entities = [world.entity(k) for k in ("term_a", "term_b", "term_c")]
        batch_id = world.replace([e.pk for e in entities], "Download", "Downloader")[
            "batch_id"
        ]

        # Roll back only term_a.
        preview = world.preview(batch_id, entity_pks=[world.entity("term_a").pk])
        world.execute(preview["token"])

        # Meanwhile a translator finalizes term_c with new wording.
        world.later_finalize_separately_reviewed("term_c", "Upload status")

        # A single subsequent sync must write the restored A, the batch B
        # and the later-edited C without dropping any of them.
        world.sync()
        content = world.file_text()
        assert "term_a = Download file" in content
        assert "term_b = Downloader settings" in content
        assert "term_c = Upload status" in content
        assert "Upload report" not in content
    finally:
        world.restore_media_root()
