"""The Sunspot collar for ZHA: the settings and the outbox of cluster 0xFC5D.

The light and Identify are standard clusters and need nothing here. The chip
temperature is one too, but ZHA shows a hundredth of it.
"""

from typing import Final

import zigpy.types as t
from zhaquirks.builder import (
    EntityType,
    QuirkBuilder,
    ReportingConfig,
    SensorDeviceClass,
    SensorStateClass,
    UnitOfTemperature,
)
from zhaquirks.clusters import CustomCluster
from zhaquirks.const import ZHA_SEND_EVENT
from zigpy.zcl import AttributeReportedEvent
from zigpy.zcl.clusters.general import DeviceTemperature
from zigpy.zcl.foundation import BaseAttributeDefs, BaseCommandDefs, ZCLAttributeDef, ZCLCommandDef

ENDPOINT: Final = 2


def _attribute(id: int, type: type, access: str) -> ZCLAttributeDef:
    # No manufacturer code: the collar does not echo one, and zigpy adds one to
    # every cluster from 0xFC00 up unless told not to.
    return ZCLAttributeDef(id=id, type=type, access=access, manufacturer_code=None)


class SunspotCluster(CustomCluster):
    """The collar's settings, its network and its messages to our server."""

    cluster_id: Final = 0xFC5D
    name: Final = "Sunspot"
    ep_attribute: Final = "sunspot"

    class AttributeDefs(BaseAttributeDefs):
        """The table in the contract."""

        beacon_secs: Final = _attribute(0x0000, t.uint16_t, "rwp")
        lost_after_secs: Final = _attribute(0x0001, t.uint32_t, "rwp")
        report_secs: Final = _attribute(0x0002, t.uint16_t, "rwp")
        report_metres: Final = _attribute(0x0003, t.uint16_t, "rwp")
        zigbee_report_secs: Final = _attribute(0x0004, t.uint16_t, "rwp")
        zigbee_network_secs: Final = _attribute(0x0005, t.uint32_t, "rwp")
        lost_lte: Final = _attribute(0x0006, t.Bool, "rwp")
        lost_satellite: Final = _attribute(0x0007, t.Bool, "rwp")
        satellite_per_day: Final = _attribute(0x0008, t.uint8_t, "rwp")
        settings_revision: Final = _attribute(0x0010, t.uint32_t, "rp")
        channel: Final = _attribute(0x0011, t.uint8_t, "rp")
        link_quality: Final = _attribute(0x0012, t.uint8_t, "rp")
        pan_id: Final = _attribute(0x0013, t.uint16_t, "rp")
        outbox: Final = _attribute(0x0100, t.LVBytes, "rp")
        trace: Final = _attribute(0x0101, t.LVBytes, "rp")

    class ServerCommandDefs(BaseCommandDefs):
        """The way back for our server's reply."""

        deliver: Final = ZCLCommandDef(
            id=0x00,
            schema={"offset": t.uint16_t, "total": t.uint16_t, "piece": t.LVBytes},
            manufacturer_code=None,
        )

    def __init__(self, *args, **kwargs):
        """Pass on what the collar puts in its outbox."""
        super().__init__(*args, **kwargs)
        self.on_event(AttributeReportedEvent.event_type, self._reported)

    def _reported(self, event: AttributeReportedEvent) -> None:
        # Hex, because Home Assistant stores events as JSON.
        if event.attribute_id == self.AttributeDefs.outbox.id and event.value:
            self.listener_event(ZHA_SEND_EVENT, "outbox", {"message": bytes(event.value).hex()})
        elif event.attribute_id == self.AttributeDefs.trace.id and event.value:
            self.listener_event(ZHA_SEND_EVENT, "trace", {"piece": bytes(event.value).hex()})


def _names(attribute: str, name: str) -> dict:
    return {
        "attribute_name": attribute,
        "cluster_id": SunspotCluster.cluster_id,
        "endpoint_id": ENDPOINT,
        "translation_key": attribute,
        "fallback_name": name,
    }


def _number(
    quirk: QuirkBuilder, attribute: str, name: str, low: int, high: int, unit: str | None = "s"
) -> QuirkBuilder:
    return quirk.number(**_names(attribute, name), min_value=low, max_value=high, step=1, unit=unit, mode="box")


def _sensor(quirk: QuirkBuilder, attribute: str, name: str, **kwargs) -> QuirkBuilder:
    return quirk.sensor(**_names(attribute, name), entity_type=EntityType.DIAGNOSTIC, **kwargs)


collar = QuirkBuilder("2143 Labs", "sunspot-collar").replaces(SunspotCluster, endpoint_id=ENDPOINT)
_number(collar, "beacon_secs", "Handheld beacon every", 30, 900)
_number(collar, "lost_after_secs", "Lost after", 300, 86400)
_number(collar, "report_secs", "Report position every", 30, 3600)
_number(collar, "report_metres", "Report position after", 1, 1000, "m")
_number(collar, "zigbee_report_secs", "Report over Zigbee every", 10, 3600)
_number(collar, "zigbee_network_secs", "Report the network every", 60, 86400)
_number(collar, "satellite_per_day", "Satellite messages a day", 5, 200, None)
collar.switch(**_names("lost_lte", "LTE when lost"))
collar.switch(**_names("lost_satellite", "Satellite when lost"))
_sensor(collar, "settings_revision", "Settings revision")
_sensor(collar, "channel", "Zigbee channel")
_sensor(collar, "link_quality", "Zigbee link quality")
_sensor(collar, "pan_id", "Zigbee network", attribute_converter=lambda value: f"0x{value:04x}")

collar.prevent_default_entity_creation(
    endpoint_id=1,
    cluster_id=DeviceTemperature.cluster_id,
    function=lambda entity: entity.translation_key != "chip_temperature",
)
collar.sensor(
    "current_temperature",
    DeviceTemperature.cluster_id,
    entity_type=EntityType.DIAGNOSTIC,
    device_class=SensorDeviceClass.TEMPERATURE,
    state_class=SensorStateClass.MEASUREMENT,
    unit=UnitOfTemperature.CELSIUS,
    suggested_display_precision=0,
    reporting_config=ReportingConfig(min_interval=30, max_interval=900, reportable_change=1),
    translation_key="chip_temperature",
    fallback_name="Chip temperature",
)
collar.add_to_registry()

base = QuirkBuilder("2143 Labs", "sunspot-base").replaces(SunspotCluster, endpoint_id=ENDPOINT)
# Only the network readings: the base has no collar settings, and its messages
# arrive through the same outbox event. ZHA's own switch comes from endpoint 1.
_sensor(base, "channel", "Zigbee channel")
_sensor(base, "link_quality", "Zigbee link quality")
_sensor(base, "pan_id", "Zigbee network", attribute_converter=lambda value: f"0x{value:04x}")
base.add_to_registry()
