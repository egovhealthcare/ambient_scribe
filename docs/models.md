# CARE Scribe data model (v9)

Four tables in the `ambient_scribe` app, all extending `care.utils.models.base.BaseModel`. From `BaseModel` every row carries:

- **`external_id`** — a UUID, and the **only** identity exposed over the API (`id` / `session_id` / `file_id` / `job_id` all speak UUIDs, never the internal integer PK).
- `created_date`, `modified_date` (auto-managed), `deleted` (soft-delete flag).

Design invariants:

1. **The EMR points to Scribe, never the reverse.** Scribe stores no patient/encounter/EMR reference for linkage; `QuestionnaireResponse` on the EMR side carries `scribe_session_id`. `facility` is org scoping (like `user`), not patient identity.
2. **Log is truth; session is a derived view.** On any disagreement, recompute the session from the log.
3. **Enforcement is approximate; accounting is exact.** Quota gates on live `SUM(token_usage)`; the log is the disputable ledger.

---

## `Scribe` (the dictation session)

Table `ambient_scribe_scribe`. Conceptually the "session"; the class name stays `Scribe` (no table rename). Never queried to build a prompt — the client sends self-contained requests.

| Field                    | Type                                                                                 | Notes                                                                                                                                                                                                   |
| ------------------------ | ------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `external_id`            | UUID (BaseModel)                                                                     | the API `id`; the EMR stores this                                                                                                                                                                       |
| `requested_by`           | FK User (SET_NULL)                                                                   | owner; own-only queryset scoping                                                                                                                                                                        |
| `requested_in_facility`  | FK Facility (SET_NULL)                                                               | quota org scope                                                                                                                                                                                         |
| `requested_in_encounter` | FK Encounter (SET_NULL)                                                              | populated from `encounter_id` at create when the caller is on an encounter; lets history deep-link an encounter to the sessions that touched it. Still scoping/linkage, never patient identity (Rule 1) |
| `status`                 | `active` \| `committed` \| `abandoned`                                               | lifecycle only — **not** job state (that lives on the log)                                                                                                                                              |
| `transcript`             | JSON `{chunk_id: {"text": ...}}`                                                     | client owns ordering; retained as audit                                                                                                                                                                 |
| `ai_response`            | JSON                                                                                 | latest **extract** result; last-write-wins; retained as audit. A `resolve` call never writes here — it would clobber the proposals                                                                      |
| `config`                 | JSON `{"poll_ms": ...}`                                                              | set at create, immutable                                                                                                                                                                                |
| `outcomes`               | JSON `{"fields": {field_id: {"outcome": ..., "type": ...}}, "counts": {outcome: n}}` | judgments only, never values. `outcome` ∈ `accepted` \| `edited` \| `cleared` \| `rejected` — reported by the client as the clinician leaves the form                                                   |
| `feedback`               | JSON `{"rating": +1/-1/null, "comments": ...}`                                       |                                                                                                                                                                                                         |
| `attested_at`            | datetime (nullable)                                                                  | per-session attestation at create (legacy rows backfilled from `created_date`)                                                                                                                          |
| `committed_at`           | datetime (nullable)                                                                  | stamped when `status → committed`                                                                                                                                                                       |

Indexed on `(requested_by, -created_date)`. Convenience properties `audio_file_ids` / `document_file_ids` return the session's completed files of each type.

> Job/pipeline state left the session in v9. There is no more `CREATED→READY→GENERATING_*→COMPLETED` machine, no `form_data`/`prompt`/`text`/`chat_model`/`transcript_only` columns, and no `PATCH status=READY` trigger — inference starts only via explicit `POST /transcribe` or `/extract`.

---

## `ScribeFile` (one uploaded blob)

Table `ambient_scribe_scribefile`. A session owns N files (`session.files`). The `file_id` (`external_id`) is the single blob identity in the API and the log; storage paths are never exposed.

| Field              | Type                                                           | Notes                                                                                                 |
| ------------------ | -------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| `external_id`      | UUID                                                           | the API `file_id`                                                                                     |
| `session`          | FK Scribe (CASCADE, `related_name="files"`)                    | a file belongs to exactly one session; cannot cross sessions                                          |
| `mime_type`        | str                                                            | source of truth for the provider MIME + audio/image distinction                                       |
| `file_type`        | int enum `OTHER(0)` / `SCRIBE_AUDIO(1)` / `SCRIBE_DOCUMENT(2)` | derived server-side from `mime_type`; also the S3 key partition                                       |
| `internal_name`    | str                                                            | PII-safe minted name (`uuid4 + epoch [+ ext]`); the S3 object key is `f"{file_type}/{internal_name}"` |
| `name`             | str                                                            | client-supplied display name                                                                          |
| `meta`             | JSON                                                           | `{"length": <ms>}` for audio (drives the transcribe output-token cap)                                 |
| `upload_completed` | bool                                                           | set via the PATCH step; enqueue requires it `True`                                                    |
| `uploaded_by`      | FK User (SET_NULL)                                             |                                                                                                       |
| `associating_id`   | str                                                            | **legacy** — old free-text link, retained; superseded by the `session` FK                             |
| `signed_url`       | str (nullable)                                                 | legacy column; the v9 upload flow returns the URL in the response and does **not** persist it         |

Storage is via `S3FilesManager(BucketType.PATIENT)`. `associating_id` was backfilled into the `session` FK during migration (invalid legacy values left null).

---

## `ScribeRequestLog` (the job log — append-driven telemetry + quota truth)

Table `ambient_scribe_scriberequestlog`. **One row per inference call**, created at enqueue time and driven `pending → running → done/failed`. This row _is_ the quota accounting and the durable job state (replacing Celery's ambiguous `PENDING`).

| Field              | Type                                                          | Notes                                                                                                                                                             |
| ------------------ | ------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `job_id`           | str, **unique**                                               | the Celery task id; keys de-duplication so redelivery can't double-log or double-call the provider                                                                |
| `session`          | FK Scribe (CASCADE, `related_name="logs"`)                    | → `requested_by` powers `GET /jobs` ownership                                                                                                                     |
| `endpoint`         | str                                                           | `transcribe` \| `extract` \| `resolve`                                                                                                                            |
| `status`           | str                                                           | `pending` \| `running` \| `done` \| `failed`                                                                                                                      |
| `model_version`    | str                                                           | provider/model that served the call                                                                                                                               |
| `request_payload`  | JSON                                                          | **metadata + file_ids only — never audio/image bytes** (`chunk_id`, `file_id`s, `schema_hash`, sizes)                                                             |
| `response_payload` | JSON (nullable)                                               | the model result; the audit record served back by `GET /jobs` and the session trace. For a `resolve` call this is the `term → candidates → selection` audit trail |
| `token_usage`      | JSON `{"input_text", "input_audio", "input_image", "output"}` | retained forever; the quota ledger                                                                                                                                |
| `duration_ms`      | int (nullable)                                                |                                                                                                                                                                   |
| `error`            | text (nullable)                                               | failure detail; the **session is never** marked failed by inference                                                                                               |

Indexed on `(session, created_date)` and `(session, endpoint, status)` — the second backs the extract in-flight guard.

**Concurrency (guarded claim + lease).** `run_inference` claims the row with an atomic `pending → running` update stamping `modified_date`. A redelivered task whose row is already `done` returns the stored result; one still `running` within the lease no-ops; one `running` past `JOB_LEASE_SECONDS` (derived = Celery soft-time-limit + 300s, so a legitimate long call is never falsely reclaimed) is reclaimed via a predicate + rowcount check so two stale redeliveries can't both proceed. The provider is thus never called twice.

Migration folded the legacy `meta.processings` / `meta.iterations` and the old `chat_input_tokens` / `chat_output_tokens` totals into per-session log rows (one dated snapshot row carries the cost; per-entry rows carry `token_usage={}` to avoid double-billing).

---

## `ScribeQuota`

Table `ambient_scribe_scribequota`. Set via Django admin (no public write endpoint). Two row types on one table, enforced by `clean()`:

- **`(facility, user=NULL)`** — a facility budget, with an optional per-user sub-cap.
- **`(user, facility=NULL)`** — a standalone user budget.
- **`(user, facility)` both set** — holds the user's TNC acceptance + `allow_*` flags for that facility (created by `accept-tnc`).

| Field                           | Notes                                                                               |
| ------------------------------- | ----------------------------------------------------------------------------------- |
| `tokens`                        | monthly facility token budget                                                       |
| `tokens_per_user`               | per-user monthly sub-cap within the facility                                        |
| `allow_ocr`                     | required when a request carries images                                              |
| `allow_scribe`                  | required for `extract`                                                              |
| `allow_notes_scribe`            | required for `transcribe` (transcript-only)                                         |
| `tnc_hash`, `tnc_accepted_date` | the durable per-user TNC contract; the gate requires `tnc_hash == hash(SCRIBE_TNC)` |

**Usage has no stored counter.** `used(user, facility)` sums `token_usage` over `ScribeRequestLog` (joined through `session`) for the current month, cache-free — accounting is always exact and there is no drift to repair. The old write-back `used` column was dropped.

The enqueue gate (`quota.check_quota`) short-circuits with an explicit reason on the first failure: missing facility/user quota → TNC mismatch → facility tokens exhausted → per-user tokens exhausted → OCR not allowed (when images) → per-endpoint scribe flag not allowed. A user **or** facility flag grants (either-grants semantics).

---

## Retention

CARE is an EMR. Everything is **retained as audit for the life of the record** — there is no content window and no purge task. Session content and the AI-call trace sit at the same tier.

| Data                                       | Mechanism                                                                                          |
| ------------------------------------------ | -------------------------------------------------------------------------------------------------- |
| `session.transcript` / `ai_response`       | retained; the auditable record of what was dictated and what Scribe proposed                       |
| log `request_payload` / `response_payload` | retained; `request_payload` carries ids + `schema_hash` only (no inline bytes), `response_payload` in full |
| file objects (audio, images)               | GCS lifecycle = cost-class transitions only; Scribe never deletes                                  |

Because nothing is purged, PHI exposure is bounded by **access**, not deletion: sessions and their traces are owner-scoped, and cross-user reads require `is_staff` (`?scope=all`). CMEK, access controls, and cold storage apply. If a deployment ever needs a purge, it is a new opt-in task — not the default.

---

## Server settings (Google/Vertex only)

`SCRIBE_MODEL` (default `gemini-2.5-flash`) · `SCRIBE_POLL_MS` (default `1000`) · `SCRIBE_GOOGLE_PROJECT_ID` / `SCRIBE_GOOGLE_LOCATION` (required) · `SCRIBE_GOOGLE_APPLICATION_CREDENTIALS_B64` · `SCRIBE_TRANSCRIBE_LANGUAGE` (empty = auto-detect) · `SCRIBE_TNC` · `SCRIBE_EXTRACT_PROMPT_OVERRIDES` (per-questionnaire prompts, keyed by slug; a dict or JSON string) · `SCRIBE_RESOLVE_ENABLED` (default `true`; off ⇒ ambiguous terms are left uncoded). `JOB_LEASE_SECONDS` is derived, not configurable.

Extract-tuning constants live in `tasks/scribe.py`, not settings: `EXTRACT_TEMPERATURE` (0.1), `EXTRACT_MAX_OUTPUT_TOKENS` (16384), `EXTRACT_THINKING_BUDGET` (0 for flash, 1024 for pro). The client sends a `questionnaire_slug` for prompt selection — never prompt text; a client-supplied prompt would be a prompt-injection vector into a clinical form. OpenAI/Azure and per-request model overrides were removed.
