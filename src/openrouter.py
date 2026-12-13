"""The OpenRouter key, read from the environment variable named in settings.toml.

`[openrouter] api_key_env` names the variable; the key itself is only in .env, never in
settings.toml (which is committed). main.py's check, the extraction crew's model and Jev
all read the key through here, so the variable's name is written in one place.
"""

import os


def api_key_env(settings: dict) -> str:
    """The name of the environment variable that holds the OpenRouter key."""
    return settings["openrouter"]["api_key_env"]


def api_key(settings: dict) -> str | None:
    """The OpenRouter key; None when the variable is unset or empty."""
    return os.environ.get(api_key_env(settings)) or None
