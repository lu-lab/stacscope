"""The ``SignalOutput`` port over NI-DAQmx.

Everything NI-specific lives here: which task is master, where the digital
lines get their clock, and which driver error codes mean the output gapped.
The port itself knows none of it.

The output tasks are the instrument's, saved in NI MAX: one analog output task
and one digital output task, named when the adapter is built. MAX owns their
channels, rate and clock routing. The adapter loads them, checks them against
the configuration it is given, and refuses to run if they disagree -- so a
change to the rig is made in one place, NI MAX, and a stale configuration is
caught at setup rather than mid-acquisition. read_output_config reads the
configuration straight from the saved tasks, so it need not be written twice.

The saved tasks must be set up the way this adapter needs, and it checks that
too. The board is the rig's sole timing authority, so the analog task runs on
the board's own clock and the digital task takes its clock from
ao/SampleClock. Both run continuously with regeneration disabled, which is
what makes a sample play exactly once: fall behind and the driver reports a
gap rather than silently replaying the last block.
"""

import contextlib
import logging
from typing import TYPE_CHECKING

import numpy as np
from nidaqmx.constants import (
    AcquisitionType,
    DataTransferActiveTransferMode,
    RegenerationMode,
    TaskMode,
)
from nidaqmx.error_codes import DAQmxErrors
from nidaqmx.errors import DaqError

from stacscope.core.ports import Channel, OutputConfig, Underflow

if TYPE_CHECKING:
    from stacscope.core.ports import Clock

_log = logging.getLogger(__name__)

POLL = 0.001
"""How often to ask the driver for space. Through the injected clock, so a test
pays nothing for it and the instrument pays one millisecond."""

DRAIN_MARGIN = 1.0
"""Seconds added to the buffer's own playing time before a drain gives up. A
drain that hangs would hold the whole shutdown path."""

TAIL_PAD = 128
"""Samples a drain writes after the caller's last ones, each channel holding
its last value, so that the outputs end where the caller's last sample put
them."""
# Step 3, H10, on Dev1: output that has wrapped its host buffer and ends
# part-way through it never generates its last 64 digital samples, plus the
# end's offset from a multiple of 4 -- up to 67. The lines were left where
# they stood ~0.64 ms before the end. Output that never wrapped, or ended
# exactly on a wrap, lost none, and so did any padded by at least the loss
# (32 of padding still lost edges; 65 and 128 lost none). The analog side
# could not be measured (its count cannot be trusted after the end), so both
# tasks are padded. 128 is about twice the loss, and costs ~1.3 ms.
# The user chose this over requiring every COOLDOWN to end in a parked
# stretch, which would push this board's quirk into every rig's config.

BUFFER_SAMPLES = 5000
"""The instrument's host buffer depth per channel, used by
``read_output_config`` when the caller names none: 50 ms at 100 kS/s. A
deeper buffer rides out longer stalls and delays every update by as much."""
# Chosen by the user, 2026-09-23, from the Step 3 measurements on Dev1 through
# WaveformSource. An update reaches the pins one lead after it is accepted (the
# host buffer plus ~20 ms in the board's FIFO), and a stall of the event loop
# survives if it is shorter than what is queued at the thinnest (about 3/4 of
# the host buffer, since refills top up a quarter at a time, plus that FIFO):
#   3276 (the floor)  lead ~39 ms   thinnest 38 ms   30 ms survives, 40 runs dry
#   5000              lead ~61 ms   thinnest 58 ms   50 ms survives, 60 runs dry
#   10000             lead ~119 ms  not measured, ~90 ms expected
# The floor leaves 30 ms against a 16 ms Windows timer step, and a 60 s soak
# there dipped to ~16 ms queued. 5000 costs ~17 ms of latency for 20 ms more
# tolerance. Go higher (10000) if any of these turns up:
#   - WaveformSource shares its event loop with other actors, and H5 or H7 run
#     in that process reports the loop held for more than ~40 ms (a long
#     handler, a file write, a GC pause);
#   - a long soak at 5000 has its thinnest queue below ~20 ms, or runs dry;
#   - is_task_done moves back onto the loop at a fixed rate (it holds it for
#     up to 37 ms), or AO goes back to interrupt transfer (10-20 ms less
#     tolerance on the raw probe);
#   - the rig drops to three AO channels or fewer: the onboard FIFO is 16384
#     samples shared by the channels, so the floor rises to 5461 and configure
#     refuses 5000;
#   - the rate changes: this is a sample count, so rescale it to keep 50 ms.

UNDERFLOW_CODES = frozenset({
    DAQmxErrors.GEN_STOPPED_TO_PREVENT_REGEN_OF_OLD_SAMPLES,
    DAQmxErrors.OUTPUT_FIFO_UNDERFLOW,
    DAQmxErrors.OUTPUT_FIFO_UNDERFLOW_2,
    DAQmxErrors.DAC_UNDERFLOW,
})
"""The driver's several ways of saying the output ran dry. Nothing else is an
underflow: reporting another fault as one would send a caller off refilling
harder at a board that has, say, overheated."""
# The regeneration one is first because it is the one this rig actually meets.
# With regeneration disabled the driver stops the generation rather than replay
# old samples, and reports that -- so it is the ordinary consequence of a late
# refill, and equally the ordinary way a drained buffer announces it is empty.
# The other three are the board failing to fetch in time, which is rarer and
# further down.


class NiSignalOutput:
    def __init__(self, clock: "Clock", *, ao_task: str, do_task: str, system=None) -> None:
        """``ao_task`` and ``do_task`` name the analog and digital output tasks
        saved in NI MAX. Nothing is loaded, and the board is not reserved,
        until ``configure``. ``system`` is ``nidaqmx.system.System.local()``
        unless a test supplies a stand-in."""
        self._clock = clock
        self._ao_task = ao_task
        self._do_task = do_task
        self._system = system
        self._config: OutputConfig | None = None
        self._written = 0
        self._last: tuple[np.ndarray, np.ndarray] | None = None
        self._playing = False
        self._draining = False
        self._reported = False
        self._last_generated = 0
        self._played_at_stop: int | None = None
        self._buffer_used = False
        """Whether anything has been written since the tasks were last
        committed: the next ``arm`` must then commit them again."""
        self._ao = None
        self._do = None
        self._closed = False

    async def configure(self, config: OutputConfig) -> None:
        """Load both tasks from NI MAX, check them against ``config``, and
        reserve the board.

        Raises ``LookupError`` naming a task NI MAX does not have, before
        anything is loaded, and ``ValueError`` listing every way the saved
        tasks differ from ``config``. After a ``ValueError`` the tasks stay
        loaded until ``close``, which is safe to call whatever happened here."""
        self._open()
        self._config = config
        system = self._system or _local_system()
        _require(system, self._ao_task, self._do_task)
        self._ao = system.tasks[self._ao_task].load()
        self._do = system.tasks[self._do_task].load()

        # Checked, never imposed: overriding MAX here would have the rig's
        # owner edit one thing and get another, and quietly "fixing" a
        # transposed pair of scanners is worse than refusing to run.
        problems = _differences(self._ao, self._do, config)
        if problems:
            raise ValueError(
                "the tasks saved in NI MAX do not match the configuration:\n  "
                + "\n  ".join(problems)
            )

        # The two things MAX does not own. DMA because a saved analog output
        # task comes back POLLED (read off the instrument's own task, where the
        # digital one comes back DMA), and the PCI-6733 refuses programmed I/O
        # for buffered analog output at commit, -200767 (Step 3, H4). So this
        # is required, not tuning.
        self._ao.ao_channels.all.ao_data_xfer_mech = DataTransferActiveTransferMode.DMA
        self._do.do_channels.all.do_data_xfer_mech = DataTransferActiveTransferMode.DMA
        for task in (self._ao, self._do):
            task.out_stream.output_buf_size = config.buffer_samples

        # Committing reserves and programs the board once, here, rather than
        # on every start/stop cycle -- which is what the LabVIEW engine does
        # for this board, and what keeps an arm from paying for it. It is also
        # what makes the buffer's free space readable at all: an uncommitted
        # task answers that question with an error, and the refill loop's
        # first act is to ask it.
        for task in (self._ao, self._do):
            task.control(TaskMode.TASK_COMMIT)

    async def arm(self) -> None:
        """Prepare a fresh stream. If anything has been written since the
        board was last committed, both tasks are unreserved and committed
        again first, to empty their buffers; a driver refusal is raised
        as the driver's error, and the next ``arm`` tries again."""
        self._open()
        if self._buffer_used:
            self._recommit()
            self._buffer_used = False
        self._written = 0
        self._last = None
        self._playing = False
        self._draining = False
        self._reported = False
        self._played_at_stop = None

    def _recommit(self) -> None:
        # Once a pair of tasks has played and been stopped, drained or not,
        # DAQmx reads both buffers' free space as 0 until the tasks are
        # unreserved and committed again; a commit alone does nothing. Seen on
        # Dev1 and on the simulated Dev1-sim, 2026-12-08: the four calls took
        # about 1.3 ms, and the space then read the whole buffer on four runs
        # in a row. The unreserve should also drop samples written but never
        # played, which would otherwise lead the next run: DAQmx's task model
        # gives the buffer back on unreserve. That part was not observed.
        #
        # NOT MEASURED: what the analog outputs (galvos, ETL) do while the
        # tasks are unreserved. That is why it is done only after something
        # was written, so the first acquisition of a launch never does it. The
        # check on the real board is in notes/instrument-dev-box.md, under
        # "Re-arming the board between acquisitions".
        #
        # Rejected: counting free space here, without unreserving, whenever
        # nothing has been written since `arm`. On Dev1-sim a write after a
        # stop was refused, so that may work only on the physical board.
        #
        # The slave is released first, then both are committed in the order
        # `configure` commits them. Nothing is reset until both commits have
        # taken, so a refusal anywhere leaves `_buffer_used` set and the next
        # arm starts the sequence again.
        for task in (self._do, self._ao):
            task.control(TaskMode.TASK_UNRESERVE)
        for task in (self._ao, self._do):
            task.control(TaskMode.TASK_COMMIT)
        _log.debug("unreserved and committed %s and %s again", self._ao_task, self._do_task)

    def space_available(self) -> int:
        self._open()
        with self._translated():
            # Both buffers, not only the master's: a write that does not fit
            # the digital task's buffer waits inside the driver for room, and
            # holds the event loop while it does. On the PCI-6733 the digital
            # buffer is usually the fuller one -- its onboard FIFO is 2047
            # samples to the analog task's 3276, so less has drained out of it.
            # Asking only the analog task, writes blocked 5-12 ms each and
            # starved every other coroutine for whole cycles (Step 3, refill
            # experiments).
            space = min(self._ao.out_stream.space_avail, self._do.out_stream.space_avail)
            # A PCI-6733 that has run dry reads 0 here, with no error, for as
            # long as it is left (Step 3, H1) -- which is also what a full
            # buffer reads. Only `is_task_done` raises the ran-dry error, but
            # on Dev1 it costs 16 ms at the median and 37 at worst, holding the
            # event loop, against 0.03 ms for the generated count. Asked on
            # every full poll, it spent most of the ~47 ms a minimum-size
            # buffer holds. So it is asked only when the count has stopped
            # moving since the last full poll: a count still advancing cannot
            # have run dry. After running dry the analog count stops at the
            # last value the driver read before the error (H1's second
            # survey; 0 if nothing read it), so it stands still and the report
            # comes on the next full poll -- a millisecond.
            #
            # If this ever misses a gap, the alternatives weighed were: asking
            # `is_task_done` from a worker thread, off the event loop (costs
            # nothing on the loop, but the answer arrives late and the thread
            # needs a lifetime); or at a fixed low rate, say every 50 ms (one
            # 16 ms stall per interval, and a gap reported up to that late).
            if space == 0 and self._playing:
                generated = self._ao.out_stream.total_samp_per_chan_generated
                if generated == self._last_generated:
                    self._ao.is_task_done()
                self._last_generated = generated
            return space

    async def write(self, ao, do, *, label: str | None = None) -> None:
        """``label`` is for diagnostics on our side and never reaches the
        driver, which has no notion of where one waveform ends.

        Sample values are passed through untouched. What an analog line drives
        and what it may safely be driven to are the instrument's business, set
        up in NI MAX, and opaque from here."""
        samples = ao.shape[1]
        space = self.space_available()  # raises Underflow first, if that is why there is no room
        if samples > space:
            raise ValueError(f"{samples} samples do not fit in {space} free")
        # Never auto-start: the first write must not be what starts the AO
        # task, or it would clock out before the digital lines are waiting.
        # Marked before the driver sees anything: a write refused half-way may
        # still have left samples in one task's buffer.
        self._buffer_used = True
        with self._translated():
            self._ao.write(_for_driver(ao), auto_start=False)
            self._do.write(_for_driver(do), auto_start=False)
        self._written += samples
        self._last = (ao[:, -1:].copy(), do[:, -1:].copy())

    async def go(self) -> None:
        self._open()
        if not self._written:
            raise RuntimeError("nothing has been written: there is nothing to play")
        # The slave first. It takes its clock from the master's output, so it
        # has to be waiting before the master produces an edge.
        self._do.start()
        self._ao.start()
        self._playing = True
        self._last_generated = 0

    def samples_played(self) -> int:
        if self._played_at_stop is not None:
            return self._played_at_stop
        if not self._playing:
            return 0
        # The analog task's count: it is the master, and its sample clock is
        # the one the digital task follows. Capped at what the caller wrote:
        # the padding a drain adds (TAIL_PAD) is generated too, and is ours.
        with self._translated():
            generated = self._ao.out_stream.total_samp_per_chan_generated
        return min(generated, self._written)

    async def wait_for_space(self, n: int) -> None:
        while (space := self.space_available()) < n:
            if not self._playing:
                raise RuntimeError(
                    f"{space} samples free and nothing is playing: no more will free"
                )
            await self._clock.sleep(POLL)

    async def drain(self) -> None:
        """Everything written plays out, and the outputs are left at the last
        values written. From here running dry is the ending we asked for, so
        an underflow reported during it is not a fault."""
        self._open()
        self._draining = True
        timeout = self._config.buffer_samples / self._config.rate + DRAIN_MARGIN
        deadline = self._clock.now() + timeout
        await self._hold_last_values(deadline)
        # Each task is waited on separately. They share the AO sample clock,
        # but one of them running dry says nothing about the other having
        # finished, and a drain that skips the digital task leaves lines
        # asserted -- the half-stopped rig that `stop` goes to lengths to
        # avoid.
        for task in (self._ao, self._do):
            await self._play_out(task, deadline, timeout)

    async def _hold_last_values(self, deadline: float) -> None:
        # See TAIL_PAD. The padding is not counted in `_written`: the drain
        # still ends when the caller's samples have played, and a gap is
        # still dated by them. It waits for room like any write -- a drain
        # usually follows the refill that filled the buffer, and TAIL_PAD
        # frees in about a millisecond -- but not past the drain's deadline,
        # and not at all once the output has run dry: nothing is left to
        # protect, and the driver refuses writes.
        if not self._written:
            return
        while True:
            space = self.space_available()
            if space is None:  # ran dry: `_translated` swallows that while draining
                return
            if space >= TAIL_PAD:
                break
            if not self._playing or self._clock.now() >= deadline:
                return
            await self._clock.sleep(POLL)
        ao, do = (np.repeat(last, TAIL_PAD, axis=1) for last in self._last)
        with self._translated():
            self._ao.write(_for_driver(ao), auto_start=False)
            self._do.write(_for_driver(do), auto_start=False)

    async def _play_out(self, task, deadline: float, timeout: float) -> None:
        # Ending means our samples have been generated, or that the driver
        # reports the buffer emptied -- which it does as an underflow, and
        # which is exactly what a drain is waiting for. Either alone falls
        # short (Step 3, H2, on the physical PCI-6733):
        # - its analog task's count stops updating when output ends: it
        #   keeps the last value read before the error (99 985 of 100 000
        #   in H2), so it may never reach what was written, and only
        #   `is_task_done` raising the ran-dry error ends that task. The
        #   digital task's count, of samples moved into its FIFO, stays
        #   right, and reaches what was written -- given the padding, which
        #   is what the board drops instead (TAIL_PAD).
        # - its digital task never reports running dry, and a simulated
        #   device stalls rather than run dry; the count ends those.
        # `wait_until_done`, which the legacy engine used and which ended
        # there by raising the ran-dry error, timed out instead on NI-DAQmx
        # 20.0 against this board.
        while True:
            try:
                played = task.out_stream.total_samp_per_chan_generated
                if played >= self._written or task.is_task_done():
                    return
            except DaqError as exc:
                if exc.error_code not in UNDERFLOW_CODES:
                    raise
                return
            if self._clock.now() >= deadline:
                raise TimeoutError(
                    f"{task.name} played {played} of {self._written} samples in {timeout} s"
                )
            await self._clock.sleep(POLL)

    async def stop(self) -> None:
        """Safe in any state, any number of times. Both tasks are stopped even
        if the first refuses: giving up halfway leaves half the rig running,
        which on this instrument means lines still asserted."""
        if self._playing and self._played_at_stop is None:
            # Kept, not read again later: nothing plays after a stop, and a
            # stopped task's count is not ours to rely on.
            try:
                self._played_at_stop = self.samples_played()
            except Exception as exc:  # noqa: BLE001 - a stop must go ahead whatever the count says
                # Kept as 0, which reads as nothing played: said why.
                _log.warning("the samples played could not be read at the stop, so 0 is kept: %s", exc)
                self._played_at_stop = 0
        self._playing = False
        failures = []
        for task in (self._ao, self._do):
            if task is None:
                continue
            try:
                task.stop()
            except DaqError as exc:  # noqa: PERF203 - each task gets its own attempt
                if exc.error_code not in UNDERFLOW_CODES:
                    failures.append(exc)
                    continue
                # A board that ran dry says so once more here, and the stop
                # still takes (Step 3, H1). The gap is reported only if nobody
                # has heard of it: after a drain it is the ending asked for,
                # and after an Underflow it has been said. The legacy engine
                # drew the same line -- "Unexpected stops still propagate the
                # error."
                if not (self._draining or self._reported):
                    failures.append(self._underflow(exc))
        if failures:
            raise ExceptionGroup("the driver refused to stop a task", failures)

    async def close(self) -> None:
        """Release both tasks and the board. Safe in any state, any number of
        times, and the adapter is unusable afterwards. Raises an
        ``ExceptionGroup`` of the driver's refusals if either task would not
        close; both are attempted regardless."""
        # Until this runs the board is reserved against anything else wanting
        # it, and DAQmx refuses a second task under a name still taken, so an
        # adapter never closed can be built only once per process. The legacy
        # Stop Core.vi cleared both tasks on every exit path; the core's
        # teardown does the same by calling this.
        self._closed = True
        failures = []
        for task in (self._ao, self._do):
            if task is None:
                continue
            try:
                task.close()
            except DaqError as exc:  # noqa: PERF203 - each task gets its own attempt
                failures.append(exc)
        self._ao = self._do = None
        if failures:
            raise ExceptionGroup("the driver refused to close a task", failures)

    def _open(self) -> None:
        if self._closed:
            raise RuntimeError("the output has been closed")

    @contextlib.contextmanager
    def _translated(self):
        """Turn the driver's underflow codes into the port's one exception,
        and leave every other error exactly as the driver raised it."""
        try:
            yield
        except DaqError as exc:
            if exc.error_code not in UNDERFLOW_CODES:
                raise
            if self._draining:
                return  # running dry is what a drain is waiting for
            raise self._underflow(exc) from exc

    def _underflow(self, exc: DaqError) -> Underflow:
        # When it ran dry is what was written over the rate: with
        # regeneration off the board plays exactly that and stops. The sample
        # count is no use here -- the analog task's stops at the last value
        # read before the error, 0 if nothing read it (Step 3, H1).
        self._reported = True
        underflow = Underflow(self._written / self._config.rate)
        underflow.__cause__ = exc
        return underflow


def read_output_config(
    ao_task: str, do_task: str, *, buffer_samples: int = BUFFER_SAMPLES, system=None
) -> OutputConfig:
    """The ``OutputConfig`` that the tasks saved in NI MAX describe: their
    channels in MAX's order, labelled with MAX's channel names, at the analog
    task's rate. ``buffer_samples`` is the caller's, since MAX does not hold
    it, and defaults to ``BUFFER_SAMPLES``. Both tasks are released again
    before this returns. Raises
    ``LookupError`` naming a task NI MAX does not have."""
    system = system or _local_system()
    _require(system, ao_task, do_task)
    with contextlib.ExitStack() as held:
        ao = system.tasks[ao_task].load()
        held.callback(ao.close)
        do = system.tasks[do_task].load()
        held.callback(do.close)
        return _read(ao, do, buffer_samples)


def _local_system():
    # Imported here so this module can be read without a driver present.
    import nidaqmx.system

    return nidaqmx.system.System.local()


def _require(system, *names: str) -> None:
    # Asked before loading anything. The driver's own answer comes only from
    # `load`, as a bare code -- indexing the saved tasks by an unknown name
    # succeeds -- and by then the other task may already be holding the board.
    for name in names:
        if name not in system.tasks:
            raise LookupError(
                f"NI MAX has no task named {name!r}. Create or import it in NI MAX, "
                "under Data Neighborhood > NI-DAQmx Tasks."
            )


def _read(ao, do, buffer_samples: int) -> OutputConfig:
    # MAX's order is kept exactly: it is the order of the caller's array rows,
    # and it is not the order of the physical lines (on the instrument Scan2
    # is ao3 and Scan3 is ao2), so sorting anywhere swaps two scanners.
    return OutputConfig(
        rate=ao.timing.samp_clk_rate,
        ao=tuple(Channel(c.physical_channel.name, c.name) for c in ao.ao_channels),
        do=tuple(Channel(c.physical_channel.name, c.name) for c in do.do_channels),
        buffer_samples=buffer_samples,
    )


def _differences(ao, do, config: OutputConfig) -> list[str]:
    """Every way the loaded tasks disagree with ``config``, or with what the
    refill design needs of them, as lines naming the task."""
    found = _read(ao, do, config.buffer_samples)
    problems = [
        f"{task.name} has channels {_listing(have)}; configured {_listing(wanted)}"
        for task, have, wanted in ((ao, found.ao, config.ao), (do, found.do, config.do))
        if have != wanted
    ]
    for task in (ao, do):
        if task.timing.samp_clk_rate != config.rate:
            problems.append(
                f"{task.name} runs at {task.timing.samp_clk_rate} S/s; configured {config.rate}"
            )
        if task.timing.samp_quant_samp_mode is not AcquisitionType.CONTINUOUS:
            problems.append(f"{task.name} is not set to continuous samples")
        if task.out_stream.regen_mode is not RegenerationMode.DONT_ALLOW_REGENERATION:
            problems.append(f"{task.name} allows regeneration")
        # A host buffer smaller than the board's own is not safe on the
        # PCI-6733, however promptly it is refilled: the driver refills the
        # board in blocks of about 2050 samples, and below its FIFO's size it
        # raised -50410 ("no more space in the buffer") with 15 ms still queued,
        # or ran dry (Step 3, refill experiments). The FIFO's size depends on
        # the channel count, so it is read, not assumed.
        onboard = task.out_stream.output_onbrd_buf_size
        if config.buffer_samples < onboard:
            problems.append(
                f"buffer_samples is {config.buffer_samples}, smaller than {task.name}'s onboard "
                f"buffer of {onboard} samples; it must be at least that"
            )
    # The source reads back fully qualified whatever form it was saved in
    # ("ao/SampleClock" in the export file). The device is the one the analog
    # task is actually on, so a rig moved to another board is reported once,
    # as channels, rather than again here.
    if found.ao:
        clock = f"/{found.ao[0].physical.split('/')[0]}/ao/SampleClock"
        if do.timing.samp_clk_src != clock:
            problems.append(f"{do.name} is clocked from {do.timing.samp_clk_src!r}, not {clock!r}")
    return problems


def _listing(channels: tuple[Channel, ...]) -> str:
    return "[" + ", ".join(f"{c.label}={c.physical}" for c in channels) + "]"


def _for_driver(samples):
    """Drop the channel axis for a one-channel task, and make the array
    contiguous.

    DAQmx infers the channel count from the array it is handed and refuses a
    two-dimensional one for a task with a single channel. The port speaks
    channels x n whatever the count, so the difference is absorbed here.
    nidaqmx's ctypes layer also refuses an array that is not C-contiguous,
    and a chunk of a waveform -- columns sliced out of it -- is not. The copy
    that makes it so is what a contiguous array skips.
    """
    return np.ascontiguousarray(samples[0] if samples.shape[0] == 1 else samples)

