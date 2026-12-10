"""A simulated Hamamatsu camera: the DCAM camera device with no camera attached.

The real DCAM device runs here over a simulated DCAM-API library instead of
dcamapi.dll, so whatever drives it (a client, an app) uses the same device,
the same property names and labels, and meets the same refusals as on the
rig. The simulated camera is built to behave like an ORCA-Flash4.0 V3. It
runs on any operating system, with no DCAM-API installed.

In a rig config, it is a device of kind "simulated_dcam", triggered by the
simulated source's pulses on the line its trigger names, and it runs in the
engine's own process:

    [devices.flash]
    kind = "simulated_dcam"
    trigger = "HamamatsuCamTrigger"
    ready_timeout = 30.0
    buffer_name = "stacscope_flash"
    n_slots = 300
    capacity_bytes = 235929600
    max_slots = 300
    settings = [["SENSOR MODE", "PROGRESSIVE"], ["TRIGGER SOURCE", "EXTERNAL"]]

With TRIGGER SOURCE set to EXTERNAL, each rising edge on the trigger line
while an acquisition runs makes one frame, whatever TRIGGER ACTIVE and
TRIGGER POLARITY say; the simulation sees rising edges only. INTERNAL (free
running) makes no frames. Each frame is one grey level, which steps from
frame to frame.

The sensor is 2048 x 2048, 16 bits a pixel. In PROGRESSIVE the exposure time
is a whole number of line intervals, so a value between is rounded: 50 us is
applied as 5 lines, 48.72 us. INTERNAL LINE INTERVAL, TIMING READOUT TIME
and TIMING MIN TRIGGER INTERVAL follow the sensor mode, subarray and
exposure, by a simple model of the camera rather than its own figures. A
subarray that would pass the sensor's edge is refused, so set a size before
its position.

An acquisition with a file name creates its .dcimg file, empty: the driver's
recorder is not simulated.
"""
# For end use and not for commercial purposes.
#
# The library is also the DCAM adapter's test double (tests/adapters/dcam).
# What it can and cannot prove, stated plainly because it is easy to forget:
# it pins *our* call sequence, and our use of the structs, against DCAM-API as
# its reference documents it. It cannot prove the argument types or the
# struct layouts -- it uses the adapter's own structs -- which is the
# conformance test's job against the installed headers, and it cannot prove
# what the camera does, which only the hardware suites can. Where the
# documentation is silent, it takes the reading that is harder on the
# adapter, and says so beside the code:
#
# - ``dcamwait_start`` sees only events that happen while it waits, and
#   ``dcamwait_abort`` with nobody waiting does nothing (documented). The
#   Flash latches FRAMEREADY, so a frame that lands between waits ends the
#   next one at once (M4); the adapter must not depend on it.
# - Frame stamps run on across captures from an arbitrary number, rather than
#   restarting at 0. The Flash restarts them at 0 for every capture (M3); a
#   camera need not.
# - A lost frame is reported by a gap in the frame stamps, by
#   ``DCAMERR_LOSTFRAME`` from the next wait, or both (``loss_report``).
# - Property IDs are numbered unlike dcamprop.h, and pixel types, sensor
#   modes and trigger sources unlike the headers, so an adapter that
#   hard-coded any of them fails here.
# - ``dcamprop_queryvalue`` ends a walk through a property's values with
#   ``DCAMERR_OUTOFRANGE``, as the Flash does (the reference says
#   ``DCAMERR_OUTOFVALUE``, which no header defines).
# - ``dcamcap_firetrigger`` with no capture running is refused with
#   ``DCAMERR_NOTBUSY``, as the Flash refuses it (S6). While capturing it
#   succeeds whatever the trigger source, and fires only in SOFTWARE
#   (documented: "only effective" then; untried on the Flash).
# - A change to a setting that shapes the frame (``SENSOR MODE``, ``SUBARRAY
#   VSIZE``) is refused while frame memory is attached: with
#   ``DCAMERR_BUSY`` while capturing, as the Flash refuses one (V3), and
#   otherwise with ``DCAMERR_ACCESSDENY``, which the header describes as
#   "cannot access during this DCAM STATUS" (untried on the Flash).
#   ``refused_while_attached`` can be emptied to make a driver that lets one
#   through.
# - ``dcamprop_getattr`` gives a mode its values' range and a number its
#   limits and step, as a camera does, and says which properties are
#   writable while capturing. Only EXPOSURE TIME is, until a test adds one to
#   ``writable_while_capturing``.
# - The DCIMG recorder (``dcamrec_*``) keeps what it records in
#   ``recordings`` rather than writing DCIMG; it only creates the file.
#   ``dcamcap_record`` binds a file to the next capture only (documented: "a
#   one time function"), and needs frame memory attached and no capture
#   running (documented: "during READY state"). Recording stops by itself at
#   the file's frame limit (documented). After a stop the recorder may go on
#   writing for a while (``recorder_lag``), reporting fewer frames until it
#   is done: undocumented, and harder on the adapter than a recorder that is
#   done at once. Closing a file while a capture records into it, or
#   uninitializing with one open, is misuse: the reference says data "may be
#   lost" when a file is not closed.
#
# Every call is logged in ``calls``, and any use the reference forbids -- a
# call after ``dcamapi_uninit``, closing a wait handle while a wait is running
# on it, a null frame address -- is recorded in ``misuse``, which every test
# expects to be empty.

import ctypes
import math
import os
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np

from stacscope.adapters.dcam import _api
from stacscope.adapters.dcam.camera import _MOST_FRAMES, IN_FLIGHT, DcamCamera

ERR_NOTBUSY = _api._signed(0x80000107)
ERR_INVALIDHANDLE = _api._signed(0x80000807)
ERR_INVALIDPARAM = _api._signed(0x80000808)
ERR_OUTOFRANGE = _api._signed(0x80000822)
ERR_NOTWRITABLE = _api._signed(0x80000823)
ERR_NOTREADABLE = _api._signed(0x80000824)
ERR_INVALIDPROPERTYID = _api._signed(0x80000825)
ERR_ACCESSDENY = _api._signed(0x8000082C)
ERR_NOVALUETEXT = _api._signed(0x8000082D)
ERR_INVALIDWAITHANDLE = _api._signed(0x84002001)
ERR_FAILEDOPENRECFILE = _api._signed(0x84001001)
ERR_INVALIDRECHANDLE = _api._signed(0x84001002)

PIXEL_TYPES = {"MONO8": 21, "MONO16": 22, "MONO12": 23, "MONO12P": 25}
"""Value numbers for BUFFER PIXEL TYPE, deliberately not dcamapi4.h's."""

PIXEL_BYTES = {"MONO8": 1, "MONO16": 2, "MONO12": 2, "MONO12P": 1.5}

_ID_BASE = 0x0FA00010
"""Property IDs start here, stepping by 0x10: nowhere near dcamprop.h's."""

TIMESTAMP_START_US = 1_700_000_000_000_000
FRAME_PERIOD_US = 10_000
"""The frame stamped ``1000 + n`` is time-stamped ``TIMESTAMP_START_US + n *
FRAME_PERIOD_US`` microseconds, as seconds and microseconds."""


_REC_BASE = 0x7000
"""Recording handles are this plus the file's index in ``recordings``."""


def error_text(code: int) -> str:
    """What the fake's ``dcamdev_getstring`` says about an error code."""
    return f"fake DCAM text for {code & 0xFFFFFFFF:#010x}"


EXPOSURE_STEP = 1e-4
"""The fake's exposure time rounds to whole multiples of this, in seconds,
as the Flash's rounds to whole line intervals."""

RECORD_PER_FILE = 256
RECORD_PER_SESSION = 1016
RECORD_PER_FRAME_EXTRA = 64
"""The recorder's fixed sizes, as the dev box Flash states them (survey): a
file and a session cost these many bytes, and a frame its BUFFER FRAMEBYTES
plus 64."""

EVENT_HISTORY = 1024
"""The most capture events (frames ready, stops, aborts) the library holds
at once; a wait sees only those that happen while it waits."""

SENSOR = (2048, 2048)
"""The simulated Flash's sensor, rows by columns."""

MIN_TRIGGER_INTERVAL = 0.02
"""Seconds: TIMING MIN TRIGGER INTERVAL, until a test sets it."""

LINE_INTERVAL = 9.74436e-6
"""Seconds: INTERNAL LINE INTERVAL, the time to read one row."""
# The ORCA-Flash4.0 V3's line interval at its standard readout speed: 1024
# rows read two at a time in AREA give its 100 frames a second at full frame.

SUBARRAY = ("SUBARRAY HPOS", "SUBARRAY HSIZE", "SUBARRAY VPOS", "SUBARRAY VSIZE")

WRITABLE = {
    "SENSOR MODE",
    "TRIGGER SOURCE",
    "TRIGGER ACTIVE",
    "TRIGGER POLARITY",
    "EXPOSURE TIME",
    "SUBARRAY MODE",
    *SUBARRAY,
}

EXPOSURE_RANGE = (1e-3, 10.0)
SUBARRAY_STEP = 4
SENSOR_TEMPERATURE = -10.0


@dataclass
class SimulatedRecording:
    """One file opened with ``dcamrec_openW``, and what was recorded to it."""

    path: str
    """The file's full path, as DCAM makes it from ``path`` and ``ext``."""
    max_frames: int
    count: int = 0
    """How many frames it holds."""
    frames: list[bytes] = field(default_factory=list)
    """Every frame recorded, as the bytes the grabber wrote for it, if the
    library keeps its history."""
    framestamps: list[int] = field(default_factory=list)
    missing: int = 0
    recording: bool = False
    closed: bool = False
    lag: int = 0
    """Status reads left before a stopped recorder reports itself done."""


@dataclass
class _Property:
    id: int
    value: float
    texts: dict[float, str] = field(default_factory=dict)
    step: float = 0.0
    """If set, a value is rounded to a multiple of it when set."""
    kind: int = _api.PROPTYPE_LONG
    """MODE for one with texts, whatever is given here."""
    range: tuple[float, float] | None = None
    unit: int = 0
    readable: bool = True


class SimulatedDcam:
    """The library, one camera, and the controls a test drives it with.

    The camera's format is set here as its properties would set it: ``width``
    and ``height`` of the image, which is also the sensor, ``pixel_type`` by its DCAM name, ``row_bytes``
    and ``top_offset`` for what the grabber adds, and ``frame_bytes`` for the
    whole of what it writes per frame. ``stamps`` says whether the camera can
    attach time and frame stamp buffers. ``in_flight`` is how many frames past
    the newest reported one the grabber has begun writing (see ``pulse``).
    """

    def __init__(
        self,
        *,
        width: int = 40,
        height: int = 24,
        pixel_type: str = "MONO16",
        row_bytes: int | None = None,
        top_offset: int = 0,
        frame_bytes: int | None = None,
        cameras: int = 1,
        stamps: bool = True,
        in_flight: int = 0,
        loss_report: str = "both",
        framestamp_start: int = 1000,
        history: bool = True,
        open_delay: float = 0.0,
    ) -> None:
        pixel = PIXEL_BYTES[pixel_type]
        row_bytes = row_bytes or int(width * pixel)
        frame_bytes = frame_bytes or top_offset + height * row_bytes
        self.pixel_type = pixel_type
        self.sensor = (height, width)
        """The sensor, rows by columns: the image when SUBARRAY MODE is OFF,
        and the bounds of the subarray."""
        self._padding = frame_bytes - (top_offset + height * row_bytes)
        """Bytes the grabber adds after the last row, kept by ``reshape``."""
        self._row_padding = row_bytes - int(width * pixel)
        """Bytes the grabber adds after each row, kept likewise."""
        self.refused_while_attached = {"SENSOR MODE", "SUBARRAY MODE", *SUBARRAY}
        """Settings ``dcamprop_setgetvalue`` refuses while frames are attached."""
        self.writable_while_capturing = {"EXPOSURE TIME"}
        """Settings ``dcamprop_getattr`` says may be written while capturing."""
        self.zero_step: set[str] = set()
        """Settings ``dcamprop_getattr`` says have a step, and gives it as 0."""
        self.cameras = cameras
        self.stamps = stamps
        self.in_flight = in_flight
        self.loss_report = loss_report
        self.history = history
        self.open_delay = open_delay
        """Seconds ``dcamdev_open`` takes, as a camera's driver does."""
        self.calls: list[str] = []
        """Every call made, by name, if ``history``."""
        self.misuse: list[str] = []
        self.missed = 0
        """Pulses that arrived when no capture was running."""
        self.wait_gate: threading.Event | None = None
        """If set, every ``dcamwait_start`` stops at its entrance, before it
        begins to wait, until the gate opens. ``at_gate`` is set when one
        arrives there. A test uses the two to act in that gap."""
        self.at_gate = threading.Event()
        self.linger = 0.0
        """Seconds a wait stays inside ``dcamwait_start`` after it has its
        answer, as a driver's thread may before it returns."""
        self.recordings: list[SimulatedRecording] = []
        """Every file opened, in order."""
        self.recorder_lag = 0
        """How many ``dcamrec_status`` reads after a stop still find the
        recorder writing, one frame short; -1 for a recorder that never
        finishes."""
        self._miss_recording = 0

        # IMAGE ROWBYTES and friends describe the image as the camera sends it;
        # BUFFER ROWBYTES and friends describe it in memory the adapter
        # attaches. They differ here, so reading the wrong ones shows.
        types = {number: name for name, number in PIXEL_TYPES.items()}
        self._properties: dict[str, _Property] = {}
        for name, value, texts in [
            ("SENSOR MODE", 31, {31: "AREA", 32: "PROGRESSIVE"}),
            ("TRIGGER SOURCE", 52, {51: "INTERNAL", 52: "EXTERNAL", 53: "SOFTWARE"}),
            ("IMAGE WIDTH", width, {}),
            ("IMAGE HEIGHT", height, {}),
            ("IMAGE ROWBYTES", int(width * pixel), {}),
            ("IMAGE FRAMEBYTES", int(width * pixel) * height, {}),
            ("IMAGE TOP OFFSET BYTES", 0, {}),
            ("IMAGE PIXEL TYPE", PIXEL_TYPES[pixel_type], types),
            ("BUFFER ROWBYTES", row_bytes, {}),
            ("BUFFER FRAMEBYTES", frame_bytes, {}),
            ("BUFFER TOP OFFSET BYTES", top_offset, {}),
            ("BUFFER PIXEL TYPE", PIXEL_TYPES[pixel_type], types),
        ]:
            self._properties[name] = _Property(_ID_BASE + 0x10 * len(self._properties), value, texts)
        self._properties["EXPOSURE TIME"] = _Property(
            _ID_BASE + 0x10 * len(self._properties),
            0.01,
            step=EXPOSURE_STEP,
            kind=_api.PROPTYPE_REAL,
            range=EXPOSURE_RANGE,
            unit=_api.PROPUNIT_SECOND,
        )
        self._properties["SUBARRAY VSIZE"] = _Property(
            _ID_BASE + 0x10 * len(self._properties),
            height,
            step=SUBARRAY_STEP,
            range=(SUBARRAY_STEP, height),
        )
        # The Flash's own floor on the trigger period: 20.0 ms at full frame
        # and 10 ms exposure (dev box survey). Read-only; a test sets it
        # with set_property, as a change of exposure or readout would.
        self._properties["TIMING MIN TRIGGER INTERVAL"] = _Property(
            _ID_BASE + 0x10 * len(self._properties),
            MIN_TRIGGER_INTERVAL,
            kind=_api.PROPTYPE_REAL,
            unit=_api.PROPUNIT_SECOND,
        )
        self._properties["SENSOR TEMPERATURE"] = _Property(
            _ID_BASE + 0x10 * len(self._properties),
            SENSOR_TEMPERATURE,
            kind=_api.PROPTYPE_REAL,
            unit=_api.PROPUNIT_CELSIUS,
        )
        for name, value in [
            ("RECORD FIXED BYTES PER FILE", RECORD_PER_FILE),
            ("RECORD FIXED BYTES PER SESSION", RECORD_PER_SESSION),
            ("RECORD FIXED BYTES PER FRAME", frame_bytes + RECORD_PER_FRAME_EXTRA),
        ]:
            self._properties[name] = _Property(_ID_BASE + 0x10 * len(self._properties), value)
        # The subarray starts ON and covering the whole sensor, which is the
        # same image as OFF; so a size written alone reshapes the image. (The
        # Flash starts with it OFF.)
        for name, value, low, high in [
            ("SUBARRAY HPOS", 0, 0, width - SUBARRAY_STEP),
            ("SUBARRAY HSIZE", width, SUBARRAY_STEP, width),
            ("SUBARRAY VPOS", 0, 0, height - SUBARRAY_STEP),
        ]:
            self._properties[name] = _Property(
                _ID_BASE + 0x10 * len(self._properties), value, step=SUBARRAY_STEP, range=(low, high)
            )
        for name, value, texts in [
            ("SUBARRAY MODE", 62, {61: "OFF", 62: "ON"}),
            ("TRIGGER ACTIVE", 71, {71: "EDGE", 72: "LEVEL", 73: "SYNCREADOUT"}),
            ("TRIGGER POLARITY", 81, {81: "NEGATIVE", 82: "POSITIVE"}),
        ]:
            self._properties[name] = _Property(_ID_BASE + 0x10 * len(self._properties), value, texts)
        for name, value in [("INTERNAL LINE INTERVAL", LINE_INTERVAL), ("TIMING READOUT TIME", 0.0)]:
            self._properties[name] = _Property(
                _ID_BASE + 0x10 * len(self._properties), value, kind=_api.PROPTYPE_REAL, unit=_api.PROPUNIT_SECOND
            )
        # TIMING MIN TRIGGER INTERVAL keeps the Flash's own figure until a
        # setting changes; the model below gives 19.98 ms for the same case.
        self._retime(floor=False)

        self._lock = threading.Condition()
        self._scripted: dict[str, list[tuple[str, int]]] = {}
        self._initialized = False
        self._hdcam: int | None = None
        self._next_handle = 0x5000
        self._waits: dict[int, int] = {}  # hwait -> number of calls waiting on it
        self._events: list[tuple[str, int | None]] = []  # (kind, hwait for an abort)
        self._events_dropped = 0  # events trimmed from the front of _events
        self._lost_pending = False
        self._busy = False
        self._frames: list[int] | None = None
        self._timestamps: list[int] | None = None
        self._framestamps: list[int] | None = None
        self._count = 0
        self._newest = -1
        self._framestamp = framestamp_start
        self._begun: list[int] = []  # frames the grabber has begun but not finished
        self._record_next: SimulatedRecording | None = None  # bound by dcamcap_record
        self._recorder: SimulatedRecording | None = None  # recording this capture

    # --- controls ------------------------------------------------------------------

    def fail(self, name: str, code: int, *, times: int = 1, after: int = 0) -> None:
        """Let the next ``after`` calls to ``name`` work, then make ``times``
        calls do nothing and return ``code``."""
        script = self._scripted.setdefault(name, [])
        script.extend([("pass", 0)] * after + [("fail", code)] * times)

    def succeed_with(self, name: str, code: int) -> None:
        """Make the next call to ``name`` work, and return ``code``: DCAM allows
        a success that is any positive number."""
        self._scripted.setdefault(name, []).append(("succeed", code))

    def set_property(self, name: str, value: float) -> None:
        """Change a property, as a camera setting would."""
        self._properties[name].value = value

    def label(self, name: str) -> str:
        """The label of a property's current value, as the camera holds it."""
        prop = self._properties[name]
        return prop.texts[prop.value]

    def reshape(self, height: int) -> None:
        """Make the image ``height`` rows, as a subarray setting would, with
        the grabber's row padding, top offset and trailing bytes as before."""
        self._properties["SUBARRAY VSIZE"].value = height
        self._shape()

    def _shape(self) -> None:
        """Make the image what SUBARRAY MODE and the subarray say."""
        if self.label("SUBARRAY MODE") == "ON":
            height, width = int(self._value("SUBARRAY VSIZE")), int(self._value("SUBARRAY HSIZE"))
        else:
            height, width = self.sensor
        row = int(width * PIXEL_BYTES[self.pixel_type])
        pitch = row + self._row_padding
        top = int(self._value("BUFFER TOP OFFSET BYTES"))
        frame = top + pitch * height + self._padding
        for name, value in [
            ("IMAGE WIDTH", width),
            ("IMAGE HEIGHT", height),
            ("IMAGE ROWBYTES", row),
            ("IMAGE FRAMEBYTES", row * height),
            ("BUFFER ROWBYTES", pitch),
            ("BUFFER FRAMEBYTES", frame),
            ("RECORD FIXED BYTES PER FRAME", frame + RECORD_PER_FRAME_EXTRA),
        ]:
            if name in self._properties:
                self._properties[name].value = value

    def _retime(self, *, floor: bool = True) -> None:
        """Bring the timing in line with the sensor mode, image and exposure.

        A model, not the camera's own figures: the readout is the rows times
        the line interval in PROGRESSIVE, which reads one row after another,
        and half that in AREA, which reads the two halves together. In
        PROGRESSIVE the exposure is each row's, in whole line intervals. The
        floor on the trigger period (``floor``) is readout plus exposure."""
        properties = self._properties
        progressive = self.label("SENSOR MODE") == "PROGRESSIVE"
        line = LINE_INTERVAL
        rows = int(self._value("IMAGE HEIGHT"))
        readout = rows * line if progressive else math.ceil(rows / 2) * line
        exposure = properties.get("EXPOSURE TIME")
        if exposure is not None:
            if progressive:
                exposure.range, exposure.step = (line, EXPOSURE_RANGE[1]), line
            else:
                exposure.range, exposure.step = EXPOSURE_RANGE, EXPOSURE_STEP
            # A value the new mode cannot take is brought inside its range,
            # as a camera must do something with it (untried on the Flash).
            low, high = exposure.range
            exposure.value = min(max(exposure.value, low), high)
        if "TIMING READOUT TIME" in properties:
            properties["TIMING READOUT TIME"].value = readout
        if floor and exposure is not None and "TIMING MIN TRIGGER INTERVAL" in properties:
            properties["TIMING MIN TRIGGER INTERVAL"].value = readout + exposure.value

    def remove_property(self, name: str) -> None:
        """Make the camera one that lacks ``name``."""
        del self._properties[name]

    def pulse(self, n: int = 1) -> None:
        """``n`` trigger pulses on the camera's input. Each begins a frame in
        the next slot; a frame is finished, stamped and reported once
        ``in_flight`` more have begun, or at ``settle``. Pulses outside a
        capture are counted in ``missed``."""
        with self._lock:
            for _ in range(n):
                if not self._busy:
                    self.missed += 1
                    continue
                frame = self._count + len(self._begun)
                self._begin(frame)
                self._begun.append(frame)
                while len(self._begun) > self.in_flight:
                    self._finish(self._begun.pop(0))
            self._lock.notify_all()

    def settle(self) -> None:
        """Let the grabber finish every frame it has begun, as it does once
        the triggers stop."""
        with self._lock:
            while self._begun:
                self._finish(self._begun.pop(0))
            self._lock.notify_all()

    def lose(self, n: int = 1) -> None:
        """The camera exposes ``n`` frames the grabber never delivers."""
        with self._lock:
            if self.loss_report in ("gap", "both"):
                self._framestamp += n  # the camera counted them; nobody saw them
            if self.loss_report in ("error", "both"):
                self._lost_pending = True
            self._lock.notify_all()

    def miss_recording(self, n: int = 1) -> None:
        """The recorder fails to write the next ``n`` frames the grabber
        delivers, and counts them missing."""
        with self._lock:
            self._miss_recording += n

    @property
    def open_recordings(self) -> list[SimulatedRecording]:
        return [r for r in self.recordings if not r.closed]

    @property
    def attached(self) -> bool:
        return self._frames is not None

    @property
    def capturing(self) -> bool:
        return self._busy

    def waiting(self) -> int:
        """How many calls are inside ``dcamwait_start`` now."""
        with self._lock:
            return sum(self._waits.values())

    # --- the grabber -------------------------------------------------------------------

    def _begin(self, frame: int) -> None:
        """Write the frame's first row, as the grabber does before the rest."""
        slot = frame % len(self._frames)
        image = self._image(frame)
        top = int(self._value("BUFFER TOP OFFSET BYTES"))
        row = int(self._value("IMAGE WIDTH") * PIXEL_BYTES[self.pixel_type])
        ctypes.memmove(self._frames[slot] + top, image[top : top + row].ctypes.data, row)

    def _finish(self, frame: int) -> None:
        slot = frame % len(self._frames)
        image = self._image(frame)
        ctypes.memmove(self._frames[slot], image.ctypes.data, image.nbytes)
        if self._timestamps is not None:
            micros = TIMESTAMP_START_US + (self._framestamp - 1000) * FRAME_PERIOD_US
            stamp = _api.DCAM_TIMESTAMP.from_address(self._timestamps[slot])
            stamp.sec, stamp.microsec = divmod(micros, 1_000_000)
        if self._framestamps is not None:
            ctypes.c_int32.from_address(self._framestamps[slot]).value = _as_int32(self._framestamp)
        recorder = self._recorder
        if recorder is not None and recorder.recording:
            if self._miss_recording:
                self._miss_recording -= 1
                recorder.missing += 1
            else:
                recorder.count += 1
                if self.history:
                    recorder.frames.append(image.tobytes())
                    recorder.framestamps.append(self._framestamp)
                if recorder.count >= recorder.max_frames:
                    recorder.recording = False  # documented: stops by itself
        self._framestamp += 1
        self._count += 1
        self._newest = slot
        self._event("frameready")

    def _image(self, frame: int) -> np.ndarray:
        """Everything the grabber writes for a frame: pixels of one value, never
        the contract's sentinel, and zeros in any padding."""
        image = np.zeros(int(self._value("BUFFER FRAMEBYTES")), np.uint8)
        top = int(self._value("BUFFER TOP OFFSET BYTES"))
        pitch = int(self._value("BUFFER ROWBYTES"))
        row = int(self._value("IMAGE WIDTH") * PIXEL_BYTES[self.pixel_type])
        height = int(self._value("IMAGE HEIGHT"))
        image[top : top + height * pitch].reshape(height, pitch)[:, :row] = frame % 200 + 1
        return image

    def _event(self, kind: str, hwait: int | None = None) -> None:
        """Note a capture event for the waits, holding at most
        ``EVENT_HISTORY``. A wait wakes at each one, so none it is due to see
        is trimmed before it looks."""
        self._events.append((kind, hwait))
        excess = len(self._events) - EVENT_HISTORY
        if excess > 0:
            del self._events[:excess]
            self._events_dropped += excess

    def _value(self, name: str) -> float:
        return self._properties[name].value

    # --- the function table --------------------------------------------------------------

    def _call(self, name: str) -> tuple[str, int] | None:
        if self.history:
            self.calls.append(name)
        scripted = self._scripted.get(name)
        if scripted:
            step = scripted.pop(0)
            if step[0] != "pass":
                return step
        if not self._initialized and name != "dcamapi_init":
            self.misuse.append(f"{name} before dcamapi_init or after dcamapi_uninit")
            return ("fail", ERR_INVALIDHANDLE)
        return None

    def _device(self, name: str, hdcam) -> int | None:
        if hdcam is None or hdcam != self._hdcam:
            self.misuse.append(f"{name} with a handle that is not open: {hdcam!r}")
            return ERR_INVALIDHANDLE
        return None

    def dcamapi_init(self, param):
        with self._lock:
            if (scripted := self._call("dcamapi_init")) and scripted[0] == "fail":
                return scripted[1]
            p = param.contents
            if p.size != ctypes.sizeof(_api.DCAMAPI_INIT):
                self.misuse.append("DCAMAPI_INIT.size not set")
            if self._initialized:
                self.misuse.append("dcamapi_init while initialized")
            self._initialized = True
            p.iDeviceCount = self.cameras
            if self.cameras == 0:
                return _api.ERR_NOCAMERA  # documented: an error when none is found
            return scripted[1] if scripted else _api.SUCCESS

    def dcamapi_uninit(self):
        with self._lock:
            if (scripted := self._call("dcamapi_uninit")) and scripted[0] == "fail":
                return scripted[1]
            for recording in self.open_recordings:
                self.misuse.append(f"dcamapi_uninit with {recording.path} still open")
            if self._hdcam is not None:
                self._close_device()
            self._initialized = False
            return _api.SUCCESS

    def dcamdev_open(self, param):
        with self._lock:
            if scripted := self._call("dcamdev_open"):
                if scripted[0] == "fail":
                    return scripted[1]
            p = param.contents
            if not 0 <= p.index < self.cameras:
                return ERR_INVALIDPARAM
            time.sleep(self.open_delay)
            self._hdcam = self._next_handle
            self._next_handle += 1
            p.hdcam = self._hdcam
            return _api.SUCCESS

    def dcamdev_close(self, hdcam):
        with self._lock:
            if (scripted := self._call("dcamdev_close")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamdev_close", hdcam):
                return error
            self._close_device()
            return _api.SUCCESS

    def _close_device(self) -> None:
        # Documented: "forcibly terminates active capturing and waiting
        # sessions, and releases attached or allocated buffers".
        self._busy = False
        self._recorder = self._record_next = None
        for hwait, waiting in self._waits.items():
            if waiting:
                self._event("abort", hwait)
        self._waits.clear()
        self._frames = self._timestamps = self._framestamps = None
        self._hdcam = None
        self._lock.notify_all()

    def dcamdev_getcapability(self, hdcam, param):
        with self._lock:
            if (scripted := self._call("dcamdev_getcapability")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamdev_getcapability", hdcam):
                return error
            p = param.contents
            if p.domain == _api.CAPDOMAIN_FUNCTION and self.stamps:
                p.capflag = _api.CAPFLAG_TIMESTAMP | _api.CAPFLAG_FRAMESTAMP
            else:
                p.capflag = 0
            return _api.SUCCESS

    def dcamdev_getstring(self, hdcam, param):
        with self._lock:
            if (scripted := self._call("dcamdev_getstring")) and scripted[0] == "fail":
                return scripted[1]
            p = param.contents
            if p.iString < 0:
                text = error_text(p.iString)
            elif p.iString == 0x04000104:
                text = "C13440-20C"  # DCAM_IDSTR_MODEL
            else:
                return ERR_INVALIDPARAM
            data = text.encode() + b"\0"
            if len(data) > p.textbytes:
                data = data[: p.textbytes - 1] + b"\0"
            ctypes.memmove(p.text, data, len(data))
            return _api.SUCCESS

    def dcamprop_getnextid(self, hdcam, pointer, option):
        with self._lock:
            if (scripted := self._call("dcamprop_getnextid")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamprop_getnextid", hdcam):
                return error
            current = pointer.contents.value
            later = sorted(p.id for p in self._properties.values() if p.id > current)
            if not later:
                return _api.ERR_NOPROPERTY
            pointer.contents.value = later[0]
            return _api.SUCCESS

    def dcamprop_getname(self, hdcam, iprop, text, textbytes):
        with self._lock:
            if (scripted := self._call("dcamprop_getname")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamprop_getname", hdcam):
                return error
            name = self._name(iprop)
            if name is None:
                return ERR_INVALIDPROPERTYID
            text.value = name.encode()[: textbytes - 1]
            return _api.SUCCESS

    def dcamprop_getattr(self, hdcam, param):
        with self._lock:
            if (scripted := self._call("dcamprop_getattr")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamprop_getattr", hdcam):
                return error
            p = param.contents
            if p.cbSize != ctypes.sizeof(_api.DCAMPROP_ATTR):
                self.misuse.append("DCAMPROP_ATTR.cbSize not set")
            name = self._name(p.iProp)
            if name is None:
                return ERR_INVALIDPROPERTYID
            prop = self._properties[name]
            attribute = _api.PROPTYPE_MODE if prop.texts else prop.kind
            if prop.readable:
                attribute |= _api.PROPATTR_READABLE
            if name in WRITABLE:
                attribute |= _api.PROPATTR_WRITABLE
                if name in self.writable_while_capturing:
                    attribute |= _api.PROPATTR_ACCESSBUSY
            low_high = (min(prop.texts), max(prop.texts)) if prop.texts else prop.range
            if low_high is not None:
                attribute |= _api.PROPATTR_HASRANGE
                p.valuemin, p.valuemax = low_high
            if prop.step or name in self.zero_step:
                attribute |= _api.PROPATTR_HASSTEP
                p.valuestep = 0.0 if name in self.zero_step else prop.step
            p.attribute = _as_int32(attribute)
            p.iUnit = prop.unit
            return _api.SUCCESS

    def dcamprop_getvalue(self, hdcam, iprop, pointer):
        with self._lock:
            if (scripted := self._call("dcamprop_getvalue")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamprop_getvalue", hdcam):
                return error
            name = self._name(iprop)
            if name is None:
                return ERR_INVALIDPROPERTYID
            if not self._properties[name].readable:
                return ERR_NOTREADABLE
            pointer.contents.value = self._properties[name].value
            return _api.SUCCESS

    def dcamprop_getvaluetext(self, hdcam, param):
        with self._lock:
            if (scripted := self._call("dcamprop_getvaluetext")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamprop_getvaluetext", hdcam):
                return error
            p = param.contents
            name = self._name(p.iProp)
            if name is None:
                return ERR_INVALIDPROPERTYID
            text = self._properties[name].texts.get(p.value)
            if text is None:
                return ERR_NOVALUETEXT
            data = text.encode()[: p.textbytes - 1] + b"\0"
            ctypes.memmove(p.text, data, len(data))
            return _api.SUCCESS

    def dcamprop_setgetvalue(self, hdcam, iprop, pointer, option):
        with self._lock:
            if (scripted := self._call("dcamprop_setgetvalue")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamprop_setgetvalue", hdcam):
                return error
            name = self._name(iprop)
            if name is None:
                return ERR_INVALIDPROPERTYID
            if name not in WRITABLE:
                return ERR_NOTWRITABLE
            if name in self.refused_while_attached and self._frames is not None:
                return _api.ERR_BUSY if self._busy else ERR_ACCESSDENY
            prop = self._properties[name]
            value = pointer.contents.value
            if prop.texts and value not in prop.texts:
                return ERR_INVALIDPARAM  # documented, for a value without AUTOROUNDING
            if prop.step:
                value = round(value / prop.step) * prop.step
            if name in SUBARRAY and self._past_edge(name, value):
                return ERR_OUTOFRANGE  # untried on the Flash, which may clip instead
            prop.value = value
            if name in SUBARRAY or name == "SUBARRAY MODE":
                self._shape()
            if name in SUBARRAY or name in ("SUBARRAY MODE", "SENSOR MODE", "EXPOSURE TIME"):
                self._retime()
            pointer.contents.value = prop.value
            return _api.SUCCESS

    def _past_edge(self, name: str, value: float) -> bool:
        """Whether setting ``name`` to ``value`` would put the subarray past
        the sensor's edge."""
        axis = "H" if name[9] == "H" else "V"
        position = f"SUBARRAY {axis}POS"
        size = f"SUBARRAY {axis}SIZE"
        values = {position: self._value(position), size: self._value(size), name: value}
        extent = self.sensor[1] if axis == "H" else self.sensor[0]
        return values[position] + values[size] > extent

    def dcamprop_queryvalue(self, hdcam, iprop, pointer, option):
        with self._lock:
            if (scripted := self._call("dcamprop_queryvalue")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamprop_queryvalue", hdcam):
                return error
            name = self._name(iprop)
            if name is None:
                return ERR_INVALIDPROPERTYID
            values = sorted(self._properties[name].texts)
            if not values:
                return _api.ERR_NOTSUPPORT  # plain numbers are not modelled
            given = pointer.contents.value
            if option == _api.PROPOPTION_NEXT:
                found = [v for v in values if v > given][:1]
            elif option == _api.PROPOPTION_PRIOR:
                found = [v for v in values if v < given][-1:]
            else:
                self.misuse.append(f"dcamprop_queryvalue with option {option:#x}")
                return ERR_INVALIDPARAM
            if not found:
                return ERR_OUTOFRANGE
            pointer.contents.value = found[0]
            return _api.SUCCESS

    def _name(self, iprop: int) -> str | None:
        for name, prop in self._properties.items():
            if prop.id == iprop:
                return name
        return None

    def dcambuf_attach(self, hdcam, param):
        with self._lock:
            scripted = self._call("dcambuf_attach")
            if scripted and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcambuf_attach", hdcam):
                return error
            if self._busy:
                return _api.ERR_BUSY
            p = param.contents
            if p.size != ctypes.sizeof(_api.DCAMBUF_ATTACH):
                self.misuse.append("DCAMBUF_ATTACH.size not set")
            addresses = [p.buffer[i] for i in range(p.buffercount)]
            if not addresses or not all(addresses):
                # Documented: DCAM does not check, and "the system may hang up".
                self.misuse.append(f"dcambuf_attach with a null address: {addresses}")
                return ERR_INVALIDPARAM
            if p.iKind == _api.ATTACHKIND_FRAME:
                if self._frames is not None:
                    self.misuse.append("frames attached twice without a release")
                    return ERR_INVALIDPARAM
                self._frames = addresses
            elif p.iKind in (_api.ATTACHKIND_TIMESTAMP, _api.ATTACHKIND_FRAMESTAMP):
                if not self.stamps:
                    return _api.ERR_NOTSUPPORT
                if p.iKind == _api.ATTACHKIND_TIMESTAMP:
                    self._timestamps = addresses
                else:
                    self._framestamps = addresses
            else:
                return ERR_INVALIDPARAM
            return scripted[1] if scripted else _api.SUCCESS

    def dcambuf_release(self, hdcam, kind):
        with self._lock:
            if (scripted := self._call("dcambuf_release")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcambuf_release", hdcam):
                return error
            if self._busy:
                return _api.ERR_BUSY  # documented
            if kind == _api.ATTACHKIND_FRAME:
                self._frames = None
            elif kind == _api.ATTACHKIND_TIMESTAMP:
                self._timestamps = None
            elif kind == _api.ATTACHKIND_FRAMESTAMP:
                self._framestamps = None
            else:
                return ERR_INVALIDPARAM
            return _api.SUCCESS

    def dcamcap_start(self, hdcam, mode):
        with self._lock:
            if (scripted := self._call("dcamcap_start")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamcap_start", hdcam):
                return error
            if self._frames is None:
                return _api.ERR_NOTREADY  # documented: no buffer prepared
            if self._busy:
                return _api.ERR_BUSY
            for stamps in (self._timestamps, self._framestamps):
                if stamps is not None and len(stamps) != len(self._frames):
                    self.misuse.append("stamp buffers and frames differ in count")
                    return ERR_INVALIDPARAM
            if mode != _api.CAPSTART_SEQUENCE:
                self.misuse.append(f"dcamcap_start in mode {mode}, not SEQUENCE")
            self._busy = True
            if self._record_next is not None:
                self._recorder, self._record_next = self._record_next, None
                self._recorder.recording = True
            self._count = 0
            self._newest = -1
            self._begun = []
            self._lost_pending = False
            return _api.SUCCESS

    def dcamcap_stop(self, hdcam):
        with self._lock:
            if (scripted := self._call("dcamcap_stop")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamcap_stop", hdcam):
                return error
            if self._busy:
                self._busy = False
                self._begun = []  # frames cut short by the stop are never delivered
                if self._recorder is not None:
                    if self._recorder.recording:
                        self._recorder.lag = self.recorder_lag
                    self._recorder.recording = False
                    self._recorder = None
                self._event("stopped")
                self._lock.notify_all()
            return _api.SUCCESS

    def dcamcap_firetrigger(self, hdcam, kind):
        with self._lock:  # a Condition's lock is reentrant, so pulse may take it again
            if (scripted := self._call("dcamcap_firetrigger")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamcap_firetrigger", hdcam):
                return error
            if kind != 0:
                self.misuse.append(f"dcamcap_firetrigger with kind {kind}, which is reserved")
            if not self._busy:
                return ERR_NOTBUSY
            if self.label("TRIGGER SOURCE") == "SOFTWARE":
                self.pulse(1)
            return _api.SUCCESS

    def dcamcap_transferinfo(self, hdcam, param):
        with self._lock:
            if (scripted := self._call("dcamcap_transferinfo")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamcap_transferinfo", hdcam):
                return error
            p = param.contents
            p.nNewestFrameIndex = self._newest
            p.nFrameCount = self._count
            return _api.SUCCESS

    def dcamcap_record(self, hdcam, hrec):
        with self._lock:
            if (scripted := self._call("dcamcap_record")) and scripted[0] == "fail":
                return scripted[1]
            if error := self._device("dcamcap_record", hdcam):
                return error
            recording = self._recording("dcamcap_record", hrec)
            if recording is None:
                return ERR_INVALIDRECHANDLE
            if self._busy:
                return _api.ERR_BUSY
            if self._frames is None:
                return _api.ERR_NOTREADY  # documented: only in the READY state
            self._record_next = recording
            return _api.SUCCESS

    def dcamrec_openW(self, param):
        with self._lock:
            if (scripted := self._call("dcamrec_openW")) and scripted[0] == "fail":
                return scripted[1]
            p = param.contents
            if p.size != ctypes.sizeof(_api.DCAMREC_OPENW):
                self.misuse.append("DCAMREC_OPENW.size not set")
            if p.maxframepersession < 1:
                return ERR_INVALIDPARAM
            path = f"{p.path}.{p.ext}"
            try:
                open(path, "wb").close()
            except OSError:
                return ERR_FAILEDOPENRECFILE
            self.recordings.append(SimulatedRecording(path, p.maxframepersession))
            p.hrec = _REC_BASE + len(self.recordings) - 1
            return _api.SUCCESS

    def dcamrec_status(self, hrec, param):
        with self._lock:
            if (scripted := self._call("dcamrec_status")) and scripted[0] == "fail":
                return scripted[1]
            recording = self._recording("dcamrec_status", hrec)
            if recording is None:
                return ERR_INVALIDRECHANDLE
            p = param.contents
            if p.size != ctypes.sizeof(_api.DCAMREC_STATUS):
                self.misuse.append("DCAMREC_STATUS.size not set")
            written = recording.count
            flags = _api.RECSTATUSFLAG_RECORDING if recording.recording else 0
            if recording.lag:
                # Stopped, but still writing: the last frame is not in yet.
                flags = _api.RECSTATUSFLAG_RECORDING
                written = max(0, written - 1)
                if recording.lag > 0:
                    recording.lag -= 1
            p.currentsession_index = 0
            p.maxframecount_per_session = recording.max_frames
            p.currentframe_index = written - 1
            p.missingframe_count = recording.missing
            p.flags = flags
            p.totalframecount = written
            return _api.SUCCESS

    def dcamrec_close(self, hrec):
        with self._lock:
            if (scripted := self._call("dcamrec_close")) and scripted[0] == "fail":
                return scripted[1]
            recording = self._recording("dcamrec_close", hrec)
            if recording is None:
                return ERR_INVALIDRECHANDLE
            if recording is self._recorder:
                self.misuse.append(f"dcamrec_close on {recording.path} while a capture records to it")
                self._recorder = None
            if recording is self._record_next:
                self._record_next = None
            recording.recording = False
            recording.lag = 0
            recording.closed = True
            return _api.SUCCESS

    def _recording(self, name: str, hrec) -> SimulatedRecording | None:
        index = (hrec or 0) - _REC_BASE
        if not 0 <= index < len(self.recordings) or self.recordings[index].closed:
            self.misuse.append(f"{name} with a recording handle that is not open: {hrec!r}")
            return None
        return self.recordings[index]

    def dcamwait_open(self, param):
        with self._lock:
            if (scripted := self._call("dcamwait_open")) and scripted[0] == "fail":
                return scripted[1]
            p = param.contents
            if error := self._device("dcamwait_open", p.hdcam):
                return error
            hwait = self._next_handle
            self._next_handle += 1
            self._waits[hwait] = 0
            p.hwait = hwait
            p.supportevent = _api.CAPEVENT_FRAMEREADY | _api.CAPEVENT_STOPPED
            return _api.SUCCESS

    def dcamwait_close(self, hwait):
        with self._lock:
            if (scripted := self._call("dcamwait_close")) and scripted[0] == "fail":
                return scripted[1]
            if hwait not in self._waits:
                self.misuse.append(f"dcamwait_close with a handle that is not open: {hwait!r}")
                return ERR_INVALIDWAITHANDLE
            if self._waits[hwait]:
                self.misuse.append("dcamwait_close while a wait is running on it")
            del self._waits[hwait]
            return _api.SUCCESS

    def dcamwait_abort(self, hwait):
        with self._lock:
            if (scripted := self._call("dcamwait_abort")) and scripted[0] == "fail":
                return scripted[1]
            if hwait not in self._waits:
                self.misuse.append(f"dcamwait_abort with a handle that is not open: {hwait!r}")
                return ERR_INVALIDWAITHANDLE
            if self._waits[hwait]:  # documented: with nobody waiting, nothing happens
                self._event("abort", hwait)
                self._lock.notify_all()
            return _api.SUCCESS

    def dcamwait_start(self, hwait, param):
        if self.wait_gate is not None:
            self.at_gate.set()
            self.wait_gate.wait()
        with self._lock:
            if (scripted := self._call("dcamwait_start")) and scripted[0] == "fail":
                return scripted[1]
            if hwait not in self._waits:
                self.misuse.append(f"dcamwait_start with a handle that is not open: {hwait!r}")
                return ERR_INVALIDWAITHANDLE
            p = param.contents
            self._waits[hwait] += 1
            code = self._wait(hwait, p)
        # Still inside the call, and still counted as waiting, while it lingers.
        time.sleep(self.linger)
        with self._lock:
            if hwait in self._waits:
                self._waits[hwait] -= 1
        return code

    def _wait(self, hwait, p) -> int:
        deadline = time.monotonic() + p.timeout / 1000
        seen = self._events_dropped + len(self._events)  # only what happens from now on
        while True:
            if self._lost_pending:
                self._lost_pending = False
                return _api.ERR_LOSTFRAME
            for kind, target in self._events[max(0, seen - self._events_dropped) :]:
                if kind == "abort" and target == hwait:
                    return _api.ERR_ABORT
                if kind == "frameready" and p.eventmask & _api.CAPEVENT_FRAMEREADY:
                    p.eventhappened = _api.CAPEVENT_FRAMEREADY
                    return _api.SUCCESS
                if kind == "stopped" and p.eventmask & _api.CAPEVENT_STOPPED:
                    p.eventhappened = _api.CAPEVENT_STOPPED
                    return _api.SUCCESS
            seen = self._events_dropped + len(self._events)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _api.ERR_TIMEOUT
            self._lock.wait(remaining)


class SimulatedDcamCamera(DcamCamera):
    """The DCAM camera device over a simulated ORCA-Flash4.0 V3: a 2048 x
    2048 sensor, 16 bits a pixel. Everything but the library is
    ``DcamCamera``'s, and takes the same arguments.

    ``bus`` is the simulated trigger wire, and ``trigger`` the label of the
    line on it that triggers the camera; the rig supplies both. While an
    acquisition runs with TRIGGER SOURCE set to EXTERNAL, each rising edge
    on the line makes one frame, whatever TRIGGER ACTIVE and TRIGGER
    POLARITY say. ``open_delay`` is how many seconds opening the camera
    takes. ``library`` is the ``SimulatedDcam`` it runs over, kept without
    history.

    A recording's file is created empty, so, unlike on the camera, it takes
    no room on the disk and no free space is kept for it: a file may hold
    up to ``max_record_frames``, if given.
    """

    def __init__(
        self,
        buffer_name: str,
        *,
        n_slots: int,
        capacity_bytes: int,
        max_slots: int,
        bus=None,
        trigger: str = "camera_trigger",
        settings: Iterable[tuple[str, float | str]] = (),
        in_flight: int = IN_FLIGHT,
        save_directory: str | os.PathLike | None = None,
        max_record_frames: int | None = None,
        open_delay: float = 0.0,
    ) -> None:
        self.library = SimulatedDcam(width=SENSOR[1], height=SENSOR[0], history=False, open_delay=open_delay)
        super().__init__(
            buffer_name,
            n_slots=n_slots,
            capacity_bytes=capacity_bytes,
            max_slots=max_slots,
            settings=settings,
            in_flight=in_flight,
            save_directory=save_directory,
            max_record_frames=max_record_frames,
            library=self.library,
        )
        self.bus = bus
        self.trigger = trigger

    async def setup(self) -> None:
        await super().setup()
        if self.bus is not None:
            self.bus.subscribe(self.trigger, self._triggered)

    async def teardown(self) -> None:
        if self.bus is not None:
            self.bus.unsubscribe(self.trigger, self._triggered)
        await super().teardown()

    def _frame_limit(self, directory) -> int:
        # The real file takes its whole size when it opens, hence the
        # camera's headroom; this one is empty, and the headroom (100 GiB)
        # would refuse recording on most machines that run a simulation.
        return self.max_record_frames or _MOST_FRAMES

    def _triggered(self) -> None:
        # Runs on the bus's delivery task, outside the mailbox, as a camera's
        # trigger input does. The wire carries rising edges only, so EDGE
        # and POSITIVE is the one combination it models faithfully.
        if self.library.label("TRIGGER SOURCE") == "EXTERNAL":
            self.library.pulse()


def _as_int32(n: int) -> int:
    """A frame stamp as DCAM's int32 field holds it, wrapping as it does."""
    n &= 0xFFFFFFFF
    return n - (1 << 32) if n & 0x80000000 else n
