"""HR3-HR6 -- arming the NI adapter again after an acquisition (the plan's HL1).

Once a pair of tasks has played and been stopped, DAQmx reads their free
space as 0 until they are unreserved and committed again; a commit alone does
nothing. Seen on Dev1 and Dev1-sim. The fake models it (``FakeTask.spent``),
so these run without a driver.

Run with:  uv run --extra nidaqmx pytest tests/adapters/nidaqmx
"""

import numpy as np
import pytest
from nidaqmx.constants import TaskMode
from nidaqmx.errors import DaqError
from test_configure import AO_TASK, BUFFER, CONFIG, DO_TASK, adapter, rig

from stacscope.adapters.simulated import VirtualClock

RECOMMIT = [("unreserve", DO_TASK), ("unreserve", AO_TASK), ("commit", AO_TASK), ("commit", DO_TASK)]
"""What an arm after a run does to the board: the slave released first, then
both committed in the order ``configure`` commits them."""


def block(n, value=1.0):
    return np.full((2, n), value), np.zeros((2, n), dtype=bool)


@pytest.fixture
def daq():
    return rig(space=BUFFER)


@pytest.fixture
async def output(daq):
    output = adapter(VirtualClock(), daq)
    await output.configure(CONFIG)
    await output.arm()
    return output


def controls(daq, since: int) -> list[tuple[str, str]]:
    return [(event, name) for event, name in daq.log[since:] if event in ("unreserve", "commit")]


async def run_and_stop(output):
    await output.write(*block(64))
    await output.go()
    await output.stop()


def test_the_fake_reads_no_space_after_a_run_until_unreserved_and_committed(daq):
    """The fake's model of HL1, checked on its own, so that HR3 is red for the
    adapter's reason and not the fake's: a commit alone gives nothing back."""
    task = daq.tasks[AO_TASK].load()
    task.control(TaskMode.TASK_COMMIT)
    task.start()
    task.stop()
    assert task.out_stream.space_avail == 0

    task.control(TaskMode.TASK_COMMIT)
    assert task.out_stream.space_avail == 0

    task.control(TaskMode.TASK_UNRESERVE)
    task.control(TaskMode.TASK_COMMIT)
    assert task.out_stream.space_avail == BUFFER


async def test_hr3_arm_after_a_run_gives_the_whole_buffer_back(output, daq):
    """HR3. Without this the second acquisition of a launch finds no space,
    takes it for a pre-roll that filled the buffer, and starts with nothing
    written. Both tasks are unreserved, the slave first, then committed in
    ``configure``'s order; and the next run starts."""
    await run_and_stop(output)
    assert output.space_available() == 0  # HL1, as the driver reports it

    mark = len(daq.log)
    await output.arm()

    assert controls(daq, mark) == RECOMMIT
    assert output.space_available() == BUFFER
    await output.write(*block(64))
    await output.go()
    assert daq.starts()[-2:] == [DO_TASK, AO_TASK]


async def test_hr3_every_arm_after_a_run_does_it_again(output, daq):
    """Three acquisitions in a row: the remedy is not a one-off."""
    for _ in range(3):
        await run_and_stop(output)
        mark = len(daq.log)
        await output.arm()
        assert controls(daq, mark) == RECOMMIT
        assert output.space_available() == BUFFER


async def test_hr4_an_arm_with_nothing_written_leaves_the_board_alone(output, daq):
    """HR4. What the analog outputs do while their task is unreserved has not
    been measured, so the board is unreserved only when it must be. The first
    acquisition of a launch drives it as before this fix, and so does an arm
    after one stopped before anything was written."""
    assert controls(daq, 0) == [("commit", AO_TASK), ("commit", DO_TASK)]  # configure's own

    mark = len(daq.log)
    await output.stop()
    await output.arm()
    await output.arm()

    assert controls(daq, mark) == []


async def test_hr5_samples_written_but_never_played_are_dropped_by_the_next_arm(output, daq):
    """HR5. An acquisition stopped before ``go`` leaves its samples in the
    driver's buffer. Unless the next arm drops them, they would play first in
    the next run, ahead of its WARMUP."""
    await output.write(*block(64))
    await output.stop()

    mark = len(daq.log)
    await output.arm()

    assert controls(daq, mark) == RECOMMIT


@pytest.mark.parametrize(
    ("task", "mode"),
    [(AO_TASK, TaskMode.TASK_UNRESERVE), (DO_TASK, TaskMode.TASK_COMMIT)],
    ids=["ao-unreserve", "do-commit"],
)
async def test_hr6_a_refused_rearm_is_raised_and_tried_again(output, daq, task, mode):
    """HR6. The driver's own error reaches the caller, so the acquisition is
    refused rather than run on a board in an unknown state; and the next arm
    starts the whole sequence again, since nothing says how far it got."""
    await run_and_stop(output)
    daq.task(task).refuse = mode

    with pytest.raises(DaqError):
        await output.arm()

    daq.task(task).refuse = None
    mark = len(daq.log)
    await output.arm()

    assert controls(daq, mark) == RECOMMIT
    assert output.space_available() == BUFFER
