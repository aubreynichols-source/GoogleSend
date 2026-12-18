"""Merge-field rendering: {first_name} or {first_name|there} (with a fallback)."""
import re

FIELD = re.compile(r"\{\s*([A-Za-z0-9_ ]+?)\s*(?:\|([^}]*))?\}")


class MissingField(Exception):
    pass


def normalize_key(k):
    return re.sub(r"[^a-z0-9]+", "_", (k or "").strip().lower()).strip("_")


def render(text, fields):
    """Fill {field} placeholders. A field with no value and no fallback raises
    MissingField, so nobody receives "Hi {first_name},"."""
    data = {normalize_key(k): ("" if v is None else str(v).strip()) for k, v in fields.items()}

    def sub(m):
        key = normalize_key(m.group(1))
        fallback = m.group(2)
        val = data.get(key, "")
        if val:
            return val
        if fallback is not None:
            return fallback
        raise MissingField(key)

    return FIELD.sub(sub, text or "")


def fields_used(text):
    return sorted({normalize_key(m.group(1)) for m in FIELD.finditer(text or "") if m.group(2) is None})
