"""SD9: the simulated Flash in a rig config.

``kind = "simulated_dcam"`` is the real DCAM device over the simulated
library, triggered by the simulated source's pulses. Like
``simulated_camera``, the wire that carries them lives in the engine's own
process, so the rig checks at load what would otherwise be a camera no
pulse can reach.
"""

import pytest

from stacscope.adapters.dcam import DcamCamera, SimulatedDcamCamera
from stacscope.app import ConfigError, parse_config

RIG = """
[source]
kind = "simulated"
rate = 1000.0
buffer_samples = 100
ready_timeout = 2.0
ao = { etl = "Dev1/ao0" }
do = { HamamatsuCamTrigger = "Dev1/port0/line0" }

[devices.flash]
kind = "simulated_dcam"
trigger = "HamamatsuCamTrigger"
ready_timeout = 10.0
buffer_name = "sim_flash"
n_slots = 300
capacity_bytes = 235929600
max_slots = 300
settings = [["SENSOR MODE", "PROGRESSIVE"]]
"""


def _with(text: str, old: str, new: str) -> str:
    assert old in text
    return text.replace(old, new)


def test_sd9_simulated_dcam_is_the_dcam_device_over_the_simulated_library():
    (flash,) = parse_config(RIG).devices

    assert flash.cls is SimulatedDcamCamera
    assert issubclass(flash.cls, DcamCamera)
    assert flash.simulated_trigger and flash.trigger == "HamamatsuCamTrigger"
    assert flash.options["settings"] == (("SENSOR MODE", "PROGRESSIVE"),)


REFUSED = {
    "in a process of its own": (_with(RIG, 'kind = "simulated_dcam"', 'kind = "simulated_dcam"\nplacement = "process"'), "process"),
    "with no trigger line": (_with(RIG, 'trigger = "HamamatsuCamTrigger"\n', ""), "trigger"),
    "with nothing simulated to trigger it": (
        _with(
            RIG,
            'kind = "simulated"\nrate = 1000.0\nbuffer_samples = 100\nready_timeout = 2.0\n'
            'ao = { etl = "Dev1/ao0" }\ndo = { HamamatsuCamTrigger = "Dev1/port0/line0" }',
            'kind = "nidaqmx"\nao_task = "SPIM_Analog_Task"\ndo_task = "SPIM_Digital_Task"\nready_timeout = 2.0',
        ),
        "simulated source",
    ),
    "given the bus": (_with(RIG, 'buffer_name = "sim_flash"', 'buffer_name = "sim_flash"\nbus = "wire"'), "bus"),
    "given a library": (_with(RIG, 'buffer_name = "sim_flash"', 'buffer_name = "sim_flash"\nlibrary = "dcamapi.dll"'), "library"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_sd9_a_simulated_flash_that_could_not_work_is_refused_at_load(case):
    text, named = REFUSED[case]
    with pytest.raises(ConfigError) as refused:
        parse_config(text)
    assert named in str(refused.value)
