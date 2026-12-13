"""Streamdeck layout + focus mode."""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from viam.proto.common import ResourceName
from viam.resource.base import ResourceBase
from viam.services.generic import Generic as GenericService

from .dispatcher import HomeActionDispatcher

LOGGER = logging.getLogger(__name__)

DEFAULT_DECK_KEY_COUNT = 15
DEFAULT_DECK_REFRESH_SEC = 30
DEFAULT_FOCUS_TIMEOUT_SEC = 60.0
MUSIC_FOCUS_TIMEOUT_SEC = 60.0  # TECH DEBT — see dispatcher.py top-of-file banner.
PLAYLISTS_FOCUS_TIMEOUT_SEC = 60.0  # TECH DEBT — see dispatcher.py top-of-file banner.
FEED_CONFIRM_TIMEOUT_SEC = 15.0
LIGHT_CONTROLS_TIMEOUT_SEC = 15.0
WATER_CONTROLS_TIMEOUT_SEC = 15.0


def validate_deck_key_count(attrs: dict) -> None:
    v = attrs.get("deck_key_count")
    if v is None:
        return
    if isinstance(v, bool) or not isinstance(v, int | float) or v <= 0:
        raise ValueError("`deck_key_count` must be a positive integer")


class DeckRenderer:
    def __init__(
        self,
        component_name: str,
        items_getter: Callable[[], list[dict]],
        find_item: Callable[[str], dict | None],
        dispatcher: HomeActionDispatcher,
        devices_getter: Callable[[], list[dict]] | None = None,
    ) -> None:
        self._component_name = component_name
        self._items_getter = items_getter
        self._find_item = find_item
        self._dispatcher = dispatcher
        self._devices_getter = devices_getter or (lambda: [])
        self._streamdeck: GenericService | None = None
        self._streamdeck_name: str = ""
        self._deck_key_count: int = DEFAULT_DECK_KEY_COUNT
        self._deck_refresh_sec: float = DEFAULT_DECK_REFRESH_SEC
        self._deck_refresh_task: asyncio.Task | None = None
        self._focus_item_id: str | None = None
        self._focus_timeout_sec: float = DEFAULT_FOCUS_TIMEOUT_SEC
        self._focus_timer_task: asyncio.Task | None = None
        # TECH DEBT — see dispatcher.py top-of-file banner.
        self._music_focused: bool = False
        self._music_focus_timer_task: asyncio.Task | None = None
        # TECH DEBT — see dispatcher.py top-of-file banner.
        self._playlists_focused: bool = False
        self._playlists_focus_timer_task: asyncio.Task | None = None
        self._feed_confirm_focused: bool = False
        self._feed_confirm_timer_task: asyncio.Task | None = None
        self._light_controls_focused: bool = False
        self._light_controls_timer_task: asyncio.Task | None = None
        self._water_controls_focused: bool = False
        self._water_controls_timer_task: asyncio.Task | None = None

    @staticmethod
    def validate_config_attrs(attrs: dict) -> list[str]:
        optional: list[str] = []
        streamdeck = attrs.get("streamdeck")
        if streamdeck is not None:
            if not isinstance(streamdeck, str) or not streamdeck:
                raise ValueError("`streamdeck` must be a non-empty string")
            # Optional so the streamdeck can hard-depend on the tracker (needed
            # for its key callbacks to reach us) without a circular required-dep
            # loop. Optional deps still trigger reconfigure when they resolve.
            optional.append(streamdeck)
        validate_deck_key_count(attrs)
        return optional

    def reconfigure(self, attrs: dict, dependencies: Mapping[ResourceName, ResourceBase]) -> None:
        self._streamdeck_name = str(attrs.get("streamdeck") or "")
        self._deck_key_count = int(attrs.get("deck_key_count") or DEFAULT_DECK_KEY_COUNT)

        self._streamdeck = None
        for name, resource in dependencies.items():
            if (
                self._streamdeck_name
                and name.name == self._streamdeck_name
                and isinstance(resource, GenericService)
            ):
                self._streamdeck = resource
        if self._streamdeck_name and self._streamdeck is None:
            LOGGER.warning(
                "streamdeck %r not found among dependencies; deck fanout disabled",
                self._streamdeck_name,
            )

        self._focus_item_id = None
        self._cancel_focus_timer()

        if self._deck_refresh_task and not self._deck_refresh_task.done():
            self._deck_refresh_task.cancel()
        with contextlib.suppress(RuntimeError):
            self._deck_refresh_task = asyncio.create_task(self._deck_refresh_loop())

    @property
    def key_count(self) -> int:
        return self._deck_key_count

    @property
    def streamdeck_name(self) -> str:
        return self._streamdeck_name

    @property
    def focused_item_id(self) -> str | None:
        return self._focus_item_id

    async def push_layout(self) -> None:
        if self._streamdeck is None:
            return
        focused = self._find_item(self._focus_item_id) if self._focus_item_id is not None else None
        if focused is None and self._focus_item_id is not None:
            self._focus_item_id = None
            self._cancel_focus_timer()
        # TECH DEBT — see dispatcher.py top-of-file banner.
        if focused is not None:
            self._exit_music_focus()
            self._exit_playlists_focus()
            self._feed_confirm_focused = False
            self._cancel_feed_confirm_timer()
            self._exit_light_controls()
            self._exit_water_controls()
        if (
            focused is None
            and not self._music_focused
            and not self._playlists_focused
            and not self._feed_confirm_focused
            and not self._light_controls_focused
            and not self._water_controls_focused
        ):
            await self._dispatcher.refresh_thermostat_state()
            await self._dispatcher.refresh_music_state()
            await self._dispatcher.refresh_light_state()
            await self._dispatcher.refresh_shades_state()
            await self._dispatcher.refresh_christmas_state()
        if focused is not None:
            keys = self._focus_layout(focused)
        elif self._feed_confirm_focused:
            keys = self._feed_confirm_layout()
        elif self._light_controls_focused:
            keys = self._light_controls_layout()
        elif self._water_controls_focused:
            keys = self._water_controls_layout()
        elif self._playlists_focused:
            keys = self._playlists_focus_layout()
        elif self._music_focused:
            keys = self._music_focus_layout()
        else:
            keys = self._main_layout()
        try:
            await self._streamdeck.do_command({"update_display": {"keys": keys}})
        except Exception as e:
            LOGGER.warning("deck layout push failed: %s", e)

    async def press(self, item_id: str) -> str | None:
        if self._focus_item_id == item_id:
            self._focus_item_id = None
            self._cancel_focus_timer()
        else:
            self._focus_item_id = item_id
            self._arm_focus_timer()
        await self.push_layout()
        return self._focus_item_id

    # TECH DEBT — see dispatcher.py top-of-file banner.
    async def enter_music_focus(self) -> None:
        self._focus_item_id = None
        self._cancel_focus_timer()
        self._exit_playlists_focus()
        self._music_focused = True
        self._arm_music_focus_timer()
        await self.push_layout()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    async def exit_music_focus(self) -> None:
        self._exit_music_focus()
        await self.push_layout()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def _exit_music_focus(self) -> None:
        self._music_focused = False
        self._cancel_music_focus_timer()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    async def enter_playlists_focus(self) -> None:
        self._focus_item_id = None
        self._cancel_focus_timer()
        self._exit_music_focus()
        self._playlists_focused = True
        self._dispatcher.music_playlists_reset_page()
        await self._dispatcher.refresh_music_playlists()
        self._arm_playlists_focus_timer()
        await self.push_layout()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    async def exit_playlists_focus_to_music(self) -> None:
        self._exit_playlists_focus()
        self._music_focused = True
        self._arm_music_focus_timer()
        await self.push_layout()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def _exit_playlists_focus(self) -> None:
        self._playlists_focused = False
        self._cancel_playlists_focus_timer()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    async def playlists_next_page(self) -> None:
        self._dispatcher.music_playlists_advance_page(self._deck_key_count)
        self._arm_playlists_focus_timer()
        await self.push_layout()

    def rearm_focus_timer(self) -> None:
        self._arm_focus_timer()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def rearm_music_focus_timer(self) -> None:
        if self._music_focused:
            self._arm_music_focus_timer()

    async def _deck_refresh_loop(self) -> None:
        # Viam doesn't reliably re-fire reconfigure when an optional dep
        # (streamdeck) becomes available after we booted. Poll to self-heal.
        while True:
            try:
                await asyncio.sleep(self._deck_refresh_sec)
            except asyncio.CancelledError:
                return
            if self._streamdeck is None:
                continue
            await self.push_layout()

    def _cancel_focus_timer(self) -> None:
        if self._focus_timer_task and not self._focus_timer_task.done():
            self._focus_timer_task.cancel()
        self._focus_timer_task = None

    def _arm_focus_timer(self) -> None:
        self._cancel_focus_timer()
        with contextlib.suppress(RuntimeError):
            self._focus_timer_task = asyncio.create_task(self._focus_timeout_loop())

    async def _focus_timeout_loop(self) -> None:
        try:
            await asyncio.sleep(self._focus_timeout_sec)
        except asyncio.CancelledError:
            return
        self._focus_item_id = None
        await self.push_layout()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def _cancel_music_focus_timer(self) -> None:
        if self._music_focus_timer_task and not self._music_focus_timer_task.done():
            self._music_focus_timer_task.cancel()
        self._music_focus_timer_task = None

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def _arm_music_focus_timer(self) -> None:
        self._cancel_music_focus_timer()
        with contextlib.suppress(RuntimeError):
            self._music_focus_timer_task = asyncio.create_task(self._music_focus_timeout_loop())

    # TECH DEBT — see dispatcher.py top-of-file banner.
    async def _music_focus_timeout_loop(self) -> None:
        try:
            await asyncio.sleep(MUSIC_FOCUS_TIMEOUT_SEC)
        except asyncio.CancelledError:
            return
        self._music_focused = False
        await self.push_layout()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def _music_focus_layout(self) -> dict[str, dict]:
        keys: dict[str, dict] = {}
        for slot in range(self._deck_key_count):
            keys[str(slot)] = self._empty_slot()
        for slot, cfg in self._dispatcher.music_focus_key_configs(self._deck_key_count).items():
            keys[str(slot)] = cfg
        return keys

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def _cancel_playlists_focus_timer(self) -> None:
        if self._playlists_focus_timer_task and not self._playlists_focus_timer_task.done():
            self._playlists_focus_timer_task.cancel()
        self._playlists_focus_timer_task = None

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def _arm_playlists_focus_timer(self) -> None:
        self._cancel_playlists_focus_timer()
        with contextlib.suppress(RuntimeError):
            self._playlists_focus_timer_task = asyncio.create_task(
                self._playlists_focus_timeout_loop()
            )

    # TECH DEBT — see dispatcher.py top-of-file banner.
    async def _playlists_focus_timeout_loop(self) -> None:
        try:
            await asyncio.sleep(PLAYLISTS_FOCUS_TIMEOUT_SEC)
        except asyncio.CancelledError:
            return
        self._playlists_focused = False
        await self.push_layout()

    # TECH DEBT — see dispatcher.py top-of-file banner.
    def _playlists_focus_layout(self) -> dict[str, dict]:
        keys: dict[str, dict] = {}
        for slot in range(self._deck_key_count):
            keys[str(slot)] = self._empty_slot()
        for slot, cfg in self._dispatcher.music_playlists_key_configs(self._deck_key_count).items():
            keys[str(slot)] = cfg
        return keys

    def _cancel_feed_confirm_timer(self) -> None:
        if self._feed_confirm_timer_task and not self._feed_confirm_timer_task.done():
            self._feed_confirm_timer_task.cancel()
        self._feed_confirm_timer_task = None

    def _arm_feed_confirm_timer(self) -> None:
        self._cancel_feed_confirm_timer()
        with contextlib.suppress(RuntimeError):
            self._feed_confirm_timer_task = asyncio.create_task(
                self._feed_confirm_timeout_loop()
            )

    async def _feed_confirm_timeout_loop(self) -> None:
        try:
            await asyncio.sleep(FEED_CONFIRM_TIMEOUT_SEC)
        except asyncio.CancelledError:
            return
        self._feed_confirm_focused = False
        await self.push_layout()

    def _feed_confirm_layout(self) -> dict[str, dict]:
        keys: dict[str, dict] = {}
        for slot in range(self._deck_key_count):
            keys[str(slot)] = self._empty_slot()
        for slot, cfg in self._dispatcher.feed_confirm_key_configs(self._deck_key_count).items():
            keys[str(slot)] = cfg
        return keys

    async def enter_feed_confirm(self) -> None:
        self._feed_confirm_focused = True
        self._focus_item_id = None
        self._cancel_focus_timer()
        self._exit_music_focus()
        self._exit_playlists_focus()
        self._exit_water_controls()
        self._arm_feed_confirm_timer()
        await self.push_layout()

    async def exit_feed_confirm(self) -> None:
        self._feed_confirm_focused = False
        self._cancel_feed_confirm_timer()
        await self.push_layout()

    def _cancel_light_controls_timer(self) -> None:
        if self._light_controls_timer_task and not self._light_controls_timer_task.done():
            self._light_controls_timer_task.cancel()
        self._light_controls_timer_task = None

    def _arm_light_controls_timer(self) -> None:
        self._cancel_light_controls_timer()
        with contextlib.suppress(RuntimeError):
            self._light_controls_timer_task = asyncio.create_task(
                self._light_controls_timeout_loop()
            )

    async def _light_controls_timeout_loop(self) -> None:
        try:
            await asyncio.sleep(LIGHT_CONTROLS_TIMEOUT_SEC)
        except asyncio.CancelledError:
            return
        self._light_controls_focused = False
        await self.push_layout()

    def _light_controls_layout(self) -> dict[str, dict]:
        keys: dict[str, dict] = {}
        for slot in range(self._deck_key_count):
            keys[str(slot)] = self._empty_slot()
        for slot, cfg in self._dispatcher.light_controls_key_configs(self._deck_key_count).items():
            keys[str(slot)] = cfg
        return keys

    async def enter_light_controls(self) -> None:
        self._light_controls_focused = True
        self._focus_item_id = None
        self._cancel_focus_timer()
        self._exit_music_focus()
        self._exit_playlists_focus()
        self._feed_confirm_focused = False
        self._cancel_feed_confirm_timer()
        self._exit_water_controls()
        await self._dispatcher.refresh_light_state()
        self._arm_light_controls_timer()
        await self.push_layout()

    async def exit_light_controls(self) -> None:
        self._exit_light_controls()
        await self.push_layout()

    def _exit_light_controls(self) -> None:
        self._light_controls_focused = False
        self._cancel_light_controls_timer()

    def rearm_light_controls_timer(self) -> None:
        if self._light_controls_focused:
            self._arm_light_controls_timer()

    def _cancel_water_controls_timer(self) -> None:
        if self._water_controls_timer_task and not self._water_controls_timer_task.done():
            self._water_controls_timer_task.cancel()
        self._water_controls_timer_task = None

    def _arm_water_controls_timer(self) -> None:
        self._cancel_water_controls_timer()
        with contextlib.suppress(RuntimeError):
            self._water_controls_timer_task = asyncio.create_task(
                self._water_controls_timeout_loop()
            )

    async def _water_controls_timeout_loop(self) -> None:
        try:
            await asyncio.sleep(WATER_CONTROLS_TIMEOUT_SEC)
        except asyncio.CancelledError:
            return
        self._water_controls_focused = False
        await self.push_layout()

    def _water_controls_layout(self) -> dict[str, dict]:
        keys: dict[str, dict] = {}
        for slot in range(self._deck_key_count):
            keys[str(slot)] = self._empty_slot()
        for slot, cfg in self._dispatcher.water_controls_key_configs(self._deck_key_count).items():
            keys[str(slot)] = cfg
        return keys

    async def enter_water_controls(self) -> None:
        self._water_controls_focused = True
        self._focus_item_id = None
        self._cancel_focus_timer()
        self._exit_music_focus()
        self._exit_playlists_focus()
        self._feed_confirm_focused = False
        self._cancel_feed_confirm_timer()
        self._exit_light_controls()
        self._arm_water_controls_timer()
        await self.push_layout()

    async def exit_water_controls(self) -> None:
        self._exit_water_controls()
        await self.push_layout()

    def _exit_water_controls(self) -> None:
        self._water_controls_focused = False
        self._cancel_water_controls_timer()

    def _slotted_items(self, device: str = "kitchen") -> dict[int, dict]:
        out: dict[int, dict] = {}
        for item in self._items_getter():
            b = item.get("button")
            if not b or b.get("device") != device:
                continue
            slot = b.get("slot")
            if isinstance(slot, int) and 0 <= slot < self._deck_key_count:
                out[slot] = item
        return out

    def _item_key(self, item: dict, *, color: str | None) -> dict:
        name = item.get("name", "")
        has_supply = item.get("package_qty") is not None
        text = f"{name} {int(item.get('quantity') or 0)}" if has_supply else name
        # Streamdeck merges key updates rather than replacing, so when color
        # is None we must explicitly clear it — otherwise a prior red/green
        # from this slot's last render sticks.
        cfg: dict[str, Any] = {
            "text": text,
            "color": color if color is not None else "",
            "text_color": "white" if color is not None else "",
            "component": self._component_name,
            "method": "do_command",
            "args": [{"command": "press", "id": item["id"]}],
        }
        return cfg

    def _empty_slot(self) -> dict:
        # Empty slot needs component + method to pass the streamdeck module's
        # key validation, and non-empty text so it doesn't reject with
        # "nothing to display for key". The streamdeck module MERGES key
        # updates rather than replacing, so we explicitly clear color too —
        # otherwise a previous key's green/red would persist here.
        return {
            "text": " ",
            "color": "",
            "text_color": "",
            "component": self._component_name,
            "method": "do_command",
            "args": [{"command": "status"}],
        }

    def _focus_control(self, text: str, delta: int, color: str) -> dict:
        return {
            "text": text,
            "color": color,
            "text_color": "white",
            "component": self._component_name,
            "method": "do_command",
            "args": [{"command": "focus_step", "delta": delta}],
        }

    def _focus_item(self, item: dict) -> dict:
        cfg = self._item_key(item, color=None)
        cfg["color"] = ""
        cfg["text_color"] = ""
        return cfg

    def _owning_device_name(self) -> str:
        for d in self._devices_getter():
            if d.get("streamdeck") == self._streamdeck_name:
                name = d.get("name")
                if isinstance(name, str) and name:
                    return name
        return "kitchen"

    def _main_layout(self) -> dict[str, dict]:
        slotted = self._slotted_items(self._owning_device_name())
        reserved = self._dispatcher.reserved_slot_map(self._deck_key_count)
        keys: dict[str, dict] = {}
        for slot in range(self._deck_key_count):
            if slot in reserved:
                keys[str(slot)] = (
                    self._dispatcher.reserved_slot_config(reserved[slot]) or self._empty_slot()
                )
                continue
            item = slotted.get(slot)
            if item is not None:
                keys[str(slot)] = self._item_key(item, color=_item_color(item))
            else:
                keys[str(slot)] = self._empty_slot()
        return keys

    def _focus_layout(self, item: dict) -> dict[str, dict]:
        # Clamp so −/+/item still fit on smaller decks.
        requested = self._dispatcher.item_focus_slot(self._deck_key_count)
        item_slot = min(requested, self._deck_key_count - 1)
        minus_slot = max(0, item_slot - 1)
        plus_slot = min(self._deck_key_count - 1, item_slot + 1)
        keys: dict[str, dict] = {}
        for slot in range(self._deck_key_count):
            keys[str(slot)] = self._empty_slot()
        if minus_slot != item_slot:
            keys[str(minus_slot)] = self._focus_control("-", -1, "red")
        if plus_slot != item_slot:
            keys[str(plus_slot)] = self._focus_control("+", 1, "seagreen")
        keys[str(item_slot)] = self._focus_item(item)
        return keys


def _threshold_color(item: dict) -> str | None:
    threshold = item.get("threshold")
    if threshold is None:
        return None
    qty = int(item.get("quantity") or 0)
    return None if qty > threshold else "red"


def _item_color(item: dict) -> str | None:
    # Routine actionability trumps threshold — "press me now" beats "getting low".
    routine = item.get("routine")
    if routine is not None:
        last_iso = routine.get("last_done_at")
        actionable = True
        if last_iso:
            try:
                last = datetime.fromisoformat(last_iso)
                actionable = (datetime.now(UTC) - last) >= timedelta(
                    days=int(routine.get("interval_days", 1))
                )
            except ValueError:
                actionable = True
        return "seagreen" if actionable else None
    return _threshold_color(item)
