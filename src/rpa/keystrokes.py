"""Shared pywinauto `type_keys` helpers for rpa_filler (issues #23, #24).

`type_keys` treats `+^%~(){}` as special (modifier/group syntax); a real field
value can contain any of them, so they must be escaped. Typing also happens in
short chunks so a `SafetyGuard.check()` runs between them, letting Esc
interrupt mid-type -- `chunk_keys` never splits an escaped token across two
chunks, which would send pywinauto an unterminated, malformed one.
"""

import re

_SPECIAL_KEYS = set("+^%~(){}")
_KEY_TOKEN_RE = re.compile(r"\{.\}|.")


def escape_for_type_keys(text: str) -> str:
    """Escape pywinauto `type_keys`'s special characters (`+^%~(){}`) by
    wrapping each one in braces, so they are typed literally."""
    return "".join(f"{{{ch}}}" if ch in _SPECIAL_KEYS else ch for ch in text)


def chunk_keys(escaped: str, chunk_size: int) -> list[str]:
    """Split already-escaped text into pieces of about `chunk_size` characters
    each, without ever splitting one `{X}` escape token across two pieces."""
    tokens = _KEY_TOKEN_RE.findall(escaped)
    return ["".join(tokens[i : i + chunk_size]) for i in range(0, len(tokens), chunk_size)]
