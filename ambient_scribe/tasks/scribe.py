import base64
import json
import logging
import textwrap
from datetime import datetime, timedelta
from time import perf_counter

from celery import shared_task
from django.conf import settings
from django.db.models.expressions import RawSQL
from django.utils import timezone
from google import genai
from google.genai import types
from google.oauth2 import service_account

from ambient_scribe.models.scribe import Scribe
from ambient_scribe.models.scribe_file import ScribeFile
from ambient_scribe.models.scribe_request_log import ScribeRequestLog
from ambient_scribe.settings import plugin_settings
from ambient_scribe.utils import hash_string

logger = logging.getLogger(__name__)

TRANSCRIPT_ONLY_TRANSCRIBE_TEMPERATURE = 0.1

# Extract tuning. Temperature stays low but non-zero: at exactly 0 the 2.5 Flash
# structured-output path is prone to degenerate token repetition.
EXTRACT_TEMPERATURE = 0.1
# Thinking tokens are billed against max_output_tokens, so this must leave headroom
# for a large form's JSON on top of any thinking budget.
EXTRACT_MAX_OUTPUT_TOKENS = 16384
# Measured on the observation form (4 trials/arm, same transcript): a 512-token
# budget scored no better than none (26/30 vs 27/30 recall, zero false fills either
# way), so flash stays at 0 — literal, cheaper, faster. Pro keeps a real budget.
EXTRACT_THINKING_BUDGET = 0
EXTRACT_THINKING_BUDGET_PRO = 1024

# Derived, not a setting: guarantees the job lease always outlives the Celery
# soft time limit, so a long provider call is never falsely reclaimed as stale.
JOB_LEASE_SECONDS = settings.CELERY_TASK_SOFT_TIME_LIMIT + 300

DEFAULT_EXTRACT_PROMPT = textwrap.dedent(
    """
    You are a clinical scribe. You will receive a patient encounter as text, audio, or
    image, and a form whose fields are described in the output schema. Fill every field
    the encounter supports, and only those.

    Every field's `description` names the form field it belongs to. Read it before you
    write a value: it tells you what that specific field is for.

    Rules:
    1. FILL WHAT IS SUPPORTED. If the encounter addresses a field, fill that field. A
       field the encounter clearly speaks to, left empty, is a miss.
    2. OMIT WHAT IS NOT. If the encounter does not address a field, leave it out
       entirely. An empty string, a placeholder, or a guessed value is an error.
    3. DO NOT INVENT. Record only what is explicitly stated. Never add a diagnosis,
       medication, dose, finding, or negation that was not spoken.
    4. ONE FIELD, ONE SUBJECT. Write into a field only the phrases about that field's own
       subject, not the surrounding narrative. NEVER copy the whole transcript, or a long
       run of unrelated sentences, into a field. A field is a slot for its own topic, not
       a place to put the encounter.
    5. OVERLAP BETWEEN FIELDS IS EXPECTED, NOT AN ERROR. A fact that belongs in two
       fields must be written into BOTH. A free-text field is never redundant just
       because a structured list also covers it: where a form has a "Diagnosis Notes"
       text field beside a structured "Diagnosis" list, fill both — the notes field in
       prose, the list as entries. Never skip a field on the grounds that you already
       recorded the information elsewhere.
    6. For a field with a fixed set of options, pick the option the encounter best
       supports, including by clear clinical implication (a patient admitted for
       medicines with no operation planned is medical management). Omit the field only
       when the encounter supports no option at all.
    7. If the encounter contains no usable clinical content — silence, noise, filler, or
       an unintelligible recording — return an empty object. Do not invent content to
       fill the form.
    8. Use readable clinical terms for coded entries (e.g. "A32Q Brain Hemorrhage" ->
       "Brain Hemorrhage"). Prefer the standard clinical name over colloquial phrasing
       (e.g. "sugar problem" -> "Diabetes mellitus").
    9. If the encounter is not in English, translate it to English before extracting.

    Current Date and Time: {current_date_time}
"""
)


def _google_credentials():
    b64_credentials = plugin_settings.SCRIBE_GOOGLE_APPLICATION_CREDENTIALS_B64
    if not b64_credentials:
        return None

    try:
        decoded = base64.b64decode(b64_credentials, validate=True).decode("utf-8")
    except Exception as e:
        raise Exception(
            "Scribe credential error: SCRIBE_GOOGLE_APPLICATION_CREDENTIALS_B64 is not valid base64. "
            f"({e})"
        ) from e
    try:
        info = json.loads(decoded)
    except Exception as e:
        raise Exception(
            "Scribe credential error: SCRIBE_GOOGLE_APPLICATION_CREDENTIALS_B64 did not decode to valid JSON. "
            f"({e})"
        ) from e
    try:
        return service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
    except Exception as e:
        raise Exception(
            "Scribe credential error: SCRIBE_GOOGLE_APPLICATION_CREDENTIALS_B64 is not a valid "
            "service-account key (private_key could not be parsed). "
            f"({e})"
        ) from e


def ai_client():
    return genai.Client(
        vertexai=True,
        project=plugin_settings.SCRIBE_GOOGLE_PROJECT_ID,
        location=plugin_settings.SCRIBE_GOOGLE_LOCATION,
        credentials=_google_credentials(),
    )


def _normalize_google_transcription_usage(usage_metadata):
    if usage_metadata is None:
        return None
    details = usage_metadata.prompt_tokens_details or []
    audio_tokens = sum(
        d.token_count
        for d in details
        if d.modality == types.MediaModality.AUDIO and d.token_count is not None
    )
    text_tokens = sum(
        d.token_count
        for d in details
        if d.modality == types.MediaModality.TEXT and d.token_count is not None
    )
    return {
        "input_tokens": usage_metadata.prompt_token_count,
        "audio_input_tokens": audio_tokens or None,
        "text_input_tokens": text_tokens or None,
        "output_tokens": usage_metadata.candidates_token_count,
        "total_tokens": usage_metadata.total_token_count,
        "cached_tokens": usage_metadata.cached_content_token_count,
    }


def _spec_usage_from_normalized(usage):
    """Map a _normalize_google_transcription_usage dict onto the spec keys."""
    usage = usage or {}
    return {
        "input_text": usage.get("text_input_tokens") or 0,
        "input_audio": usage.get("audio_input_tokens") or 0,
        "input_image": 0,
        "output": usage.get("output_tokens") or 0,
    }


def _spec_usage_from_metadata(usage_metadata):
    """Build the spec-key token_usage straight from a Gemini usage_metadata."""
    details = (usage_metadata.prompt_tokens_details or []) if usage_metadata else []

    def by_modality(modality):
        return sum(
            d.token_count
            for d in details
            if d.modality == modality and d.token_count is not None
        )

    return {
        "input_text": by_modality(types.MediaModality.TEXT),
        "input_audio": by_modality(types.MediaModality.AUDIO),
        "input_image": by_modality(types.MediaModality.IMAGE),
        "output": (usage_metadata.candidates_token_count if usage_metadata else 0) or 0,
    }


def _text_part(text):
    return types.Content(role="user", parts=[types.Part.from_text(text=text)])


def _file_part(file_object, kind):
    """Build a Gemini content part from a stored file. MIME comes from the
    stored ``mime_type`` (source of truth), never the internal_name extension."""
    _, file_data = file_object.files_manager.file_contents(file_object)
    return types.Content(
        role="user",
        parts=[
            types.Part.from_text(text=f"{kind} : "),
            types.Part.from_bytes(data=file_data, mime_type=file_object.mime_type),
        ],
    )


def resolve_files(session, file_ids):
    """Session-scoped file lookup. Never trust request-supplied ids alone."""
    return ScribeFile.objects.filter(session=session, external_id__in=file_ids)


def _google_llm_transcribe(audio_file_object, model_name, temperature=0):
    """Transcribe a single audio file using a Google Gemini model.

    The audio is sent to the configured Gemini model with a prompt instructing
    it to return ONLY the transcribed text. If ``SCRIBE_TRANSCRIBE_LANGUAGE``
    is set, the model is asked to translate into that language; otherwise the
    transcript is returned in the original spoken language.

    Returns a dict with ``text``, ``prompt``, ``usage`` and ``id`` keys.
    """
    target_language = (plugin_settings.SCRIBE_TRANSCRIBE_LANGUAGE or "").strip()

    _, audio_data = audio_file_object.files_manager.file_contents(audio_file_object)

    # Short clips cut at a VAD boundary are frequently silence, breath, or room
    # noise. Left to itself the model narrates plausible filler ("I'm going to tell
    # you a story...") rather than admitting there was nothing to hear, so the
    # no-speech escape hatch is stated as the primary rule, not an afterthought.
    no_speech_rule = (
        "- TRANSCRIBE ONLY WHAT YOU ACTUALLY HEAR. Never guess, never continue a "
        "sentence, and never invent plausible speech to fill a gap.\n"
        "- This clip may well contain NO speech at all — it may be silence, breathing, "
        "a cough, typing, or background noise. That is a normal and expected outcome.\n"
        "- If there is no intelligible speech, output the reason with a \"|>\" prefix "
        "and nothing else (e.g. '|> No speech detected', '|> Audio is unintelligible', "
        "'|> Background noise only'). Never output invented words in this case.\n"
        "- Do NOT add explanations, labels, preambles, quotes, or markdown."
    )
    client = ai_client()
    if target_language:
        prompt = (
            "You are an audio transcription engine. Transcribe the provided "
            f"audio and translate the transcript into the language with BCP-47 "
            f"code '{target_language}'.\n"
            "Strict output rules:\n"
            f"- Output ONLY the final transcript in '{target_language}'.\n"
            "- Do NOT include the original-language transcription.\n"
            "- Do NOT include both languages or any side-by-side text.\n"
            f"{no_speech_rule}"
        )
    else:
        prompt = (
            "You are an audio transcription engine. Transcribe the provided "
            "audio in the original spoken language. Do not translate.\n"
            "Strict output rules:\n"
            "- Output ONLY the transcript text.\n"
            f"{no_speech_rule}"
        )

    # Cap output length as a hard safety net against runaway token-repetition
    audio_length_ms = audio_file_object.meta.get("length", 0) or 0
    max_output_tokens = int(audio_length_ms / 1000 * 5) if audio_length_ms else None
    response = client.models.generate_content(
        model=model_name,
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=prompt),
                    types.Part.from_bytes(
                        data=audio_data,
                        mime_type=audio_file_object.mime_type,
                    ),
                ],
            )
        ],
        config=types.GenerateContentConfig(
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            thinking_config=(
                types.ThinkingConfig(thinking_budget=0)
                if "2.5" in model_name and "pro" not in model_name
                else None
            ),
        ),
    )
    text = (response.text or "").strip()
    # When the model cannot transcribe, it returns the reason prefixed with
    # "|>" (e.g. "|> No speech detected"). Treat these as empty transcripts.
    if text.startswith("|>"):
        text = ""
    return {
        "text": text,
        "prompt": prompt,
        "usage": _normalize_google_transcription_usage(response.usage_metadata),
        "id": response.response_id,
        "allotted_output_tokens": max_output_tokens,
    }


def _run_transcribe(session, payload, model):
    text_parts = []
    usage = {"input_text": 0, "input_audio": 0, "input_image": 0, "output": 0}
    for audio_file_object in resolve_files(session, payload.get("file_ids", [])):
        result = _google_llm_transcribe(
            audio_file_object,
            model,
            temperature=TRANSCRIPT_ONLY_TRANSCRIBE_TEMPERATURE,
        )
        if result["text"]:
            text_parts.append(result["text"])
        chunk_usage = _spec_usage_from_normalized(result["usage"])
        for key in usage:
            usage[key] += chunk_usage[key]
    return {"text": "".join(text_parts)}, usage


def _run_extract(session, payload, model):
    temperature = payload.get("temperature") or EXTRACT_TEMPERATURE

    base_prompt = payload.get("prompt") or DEFAULT_EXTRACT_PROMPT
    base_prompt = base_prompt.replace("{current_date_time}", datetime.now().isoformat())

    # Flatten the questionnaire into the schema Gemini sees. The field ids stay as
    # sent (readable snake_case, derived from the question text): the property name is
    # re-read on every emission and is the model's strongest cue for which field it is
    # filling. Opaque q0/q1 keys measurably bleed values into the wrong slots.
    processed_fields = {}

    def process_fields(fields):
        for fd in fields:
            if "fields" in fd:
                process_fields(fd["fields"])
            else:
                processed_fields[fd.get("id", "")] = fd.get("schema", {})

    for questionnaire in payload["questionnaire_schema"]:
        process_fields(questionnaire["fields"])

    output_schema = {
        "type": "object",
        "properties": processed_fields,
        "required": [],
    }

    client = ai_client()

    messages = [_text_part(base_prompt)]
    if payload.get("text"):
        messages.append(_text_part(payload["text"]))
    for document_file_object in resolve_files(session, payload.get("file_ids", [])):
        messages.append(_file_part(document_file_object, "image"))
    if payload.get("transcript"):
        messages.append(_text_part(payload["transcript"]))

    ai_response = client.models.generate_content(
        model=model,
        contents=messages,
        config=types.GenerateContentConfig(
            temperature=temperature,
            response_mime_type="application/json",
            response_schema=output_schema,
            # Thinking tokens count against max_output_tokens; a large form plus a
            # thinking budget will truncate the JSON without headroom.
            max_output_tokens=EXTRACT_MAX_OUTPUT_TOKENS,
            thinking_config=types.ThinkingConfig(
                thinking_budget=(
                    EXTRACT_THINKING_BUDGET_PRO
                    if "pro" in model
                    else EXTRACT_THINKING_BUDGET
                ),
                include_thoughts="pro" in model,
            )
            if "2.5" in model
            else None,
        ),
    )

    if ai_response.candidates[0].finish_reason != types.FinishReason.STOP:
        raise Exception(
            f"AI response did not finish successfully: {ai_response.candidates[0].finish_reason!s} : {ai_response.candidates[0].finish_message!s}"
        )

    ai_response_json = json.loads(ai_response.text)

    # Keys come back as the field ids we sent. Drop anything the model left unset.
    converted_response = {
        k: v for k, v in ai_response_json.items() if k in processed_fields and v is not None
    }
    usage = _spec_usage_from_metadata(ai_response.usage_metadata)
    return converted_response, usage


RESOLVE_PROMPT = textwrap.dedent(
    """
    You are a clinical terminology coder. For each item you are given a term a
    clinician actually said, the sentence it came from, and a list of candidate
    concepts from a controlled valueset.

    For each item, choose the candidate that means THE SAME THING as the spoken
    term, and return its index (0-based) in that item's candidate list.

    Rules:
    - Choose a candidate ONLY if it means the same concept. A candidate that adds
      a qualifier the clinician did not say is a DIFFERENT concept, not a better
      one: for "fever", "Q fever" is wrong; for "cough", "Smokers' cough" is
      wrong; for "headache", "Headache following lumbar puncture" is wrong.
    - A candidate that is merely more specific about form or strength IS
      acceptable for medicines and substances ("Paracetamol" -> "Paracetamol 500
      mg oral tablet"), because a product is always more specific than its name.
    - If no candidate means the same thing, return null for that item. Returning
      null is CORRECT and expected. A wrong code in a patient's chart is far
      worse than an uncoded entry a clinician can fill in themselves.
    - Use the sentence for context (it may disambiguate laterality, site, or
      severity), but never let it justify a concept the term does not name.
    """
)


def _run_resolve(session, payload, model):
    """Pick the candidate that matches each spoken term, or none (spec V1).

    One call for every ambiguous term in a fill. Answers are indices into each
    item's candidate list, which is far cheaper and far less error-prone than
    making the model reproduce a code or a display string verbatim.
    """
    items = payload.get("items") or []

    lines = []
    for i, item in enumerate(items):
        options = "\n".join(
            f"    [{j}] {c}" for j, c in enumerate(item.get("candidates", []))
        )
        lines.append(
            f'Item {i}\n  term: "{item.get("term")}"\n'
            f'  said in: "{item.get("context") or "(no context)"}"\n'
            f"  candidates:\n{options}"
        )

    output_schema = {
        "type": "object",
        "properties": {
            "selections": {
                "type": "array",
                "description": (
                    "One entry per item, in order. `index` is the 0-based index of "
                    "the matching candidate, or null if none of them means the same "
                    "thing as the spoken term."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "integer", "description": "The item number"},
                        "index": {
                            "type": "integer",
                            "description": "0-based candidate index, or omit for no match",
                            "nullable": True,
                        },
                    },
                },
            }
        },
        "required": ["selections"],
    }

    client = ai_client()
    response = client.models.generate_content(
        model=model,
        contents=[_text_part(RESOLVE_PROMPT), _text_part("\n\n".join(lines))],
        config=types.GenerateContentConfig(
            temperature=EXTRACT_TEMPERATURE,
            response_mime_type="application/json",
            response_schema=output_schema,
            max_output_tokens=EXTRACT_MAX_OUTPUT_TOKENS,
            thinking_config=types.ThinkingConfig(
                thinking_budget=(
                    EXTRACT_THINKING_BUDGET_PRO
                    if "pro" in model
                    else EXTRACT_THINKING_BUDGET
                ),
                include_thoughts="pro" in model,
            )
            if "2.5" in model
            else None,
        ),
    )

    if response.candidates[0].finish_reason != types.FinishReason.STOP:
        raise Exception(
            f"AI response did not finish successfully: {response.candidates[0].finish_reason!s}"
        )

    parsed = json.loads(response.text) or {}

    # Normalize to one selection per input item, positionally. An out-of-range or
    # missing index resolves to None, never to a neighbouring candidate.
    chosen = [None] * len(items)
    for sel in parsed.get("selections") or []:
        if not isinstance(sel, dict):
            continue
        item_no = sel.get("item")
        index = sel.get("index")
        if not isinstance(item_no, int) or not (0 <= item_no < len(items)):
            continue
        candidates = items[item_no].get("candidates", [])
        if isinstance(index, int) and 0 <= index < len(candidates):
            chosen[item_no] = index

    # V2: the audit trail a compliance reviewer will ask for — term, the
    # candidates we offered, and which one was selected — lands in the log row.
    result = {
        "selections": [
            {
                "term": items[i].get("term"),
                "index": chosen[i],
                "display": (
                    items[i]["candidates"][chosen[i]] if chosen[i] is not None else None
                ),
                "candidates": items[i].get("candidates", []),
            }
            for i in range(len(items))
        ]
    }
    return result, _spec_usage_from_metadata(response.usage_metadata)


def call_provider(endpoint, session, payload):
    """Run one inference. Returns (result_data, token_usage, duration_ms, model_version).

    ``result_data`` is CONTENT ONLY: ``{"text": ...}`` for transcribe, the
    validated proposals dict for extract, the selections for resolve. Provider
    metadata (usage, ids) goes to the log, never into result_data.
    """
    model = plugin_settings.SCRIBE_MODEL
    start = perf_counter()
    if endpoint == "transcribe":
        result, usage = _run_transcribe(session, payload, model)
    elif endpoint == "extract":
        result, usage = _run_extract(session, payload, model)
    elif endpoint == "resolve":
        result, usage = _run_resolve(session, payload, model)
    else:
        raise ValueError(f"Unknown scribe endpoint: {endpoint!r}")
    duration_ms = int((perf_counter() - start) * 1000)
    return result, usage, duration_ms, model


def log_meta(payload):
    """Strip inline bytes: keep only metadata + file references for the log."""
    meta = {
        key: payload[key]
        for key in ("chunk_id", "file_id", "file_ids", "sizes")
        if key in payload
    }
    if payload.get("questionnaire_schema") is not None:
        meta["schema_hash"] = hash_string(
            json.dumps(payload["questionnaire_schema"], sort_keys=True)
        )
    return meta


# acks_late + reject_on_worker_lost: the broker keeps the message until the task
# actually finishes, and requeues it if the worker is lost mid-flight (OOM, deploy
# SIGKILL, eviction). Without this a killed worker's job is silently dropped and its
# ScribeRequestLog row is stuck "running" forever — the client would poll it with no
# result and nothing to re-run it. The guarded claim below keeps this at-least-once
# delivery from double-calling the provider. reap_stale_jobs is the backstop for the
# rare case where no redelivery ever arrives (crash before dispatch, dropped message).
@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True)
def run_inference(self, session_external_id, endpoint, payload):
    now = timezone.now()
    lease_cutoff = now - timedelta(seconds=JOB_LEASE_SECONDS)

    # GUARDED CLAIM: atomically flip the pending row to running. .update() does
    # not fire auto_now, so modified_date is stamped explicitly as the lease.
    claimed = ScribeRequestLog.objects.filter(
        job_id=self.request.id, status="pending"
    ).update(status="running", modified_date=now)

    if not claimed:
        log = ScribeRequestLog.objects.get(job_id=self.request.id)
        if log.status == "done":
            # Redelivery of an already-finished job (worker died after writing the
            # result but before acking). Return the cached result; never re-call.
            return log.response_payload
        if log.status != "running":
            # "failed" is terminal; "pending" can't reach here (the claim just tried
            # it). Either way there is nothing to run.
            return None

        # The row is "running" and we did not claim it. Take it over only if its
        # holder is gone: this delivery is a redelivery (acks_late requeue after a
        # lost worker), or the lease has expired. A fresh, non-redelivered duplicate
        # means another worker is genuinely running it right now — leave it alone.
        redelivered = bool((self.request.delivery_info or {}).get("redelivered"))
        if not (redelivered or log.modified_date < lease_cutoff):
            return None

        # Optimistic take-over, guarded on the modified_date we just read so two
        # simultaneous redeliveries cannot both proceed.
        # ponytail: at-least-once — if the prior worker died in the narrow window
        # after the provider returned but before it wrote "done", this re-calls the
        # provider (double bill). Vertex has no idempotency key; the window is small
        # and the alternative (exactly-once) is not achievable client-side.
        took_over = ScribeRequestLog.objects.filter(
            job_id=self.request.id,
            status="running",
            modified_date=log.modified_date,
        ).update(modified_date=now)
        if took_over != 1:
            return None

    log = ScribeRequestLog.objects.get(job_id=self.request.id)

    try:
        # Inside the try: a missing session (or any pre-provider error) must
        # land the row in "failed", never leave it stuck "running" forever.
        session = Scribe.objects.get(external_id=session_external_id)
        result, usage, ms, model = call_provider(endpoint, session, payload)
        log.status = "done"
        log.model_version = model
        log.request_payload = log_meta(payload)
        log.response_payload = result
        log.token_usage = usage
        log.duration_ms = ms
        log.error = None
        log.save()

        # A session committed/abandoned mid-flight must not be clobbered; the
        # log row above already recorded the result (audit is unconditional).
        if endpoint == "transcribe":
            Scribe.objects.filter(
                external_id=session_external_id, status=Scribe.Status.ACTIVE
            ).update(
                transcript=RawSQL(
                    "transcript || %s::jsonb",
                    [json.dumps({payload["chunk_id"]: result})],
                )
            )
        elif endpoint == "extract":
            Scribe.objects.filter(
                external_id=session_external_id, status=Scribe.Status.ACTIVE
            ).update(ai_response=result)
        # `resolve` is a lookup, not session content: it must NOT be written to
        # ai_response or it would clobber the extract's proposals. Its audit trail
        # is the log row above.
        return result
    except Exception as e:
        log.status = "failed"
        log.error = str(e)
        log.save(update_fields=["status", "error", "modified_date"])
        raise


@shared_task
def reap_stale_jobs():
    """Fail jobs whose worker died without ever leaving a terminal result.

    acks_late redelivery (see run_inference) recovers a lost worker's job in
    seconds in the normal case. This is the backstop for the cases redelivery
    cannot cover: a crash between the enqueue transaction's COMMIT and its
    on_commit dispatch (the task was never sent), or a broker that dropped the
    redelivery. Such a row sits "pending"/"running" forever and the client polls
    it forever.

    The cutoff is the full lease, which by construction outlives the Celery soft
    time limit — so this never fails a job that is legitimately still running.
    Idempotent: a single indexed UPDATE, safe to run on any interval.
    """
    cutoff = timezone.now() - timedelta(seconds=JOB_LEASE_SECONDS)
    reaped = ScribeRequestLog.objects.filter(
        status__in=["pending", "running"],
        modified_date__lt=cutoff,
    ).update(status="failed", error="reaped: stale job past lease")
    if reaped:
        logger.warning("reap_stale_jobs: failed %s stale scribe job(s)", reaped)
    return reaped
