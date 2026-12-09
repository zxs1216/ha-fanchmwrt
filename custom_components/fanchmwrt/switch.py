"""Switch platform for OpenWrt integration."""

from __future__ import annotations

from .helpers.compact import (
    filter_router_only,
    filter_v4_entities,
    router_identifier_set,
)

import logging
import re

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api.base import OpenWrtClient, ServiceInfo
from .const import (
    CONF_ENABLE_FIREWALL,
    CONF_ENABLE_LED,
    CONF_ENABLE_SERVICES,
    CONF_ENABLE_SQM,
    CONF_ENABLE_VPN,
    CONF_SKIP_RANDOM_MAC,
    CONF_TRACK_DEVICES,
    CONF_TRACK_WIRED,
    DATA_CLIENT,
    DATA_COORDINATOR,
    DATA_OPENCLASH,
    DEFAULT_SKIP_RANDOM_MAC,
    DEFAULT_TRACK_DEVICES,
    DEFAULT_TRACK_WIRED,
    DOMAIN,
)
from .coordinator import OpenWrtDataCoordinator
from .helpers import (
    _get_router_device_id,
    _lookup_device,
    format_ap_device_id,
    format_ap_name,
    format_radio_device_id,
    format_radio_name,
    normalize_band,
)
from .switches import (
    SERVICE_ICONS,
    OpenWrtAccessControlSwitch,
    OpenWrtAdBlockSwitch,
    OpenWrtBanIpSwitch,
    OpenWrtFirewallRuleSwitch,
    OpenWrtFirewallSwitch,
    OpenWrtLedSwitch,
    OpenWrtRadioSwitch,
    OpenWrtServiceSwitch,
    OpenWrtSimpleAdBlockSwitch,
    OpenWrtSqmSwitch,
    OpenWrtWireGuardSwitch,
    OpenWrtWirelessSwitch,
    OpenWrtWpsSwitch,
    _add_access_control_switches,
    _add_firewall_switches,
    _add_led_switches,
    _add_package_switches,
    _add_service_switches,
    _add_sqm_switches,
    _add_vpn_switches,
    _add_wireless_switches,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switches."""
    coordinator: OpenWrtDataCoordinator = hass.data[DOMAIN][entry.entry_id][
        DATA_COORDINATOR
    ]
    client: OpenWrtClient = hass.data[DOMAIN][entry.entry_id][DATA_CLIENT]

    # OpenClash 启停开关（如果存在 OpenClash 条目）
    if DATA_OPENCLASH in hass.data[DOMAIN][entry.entry_id]:
        from .openclash import OpenClashCoordinator
        oc_coordinator: OpenClashCoordinator = hass.data[DOMAIN][entry.entry_id][DATA_OPENCLASH]
        async_add_entities([OpenClashSwitch(oc_coordinator, entry)])

    tracked_keys: set[str] = set()

    def _async_add_new_entities() -> None:
        """Add new entities."""
        if not coordinator.data:
            return

        perms = coordinator.data.permissions
        pkgs = coordinator.data.packages
        entities: list[SwitchEntity] = []

        # 旁路由精简：仅保留服务开关
        # （无线 / 防火墙 / 访问控制 / SQM / VPN / LED / AdBlock 类开关已移除）
        if perms.write_services and entry.options.get(CONF_ENABLE_SERVICES, True):
            _add_service_switches(coordinator, entry, client, entities, tracked_keys)

        if entities:
            async_add_entities(
                filter_v4_entities(
                    filter_router_only(entities, router_identifier_set(entry, coordinator))
                )
            )

    # Register listener and run initial discovery
    entry.async_on_unload(coordinator.async_add_listener(_async_add_new_entities))
    _async_add_new_entities()

    @callback
    def _async_cleanup_entities() -> None:
        """Clean up stale entities from the entity registry."""
        ent_reg = er.async_get(hass)
        entries = er.async_entries_for_config_entry(ent_reg, entry.entry_id)

        track_devices = entry.options.get(
            CONF_TRACK_DEVICES,
            entry.data.get(CONF_TRACK_DEVICES, DEFAULT_TRACK_DEVICES),
        )
        track_wired = entry.options.get(
            CONF_TRACK_WIRED,
            entry.data.get(CONF_TRACK_WIRED, DEFAULT_TRACK_WIRED),
        )

        for ent in entries:
            if ent.domain != "switch":
                continue

            unique_id = ent.unique_id
            # Cleanup access control switches if device tracking is disabled
            if "_access_" in unique_id:
                if not track_devices:
                    ent_reg.async_remove(ent.entity_id)
                    continue

                mac = unique_id.split("_access_")[-1].replace("_", ":").lower()
                # Remove wired access switches if wired tracking is disabled
                if not track_wired and mac in coordinator._device_history:
                    if not coordinator._device_history[mac].get("is_wireless"):
                        ent_reg.async_remove(ent.entity_id)
                        continue

            # Cleanup orphaned wireless switches (e.g. ghost radios) only if wireless interfaces are known
            if (
                "_wireless_" in unique_id
                and coordinator.data
                and coordinator.data.wireless_interfaces
            ):
                iface_name = unique_id.split("_wireless_")[-1]
                if not re.match(
                    r"^(?:wifinet\d+|@?wifi-iface\[\d+\])$", iface_name, re.IGNORECASE
                ) and not any(
                    w.name == iface_name
                    or w.section == iface_name
                    or (w.ifname and w.ifname == iface_name)
                    or (w.ssid and w.ssid == iface_name)
                    for w in coordinator.data.wireless_interfaces
                ):
                    ent_reg.async_remove(ent.entity_id)
                    continue

            if (
                "_radio_" in unique_id
                and coordinator.data
                and coordinator.data.wireless_interfaces
            ):
                radio = unique_id.split("_radio_")[-1]
                if not any(
                    wifi.radio == radio for wifi in coordinator.data.wireless_interfaces
                ):
                    ent_reg.async_remove(ent.entity_id)
                    continue

    hass.add_job(_async_cleanup_entities)


class OpenClashSwitch(SwitchEntity):
    """OpenClash 启停开关。"""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:power"
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_oc_power"
        self._attr_name = "OpenClash 运行"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.data.get(CONF_HOST, 'router')}_openclash")},
        )

    @property
    def is_on(self) -> bool:
        """根据 mihomo API 是否可达判断运行状态。"""
        data = self.coordinator.data
        return bool(data and data.proxies)

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    async def async_turn_on(self, **kwargs) -> None:
        """启动 OpenClash。"""
        ssh = self.coordinator._ssh
        import paramiko  # noqa: PLC0415

        def _start():
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(ssh["host"], username=ssh["username"], password=ssh["password"], timeout=10)
            _, stdout, _ = client.exec_command("/etc/init.d/openclash start", timeout=10)
            exit_code = stdout.channel.recv_exit_status()
            client.close()
            return exit_code == 0

        success = await self.coordinator.hass.async_add_executor_job(_start)
        if success:
            await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs) -> None:
        """停止 OpenClash。"""
        ssh = self.coordinator._ssh
        import paramiko  # noqa: PLC0415

        def _stop():
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(ssh["host"], username=ssh["username"], password=ssh["password"], timeout=10)
            _, stdout, _ = client.exec_command("/etc/init.d/openclash stop", timeout=10)
            exit_code = stdout.channel.recv_exit_status()
            client.close()
            return exit_code == 0

        success = await self.coordinator.hass.async_add_executor_job(_stop)
        if success:
            await self.coordinator.async_request_refresh()


__all__ = [
    "CONF_ENABLE_FIREWALL",
    "CONF_ENABLE_LED",
    "CONF_ENABLE_SERVICES",
    "CONF_ENABLE_SQM",
    "CONF_ENABLE_VPN",
    "CONF_HOST",
    "CONF_SKIP_RANDOM_MAC",
    "CONF_TRACK_DEVICES",
    "CONF_TRACK_WIRED",
    "CoordinatorEntity",
    "DATA_CLIENT",
    "DATA_COORDINATOR",
    "DEFAULT_SKIP_RANDOM_MAC",
    "DEFAULT_TRACK_DEVICES",
    "DEFAULT_TRACK_WIRED",
    "DOMAIN",
    "DeviceInfo",
    "EntityCategory",
    "HomeAssistant",
    "HomeAssistantError",
    "OpenWrtAccessControlSwitch",
    "OpenWrtAdBlockSwitch",
    "OpenWrtBanIpSwitch",
    "OpenWrtClient",
    "OpenWrtDataCoordinator",
    "OpenWrtFirewallRuleSwitch",
    "OpenWrtFirewallSwitch",
    "OpenWrtLedSwitch",
    "OpenWrtRadioSwitch",
    "OpenWrtServiceSwitch",
    "OpenWrtSimpleAdBlockSwitch",
    "OpenWrtSqmSwitch",
    "OpenWrtWireGuardSwitch",
    "OpenWrtWirelessSwitch",
    "OpenWrtWpsSwitch",
    "SERVICE_ICONS",
    "ServiceInfo",
    "SwitchDeviceClass",
    "SwitchEntity",
    "_add_access_control_switches",
    "_add_firewall_switches",
    "_add_led_switches",
    "_add_package_switches",
    "_add_service_switches",
    "_add_sqm_switches",
    "_add_vpn_switches",
    "_add_wireless_switches",
    "_get_router_device_id",
    "_lookup_device",
    "async_setup_entry",
    "er",
    "format_ap_device_id",
    "format_ap_name",
    "format_radio_device_id",
    "format_radio_name",
    "normalize_band",
]
