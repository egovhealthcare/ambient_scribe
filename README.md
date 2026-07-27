# Care Scribe

[![Release Status](https://img.shields.io/pypi/v/ambient_scribe.svg)](https://pypi.python.org/pypi/ambient_scribe)
[![Build Status](https://github.com/egovhealthcare/ambient_scribe/actions/workflows/build.yaml/badge.svg)](https://github.com/egovhealthcare/ambient_scribe/actions/workflows/build.yaml)

Care Scribe is a plugin for care to add voice auto fill support using Google Cloud Speech-to-Text and generative AI.


## Features

- Voice auto fill support for care
- Support for Google Cloud Speech-to-Text and generative AI

## Installation

https://care-be-docs.ohc.network/pluggable-apps/configuration.html

https://github.com/ohcnetwork/care/blob/develop/plug_config.py


To install care scribe, you can add the plugin config in [care/plug_config.py](https://github.com/ohcnetwork/care/blob/develop/plug_config.py) as follows:

```python
...

scribe_plug = Plug(
    name="ambient_scribe",
    package_name="git+https://github.com/egovhealthcare/ambient_scribe.git",
    version="@master",
    configs={
        # Model and polling configuration
        "SCRIBE_MODEL": "gemini-2.5-flash",  # GenerativeAI model to use
        "SCRIBE_POLL_MS": "1000",  # Polling interval in milliseconds
        "SCRIBE_CONTENT_WINDOW_DAYS": "7",  # Content window in days

        # Google Cloud Configuration
        "SCRIBE_GOOGLE_PROJECT_ID": "my-gcp-project",
        "SCRIBE_GOOGLE_LOCATION": "us-central1",
        "SCRIBE_GOOGLE_APPLICATION_CREDENTIALS_B64": "",  # Base64-encoded service account key
        "SCRIBE_TRANSCRIBE_LANGUAGE": "en-US",  # Language for speech-to-text transcription

        # Terms and Conditions
        "SCRIBE_TNC": "",  # Terms and Conditions that will be shown to the user before using the plugin. Supports HTML tags.

    },
)
plugs = [scribe_plug]
...
```

The plugin will try to find the API key from the config first and then from the environment variable.

## License

This project is licensed under the terms of the [MIT license](LICENSE).


---
This plugin was created with [Cookiecutter](https://github.com/audreyr/cookiecutter) using the [ohcnetwork/care-plugin-cookiecutter](https://github.com/ohcnetwork/care-plugin-cookiecutter).
