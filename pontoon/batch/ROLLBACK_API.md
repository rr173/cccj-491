# Reversible replace batches (batch rollback)

The batch find-and-replace entry point (`POST /batch-edit-translations/` with
`action=replace`) now records a **replace batch** for every run. A recorded
batch can be previewed and rolled back, with per-entry skip reasons and full
audit history. The implementation lives in:

- `pontoon/batch/models.py` — `ReplaceBatch`, `ReplaceBatchItem`,
  `RollbackPreview`, `BatchRollback`, `BatchRollbackItem`
- `pontoon/batch/rollback.py` — planning, eligibility and execution
- `pontoon/batch/views.py` / `forms.py` / `urls.py` — HTTP endpoints
- `pontoon/batch/tests/test_rollback.py` — endpoint/service tests
- `pontoon/batch/tests/test_rollback_git_demo.py` — real temporary local Git
  repository end-to-end demonstration

Historical replacements are **never** turned into batches: batches exist only
for replace runs executed by the new code.

## Scope and permissions

A batch is scoped to **one project + one locale** and to the explicitly
selected entity ids sent to the replace endpoint (the same selection the
existing UI sends). Mixed-project replace calls are rejected with `400`.

Rollback endpoints require an authenticated user with **current** translate
permission for the batch's project/locale (`can_translate`, the same check the
replace entry uses) and refuse read-only project/locales (`readonly_exists`).
All endpoints require the AJAX header `X-Requested-With: XMLHttpRequest`.

The original replacement rule (`find`/`replace`), the same replacement
implementation (including Fluent text-element handling) and the same format
checks are reused; rollback itself does not re-run the replacement rule — it
restores the snapshot of the pre-batch translation as a new revision.

## Recording a batch (existing entry, extended response)

```bash
curl -X POST 'https://pontoon.example/batch-edit-translations/' \
  -H 'X-Requested-With: XMLHttpRequest' \
  -H 'Cookie: sessionid=…' \
  --data-urlencode 'locale=kg' \
  --data-urlencode 'action=replace' \
  --data-urlencode 'entities=101,102,103' \
  --data-urlencode 'find=Download' \
  --data-urlencode 'replace=Downloader'
```

Response (new keys `batch_id` / `batch_uuid` are added to the historical
response shape):

```json
{
  "count": 2,
  "invalid_translation_count": 1,
  "badge_update": {},
  "batch_id": 42,
  "batch_uuid": "9c2f…-…"
}
```

Each selected entry gets a `ReplaceBatchItem` with one of three outcomes:

| outcome        | meaning                                                                                                              |
| -------------- | -------------------------------------------------------------------------------------------------------------------- |
| `applied`      | the rule changed the active translation; the old row was deactivated/rejected and a new approved translation created |
| `unchanged`    | no `find` match, or the replacement produced the same string                                                         |
| `check_failed` | the replacement result failed format checks; the original translation was left untouched                             |

For `applied` items the record stores the old/new translation ids, JSON
snapshots of content and review state before/after the batch, and the ids of
the batch's own `ActionLog` rows.

## List batches (discovery)

```
GET /batch-replace-batches/?project=7&locale=kg
```

```json
{
  "status": true,
  "batches": [
    {
      "id": 42,
      "uuid": "…",
      "find": "Download",
      "replace": "Downloader",
      "status": "partially_rolled_back",
      "created_at": "2026-12-08T05:00:00+00:00",
      "user": "lead",
      "item_counts": { "applied": 2, "unchanged": 1, "check_failed": 0 },
      "rollback_counts": { "pending": 0, "rolled_back": 1, "skipped": 1 }
    }
  ]
}
```

## Preview a rollback

```bash
curl -X POST 'https://pontoon.example/batch-rollback-preview/' \
  -H 'X-Requested-With: XMLHttpRequest' \
  -H 'Cookie: sessionid=…' \
  --data-urlencode 'batch=42' \
  --data-urlencode 'entities=101,102'   # optional: explicit subset -> partial rollback
```

Response:

```json
{
  "status": true,
  "token": "7d1b…-…",
  "fingerprint": "sha256…",
  "batch": {
    "id": 42,
    "project": { "id": 7, "slug": "demo" },
    "locale": { "code": "kg" },
    "find": "Download",
    "replace": "Downloader",
    "status": "completed"
  },
  "selection": [1201, 1202],
  "items": [
    {
      "item_id": 1201,
      "entity_id": 101,
      "entity_key": ["term_a"],
      "outcome": "applied",
      "eligible": true,
      "reason": null,
      "reason_message": null,
      "same_literal_as_before": false,
      "current_translation_id": 9001,
      "restored_string": "Download file",
      "detail": { "batch_new_translation_id": 9001, "later_log_ids": [] }
    },
    {
      "item_id": 1202,
      "entity_id": 102,
      "entity_key": ["term_b"],
      "outcome": "applied",
      "eligible": false,
      "reason": "later_edit",
      "reason_message": "批次之后有新的译文定稿；保留后来的结果，不覆盖。",
      "same_literal_as_before": true,
      "current_translation_id": 9010,
      "restored_string": "Download settings",
      "detail": {
        "same_literal_as_before": true,
        "current_string": "Download settings"
      }
    }
  ],
  "summary": {
    "total": 2,
    "rollbackable": 1,
    "skipped": 1,
    "by_reason": { "later_edit": 1 }
  }
}
```

The `token` is an opaque, single-use confirmation token bound to a fingerprint
of every eligibility-relevant state. The preview is stored (`RollbackPreview`)
so execution can detect drift.

### Skip reason codes

| code                  | condition                                                                                                                                                      |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `item_unchanged`      | batch item was `unchanged`; nothing to undo                                                                                                                    |
| `item_check_failed`   | batch item was `check_failed`; the batch never modified it                                                                                                     |
| `already_rolled_back` | the item was restored by an earlier rollback                                                                                                                   |
| `source_deleted`      | the source entity was deleted or marked obsolete                                                                                                               |
| `source_rebuilt`      | the entity was deleted and recreated with the same key                                                                                                         |
| `source_changed`      | the source string/value changed after the batch                                                                                                                |
| `later_edit`          | a later translation revision is now active (includes the case where the later work reproduces the old literal exactly, e.g. a separately reviewed translation) |
| `later_review`        | the batch translation's content/review state changed via review                                                                                                |
| `current_missing`     | no active translation exists for the entry                                                                                                                     |
| `concurrent_change`   | a locked re-check during execution found a race                                                                                                                |
| `selection_invalid`   | requested entity ids are not part of the batch (HTTP 400)                                                                                                      |

A routine outbound Git sync (database → repository) only writes files and does
not modify translation content or review state, so it never makes an item
ineligible.

## Execute the rollback

```bash
curl -X POST 'https://pontoon.example/batch-rollback-execute/' \
  -H 'X-Requested-With: XMLHttpRequest' \
  -H 'Cookie: sessionid=…' \
  --data-urlencode 'preview_token=7d1b…-…'
```

Success (HTTP 200):

```json
{
  "status": true,
  "replayed": false,
  "token": "7d1b…-…",
  "rollback_id": 5,
  "batch_id": 42,
  "batch_uuid": "…",
  "batch_status": "partially_rolled_back",
  "counts": { "total": 3, "rolled_back": 1, "skipped": 2 },
  "items": [
    {
      "item_id": 1201,
      "entity_id": 101,
      "disposition": "rolled_back",
      "reason": "",
      "restored_translation_id": 9100,
      "restored_string": "term_a = Download file"
    },
    {
      "item_id": 1202,
      "entity_id": 102,
      "disposition": "skipped",
      "reason": "later_edit",
      "restored_translation_id": null
    },
    {
      "item_id": 1203,
      "entity_id": 103,
      "disposition": "skipped",
      "reason": "item_unchanged",
      "restored_translation_id": null
    }
  ]
}
```

Semantics:

- Eligible items are restored by **creating a new Translation revision** that
  carries the pre-batch literal/value/properties and the pre-batch review
  state (approved/rejected/fuzzy/pretranslated and reviewer/date snapshots).
  The batch-created translation is deactivated and marked rejected by the
  rollback actor; its TM entry is removed through the standard supersession
  path and the restored revision gets the normal TM entry. All standard
  `Translation.save()` side effects run (stats delta, `ChangedEntityLocale`,
  latest translation, terminology reset), and affected
  `TranslatedResource` stats are recalculated.
- Skipped items are recorded per entry (`BatchRollbackItem`) with the reason;
  their current translations and review state are never touched.
- The batch aggregate status becomes `rolled_back` only when **every** applied
  item was restored; otherwise `partially_rolled_back` once at least one was
  restored.
- If the live plan differs from the preview fingerprint (any later edit,
  review, source change or log activity), execution is refused with
  `409 {"code": "preview_stale", "preview": <fresh preview>}` and no rollback
  is applied. The caller should re-preview and confirm again.
- Re-posting the **same successful token** returns the original stored result
  with `"replayed": true` (one `BatchRollback` per preview token, enforced by
  a one-to-one constraint).

## Interaction with Git sync

- The rollback marks affected entity/locale pairs as changed
  (`ChangedEntityLocale`), exactly like a normal translation edit, so the next
  normal `sync_project` writes the restored (or, for a previously unapproved
  state, cleared) entry to the locale file and creates a **new Pontoon commit**
  on top of the existing history. No history is rewritten.
- If the batch had already been synced, the rollback commit changes the file
  back to the restored literal (or empties/removes the entry when the restored
  state was not syncable).
- If the batch had **not** been synced yet, the batch value is deactivated
  before the first sync; the subsequent sync reads the current (restored)
  translations and can never write the rolled-back value.
- Interleaving with a running sync relies on the existing
  `ChangedEntityLocale.when <= sync_start` snapshot semantics: changes landing
  after the sync start survive for the next sync, and the rollback's
  row-locked re-check never overwrites a concurrent later revision.

## Running the demonstration tests

The Git demonstration creates a temporary bare repository and seeded clone
under `pytest`'s `tmp_path`, uses the real `git` CLI and the real Git sync
backend, and asserts the commit history and file contents:

```bash
DATABASE_URL=postgres://pontoon:pontoon@localhost:5432/pontoon \
  pytest pontoon/batch/tests/test_rollback.py \
         pontoon/batch/tests/test_rollback_git_demo.py -s
```

The `-s` output prints the temporary repository's `git log --oneline` and the
final `kg/messages.ftl` for the partial-rollback scenario.
