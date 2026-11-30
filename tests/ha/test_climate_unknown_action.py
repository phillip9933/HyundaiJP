"""Missing climate telemetry remains unknown instead of reporting off."""

from homeassistant.components.climate import HVACAction, HVACMode
import pytest

from custom_components.hyundai_jp._api import Vehicle
from custom_components.hyundai_jp._api.telemetry import JapanTelemetry
from custom_components.hyundai_jp.climate import HyundaiBluelinkCarClimateControlSwitch
from tests.ha.helpers import make_coordinator


@pytest.mark.parametrize(
    "running,mode,action",
    [
        (None, None, None),
        (False, HVACMode.OFF, HVACAction.OFF),
        (True, HVACMode.AUTO, None),
    ],
)
def test_climate_action_requires_explicit_off_telemetry(running, mode, action):
    vehicle = Vehicle(id="synthetic", air_control_is_on=running)
    entity = HyundaiBluelinkCarClimateControlSwitch(make_coordinator(vehicle), vehicle)
    assert entity.hvac_mode is mode
    assert entity.hvac_action is action


@pytest.mark.parametrize(
    "speed,running",
    [
        (0, False),
        (0.0, False),
        (1, True),
        (4, True),
        (0.5, True),
        ("0", False),
        ("4", True),
        (False, False),
        (True, True),
        (None, None),
        (-1, None),
        (-0.5, None),
        (float("inf"), None),
        (float("-inf"), None),
        (float("nan"), None),
        ("bad", None),
        ({}, None),
        ([], None),
    ],
)
def test_ccs2_blower_telemetry_reaches_climate_as_boolean_or_unknown(speed, running):
    vehicle = Vehicle(id="synthetic", air_control_is_on=True)
    blower = {"SpeedLevel": speed} if speed is not None else {}
    state = {
        "Drivetrain": {"FuelSystem": {"DTE": {"Total": 200, "Unit": 1}}},
        "Cabin": {"HVAC": {"Row1": {"Driver": {"Blower": blower}}}},
    }
    JapanTelemetry()._update_vehicle_properties_ccs2(vehicle, state)
    entity = HyundaiBluelinkCarClimateControlSwitch(make_coordinator(vehicle), vehicle)

    assert vehicle.air_control_is_on is running
    assert entity.hvac_mode is (
        None if running is None else HVACMode.AUTO if running else HVACMode.OFF
    )
    assert entity.hvac_action is (HVACAction.OFF if running is False else None)
