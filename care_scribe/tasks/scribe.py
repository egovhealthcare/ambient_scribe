import base64
import json
import logging
import re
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

from care_scribe.models.scribe import Scribe
from care_scribe.models.scribe_file import ScribeFile
from care_scribe.models.scribe_request_log import ScribeRequestLog
from care_scribe.settings import plugin_settings
from care_scribe.utils import hash_string

logger = logging.getLogger(__name__)

TRANSCRIPT_ONLY_TRANSCRIBE_TEMPERATURE = 0.1

# Derived, not a setting: guarantees the job lease always outlives the Celery
# soft time limit, so a long provider call is never falsely reclaimed as stale.
JOB_LEASE_SECONDS = settings.CELERY_TASK_SOFT_TIME_LIMIT + 300

DEFAULT_EXTRACT_PROMPT = textwrap.dedent(
    """
    You will receive a patient's encounter in the form of text, audio, or image. Your task is to extract all relevant data and populate the specified form fields accordingly. Follow the instructions and rules meticulously to ensure accuracy and compliance.

    Instructions:
    1. Analyze the encounter content thoroughly to identify and extract valid data.
    2. Use readable terms for coded entries (e.g., convert “A32Q Brain Hemorrhage” to “Brain Hemorrhage”).
    3. If the encounter contains non-English content, translate it to English before processing.
    4. If the audio or image contains no relevant data, return an empty string for the transcription field, and do not assume any context or information.
    5. You do not have to fill all fields. Only fill the fields that are relevant to the encounter. Let the rest have a null value.

    Notes Handling:
    - Populate the `note` field only if there is additional context that cannot be captured in the `value`.
    - For example, if the encounter states, “Patient's SPO2 is 20%, but had spiked to 50% an hour ago,” then you should fill `value: 20%` and `note: Spiked to 50% an hour ago`.
    - If the encounter simply states, “Patient's SPO2 is 20%,” set note as null.
    - If additional context does not exist beyond the value, set `note` field to null.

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
            "- Do NOT add explanations, labels, preambles, quotes, or markdown.\n"
            "- If the audio is empty or unintelligible, or contains no speech, instead of outputting a blank string, output the reason why you could not transcribe the audio with a prefix \"|>\" (e.g., '|> Audio is empty', '|> Audio is unintelligible', '|> No speech detected')."
        )
    else:
        prompt = (
            "You are an audio transcription engine. Transcribe the provided "
            "audio in the original spoken language. Do not translate.\n"
            "Strict output rules:\n"
            "- Output ONLY the transcript text.\n"
            "- Do NOT add explanations, labels, preambles, quotes, or markdown.\n"
            "- If the audio is empty or unintelligible, or contains no speech, instead of outputting a blank string, output the reason why you could not transcribe the audio with a prefix \"|>\" (e.g., '|> Audio is empty', '|> Audio is unintelligible', '|> No speech detected')."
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
    temperature = payload.get("temperature") or 0

    base_prompt = payload.get("prompt") or DEFAULT_EXTRACT_PROMPT
    base_prompt = base_prompt.replace("{current_date_time}", datetime.now().isoformat())

    # Flatten the questionnaire into a positional q0/q1/... schema. Renaming to
    # opaque keys keeps the schema small and stable for context caching.
    processed_fields = {}

    def process_fields(fields):
        for fd in fields:
            if "fields" in fd:
                process_fields(fd["fields"])
            else:
                processed_fields[fd.get("id", "")] = fd.get("schema", {})

    for questionnaire in payload["questionnaire_schema"]:
        process_fields(questionnaire["fields"])

    processed_fields_no_keys = {
        f"q{i}": v for i, (k, v) in enumerate(processed_fields.items())
    }
    output_schema = {
        "type": "object",
        "properties": processed_fields_no_keys,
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

    output_schema_hash = hash_string(json.dumps(output_schema, sort_keys=True))
    try:
        cache_list = list(client.caches.list())
        existing_cache = next(
            (
                cache
                for cache in cache_list
                if cache.display_name == f"scribe_{output_schema_hash}"
                and cache.model.split("/")[-1] == model
            ),
            None,
        )
    except Exception as e:
        logger.error(f"Error fetching cache: {e}")
        existing_cache = None

    tools = [
        types.Tool(
            function_declarations=[
                {
                    "name": "extract_form_fields",
                    "description": "Process the AI form fill and return the filled form data.",
                    "parameters": output_schema,
                }
            ]
        )
    ]
    tool_config = types.ToolConfig(
        function_calling_config=types.FunctionCallingConfig(
            mode=types.FunctionCallingConfigMode.ANY
        )
    )

    if not existing_cache:
        logger.info(f"=== Creating new cache for scribe_{output_schema_hash} ===")
        try:
            existing_cache = client.caches.create(
                model=model,
                config=types.CreateCachedContentConfig(
                    display_name=f"scribe_{output_schema_hash}",
                    tools=tools,
                    tool_config=tool_config,
                    ttl="86400s",
                ),
            )
        except Exception as e:
            logger.warning(f"Error creating cache: {e}")
            match = re.search(r"'message': '([^']+)'", str(e))
            message = match.group(1) if match else None
            if message and "constraint-is-too-big" in message:
                raise Exception(
                    "The form is too large for Scribe. Please try again with a smaller form."
                )
            existing_cache = None

    will_use_cache = (
        existing_cache and existing_cache.usage_metadata.total_token_count > 1024
    )

    def generate_response(retry=0):
        ai_resp = client.models.generate_content(
            model=model,
            contents=messages,
            config=types.GenerateContentConfig(
                temperature=temperature,
                cached_content=existing_cache.name if will_use_cache else None,
                tool_config=tool_config if not will_use_cache else None,
                tools=tools if not will_use_cache else None,
                thinking_config=types.ThinkingConfig(
                    thinking_budget=0 if "pro" not in model else 1024,
                    include_thoughts="pro" in model,
                )
                if "2.5" in model
                else None,
            ),
        )
        # Sometimes gemini creates a malformed function call on its server, which
        # causes a failure. Nothing we can do about it but retry once. Refer to:
        # https://discuss.ai.google.dev/t/malformed-function-call-finish-reason-happens-too-frequently-with-vertex-ai/93630
        if (
            ai_resp.candidates[0].finish_reason
            == types.FinishReason.MALFORMED_FUNCTION_CALL
        ):
            if retry > 0:
                raise Exception(
                    f"AI response was malformed, please retry : {ai_resp.candidates[0].finish_message!s}"
                )
            return generate_response(retry + 1)
        return ai_resp

    ai_response = generate_response()

    if ai_response.candidates[0].finish_reason != types.FinishReason.STOP:
        raise Exception(
            f"AI response did not finish successfully: {ai_response.candidates[0].finish_reason!s} : {ai_response.candidates[0].finish_message!s}"
        )

    ai_response_json = next(
        part.function_call.args
        for part in ai_response.candidates[0].content.parts
        if part.function_call
    )

    # Convert the opaque q0/q1/... keys back to the original field ids, dropping
    # anything the model left unset.
    converted_response = {
        k: ai_response_json.get(f"q{i}")
        for i, (k, v) in enumerate(processed_fields.items())
        if ai_response_json.get(f"q{i}") is not None
    }
    usage = _spec_usage_from_metadata(ai_response.usage_metadata)
    return converted_response, usage


def call_provider(endpoint, session, payload):
    """Run one inference. Returns (result_data, token_usage, duration_ms, model_version).

    ``result_data`` is CONTENT ONLY: ``{"text": ...}`` for transcribe, the
    validated proposals dict for extract. Provider metadata (usage, ids) goes to
    the log, never into result_data.
    """
    model = plugin_settings.SCRIBE_MODEL
    start = perf_counter()
    if endpoint == "transcribe":
        result, usage = _run_transcribe(session, payload, model)
    elif endpoint == "extract":
        result, usage = _run_extract(session, payload, model)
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


@shared_task(bind=True)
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
            return log.response_payload
        if log.status == "running" and log.modified_date >= lease_cutoff:
            # Live redelivery of an in-flight job. Do NOT call the provider.
            return None
        # Stale running row: the previous worker is presumed dead. Reclaim it.
        reclaimed = ScribeRequestLog.objects.filter(
            job_id=self.request.id,
            status="running",
            modified_date__lt=lease_cutoff,
        ).update(status="running", modified_date=now)
        if reclaimed != 1:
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
        else:
            Scribe.objects.filter(
                external_id=session_external_id, status=Scribe.Status.ACTIVE
            ).update(ai_response=result)
        return result
    except Exception as e:
        log.status = "failed"
        log.error = str(e)
        log.save(update_fields=["status", "error", "modified_date"])
        raise


@shared_task
def purge_content():
    # CONTENT-tier only: clears transcript/ai_response on old finished sessions.
    # Never touches ScribeFile rows or ScribeRequestLog payloads — those are
    # AUDIT-tier, retained by design (Reconciliation #12, spec Rule 8 / §4).
    now = timezone.now()
    Scribe.objects.filter(
        status__in=["committed", "abandoned"],
        modified_date__lt=now - timedelta(days=plugin_settings.SCRIBE_CONTENT_WINDOW_DAYS),
    ).update(transcript={}, ai_response={})
