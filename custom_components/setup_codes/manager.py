"""Merge HA device snapshots into the setup-codes store."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED
from homeassistant.helpers.area_registry import EVENT_AREA_REGISTRY_UPDATED

from .const import EVENT_UPDATED, REFRESH_COOLDOWN
from .matter_code import normalize_setup_code
from .protocols import scan_all
from .store import SetupCodesStore

import logging

_LOGGER = logging.getLogger(__name__)


def _clean_text(value: str | None) -> str | None:
    return (value or "").strip() or None


def _has_setup_code(record: dict[str, Any]) -> bool:
    return bool((record.get("setup_code") or "").strip())


def disabled_key(record: dict[str, Any]) -> str:
    """Stable identity key for hiding/disabling a device across restarts."""
    protocol = record.get("protocol") or ""
    if ha_id := record.get("ha_device_id"):
        return f"{protocol}:ha:{ha_id}"
    if native_id := record.get("native_id"):
        return f"{protocol}:native:{native_id}"
    if serial := record.get("serial_number"):
        return f"{protocol}:serial:{serial}"
    return f"id:{record.get('id', '')}"


_UNSET = object()


def _utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _records_match(record: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    """True if snapshot is the same pairing-code slot as record.

    Identity is (protocol, HA device id | native_id | serial). Protocol is
    required so a HomeKit accessory that later joins Matter keeps both setup
    codes even when serial overlaps.
    """
    protocol = snapshot.get("protocol")
    if not protocol or record.get("protocol") != protocol:
        return False
    ha_id = snapshot.get("ha_device_id")
    if ha_id and record.get("ha_device_id") == ha_id:
        return True
    native_id = snapshot.get("native_id")
    if native_id and record.get("native_id") == native_id:
        return True
    serial = snapshot.get("serial_number")
    if serial and record.get("serial_number") == serial:
        return True
    return False


def _cache_key(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("ha_device_id"),
        record.get("native_id"),
        record.get("name"),
        record.get("manufacturer"),
        record.get("model"),
        record.get("serial_number"),
        record.get("area_id"),
    )


def _apply_snapshot(record: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    """Update cached HA fields. Fills an empty setup_code from a discovered DSK."""
    before = _cache_key(record)
    record["ha_device_id"] = snapshot.get("ha_device_id")
    record["native_id"] = snapshot.get("native_id")
    record["name"] = snapshot.get("name") or record.get("name") or "Device"
    record["manufacturer"] = snapshot.get("manufacturer")
    record["model"] = snapshot.get("model")
    record["serial_number"] = snapshot.get("serial_number")
    record["area_id"] = snapshot.get("area_id")
    record.pop("area_name", None)
    record.pop("identifiers", None)
    changed = _cache_key(record) != before
    discovered = snapshot.get("discovered_setup_code")
    if discovered and not record.get("setup_code"):
        record["setup_code"] = discovered
        changed = True
    if not changed:
        return False
    record["updated_at"] = _utcnow()
    return True


def _new_record(snapshot: dict[str, Any]) -> dict[str, Any]:
    now = _utcnow()
    protocol = snapshot["protocol"]
    return {
        "id": uuid4().hex,
        "protocol": protocol,
        "ha_device_id": snapshot.get("ha_device_id"),
        "native_id": snapshot.get("native_id"),
        "name": snapshot.get("name") or "Device",
        "manufacturer": snapshot.get("manufacturer"),
        "model": snapshot.get("model"),
        "serial_number": snapshot.get("serial_number"),
        "area_id": snapshot.get("area_id"),
        "setup_code": snapshot.get("discovered_setup_code"),
        "notes": None,
        "created_at": now,
        "updated_at": now,
    }


class SetupCodesManager:
    """Owns the store, HA device sync, and record mutations."""

    def __init__(self, hass: HomeAssistant, store: SetupCodesStore) -> None:
        self.hass = hass
        self.store = store
        self._transient_records: dict[str, dict[str, Any]] = {}
        self._unsubs: list[Any] = []
        self._debouncer: Debouncer[None] | None = None
        self._area_registry_dirty = False

    def is_disabled(self, record: dict[str, Any]) -> bool:
        return self.store.is_disabled(disabled_key(record))

    def list_records(self) -> list[dict[str, Any]]:
        records = [*self.store.devices, *self._transient_records.values()]
        records.sort(key=lambda item: (item.get("name") or "").lower())
        return records

    def _get_record(self, record_id: str) -> dict[str, Any] | None:
        return self.store.get(record_id) or self._transient_records.get(record_id)

    async def async_setup(self) -> None:
        await self.store.async_load()
        if self.store.prune_without_setup_code():
            await self.store.async_save()
        await self.async_sync()
        self._debouncer = Debouncer(
            self.hass,
            _LOGGER,
            cooldown=REFRESH_COOLDOWN,
            immediate=False,
            function=self.async_sync,
        )
        self._unsubs.append(
            self.hass.bus.async_listen(
                EVENT_DEVICE_REGISTRY_UPDATED, self._async_on_registry
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen(
                EVENT_AREA_REGISTRY_UPDATED, self._async_on_registry
            )
        )

    @callback
    def async_unload(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._debouncer is not None:
            self._debouncer.async_shutdown()
            self._debouncer = None

    @callback
    def _async_on_registry(self, event: Any) -> None:
        if getattr(event, "event_type", None) == EVENT_AREA_REGISTRY_UPDATED:
            self._area_registry_dirty = True
        if self._debouncer is not None:
            self._debouncer.async_schedule_call()

    @callback
    def _async_notify_updated(self) -> None:
        self.hass.bus.async_fire(EVENT_UPDATED)

    async def async_sync(self) -> list[dict[str, Any]]:
        """Refresh cached HA fields. Only devices with setup codes are stored."""
        snapshots = scan_all(self.hass)
        matched_store_ids: set[str] = set()
        matched_transient_ids: set[str] = set()
        next_transient: dict[str, dict[str, Any]] = {}
        store_changed = False
        transient_changed = False
        area_dirty = self._area_registry_dirty
        self._area_registry_dirty = False

        for snapshot in snapshots:
            existing_stored = next(
                (
                    record
                    for record in self.store.devices
                    if record.get("id") not in matched_store_ids
                    and _records_match(record, snapshot)
                ),
                None,
            )
            if existing_stored is not None:
                if _apply_snapshot(existing_stored, snapshot):
                    store_changed = True
                matched_store_ids.add(existing_stored["id"])
                continue

            existing_transient = next(
                (
                    record
                    for record in self._transient_records.values()
                    if record.get("id") not in matched_transient_ids
                    and _records_match(record, snapshot)
                ),
                None,
            )
            if existing_transient is not None:
                if _apply_snapshot(existing_transient, snapshot):
                    transient_changed = True
                next_transient[existing_transient["id"]] = existing_transient
                matched_transient_ids.add(existing_transient["id"])
                continue

            record = _new_record(snapshot)
            next_transient[record["id"]] = record
            transient_changed = True

        if set(next_transient) != set(self._transient_records):
            transient_changed = True
        self._transient_records = next_transient

        if store_changed:
            self.store.devices.sort(key=lambda item: (item.get("name") or "").lower())
            await self.store.async_save()
        if store_changed or transient_changed or area_dirty:
            self._async_notify_updated()
        return self.list_records()

    async def async_update_record(
        self,
        record_id: str,
        *,
        setup_code: str | None | object = _UNSET,
        notes: str | None | object = _UNSET,
    ) -> dict[str, Any]:
        record = self._get_record(record_id)
        if record is None:
            raise KeyError(record_id)
        if setup_code is not _UNSET:
            record["setup_code"] = normalize_setup_code(
                record.get("protocol") or "",
                setup_code,  # type: ignore[arg-type]
            )
        if notes is not _UNSET:
            record["notes"] = _clean_text(notes)  # type: ignore[arg-type]
        record["updated_at"] = _utcnow()

        if _has_setup_code(record):
            self._transient_records.pop(record_id, None)
            self.store.upsert(record)
            self.store.devices.sort(key=lambda item: (item.get("name") or "").lower())
            await self.store.async_save()
        else:
            was_stored = self.store.delete(record_id)
            if record.get("ha_device_id") or record_id in self._transient_records:
                self._transient_records[record_id] = record
            if was_stored:
                await self.store.async_save()

        self._async_notify_updated()
        return record

    async def async_set_disabled(
        self, record_id: str, disabled: bool
    ) -> dict[str, Any]:
        record = self._get_record(record_id)
        if record is None:
            raise KeyError(record_id)
        if self.store.set_disabled(disabled_key(record), disabled):
            await self.store.async_save()
            self._async_notify_updated()
        return record

    async def async_delete(self, record_id: str) -> None:
        deleted_store = self.store.delete(record_id)
        deleted_transient = self._transient_records.pop(record_id, None) is not None
        if not deleted_store and not deleted_transient:
            raise KeyError(record_id)
        if deleted_store:
            await self.store.async_save()
        self._async_notify_updated()
