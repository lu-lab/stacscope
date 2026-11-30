"""LG7 -- a message as one line of a trace.

A trace shows what passed, not what it held: an array is its dtype and shape,
a long string is cut, a ref is its address. Summarising never raises, since
it runs in the runtime on every message while a trace is on.
"""

from dataclasses import dataclass

import numpy as np

from stacscope.core.actors import ActorRef, LocalTransport, Priority, Subscribe
from stacscope.core.actors.summary import summarize
from stacscope.core.protocol import SetWaveform, Waveform


def a_ref(address: str) -> ActorRef:
    return ActorRef(LocalTransport(lambda envelope, priority: None), address)


@dataclass(frozen=True)
class Inner:
    count: int


@dataclass(frozen=True)
class Outer:
    inner: Inner
    names: tuple[str, ...]
    table: dict


class Unprintable:
    def __repr__(self) -> str:
        raise RuntimeError("no repr for you")


@dataclass(frozen=True)
class Holds:
    thing: object


def test_lg7_an_array_is_its_dtype_and_shape():
    msg = SetWaveform(Waveform.MAIN, np.zeros((3, 5000)), np.zeros((2, 5000), dtype=bool))
    assert summarize(msg) == "SetWaveform(waveform=Waveform.MAIN, ao=float64[3, 5000], do=bool[2, 5000])"


def test_lg7_a_ref_is_its_address():
    assert summarize(Subscribe(a_ref("rig/camera"))) == "Subscribe(subscriber=rig/camera)"


def test_lg7_nested_and_plain_values():
    msg = Outer(Inner(3), ("a", "b"), {"exposure": 0.01, "on": True})
    assert summarize(msg) == "Outer(inner=Inner(count=3), names=('a', 'b'), table={'exposure': 0.01, 'on': True})"


def test_lg7_a_long_string_is_cut():
    text = summarize(Holds("x" * 500))
    assert len(text) < 120
    assert text.startswith("Holds(thing='xxxx") and "…" in text


def test_lg7_a_long_sequence_or_map_is_its_length():
    assert summarize(Holds(tuple(range(100)))) == "Holds(thing=tuple[100])"
    assert summarize(Holds({str(n): n for n in range(100)})) == "Holds(thing=dict[100])"
    assert summarize(Holds(b"\x00" * 64)) == "Holds(thing=bytes[64])"


def test_lg7_an_enum_is_its_name():
    assert summarize(Priority.URGENT) == "Priority.URGENT"


def test_lg7_a_plain_object_is_its_repr():
    assert summarize("handler") == "'handler'"
    assert summarize(2.5) == "2.5"


def test_lg7_summarising_never_raises():
    assert summarize(Unprintable()) == "<Unprintable>"
    assert summarize(Holds(Unprintable())) == "Holds(thing=<Unprintable>)"
