from django.apps import AppConfig
from care.utils.registries.feature_flag import FlagRegistry, FlagType

PLUGIN_NAME = "ambient_scribe"


class AmbientScribeConfig(AppConfig):
    name = PLUGIN_NAME
