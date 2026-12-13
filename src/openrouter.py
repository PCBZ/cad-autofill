"""How to reach OpenRouter: its address and its key, from settings.toml `[openrouter]`.

`base_url` is the one address for every model behind OpenRouter. The two clients add
different paths to it, so each gets its own form here:
  - the TypeSafe SDK (Jev) takes the API root and adds `/v1/systemone`;
  - CrewAI's OpenAI-compatible client takes the `/v1` root and adds `/chat/completions`.

`api_key_env` names the environment variable that holds the key; the key itself is only
in .env, never in settings.toml (which is committed). main.py's check, the extraction
crew's model and Jev all read the key through here, so the variable's name is written in
one place.
"""

import os

PREFIX = "openrouter/"  # CrewAI model names served through OpenRouter start with this


def uses_openrouter(model: str) -> bool:
    """Whether a CrewAI model name (settings.toml `[models]`) goes through OpenRouter."""
    return model.startswith(PREFIX)


def base_url(settings: dict) -> str:
    """OpenRouter's API root, without a trailing slash: the TypeSafe SDK's base URL."""
    return settings["openrouter"]["base_url"].rstrip("/")


def chat_base_url(settings: dict) -> str:
    """OpenRouter's OpenAI-compatible root: CrewAI's base URL for an openrouter/ model."""
    return base_url(settings) + "/v1"


def api_key_env(settings: dict) -> str:
    """The name of the environment variable that holds the OpenRouter key."""
    return settings["openrouter"]["api_key_env"]


def api_key(settings: dict) -> str | None:
    """The OpenRouter key; None when the variable is unset or empty."""
    return os.environ.get(api_key_env(settings)) or None
