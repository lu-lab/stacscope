"""SD2-SD8: the simulated DCAM library, as shipped for the simulated Flash
(rig kind ``simulated_dcam``), beyond what the adapter's own tests ask of it
as their test double: bounded history for long runs, the virtual-sheet
settings, and the camera's timing properties.

Not part of the default run (SD9-SD16 are):

    uv run pytest tests/adapters/dcam
"""
# For end use and not for commercial purposes.

import asyncio
import pathlib
import tomllib
import uuid

import numpy as np
import pytest

from stacscope.adapters.dcam import DcamCamera, DcamError, DcamFrameCapture, _api
from stacscope.adapters.dcam.simulated import (
    ERR_ACCESSDENY,
    EVENT_HISTORY,
    EXPOSURE_RANGE,
    SENSOR,
    SimulatedDcam,
)
from stacscope.core.actors import Actor, Rejected, ask, spawn
from stacscope.core.buffer import ImageBuffer
from stacscope.core.devices.image_streaming import layout_for
from stacscope.core.protocol import (
    GetProperties,
    PropertiesChanged,
    Property,
    PropertyAccess,
    SetProperty,
)


@pytest.fixture
async def opened():
    """``opened(library)`` opens a capture on it, closed after the test with
    its library checked for misuse; the segments it was given close after."""
    made = []

    def open_(library):
        capture = DcamFrameCapture(library=library, in_flight=1)
        made.append((capture, library, []))
        return capture

    def segment(capture, n_slots=4):
        layout = layout_for(capture.frame_format(), n_slots)
        writer = ImageBuffer.create(
            "sd" + uuid.uuid4().hex[:20], capacity_bytes=layout.resolve().total_bytes, max_slots=n_slots
        )
        writer.configure(layout)
        for entry in made:
            if entry[0] is capture:
                entry[2].append(writer)
        return writer

    open_.segment = segment
    yield open_
    for capture, library, writers in made:
        await capture.close()
        assert library.misuse == []
        for writer in writers:
            writer.close()


# --- SD2: bounded for long runs ------------------------------------------------------


async def test_sd2_without_history_a_long_run_keeps_nothing_it_does_not_need(opened, tmp_path):
    """The shipped camera may run for hours at hundreds of frames a second.
    As the adapter's test double, the library keeps every call, every event
    and every recorded frame's bytes; without history it keeps none of
    them, and its event list stays bounded, while a recording still counts
    what it holds, since the device checks a file against that count."""
    library = SimulatedDcam(history=False)
    capture = opened(library)
    writer = opened.segment(capture)
    await capture.attach(writer.slots)
    capture.record(tmp_path / "long.dcimg", 20_000)
    await capture.start()

    library.pulse(10_000)
    await capture.stop()
    status = await capture.close_recording()

    assert library.calls == []
    [file] = library.recordings
    assert file.frames == [] and file.framestamps == []
    assert len(library._events) <= EVENT_HISTORY
    assert status.frames == 10_000


async def test_sd2_with_history_every_call_and_recorded_frame_is_kept(opened, tmp_path):
    """The default, which the adapter's tests rely on."""
    library = SimulatedDcam()
    capture = opened(library)
    writer = opened.segment(capture)
    await capture.attach(writer.slots)
    capture.record(tmp_path / "short.dcimg", 20)
    await capture.start()

    library.pulse(3)
    await capture.stop()
    await capture.close_recording()

    assert "dcamcap_start" in library.calls
    [file] = library.recordings
    assert len(file.frames) == 3 and len(file.framestamps) == 3


# --- SD3-SD8: the virtual sheet's settings, over the DcamCamera device ----------------------

ROOT = pathlib.Path(__file__).parents[3]
LINE = 9.74436e-6
"""Seconds: the simulated Flash's line interval."""


def example_settings() -> list[tuple[str, object]]:
    """The Flash's settings in config/rig.example.toml, as a list of pairs."""
    with open(ROOT / "config" / "rig.example.toml", "rb") as file:
        flash = tomllib.load(file)["devices"]["flash"]
    return [tuple(pair) for pair in flash["settings"]]


def flash() -> SimulatedDcam:
    """The library as the simulated Flash has it: a 2048 x 2048 sensor."""
    return SimulatedDcam(width=SENSOR[1], height=SENSOR[0])


@pytest.fixture
async def launch():
    """``launch(library, settings)`` spawns a DcamCamera over ``library``
    and returns it and its ref once its setup has ended, however it ended.
    Each is stopped after the test, and its library checked for misuse."""
    parent = Actor()
    spawn(parent, name="coordinator")
    launched = []

    async def launch_(library, settings=()):
        device = DcamCamera(
            "sd" + uuid.uuid4().hex[:20],
            library=library,
            settings=settings,
            n_slots=4,
            capacity_bytes=4 * 2048 * 2048 * 2,
            max_slots=4,
        )
        ref = parent.spawn_child(device, name=f"flash{len(launched)}")
        launched.append((device, library))
        started = asyncio.ensure_future(device.started.wait())
        stopped = asyncio.ensure_future(device.stopped.wait())
        await asyncio.wait([started, stopped], return_when=asyncio.FIRST_COMPLETED)
        started.cancel()
        stopped.cancel()
        return device, ref

    yield launch_
    for device, library in launched:
        if not device.stopped.is_set():
            device.stop()
            await device.stopped.wait()
        assert library.misuse == []
    parent.stop()


async def table(ref) -> dict[str, Property]:
    return dict((await ask(ref, GetProperties(), timeout=2.0)).properties)


async def test_sd3_the_examples_virtual_sheet_settings_are_accepted_at_launch(launch):
    """The settings the legacy virtual sheet gave the Flash, in the order the
    example gives them: each is applied at launch, and one refused would
    fail it. Read from the example itself, so the two cannot drift."""
    settings = example_settings()
    device, ref = await launch(flash(), settings)

    assert device.exit_error is None and device.started.is_set()
    properties = await table(ref)
    for name, value in settings:
        if isinstance(value, str):
            assert properties[name].value == value, name
    for name in ("SUBARRAY HSIZE", "SUBARRAY HPOS", "SUBARRAY VSIZE", "SUBARRAY VPOS"):
        assert properties[name].value == dict(settings)[name]
    fmt = device.capture.frame_format()
    assert fmt.shape == (256, 1536) and np.dtype(fmt.dtype) == np.dtype("<u2")


async def test_sd4_a_subarray_past_the_sensors_edge_is_refused(launch):
    """From the full sensor, a position moved before the size is narrowed
    would put the subarray past the edge. DCAM refuses it, and the camera
    is left as it was; so the example sets each size before its position."""
    library = flash()
    device, ref = await launch(library)

    answer = await ask(ref, SetProperty("SUBARRAY HPOS", 256), timeout=2.0)

    assert isinstance(answer, Rejected)
    assert "dcamprop_setgetvalue" in answer.reason
    properties = await table(ref)
    assert properties["SUBARRAY HPOS"].value == 0
    assert properties["IMAGE WIDTH"].value == SENSOR[1]


async def test_sd5_in_progressive_the_exposure_is_whole_line_intervals(launch):
    """In PROGRESSIVE each line is exposed for a whole number of line
    intervals, so the limits and step are the line interval's, and 50 us is
    applied as 5 lines. The answer says what was applied, which is the
    value a client must use. In AREA the floor stays at 1 ms."""
    device, ref = await launch(flash(), [("SENSOR MODE", "PROGRESSIVE")])

    exposure = (await table(ref))["EXPOSURE TIME"]
    answer = await ask(ref, SetProperty("EXPOSURE TIME", 50e-6), timeout=2.0)

    assert exposure.minimum == pytest.approx(LINE) and exposure.step == pytest.approx(LINE)
    assert isinstance(answer, PropertiesChanged)
    assert answer.properties["EXPOSURE TIME"].value == pytest.approx(5 * LINE)

    await ask(ref, SetProperty("EXPOSURE TIME", 0.01), timeout=2.0)
    await ask(ref, SetProperty("SENSOR MODE", "AREA"), timeout=2.0)
    assert (await table(ref))["EXPOSURE TIME"].minimum == EXPOSURE_RANGE[0]
    assert isinstance(await ask(ref, SetProperty("EXPOSURE TIME", 50e-6), timeout=2.0), Rejected)


async def test_sd6_trigger_active_and_polarity_are_labels_set_while_idle(launch):
    """Listed by the camera's own labels, and IDLE: the core refuses them
    while armed, as it does SENSOR MODE."""
    device, ref = await launch(flash())

    properties = await table(ref)
    for name, value in [("TRIGGER ACTIVE", "EDGE"), ("TRIGGER POLARITY", "POSITIVE")]:
        answer = await ask(ref, SetProperty(name, value), timeout=2.0)
        assert isinstance(answer, PropertiesChanged)
        assert answer.properties[name].value == value

    assert properties["TRIGGER ACTIVE"].labels == ("EDGE", "LEVEL", "SYNCREADOUT")
    assert properties["TRIGGER POLARITY"].labels == ("NEGATIVE", "POSITIVE")
    assert {properties[n].access for n in ("TRIGGER ACTIVE", "TRIGGER POLARITY")} == {PropertyAccess.IDLE}


@pytest.mark.parametrize(
    ("name", "value"),
    [("SUBARRAY HPOS", 4), ("SUBARRAY HSIZE", 32), ("SUBARRAY VPOS", 4), ("SUBARRAY MODE", "OFF")],
)
@pytest.mark.parametrize("capturing", [False, True], ids=["ready", "capturing"])
async def test_sd7_the_subarray_is_refused_while_frames_are_attached(opened, name, value, capturing):
    """Each moves or resizes the frame, so the driver refuses it while
    memory is attached, as it refuses SENSOR MODE and SUBARRAY VSIZE."""
    library = SimulatedDcam()
    capture = opened(library)
    writer = opened.segment(capture)
    await capture.attach(writer.slots)
    if capturing:
        await capture.start()

    with pytest.raises(DcamError) as refused:
        capture.set(name, value)

    assert refused.value.code == (_api.ERR_BUSY if capturing else ERR_ACCESSDENY)
    if capturing:
        await capture.stop()


async def test_sd8_the_cameras_timing_follows_its_mode_subarray_and_exposure(launch):
    """A client reads the line interval and readout time from the camera,
    rather than assuming them. The line interval is read-only. In
    PROGRESSIVE the rows are read one after another, so the readout is the
    rows times the line interval; in AREA the two halves are read together,
    so it is half that. The floor on the trigger period is readout plus
    exposure."""
    device, ref = await launch(flash(), example_settings())

    first = await table(ref)
    await ask(ref, SetProperty("SUBARRAY VSIZE", 128), timeout=2.0)
    shorter = await table(ref)
    await ask(ref, SetProperty("SENSOR MODE", "AREA"), timeout=2.0)
    await ask(ref, SetProperty("EXPOSURE TIME", 0.01), timeout=2.0)
    area = await table(ref)

    line = first["INTERNAL LINE INTERVAL"]
    assert line.value == pytest.approx(LINE) and line.unit == "s"
    assert line.access is PropertyAccess.READ_ONLY
    assert first["TIMING READOUT TIME"].value == pytest.approx(256 * LINE)
    assert first["TIMING MIN TRIGGER INTERVAL"].value == pytest.approx(256 * LINE + 5 * LINE)
    assert shorter["TIMING READOUT TIME"].value == pytest.approx(128 * LINE)
    assert shorter["TIMING MIN TRIGGER INTERVAL"].value == pytest.approx(128 * LINE + 5 * LINE)
    assert area["TIMING READOUT TIME"].value == pytest.approx(64 * LINE)
    assert area["TIMING MIN TRIGGER INTERVAL"].value == pytest.approx(64 * LINE + 0.01)
