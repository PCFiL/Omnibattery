"""Run pure/runtime recovery tests with HA lifecycle boundaries explicitly stubbed.

Real phase planner, meter validation, runtime, recovery policy and storage
manager code execute. HA Store, callback and clock imports are placeholders;
the tests replace persistence and hardware writes. This is NOT a full HA test.
"""
import importlib.util
import sys
import types
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for name, path in (
    ("custom_components", ROOT / "custom_components"),
    ("custom_components.omnibattery", ROOT / "custom_components/omnibattery"),
):
    mod = types.ModuleType(name)
    mod.__path__ = [str(path)]
    sys.modules[name] = mod

for name in ("homeassistant", "homeassistant.core", "homeassistant.helpers",
             "homeassistant.helpers.storage", "homeassistant.util", "homeassistant.util.dt"):
    mod = types.ModuleType(name)
    mod.__path__ = []
    sys.modules[name] = mod
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, mod)
sys.modules["homeassistant.core"].callback = lambda fn: fn
sys.modules["homeassistant.helpers.storage"].Store = object
sys.modules["homeassistant.util.dt"].now = lambda: datetime.now(timezone.utc)
sys.modules["homeassistant.util.dt"].utcnow = lambda: datetime.now(timezone.utc)

# Use the actual grace period, power thresholds and domain without importing
# the HA-dependent register definitions in the full constants package.
spec = importlib.util.spec_from_file_location(
    "custom_components.omnibattery.const",
    ROOT / "custom_components/omnibattery/const/integration_const.py",
)
const = importlib.util.module_from_spec(spec)
sys.modules[const.__name__] = const
spec.loader.exec_module(const)

# Load only the dependency-free driver contract. Importing the complete
# package would initialise all the HA and Modbus hardware drivers.
drivers = types.ModuleType("custom_components.omnibattery.drivers")
drivers.__path__ = [str(ROOT / "custom_components/omnibattery/drivers")]
sys.modules[drivers.__name__] = drivers
from custom_components.omnibattery.drivers.base import DELIVERED_AC_POWER_KEY
drivers.DELIVERED_AC_POWER_KEY = DELIVERED_AC_POWER_KEY

import pytest
raise SystemExit(pytest.main([
    "--noconftest", "-o", "addopts=", "-q",
    str(ROOT / "tests/test_phase_soc_recovery.py"),
    str(ROOT / "tests/test_phase_soc_recovery_runtime.py"),
    str(ROOT / "tests/test_phase_soc_recovery_preview.py"),
    str(ROOT / "tests/test_phase_soc_recovery_adapter.py"),
    *sys.argv[1:],
]))
