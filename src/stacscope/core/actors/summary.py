"""One-line summaries of messages, for the runtime's message trace."""

import dataclasses
import enum

from stacscope.core.actors.ref import ActorRef

TRACE = "stacscope.messages"
"""The logger the runtime's message trace goes to, at DEBUG."""

LONGEST_TEXT = 60
"""Characters of a string, or of a plain object's repr, kept in a summary."""

MOST_ITEMS = 8
"""Items of a sequence or map shown; a longer one is shown as its length."""


def summarize(msg: object) -> str:
    """``msg`` as one short line: a dataclass by its fields, an array by its
    dtype and shape, a ref by its address, a long string cut, a long
    sequence or map by its length. Never raises: anything that cannot be
    shown is shown as its type name in angle brackets."""
    # Runs on every handled message while a trace is on, inside the runtime,
    # so a message type with a broken repr must not take the actor down.
    try:
        return _summary(msg)
    except Exception:  # noqa: BLE001 - a summary is never worth an actor
        return f"<{type(msg).__name__}>"


def _summary(value: object) -> str:
    if isinstance(value, ActorRef):
        return value.address
    if isinstance(value, enum.Enum):
        return f"{type(value).__name__}.{value.name}"
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = ", ".join(
            f"{f.name}={summarize(getattr(value, f.name))}" for f in dataclasses.fields(value)
        )
        return f"{type(value).__name__}({fields})"
    shape = getattr(value, "shape", None)
    dtype = getattr(value, "dtype", None)
    if shape is not None and dtype is not None:  # an array, numpy's or another's
        return f"{dtype}[{', '.join(str(n) for n in shape)}]"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"{type(value).__name__}[{len(value)}]"
    if isinstance(value, str):
        text = repr(value)
        return text if len(text) <= LONGEST_TEXT else f"{text[:LONGEST_TEXT]}…"
    if isinstance(value, (tuple, list)):
        if len(value) > MOST_ITEMS:
            return f"{type(value).__name__}[{len(value)}]"
        items = ", ".join(summarize(item) for item in value)
        if isinstance(value, tuple):
            return f"({items},)" if len(value) == 1 else f"({items})"
        return f"[{items}]"
    if isinstance(value, dict):
        if len(value) > MOST_ITEMS:
            return f"dict[{len(value)}]"
        return "{" + ", ".join(f"{summarize(k)}: {summarize(v)}" for k, v in value.items()) + "}"
    text = repr(value)
    return text if len(text) <= LONGEST_TEXT else f"{text[:LONGEST_TEXT]}…"
