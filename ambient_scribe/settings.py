from typing import Any

import environ
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.signals import setting_changed
from rest_framework.settings import perform_import
from django.dispatch import receiver

from ambient_scribe.apps import PLUGIN_NAME

env = environ.Env()


class PluginSettings:  # pragma: no cover
    """
    A settings object that allows plugin settings to be accessed as
    properties. For example:

        from plugin.settings import plugin_settings
        print(plugin_settings.API_KEY)

    Any setting with string import paths will be automatically resolved
    and return the class, rather than the string literal.

    """

    def __init__(
        self,
        plugin_name: str = None,
        defaults: dict | None = None,
        import_strings: set | None = None,
        required_settings: set | None = None,
    ) -> None:
        if not plugin_name:
            raise ValueError("Plugin name must be provided")
        self.plugin_name = plugin_name
        self.defaults = defaults or {}
        self.import_strings = import_strings or set()
        self.required_settings = required_settings or set()
        self._cached_attrs = set()
        self.validate()

    def __getattr__(self, attr) -> Any:
        if attr not in self.defaults:
            raise AttributeError("Invalid setting: '%s'" % attr)

        default = self.defaults[attr]
        default_type = type(default)

        # Resolution order: PLUGIN_CONFIGS -> environment variable -> default.
        # A missing OR empty/blank PLUGIN_CONFIGS value is treated as "unset" so
        # a real environment variable can still supply it. The config template
        # ships keys (e.g. SCRIBE_GOOGLE_APPLICATION_CREDENTIALS_B64) with empty
        # defaults; without this an empty config value would shadow the env var.
        val = self.user_settings.get(attr, None)
        if val is None or val == "":
            try:
                val = env(attr, cast=default_type)
            except environ.ImproperlyConfigured:
                # Not in the environment either — fall back to the default.
                val = default

        # Coerce numeric values (config strings, env strings) to the default type.
        if default_type in (int, float) and not isinstance(val, default_type):
            try:
                val = default_type(val)
            except (TypeError, ValueError):
                # Leave uncastable values as-is; validate() surfaces the problem.
                pass

        # Coerce import strings into classes
        if attr in self.import_strings:
            val = perform_import(val, attr)

        self._cached_attrs.add(attr)
        setattr(self, attr, val)
        return val

    @property
    def user_settings(self) -> dict:
        if not hasattr(self, "_user_settings"):
            self._user_settings = getattr(settings, "PLUGIN_CONFIGS", {}).get(
                self.plugin_name, {}
            )
        return self._user_settings

    def validate(self) -> None:
        """
        This method handles the validation of the plugin settings.
        It could be overridden to provide custom validation logic.

        the base implementation checks if all the required settings are truthy.
        """
        for setting in self.required_settings:
            if not getattr(self, setting):
                raise ImproperlyConfigured(
                    f'The "{setting}" setting is required. '
                    f'Please set the "{setting}" in the environment or the {PLUGIN_NAME} plugin config.'
                )

        if not getattr(self, "SCRIBE_POLL_MS") > 0:
            raise ImproperlyConfigured('"SCRIBE_POLL_MS" must be greater than 0.')

    def reload(self) -> None:
        """
        Deletes the cached attributes so they will be recomputed next time they are accessed.
        """
        for attr in self._cached_attrs:
            delattr(self, attr)
        self._cached_attrs.clear()
        if hasattr(self, "_user_settings"):
            delattr(self, "_user_settings")


REQUIRED_SETTINGS = {"SCRIBE_GOOGLE_PROJECT_ID", "SCRIBE_GOOGLE_LOCATION"}

DEFAULTS = {
    "SCRIBE_MODEL": "gemini-2.5-flash",
    "SCRIBE_POLL_MS": 1000,
    "SCRIBE_GOOGLE_PROJECT_ID": "",
    "SCRIBE_GOOGLE_LOCATION": "",
    "SCRIBE_TRANSCRIBE_LANGUAGE": "",  # source language for transcription, empty auto-detects
    "SCRIBE_GOOGLE_APPLICATION_CREDENTIALS_B64": "",
    "SCRIBE_TNC": "<Please add your terms and conditions here>",
    # Per-questionnaire extraction prompts, keyed by questionnaire slug:
    #   {"observation-form": "You are a clinical scribe. ..."}
    # Accepts a dict, or a JSON string when supplied via the environment. The
    # client sends only the SLUG — the prompt text is resolved here, server-side,
    # because a client-supplied prompt is a prompt-injection vector straight into
    # a clinical form.
    "SCRIBE_EXTRACT_PROMPT_OVERRIDES": "{}",
    # Terminology re-rank (spec V1). When lexical matching cannot confidently pick
    # a valueset candidate, ask the model. Disabled => ambiguous terms are simply
    # left uncoded, which is the safe failure either way.
    "SCRIBE_RESOLVE_ENABLED": True,
}

plugin_settings = PluginSettings(
    PLUGIN_NAME, defaults=DEFAULTS, required_settings=REQUIRED_SETTINGS
)


@receiver(setting_changed)
def reload_plugin_settings(*args, **kwargs) -> None:
    setting = kwargs["setting"]
    if setting == "PLUGIN_CONFIGS":
        plugin_settings.reload()
