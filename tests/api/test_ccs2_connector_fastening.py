"""ConnectorFastening.State is exposed as an enum, not a plug flag.

The CCS2 field follows the connector lock, not the cable
(plugged-but-idle reads 0; issues #1395, #1396), so the plug sensor
stays unknown on this path and only unknown or unexpected raw values
must not raise.
"""

import pytest

from custom_components.hyundai_jp._api.const import CONNECTOR_FASTENING_STATE
from custom_components.hyundai_jp._api.Vehicle import Vehicle
from tests.api.fixture_helpers import load_fixture

STATE_FIXTURE = "ccs2_ev9_2024_ccs2.json"


@pytest.fixture
def state():
    return load_fixture(STATE_FIXTURE)


@pytest.fixture
def vehicle() -> Vehicle:
    return Vehicle(id="test-id")


def test_reported_state_populates_enum_plug_unknown(telemetry_parser, state, vehicle):
    # EV9 fixture: fastening 0; then 1 (charged/locked). The plug sensor
    # stays None in both readings.
    telemetry_parser._update_vehicle_properties_ccs2(vehicle, state)
    assert (
        vehicle.ev_connector_fastening_state is CONNECTOR_FASTENING_STATE.DISCONNECTED
    )
    assert vehicle.ev_battery_is_plugged_in is None

    state["Green"]["ChargingInformation"].update({"ConnectorFastening": {"State": 1}})
    telemetry_parser._update_vehicle_properties_ccs2(vehicle, state)
    assert vehicle.ev_connector_fastening_state is CONNECTOR_FASTENING_STATE.CONNECTED
    assert vehicle.ev_battery_is_plugged_in is None


@pytest.mark.parametrize("raw", [5, 0.5, "invalid", [], {}, float("inf")])
def test_bad_fastening_does_not_hide_charge_door(telemetry_parser, state, vehicle, raw):
    state["Green"]["ChargingInformation"]["ConnectorFastening"] = {"State": raw}
    state["Green"]["ChargingDoor"] = {"State": 1}
    vehicle.ev_connector_fastening_state = CONNECTOR_FASTENING_STATE.CONNECTED

    telemetry_parser._update_vehicle_properties_ccs2(vehicle, state)

    assert vehicle.ev_connector_fastening_state is None
    assert vehicle.ev_battery_is_plugged_in is None
    assert vehicle.ev_charge_port_door_is_open is True


@pytest.mark.parametrize("raw", ["1", True])
def test_text_and_boolean_fastening_state(telemetry_parser, state, vehicle, raw):
    state["Green"]["ChargingInformation"]["ConnectorFastening"] = {"State": raw}

    telemetry_parser._update_vehicle_properties_ccs2(vehicle, state)

    assert vehicle.ev_connector_fastening_state is CONNECTOR_FASTENING_STATE.CONNECTED
    assert vehicle.ev_battery_is_plugged_in is None


def test_unreported_block_leaves_unknown(telemetry_parser, state, vehicle):
    state["Green"]["ChargingInformation"].pop("ConnectorFastening")
    telemetry_parser._update_vehicle_properties_ccs2(vehicle, state)
    assert vehicle.ev_connector_fastening_state is None
    assert vehicle.ev_battery_is_plugged_in is None
