# CARE Scribe API (v9)

Scribe is a metered AI utility: audio/images in, form proposals out. It is **not** a record or a PHI store — the EMR is the system of record, the client is the orchestrator.

All routes are mounted under the plugin prefix `/api/ambient_scribe/`. Every endpoint requires an authenticated session (`IsAuthenticated`). Sessions and files **404 unless owned by the caller** (`requested_by == request.user`).

Model choice, prompts, and provider are server config (Google/Vertex, `SCRIBE_MODEL`) — there are no per-request model overrides.

## Conventions

- **`id` everywhere is the UUID `external_id`**, never the internal integer PK. Request bodies pass `session_id` / `file_id` as these UUIDs.
- Inference is **enqueue-and-poll**: `POST /transcribe`, `POST /extract` and `POST /resolve` return `202 {job_id}`; the client polls `GET /jobs/{job_id}` at `config.poll_ms`. No streaming, no WebSockets.
- **One binary-upload path, no inline base64.** All audio/image bytes go through the upload endpoint → a `ScribeFile`. `/transcribe` and image/audio evidence reference a `file_id`.
- Error shapes: `400` (validation / quota / policy denial, body `{"detail": "..."}` or field errors), `404` (unknown or not owned), `409` (an extract is already in flight for the session).

---

## Sessions

### `POST /scribe/sessions` — create a session

```jsonc
// request
{
  "attestation": true,
  "facility_id": "<facility uuid>",
  "encounter_id": "<encounter uuid>"   // optional
}
```

- `attestation` must be truthy (the user acknowledges no identifiers belong in session content) or the request is rejected.
- `facility_id` is validated against the caller's `FacilityOrganizationUser` membership. It is **org scoping for quota only** — never patient/encounter identity.
- `encounter_id` is optional and must belong to the same facility. It links the session so history can deep-link from an encounter to the sessions that touched it.
- On create the server sets `attested_at = now` and `config = {"poll_ms": SCRIBE_POLL_MS}`.

### `GET /scribe/sessions/` — list sessions (history)

Owner-scoped: returns only the caller's sessions. Paginated (`limit`/`offset`).

Filters: `status`, `facility`, `encounter`, `created_after`, `created_before` (ISO-8601).

Each row is annotated **in SQL** — one query per page regardless of size — with `total_tokens`, `call_count`, `failed_count`, and the `model_version` of the most recent call.

`?scope=all` widens to every user's sessions and requires `is_staff` (the audit path); anything else `404`s. **Facility-admin visibility is deliberately not implemented** — letting an admin read other clinicians' transcripts is a privacy decision, not a queryset tweak.

### `GET /scribe/sessions/{id}/logs/` — the AI-call trace

Every inference made for the session, oldest first. Owner-scoped like the session itself.

```jsonc
{
  "results": [
    {
      "id": "…", "job_id": "…",
      "endpoint": "extract",           // transcribe | extract | resolve
      "status": "done",                // pending | running | done | failed
      "model_version": "gemini-2.5-flash",
      "request_payload": { "schema_hash": "…" },   // ids and hashes only, never bytes
      "response_payload": { … },
      "token_usage": { "input_text": 1981, "input_audio": 0, "input_image": 0, "output": 732 },
      "duration_ms": 3925,
      "error": null,
      "schema_hash": "…"
    }
  ]
}
```

Token usage is broken out **by modality** on purpose: audio and output tokens dominate cost, and a single summed number hides which one you are paying for. `schema_hash` is surfaced separately because it is how you tell "the questionnaire changed" apart from "the model got worse".

> **Retention note.** CARE is an EMR: sessions and their AI-call trace are **retained in full** for the life of the record — no content window, no purge. `response_payload` for an `extract` holds PHI-derived proposals, so access is owner-scoped (staff-only `?scope=all`) and must stay that way.

### `PATCH /scribe/sessions/{id}` — commit, abandon, report outcomes

```jsonc
{
  "status": "committed",              // or "abandoned"
  "outcomes": {
    "fields": { "diagnosis": { "outcome": "accepted", "type": "diagnosis" } },
    "counts": { "accepted": 8, "edited": 1 }
  },
  "feedback": { "rating": 1, "comments": "…" }
}
```

`outcome` is one of `accepted` | `edited` | `cleared` | `rejected`. This is the production signal on whether the fill was any good; it is stored per session and shown on the Session Detail page.

```jsonc
// response 201 (detail shape)
{ "id": "<uuid>", "status": "active", "config": { "poll_ms": 1000 },
  "transcript": {}, "ai_response": {}, "outcomes": {}, "updated_at": "..." }
```

### `GET /scribe/sessions/{id}` — detail (refill / crash recovery)

```jsonc
{ "id": "...", "status": "active", "config": { "poll_ms": 1000 },
  "transcript": { "000042-0-4800": { "text": "..." } },
  "ai_response": { "proposals": [ ... ] },
  "outcomes": { ... }, "feedback": { ... },
  "facility": { "id": "...", "name": "..." },
  "encounter": { "id": "..." },
  "updated_at": "..." }
```

Notes on `PATCH`:

- `status` may only move to `committed` or `abandoned`; `committed` stamps `committed_at`.
- `outcomes` holds **judgments only, never values** (posted as the clinician leaves the form).
- Sessions and their trace are retained in full as EMR audit (see [models — retention](./models.md#retention-tiers)); nothing is purged.

---

## Admin usage

There is no fleet-analytics endpoint. Per-user token usage this month is exposed on each quota row (`ScribeQuota.used`, log-derived) via `GET /quota/?facility_id=…` — `IsAdminUser`. Per-session cost and the AI-call trace are on `GET /scribe/sessions/{id}/logs/`. A fleet aggregate returns if and when there is production volume to justify it.

---

## Files (two-step signed upload)

Files are session-scoped and created under a session. The server derives everything sensitive — clients never see storage paths.

### `POST /scribe/sessions/{session_id}/files` — mint an upload

```jsonc
// request
{ "name": "chunk-42", "original_name": "chunk.ogg", "mime": "audio/ogg", "length": 8.4 }
```

- `mime` is validated against `settings.ALLOWED_MIME_TYPES`.
- `length` (seconds) is **required for `audio/*`** — the transcribe output-token cap is derived from it (stored as `meta["length"]` in ms). Optional for images.
- The server derives `file_type` from `mime` (`SCRIBE_AUDIO` / `SCRIBE_DOCUMENT`), mints a PII-safe `internal_name`, and sets `session` + `uploaded_by`. Client-supplied `file_type` / `associating_id` are **not** accepted.

```jsonc
// response 201
{ "file_id": "<uuid>", "mime": "audio/ogg",
  "upload_url": "https://... (signed PUT, ~1h expiry)", "expires_at": "..." }
```

The client then `PUT`s the bytes to `upload_url`. The signed URL is **return-only, never persisted**.

### `PATCH /scribe/sessions/{session_id}/files/{file_id}` — mark upload complete

```jsonc
// request
{ "upload_completed": true }
```

A job referencing a file that is not `upload_completed=True` is rejected at enqueue with a `400` (see below).

### `GET /scribe/sessions/{session_id}/files/{file_id}` — detail

```jsonc
{ "id": "...", "name": "...", "upload_completed": true, "internal_name": "...",
  "read_signed_url": "https://...", "mime_type": "audio/ogg", "length": 8400 }
```

---

## Inference (enqueue → 202)

Both endpoints require the session to be **owned and `active`** (a committed/abandoned session cannot enqueue work). The quota + policy gate runs **before** any job is created — a denial never leaves a job behind.

### `POST /scribe/transcribe`

```jsonc
// request — file_id only (no inline audio)
{
  "session_id": "<uuid>",
  "chunk_id": "000042-0-4800",   // client-assigned, self-ordering; resubmit same id = replacement
  "file_id": "<uuid>",           // an uploaded, completed, audio/* ScribeFile in this session
  "context_tail": "…last ~30s…", // accepted (documented contract); not yet consumed server-side
  "language_hints": ["ml", "en"] // accepted; not yet consumed server-side
}
// response 202
{ "job_id": "<celery task id>" }
```

Validation (all `400`/`404` before enqueue): `chunk_id` + `file_id` required; the file must belong to the session, be `upload_completed`, and have an `audio/*` mime; quota gate for `transcribe` (requires `allow_notes_scribe`).

### `POST /scribe/extract`

```jsonc
// request
{
  "session_id": "<uuid>",
  "questionnaire_schema": [ { "fields": [ ... ] } ],   // required, non-empty list; shape below
  "prior_proposals": [ ... ],                          // accepted; not yet consumed server-side
  "questionnaire_slug": "observation-form",            // optional; selects a server-side prompt
  "evidence": [
    { "type": "text",  "content": "full transcript so far" },
    { "type": "audio", "file_id": "<uuid>" },
    { "type": "image", "file_id": "<uuid>" }
  ]
}
// response 202
{ "job_id": "<celery task id>" }
```

Validation: `questionnaire_schema` must be a non-empty list; every `audio`/`image` evidence item must carry a `file_id`, and all referenced files must belong to the session and be `upload_completed`. `has_images` is derived from the **stored** file MIME, never from the client's `evidence[].type`. Quota gate for `extract` (requires `allow_scribe`; `allow_ocr` when images are present).

**Prompt overrides.** `questionnaire_slug` is a *key*, not a prompt. The server looks it up in `SCRIBE_EXTRACT_PROMPT_OVERRIDES` and falls back to `DEFAULT_EXTRACT_PROMPT` if absent. The prompt text never crosses the wire — a client-supplied prompt would be a prompt-injection vector straight into a clinical form.

**Field ids reach the model.** The `id` you send is used verbatim as the schema property name. Send readable snake_case derived from the question text (`provisional_diagnosis_notes`), never an opaque id: the property name is re-read on every emission and is the model's strongest cue for which field it is filling. Opaque keys measurably bleed values into the wrong slots.

**Descriptions are the only instruction channel.** A field's `description` must carry the question's own label. Without it the model sees an anonymous typed slot and will dump the whole transcript into the first free-text field.

**In-flight guard:** at most one `extract` may be pending/running per session — a second concurrent request gets `409 Conflict`. The guard is lease-aware: a `running` job whose worker died (stale past the job lease) is reclaimed rather than blocking forever.

#### `questionnaire_schema` field shape

Only the outer "non-empty list" check happens at the API boundary. The structure below is enforced by the worker, so a malformed schema still returns `202` and surfaces as a **failed job** on `GET /scribe/jobs/{job_id}`, not a `400`.

Each questionnaire needs a `fields` list. An entry that has its own `fields` key is a **group** and is recursed into; any other entry is a **leaf** and must carry `id` and `schema`. Groups may nest arbitrarily deep, but the tree is flattened before it reaches the model — group structure conveys nothing to the model and does not appear in the result.

```jsonc
"questionnaire_schema": [
  { "fields": [

      // leaf
      { "id": "consciousness_level", "schema": {
          "type": "string",
          "description": "Level of consciousness at time of assessment. Only fill if explicitly stated.",
          "enum": ["alert", "verbal", "pain", "unresponsive"]
      }},

      // group — recursed into; its own id/schema, if any, are ignored
      { "id": "vitals", "fields": [
          { "id": "bp_systolic", "schema": { "type": "integer", "description": "Systolic BP in mmHg" } }
      ]}

  ]}
]
```

The `fields` key is tested first, so an entry carrying **both** `fields` and `id`/`schema` is treated as a group and its own `id`/`schema` are silently dropped. A leaf must therefore never have a `fields` key.

A leaf's `schema` is passed **verbatim** to Gemini as that field's schema in the tool declaration — it is never inspected or rewritten. So it must be a valid Gemini/OpenAPI-subset JSON Schema, and:

- **`description`** is the only per-field instruction channel to the model. The top-level extract prompt is generic.
- **`enum`** is how you constrain a field to a fixed set of options. There is no separate `options` key.
- **`items` / nested `properties`** work, so a leaf may be an object or a list of objects (see below).
- Every field is optional — the generated schema always sends `required: []`.

##### Repeating sections (a list of objects)

Groups **cannot** express repetition — they are flattened into scalar leaves. Model a repeating section as a single leaf with an `array` schema instead:

```jsonc
{ "id": "medications", "schema": {
    "type": "array",
    "description": "All medications mentioned, one entry each. Omit if none stated.",
    "items": {
      "type": "object",
      "properties": {
        "name":      { "type": "string", "description": "Drug name, readable term" },
        "dose":      { "type": "string", "description": "e.g. '500 mg'" },
        "frequency": { "type": "string", "enum": ["od", "bd", "tds", "qds", "prn"] }
      }
    }
}}
```

The nested value round-trips untouched and arrives under that one key:

```json
{ "medications": [ { "name": "Amoxicillin", "dose": "500 mg", "frequency": "tds" } ] }
```

**The model's output is never validated against the schema you sent.** Whatever the provider returns is stored verbatim, so a missing property or an invented extra one reaches your client as-is — validate client-side if you depend on the shape. Note too that nested array-of-object schemas are far larger than scalar ones, and total schema size is what trips the "form is too large for Scribe" limit below.

Proposals come back in `result` as a **flat** dict keyed by leaf `id`, with unset fields omitted. Groups get no key — they contribute nothing to the result no matter how deeply nested the request was. For the example above:

```json
{ "consciousness_level": "alert", "bp_systolic": 120 }
```

**Leaf `id`s must be unique and non-empty across the whole flattened form — not merely unique within their group.** Groups provide no namespacing: leaves from every group are collected into one flat dict keyed by `id`, so two groups that each contain an `id: "notes"` collide and one silently overwrites the other. Leaves missing an `id` likewise all collapse into a single `""` entry. In both cases the surplus fields simply vanish from the proposals with no error.

Very large forms are rejected by the provider's cache-constraint limit and fail the job with "The form is too large for Scribe."

#### The `{evidence, value}` envelope

A leaf schema may be wrapped so the model quotes its source **before** it commits to a value:

```jsonc
{ "id": "diagnosis_notes", "schema": {
    "type": "object",
    "properties": {
      "evidence": { "type": "string", "description": "The exact phrase(s) supporting this value…" },
      "value":    { "type": "string" }
    },
    "propertyOrdering": ["evidence", "value"]
}}
```

2.5 preserves the schema's key order, so listing `evidence` first forces a quote-then-commit pass — a cheap chain-of-thought inside constrained decoding. It gives the client provenance to show the clinician, and it measurably *improves* accuracy rather than costing it (the model cannot commit to a value it was unable to quote). The proposal then comes back as `{"diagnosis_notes": {"evidence": "…", "value": "…"}}`; clients must unwrap it.

---

### `POST /scribe/resolve`

Terminology re-rank. The valueset expand endpoint ranks by **trigram similarity, which is not clinical relevance** — searching the condition valueset for "fever" ranks "Q fever" first, "cough" ranks "Smokers' cough" first. When lexical matching cannot settle a term with confidence, the client sends the spoken term, the sentence it came from, and the candidate list; the model picks one **or explicitly declines**.

```jsonc
// request — batched: one call resolves every ambiguous term in a fill
{
  "session_id": "<uuid>",
  "items": [
    { "term": "Lack of sleep",
      "context": "The patient is complaining mainly of a lack of sleep…",
      "candidates": ["Sleep deprivation", "Insomnia", "…"] }   // max 10 each, 50 items
  ]
}
// response 202 → poll → result
{
  "selections": [
    { "term": "Lack of sleep", "index": 0, "display": "Sleep deprivation",
      "candidates": ["Sleep deprivation", "…"] }
  ]
}
```

`index` is `null` when no candidate means the same thing, and **null is a correct, expected answer** — a wrong code in a chart is far worse than an uncoded entry the clinician can fill in themselves. Observed in practice: it declines "high fever" when offered *"At high risk for Ebola virus disease"*, and picks "Loss of appetite" over "Anorexia nervosa" for *"Anorexia"*.

Answers are **indices**, never codes or display strings — asking the model to reproduce an identifier verbatim reintroduces transcription error on the one field where an error corrupts the whole mapping.

The full `term → candidates → selection` triple is written to `ScribeRequestLog.response_payload`, which is the audit trail a compliance reviewer will ask for. Quota gate: `extract` (requires `allow_scribe`). Disable with `SCRIBE_RESOLVE_ENABLED=false`, in which case ambiguous terms are simply left uncoded.

---

## Polling

### `GET /scribe/jobs/{job_id}`

Reads the durable `ScribeRequestLog` row (not Celery's `AsyncResult`), so job state is unambiguous and ownership-checked. **404 unless the job's session is owned by the caller** — protects against cross-user result reads.

```jsonc
{ "status": "pending" | "running" | "done" | "failed",
  "result": {                                     // response_payload when done
    // transcribe: { "text": "..." }
    // extract:    { "proposals": [ { "field_link_id": "bp_systolic", "value": 118, ... } ] }
  },
  "error": "..." }                                // populated when failed
```

On `done`, the session view is also updated: transcribe merges `{chunk_id: {"text": ...}}` into `session.transcript` (atomic JSONB `||`, so concurrent chunks don't clobber each other); extract sets `session.ai_response`. These writes are skipped if the session left `active` mid-flight (finalized content is never clobbered).

**Retries are data-level:** resubmit a chunk with the same `chunk_id` to replace it; re-run extract to overwrite. Celery redelivery of the same task id is de-duplicated by the log's guarded claim — the provider is never called twice.

---

## Quota & policy (`/api/ambient_scribe/quota/...`)

Quota rows are managed via Django admin + the preserved `my-quota` / `accept-tnc` endpoints (unchanged from the prior plugin). Enforcement happens at the enqueue gate above. See [models — ScribeQuota](./models.md#scribequota) for the two-row-type scheme and the checks (`tokens`, `tokens_per_user`, `allow_ocr`, `allow_scribe`, `allow_notes_scribe`, TNC-hash acceptance). Usage is `SUM(token_usage)` over the request log, month-bucketed — no separate counter, no cache.
