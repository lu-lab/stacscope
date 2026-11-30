"""LG11, at the Coordinator -- a device's Fault, published to the clients.

The Coordinator chooses who hears what it publishes: a device subscribed for
the timing phases hears no Fault. The log counts who did hear it.
"""

import logging

from timing_support import Rig

from stacscope.adapters.simulated import Fail, FaultyDevice
from stacscope.core.actors import Fault
from stacscope.core.devices import SoftwareTimed, TimedDevice
from stacscope.core.protocol import AcquisitionStarted


class Timed(SoftwareTimed, TimedDevice):
    """Subscribes to the Coordinator, for the phases only."""


async def test_lg11_the_coordinator_logs_a_devices_fault_with_the_clients_that_heard_it(caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(camera=FaultyDevice(Fail.REPORT, on="StartDevice"), timed=Timed())
    await rig.clock.advance(0)

    assert isinstance(await rig.start(), AcquisitionStarted)
    await rig.clock.advance(1)

    [fault] = rig.listener.faults()
    assert fault == Fault(rig.coordinator.participants["camera"], "the driver reported a warning", False)
    published = [r.getMessage() for r in caplog.records if r.getMessage().startswith("coordinator published")]
    assert published == [
        "coordinator published a fault from coordinator/camera: the driver reported a warning (heard by 1)"
    ]
