"""SD10-SD14, SD16: the simulated Flash in a rig, end to end.

The real DCAM device runs over the simulated library (``kind =
"simulated_dcam"``), so its frames come through the same adapter code as on
the instrument: the trigger pulses the simulated source plays reach the
simulated camera on the wire, its driver writes each frame into the image
buffer, and the device publishes it.

These run on the real clock: the DCAM device waits on its driver in threads.
Every wait has a deadline.
"""

import asyncio
import contextlib
import pathlib
import time
import uuid

import numpy as np
import pytest

from stacscope.adapters.dcam import SimulatedDcamCamera
from stacscope.app import load_config, parse_config
from stacscope.app.rig import Rig
from stacscope.app.serve import Engine
from stacscope.client import Client
from stacscope.core.actors import Accepted, Actor, Fault, Subscribe, ask, spawn
from stacscope.core.buffer import ImageBuffer
from stacscope.core.protocol import (
    AcquisitionStarted,
    GetProperty,
    GetShortestTriggerPeriod,
    SetWaveform,
    ShortestTriggerPeriod,
    StartAcquisition,
    Waveform,
)
from stacscope.core.timing import CoordinatorState

pytestmark = pytest.mark.timeout(30)

DEADLINE = 10.0
RATE = 1000.0  # samples/s
CYCLE = 50  # samples: 50 ms
PULSES = 5  # Flash triggers per cycle
PERIOD = 4  # samples apart: 4 ms, the legacy virtual sheet's frame period
CYCLES = 3
ROI = (16, 64)  # rows, columns: small, so the frames are quick to write


def rig_file(save_directory, *, source="EXTERNAL", extra=""):
    """A simulated rig with the instrument's lines, and the Flash simulated
    in PROGRESSIVE with a small subarray."""
    tag = uuid.uuid4().hex[:12]
    frame = ROI[0] * ROI[1] * 2
    return f"""
[source]
kind = "simulated"
rate = {RATE}
buffer_samples = 1000
ready_timeout = 2.0
stop_timeout = {DEADLINE}
ao = {{ ETL = "Dev1/ao0" }}
do = {{ HamamatsuCamTrigger = "Dev1/port0/line0", LaserEnable = "Dev1/port0/line1" }}

[devices.flash]
kind = "simulated_dcam"
trigger = "HamamatsuCamTrigger"
ready_timeout = {DEADLINE}
stop_timeout = {DEADLINE}
buffer_name = "sf{tag}"
n_slots = 64
capacity_bytes = {64 * frame}
max_slots = 64
save_directory = '{save_directory}'
settings = [
    ["SENSOR MODE", "PROGRESSIVE"],
    ["SUBARRAY HSIZE", {ROI[1]}],
    ["SUBARRAY VSIZE", {ROI[0]}],
    ["SUBARRAY MODE", "ON"],
    ["TRIGGER SOURCE", "{source}"],
    ["TRIGGER ACTIVE", "EDGE"],
    ["TRIGGER POLARITY", "POSITIVE"],
    ["EXPOSURE TIME", 50e-6],
]
{extra}
"""


class Listener(Actor):
    def __init__(self):
        super().__init__()
        self.heard = []

    async def handle(self, msg):
        self.heard.append(msg)

    def faults(self):
        return [m.reason for m in self.heard if isinstance(m, Fault)]


@pytest.fixture
async def rigs():
    """Starts rigs, and closes whatever a failed test left running."""
    started = []

    async def start(text):
        rig = await Rig.start(parse_config(text))
        started.append(rig)
        listener = Listener()
        rig.ref.tell(Subscribe(spawn(listener)))
        return rig, listener

    yield start
    for rig in started:
        await rig.close()


async def load_waveforms(rig):
    """MAIN pulses the Flash PULSES times, PERIOD samples apart, from the
    start of each cycle; WARMUP and COOLDOWN pulse nothing."""
    ao = np.zeros((len(rig.output.ao), CYCLE))
    do = np.zeros((len(rig.output.do), CYCLE), dtype=bool)
    for k in range(PULSES):
        do[rig.line(rig.triggers["flash"]), k * PERIOD] = True
    quiet = np.zeros((len(rig.output.ao), 4)), np.zeros((len(rig.output.do), 4), dtype=bool)
    for name, (a, d) in [(Waveform.WARMUP, quiet), (Waveform.MAIN, (ao, do)), (Waveform.COOLDOWN, quiet)]:
        assert await ask(await rig.source(), SetWaveform(name, a, d), timeout=DEADLINE) == Accepted()


async def acquire(rig, listener, root=""):
    """Runs CYCLES cycles to the end."""
    assert isinstance(await ask(rig.ref, StartAcquisition(CYCLES, root), timeout=DEADLINE), AcquisitionStarted)
    deadline = time.monotonic() + DEADLINE
    while (state := (await rig.status()).state) is not CoordinatorState.IDLE:
        assert time.monotonic() < deadline, f"still {state}: {listener.faults()}"
        await asyncio.sleep(0.01)


def frames_of_last_acquisition(buffer_name):
    """Each frame of the last acquisition: the value its bytes were written
    with, and its hardware frame number."""
    reader = ImageBuffer.open(buffer_name)
    try:
        reader.sync()
        seen = []
        for index in range(reader.acquisition_start, reader.published()):
            slot = reader.slot_of(index)
            seen.append((int(reader.frames[slot].flat[0]) & 0xFF, int(reader.meta[slot]["hw_frame"])))
        return seen
    finally:
        reader.close()


# --- SD10, SD11: frames on the trigger wire ---------------------------------------------------


async def test_sd10_each_rising_edge_on_the_trigger_line_is_one_frame(rigs, tmp_path):
    """The frame count is caused by the pulses the source played, not told
    to the camera: PULSES a cycle for CYCLES cycles, each frame published in
    order, with its hardware frame numbers unbroken."""
    rig, listener = await rigs(rig_file(tmp_path))
    await load_waveforms(rig)

    await acquire(rig, listener)

    frames = frames_of_last_acquisition(rig.buffers["flash"])
    assert len(frames) == PULSES * CYCLES
    values = [value for value, _ in frames]
    assert values == [(n % 200) + 1 for n in range(values[0] - 1, values[0] - 1 + len(values))]
    stamps = [stamp for _, stamp in frames]
    assert stamps == list(range(stamps[0], stamps[0] + len(stamps)))
    assert listener.faults() == []


@pytest.mark.parametrize("source", ["INTERNAL", "SOFTWARE"])
async def test_sd11_with_another_trigger_source_the_line_makes_no_frame(rigs, tmp_path, source):
    """The camera listens to its trigger input only when its trigger source
    is EXTERNAL."""
    rig, listener = await rigs(rig_file(tmp_path, source=source))
    await load_waveforms(rig)

    await acquire(rig, listener)

    assert frames_of_last_acquisition(rig.buffers["flash"]) == []


# --- SD12: recording -----------------------------------------------------------------------


async def test_sd12_a_named_acquisition_creates_its_file_and_ends_without_a_fault(rigs, tmp_path):
    """The driver's recorder is not simulated, so the file is created empty,
    but the device's check of the file against the frames it published
    runs as it does on the instrument, and passes."""
    rig, listener = await rigs(rig_file(tmp_path))
    await load_waveforms(rig)

    await acquire(rig, listener, root="run-01")

    assert (tmp_path / "run-01_flash.dcimg").exists()
    assert len(frames_of_last_acquisition(rig.buffers["flash"])) == PULSES * CYCLES
    assert listener.faults() == []


# --- SD13, SD16: the simulated example rig, through serve -----------------------------------

EXAMPLE = pathlib.Path(__file__).parents[2] / "config" / "rig.simulated.example.toml"
LINE = 9.74436e-6


def example_text() -> str:
    """The simulated example, with a buffer name of the test's own, and a
    port the system chooses."""
    text = EXAMPLE.read_text(encoding="utf-8")
    assert 'buffer_name = "stacscope_flash"' in text
    text = text.replace('buffer_name = "stacscope_flash"', f'buffer_name = "sx{uuid.uuid4().hex[:12]}"')
    return text + "\n[gateway]\nport = 0\n"


@contextlib.asynccontextmanager
async def serving(text: str):
    """``stacscope serve``'s engine for ``text``, until the block ends."""
    engine = Engine(parse_config(text), say=lambda line: None)
    task = asyncio.create_task(engine.run())
    try:
        await asyncio.wait_for(engine.ready.wait(), DEADLINE)
        yield engine
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, DEADLINE)


async def test_sd13_a_client_reads_the_line_time_and_roi_height_from_the_camera(tmp_path):
    """The legacy hard-coded the line time (9.74436 us) and read the ROI
    height once. A client asks the camera for both, and for what it made of
    the exposure and the trigger floor, through the gateway as any app
    would."""

    def read(url):
        with Client(url) as client:
            flash = client.device("flash")
            return client.properties(flash), client.ask(flash, GetShortestTriggerPeriod())

    async with serving(example_text()) as engine:
        properties, floor = await asyncio.to_thread(read, engine.url)

    line = properties["INTERNAL LINE INTERVAL"]
    assert line.value == pytest.approx(LINE) and line.unit == "s"
    assert properties["SUBARRAY VSIZE"].value == 256 == properties["IMAGE HEIGHT"].value
    assert properties["TIMING READOUT TIME"].value == pytest.approx(256 * LINE)
    assert properties["EXPOSURE TIME"].value == pytest.approx(5 * LINE)
    assert isinstance(floor, ShortestTriggerPeriod)
    assert floor.seconds == pytest.approx(256 * LINE + 5 * LINE)


def test_sd16_the_simulated_example_loads():
    config = load_config(EXAMPLE)

    (flash,) = config.devices
    assert config.source.kind == "simulated"
    assert flash.cls is SimulatedDcamCamera and flash.trigger == "HamamatsuCamTrigger"
    assert [c.label for c in config.source.output.ao] == ["ETL", "Scan1", "Scan2", "Scan3", "Scan4"]
    assert [c.label for c in config.source.output.do] == ["HamamatsuCamTrigger", "LaserEnable", "ThorCamTrigger"]


async def test_sd16_serve_runs_the_simulated_example_and_frames_arrive():
    """With no hardware at all: a client loads waveforms whose MAIN pulses
    HamamatsuCamTrigger once every 4 ms, starts ten cycles, and ten frames
    of the virtual sheet's format reach the Flash's buffer."""
    text = example_text()
    config = parse_config(text)
    ao_rows, do_rows = len(config.source.output.ao), len(config.source.output.do)
    camera = [c.label for c in config.source.output.do].index("HamamatsuCamTrigger")
    cycle = int(0.004 * config.source.output.rate)

    def run(url):
        main = np.zeros((ao_rows, cycle)), np.zeros((do_rows, cycle), dtype=bool)
        main[1][camera, 0] = True
        quiet = np.zeros((ao_rows, 4)), np.zeros((do_rows, 4), dtype=bool)
        with Client(url) as client:
            source = client.source()
            for name, (ao, do) in [(Waveform.WARMUP, quiet), (Waveform.MAIN, main), (Waveform.COOLDOWN, quiet)]:
                assert client.ask(source, SetWaveform(name, ao, do)) == Accepted()
            client.start(cycles=10)
            deadline = time.monotonic() + DEADLINE
            while client.status().state is not CoordinatorState.IDLE:
                assert time.monotonic() < deadline
                time.sleep(0.01)

    async with serving(text) as engine:
        await asyncio.to_thread(run, engine.url)
        frames = frames_of_last_acquisition(engine.rig.buffers["flash"])
        reader = ImageBuffer.open(engine.rig.buffers["flash"])
        try:
            reader.sync()
            shape = reader.frames.shape[1:]
        finally:
            reader.close()

    assert len(frames) == 10
    assert shape == (256, 1536)


# --- SD14: readiness ---------------------------------------------------------------------------


async def test_sd14_the_rig_is_ready_only_once_the_camera_is_open_and_set(rigs, tmp_path):
    """The legacy waited a fixed 500 ms after adding the camera, hoping its
    driver was online by then. Here the rig waits for the camera's own
    setup, which opens DCAM and applies every launch setting, however long
    that takes; so the first thing a client asks already sees them."""
    started = time.monotonic()
    rig, _ = await rigs(rig_file(tmp_path, extra="open_delay = 1.0"))
    took = time.monotonic() - started

    sensor_mode = await ask(await rig.device("flash"), GetProperty("SENSOR MODE"), timeout=DEADLINE)

    assert took >= 1.0
    assert sensor_mode.value == "PROGRESSIVE"
