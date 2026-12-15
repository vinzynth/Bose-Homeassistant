"""Regression tests for reliability and duplicate-entity audit fixes."""

from types import SimpleNamespace

import bose
from bose import button, config_flow, registerAccessories
from bose.const import DOMAIN
from bose.media_player import BoseMediaPlayer
from bose.select import BoseAudioSelect
from bose.sensor import (
    BoseBatteryLevelSensor,
    BoseNetworkTypeSensor,
    BoseWifiSignalSensor,
)

from .conftest import FakeCoordinator, FakeHass, FakeSpeaker


async def test_reconnection_monitor_reloads_entry_instead_of_orphaning_entities(
    monkeypatch,
):
    """When a power-cycled speaker returns, schedule a clean reload so all entities rebind."""
    entry = SimpleNamespace(entry_id="e1", data={"guid": "guid-1", "ip": "10.0.0.5"})
    old_speaker = SimpleNamespace(is_connected=lambda: False)
    reloaded = []
    disconnected = []

    class ProbeSpeaker:
        async def disconnect(self):
            disconnected.append(True)

    hass = SimpleNamespace(
        data={DOMAIN: {"e1": {"speaker": old_speaker}}},
        config_entries=SimpleNamespace(
            async_get_entry=lambda entry_id: entry,
            async_schedule_reload=lambda entry_id: reloaded.append(entry_id),
        ),
    )

    async def no_sleep(_seconds):
        return None

    async def found_device(_hass):
        return [{"guid": "guid-1", "ip": "10.0.0.5"}]

    async def returns_probe(_hass, _entry, _auth):
        return ProbeSpeaker()

    monkeypatch.setattr(bose.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(bose.config_flow, "Discover_Bose_Devices", found_device)
    monkeypatch.setattr(bose, "connect_to_bose", returns_probe)

    await bose.reconnection_monitor(hass, entry, None)

    assert disconnected == [True]
    assert reloaded == ["e1"]


async def test_connect_to_bose_passes_guid_as_device_id(monkeypatch):
    """BoseSpeaker gets the stored guid upfront so get_device_id() is never None."""
    captured = {}

    class RecordingSpeaker:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def connect(self):
            return None

    monkeypatch.setattr(bose, "BoseSpeaker", RecordingSpeaker)
    entry = SimpleNamespace(data={"ip": "10.0.0.5", "guid": "guid-123"})

    speaker = await bose.connect_to_bose(None, entry, None)

    assert speaker is not None
    assert captured["device_id"] == "guid-123"
    assert captured["host"] == "10.0.0.5"


def test_entity_unique_id_falls_back_to_config_entry_guid():
    """Entities never create 'None_...' unique IDs if speaker.get_device_id() is None."""
    speaker = FakeSpeaker()
    speaker.get_device_id = lambda: None
    entry = SimpleNamespace(data={"guid": "guid-fallback"})
    entity = BoseBatteryLevelSensor(speaker, entry, FakeHass(), FakeCoordinator(speaker))

    assert entity.unique_id == "guid-fallback_battery_level"
    assert entity.device_info == {"identifiers": {(DOMAIN, "guid-fallback")}}


async def test_preset_button_has_stable_unique_id_and_handles_cleared_preset():
    """Preset unique_id is keyed by preset slot, not mutable playlist name."""
    speaker = FakeSpeaker()
    entry = SimpleNamespace(entry_id="e1", data={"guid": "guid-1", "bose_person_id": "p1"})
    preset_a = {
        "actions": [
            {"payload": {"contentItem": {"name": "Lofi Beats", "imageUrl": "http://img/1"}}}
        ]
    }
    preset_b = {
        "actions": [
            {"payload": {"contentItem": {"name": "Jazz Mix", "imageUrl": "http://img/2"}}}
        ]
    }

    btn = button.BosePresetbutton(speaker, entry, preset_a, "1")
    first_uid = btn.unique_id
    assert first_uid == "device-1_preset_1"
    assert btn.name == "Lofi Beats"

    # Renaming the preset must keep the exact same unique_id
    btn.update_preset(preset_b)
    assert btn.unique_id == first_uid
    assert btn.name == "Jazz Mix"

    # Deleting/clearing the preset must mark unavailable instead of crashing
    btn.update_preset(None)
    assert btn.available is False
    assert btn.name == "Preset 1"


async def test_button_setup_handles_null_presets():
    """button.async_setup_entry must not crash when product settings have no presets."""
    speaker = FakeSpeaker()

    async def empty_settings():
        return {"presets": None}

    speaker.get_product_settings = empty_settings
    hass = FakeHass()
    hass.data = {DOMAIN: {"e1": {"speaker": speaker}}}
    entry = SimpleNamespace(
        entry_id="e1",
        data={"guid": "guid-1"},
        async_on_unload=lambda cb: None,
    )
    added = []

    await button.async_setup_entry(
        hass, entry, lambda entities, **kwargs: added.extend(entities)
    )

    assert added == []


async def test_mixin_sensors_attach_receiver_only_once_in_added_to_hass():
    """Battery, network, and WiFi sensors must not double-attach or leak receivers."""
    entry = SimpleNamespace(data={"guid": "guid-1", "ip": "10.0.0.5"})

    for cls in (BoseBatteryLevelSensor, BoseNetworkTypeSensor, BoseWifiSignalSensor):
        speaker = FakeSpeaker()
        entity = cls(speaker, entry, FakeHass(), FakeCoordinator(speaker))
        # Not attached during __init__ (prevents leaks & disabled-entity crashes)
        assert speaker.receivers == {}

        await entity.async_added_to_hass()
        assert len(speaker.receivers) == 1

        for remove in entity._on_remove:  # noqa: SLF001
            remove()
        assert speaker.receivers == {}


async def test_battery_push_notification_writes_ha_state():
    """Real-time /system/battery push updates write state when entity is registered."""
    speaker = FakeSpeaker()
    entry = SimpleNamespace(data={"guid": "guid-1", "ip": "10.0.0.5"})
    entity = BoseBatteryLevelSensor(speaker, entry, FakeHass(), FakeCoordinator(speaker))
    entity.entity_id = "sensor.bose_battery"
    writes = []
    entity.async_write_ha_state = lambda: writes.append(entity.native_value)

    await entity.async_added_to_hass()
    speaker.notify("/system/battery", {"percent": 83})

    assert entity.native_value == 83
    assert writes == [83]


async def test_zeroconf_does_not_overwrite_ipv4_with_ipv6(monkeypatch):
    """IPv6 mDNS announcements must not overwrite a stored IPv4 speaker address."""
    flow = config_flow.BoseConfigFlow()
    flow.hass = FakeHass()
    recorded = {}

    async def fake_set_uid(uid):
        recorded["uid"] = uid

    def fake_abort_configured(updates=None):
        recorded["updates"] = updates
        raise config_flow.AbortFlow("already_configured")

    flow.async_set_unique_id = fake_set_uid
    flow._abort_if_unique_id_configured = fake_abort_configured  # noqa: SLF001

    discovery = SimpleNamespace(
        host="fe80::1234:5678",
        name="Bose Soundbar._bose-passport._tcp.local.",
        properties={"GUID": "guid-1"},
    )

    try:
        await flow.async_step_zeroconf(discovery)
    except config_flow.AbortFlow:
        pass

    assert recorded["uid"] == "guid-1"
    assert recorded["updates"] is None


async def test_register_accessories_skips_missing_serial(monkeypatch):
    """Accessories without a valid serial number must not create a bogus 'N/A' device."""
    created = []

    class FakeDR:
        def async_get_or_create(self, **kwargs):
            created.append(kwargs)
            return SimpleNamespace(id="dev-1", via_device_id="speaker-dev")

        def async_update_device(self, *args, **kwargs):
            pass

    monkeypatch.setattr(bose.dr, "async_get", lambda _hass: FakeDR())
    entry = SimpleNamespace(entry_id="e1", data={"guid": "guid-1"})

    await registerAccessories(
        FakeHass(),
        entry,
        {"subs": [{"type": "BASS_MODULE_700"}, {"serialnum": "N/A", "type": "SUB"}]},
        "speaker-dev",
    )

    assert created == []


def test_media_player_handles_null_now_playing_and_volume_fields():
    """Null nested fields from Bose firmware must not crash parsing."""
    player = object.__new__(BoseMediaPlayer)
    player._is_on = True  # noqa: SLF001
    player._available_sources = {}  # noqa: SLF001
    player._linked_media_players = {}  # noqa: SLF001

    player._parse_now_playing(  # noqa: SLF001
        {
            "state": {"status": "STOPPED", "timeIntoTrack": None},
            "source": None,
            "container": None,
            "metadata": {"trackName": None, "duration": None},
            "track": None,
        }
    )
    player._parse_audio_volume({"value": None, "muted": None})  # noqa: SLF001

    assert player._attr_media_duration == 999  # noqa: SLF001
    assert player._attr_media_position == 0  # noqa: SLF001
    assert player._attr_volume_level == 0.0  # noqa: SLF001


def test_select_handles_null_properties():
    """Select entity must tolerate properties: None in speaker payloads."""
    speaker = FakeSpeaker()
    entity = BoseAudioSelect(speaker, {"productName": "Test"}, None, FakeHass())
    entity._parse_audio_mode({"value": "NORMAL", "properties": None}, object)  # noqa: SLF001

    assert entity.current_option == "normal"
    assert entity.options == []


def test_media_player_unique_id_prefers_system_info_name():
    """Renamed speakers must keep their existing system_info-based unique_id."""
    hass = FakeHass()
    hass.data = {DOMAIN: {}}
    hass.async_create_task = lambda coro: coro.close()
    speaker = FakeSpeaker()
    speaker.get_device_id = lambda: "guid-portable"
    coordinator = FakeCoordinator(speaker)

    entry = SimpleNamespace(
        entry_id="e-portable",
        data={"name": "Portable Smart Speaker", "guid": "guid-portable", "ip": "10.0.0.9"},
        options={},
    )

    renamed = BoseMediaPlayer(
        speaker,
        {"name": "Bose Portable", "guid": "guid-portable"},
        hass,
        coordinator,
        entry,
    )
    assert renamed.unique_id == "guid-portable_bose_portable"

    missing_name = BoseMediaPlayer(
        speaker,
        {"name": "", "guid": "guid-portable"},
        hass,
        coordinator,
        entry,
    )
    assert missing_name.unique_id == "guid-portable_portable_smart_speaker"


def test_connecting_status_maps_to_buffering_without_warning(caplog):
    """Bose firmware CONNECTING state during grouping maps cleanly to BUFFERING."""
    from homeassistant.components.media_player import MediaPlayerState

    player = object.__new__(BoseMediaPlayer)
    player._is_on = True  # noqa: SLF001
    player._available_sources = {}  # noqa: SLF001
    player._linked_media_players = {}  # noqa: SLF001

    with caplog.at_level("WARNING"):
        player._parse_now_playing({"state": {"status": "CONNECTING"}})  # noqa: SLF001

    assert player._attr_state == MediaPlayerState.BUFFERING  # noqa: SLF001
    assert "State not implemented" not in caplog.text


def test_migrate_unique_id_does_not_warn_for_ignored_discovery_entry(caplog):
    """An ignored Zeroconf discovery entry must not log a false duplicate warning."""
    from homeassistant.config_entries import SOURCE_IGNORE

    ignored = SimpleNamespace(
        entry_id="ign-1",
        title="Bose Portable",
        unique_id="guid-1",
        source=SOURCE_IGNORE,
        data={"guid": "guid-1"},
    )
    legacy = SimpleNamespace(
        entry_id="real-1",
        title="Portable Smart Speaker",
        unique_id=None,
        source="user",
        data={"guid": "guid-1"},
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entry_for_domain_unique_id=lambda _domain, _guid: ignored,
            async_update_entry=lambda *a, **kw: None,
        )
    )

    with caplog.at_level("WARNING"):
        bose.async_migrate_unique_id(hass, legacy)

    assert "is a duplicate of" not in caplog.text


async def test_join_players_skips_when_all_targets_unloaded_or_disconnected(
    monkeypatch,
):
    """Joining only offline or unloaded speakers must be a no-op (no empty activeGroups POST)."""
    from bose import media_player

    calls = []

    class RecordingSpeaker:
        def __init__(self, connected=True):
            self._connected = connected

        def is_connected(self):
            return self._connected

        async def set_active_group(self, guids):
            calls.append(("set", list(guids)))

        async def add_to_active_group(self, group_id, guids):
            calls.append(("add", group_id, list(guids)))

    sb = RecordingSpeaker(connected=True)
    pt_offline = RecordingSpeaker(connected=False)

    registry = SimpleNamespace(
        async_get=lambda eid: {
            "media_player.soundbar": SimpleNamespace(config_entry_id="entry-sb"),
            "media_player.portable": SimpleNamespace(config_entry_id="entry-pt"),
            "media_player.retrying": SimpleNamespace(config_entry_id="entry-retry"),
            "media_player.unloaded": SimpleNamespace(config_entry_id="entry-missing"),
        }.get(eid)
    )
    monkeypatch.setattr(media_player.er, "async_get", lambda _hass: registry)

    player = object.__new__(BoseMediaPlayer)
    player.entity_id = "media_player.soundbar"
    player.speaker = sb
    player._active_group_id = None  # noqa: SLF001
    player._attr_group_members = []  # noqa: SLF001
    player.async_write_ha_state = lambda: None
    player.hass = SimpleNamespace(
        data={
            DOMAIN: {
                "entry-sb": {"speaker": sb, "system_info": {"guid": "guid-sb"}},
                "entry-pt": {
                    "speaker": pt_offline,
                    "system_info": {"guid": "guid-pt"},
                },
                # Partial dict with no connected speaker (e.g., setup_retry)
                "entry-retry": {"config": {"guid": "guid-retry"}},
            }
        }
    )

    # Disconnected peer -> skip without calling set_active_group([])
    await player.async_join_players(["media_player.portable"])
    # Partial setup_retry peer without speaker -> skip
    await player.async_join_players(["media_player.retrying"])
    # Unloaded peer -> skip without calling set_active_group([])
    await player.async_join_players(["media_player.unloaded"])

    assert calls == []


async def test_failed_setup_entry_leaves_no_ghost_data_entry(monkeypatch):
    """A setup_retry entry must not leave a half-populated dict in hass.data[DOMAIN]."""
    import time
    import jwt
    import pytest
    from homeassistant.exceptions import ConfigEntryNotReady

    valid_token = jwt.encode(
        {"exp": int(time.time()) + 3600}, "key", algorithm="HS256"
    )
    entry = SimpleNamespace(
        entry_id="entry-offline",
        title="Portable Smart Speaker",
        unique_id="guid-pt",
        data={
            "mail": "u@example.com",
            "ip": "10.0.0.9",
            "guid": "guid-pt",
            "access_token": valid_token,
            "refresh_token": "r",
            "bose_person_id": "p",
            "azure_refresh_token": "z",
        },
    )
    hass = FakeHass()
    hass.config_entries = SimpleNamespace(
        async_entry_for_domain_unique_id=lambda _d, _u: None,
        async_update_entry=lambda *a, **kw: True,
    )

    async def cannot_connect(_hass, _entry, _auth):
        return None

    async def no_devices(_hass):
        return []

    monkeypatch.setattr(bose, "connect_to_bose", cannot_connect)
    monkeypatch.setattr(bose.config_flow, "Discover_Bose_Devices", no_devices)

    with pytest.raises(ConfigEntryNotReady):
        await bose.async_setup_entry(hass, entry)

    assert "entry-offline" not in hass.data.get(DOMAIN, {})


async def test_offline_speaker_entities_mark_unavailable_without_rpc_or_log_spam(caplog):
    """When speaker.is_connected() is False, polls skip RPCs, log zero warnings/errors, and mark unavailable."""
    from bose.number import BoseAudioSlider

    speaker = FakeSpeaker()
    speaker.connected = False
    rpc_calls = []

    class FailingIfCalledCoordinator(FakeCoordinator):
        async def get_battery_status(self):
            rpc_calls.append("battery")
            raise AssertionError("should not poll battery when disconnected")

        async def get_network_status(self):
            rpc_calls.append("network")
            raise AssertionError("should not poll network when disconnected")

        async def get_wifi_status(self):
            rpc_calls.append("wifi")
            raise AssertionError("should not poll wifi when disconnected")

        async def get_audio_setting(self, option):
            rpc_calls.append(f"audio:{option}")
            raise AssertionError("should not poll audio setting when disconnected")

        async def get_now_playing(self):
            rpc_calls.append("now_playing")
            raise AssertionError("should not poll media_player when disconnected")

    coordinator = FailingIfCalledCoordinator(speaker)
    entry = SimpleNamespace(entry_id="e1", data={"guid": "guid-1", "ip": "10.0.0.5"}, options={})
    hass = FakeHass()

    batt = BoseBatteryLevelSensor(speaker, entry, hass, coordinator)
    net = BoseNetworkTypeSensor(speaker, entry, hass, coordinator)
    wifi = BoseWifiSignalSensor(speaker, entry, hass, coordinator)
    slider = BoseAudioSlider(speaker, entry, "bass", {"value": 0}, coordinator)

    player = object.__new__(BoseMediaPlayer)
    player.hass = hass
    player.entity_id = "media_player.bose_portable_media_player"
    player.speaker = speaker
    player.coordinator = coordinator
    player._attr_available = True  # noqa: SLF001
    player.async_write_ha_state = lambda: None

    with caplog.at_level("WARNING"):
        await batt.async_update()
        await net.async_update()
        await wifi.async_update()
        await slider.async_update()
        await player.async_update()

    assert rpc_calls == []
    assert batt.available is False
    assert net.available is False
    assert wifi.available is False
    assert slider.available is False
    assert player.available is False
    assert caplog.records == []


async def test_reconnection_monitor_logs_disconnect_once_and_backs_off(
    monkeypatch, caplog
):
    """Long offline periods log only a single warning and back off quietly."""
    import pytest

    class StopLoop(BaseException):
        pass

    entry = SimpleNamespace(entry_id="e1", data={"guid": "guid-1", "ip": "10.0.0.5"})
    speaker = SimpleNamespace(is_connected=lambda: False)
    hass = SimpleNamespace(
        data={DOMAIN: {"e1": {"speaker": speaker}}},
        config_entries=SimpleNamespace(async_get_entry=lambda _eid: entry),
    )
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 6:
            raise StopLoop

    async def no_devices(_hass):
        return []

    async def failing_connect(_hass, _entry, _auth):
        # Verify quiet flag is active when reconnection_monitor probes
        assert bose._QUIET_CONNECT.get() is True  # noqa: SLF001
        return None

    monkeypatch.setattr(bose.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(bose.config_flow, "Discover_Bose_Devices", no_devices)
    monkeypatch.setattr(bose, "connect_to_bose", failing_connect)

    with caplog.at_level("WARNING"), pytest.raises(StopLoop):
        await bose.reconnection_monitor(hass, entry, None)

    warnings = [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]
    assert len(warnings) == 1
    assert "is disconnected" in warnings[0].message
    # Online check (5s) -> reconnect delay (10s) -> offline backoff (30s, 60s, 120s, 180s)
    assert sleeps == [5, 10, 30, 60, 120, 180]


async def test_disconnect_signal_pushes_unavailable_to_non_polled_entities():
    """Non-polled entities (MediaPlayer, Button) immediately push unavailable on WS drop."""
    from homeassistant.helpers.dispatcher import DATA_DISPATCHER

    speaker = FakeSpeaker()
    entry = SimpleNamespace(entry_id="e-port", data={"guid": "guid-port", "ip": "10.0.0.9"}, options={})

    hass = FakeHass()
    hass.verify_event_loop_thread = lambda _name: None

    # Non-polled MediaPlayer
    player = object.__new__(BoseMediaPlayer)
    player.hass = hass
    player.entity_id = "media_player.bose_portable_media_player"
    player.speaker = speaker
    player._config_entry = entry  # noqa: SLF001
    player._attr_available = True  # noqa: SLF001
    player._linked_media_players = {}  # noqa: SLF001
    player._attr_source = "Chromecast built-in"  # noqa: SLF001
    player._on_remove = []  # noqa: SLF001
    player_writes = []
    player.async_write_ha_state = lambda: player_writes.append(player.available)

    # Non-polled Button (no _parse_message handler)
    pair_btn = button.BoseBluetoothPairButton(speaker, entry)
    pair_btn.hass = hass
    pair_btn.entity_id = "button.portable_bluetooth_pairing"
    pair_btn._on_remove = []  # noqa: SLF001
    btn_writes = []
    pair_btn.async_write_ha_state = lambda: btn_writes.append(pair_btn.available)

    assert player.should_poll is False
    await player.async_added_to_hass()
    await pair_btn.async_added_to_hass()

    # Simulate speaker WebSocket disconnect + monitor notification
    speaker.connected = False
    bose._notify_connection_state(hass, "e-port")  # noqa: SLF001

    assert player_writes == [False]
    assert btn_writes == [False]

    # Removing entities unsubscribes dispatcher listeners cleanly
    for cb in player._on_remove:  # noqa: SLF001
        cb()
    for cb in pair_btn._on_remove:  # noqa: SLF001
        cb()
    assert hass.data.get(DATA_DISPATCHER) == {}


async def test_silent_ws_reconnect_clears_cache_and_resyncs_media_player(monkeypatch):
    """When pybose silently replaces the WebSocket, clear cache and resync MediaPlayer."""
    import pytest

    class StopLoop(BaseException):
        pass

    ws_old = object()
    ws_new = object()
    speaker = FakeSpeaker()
    speaker._websocket = ws_old  # noqa: SLF001
    entry = SimpleNamespace(entry_id="e-sb", data={"guid": "guid-sb", "ip": "10.0.0.2"})

    coordinator = SimpleNamespace(
        data=SimpleNamespace(cached_messages={"/grouping/activeGroups": {"stale": True}})
    )
    resynced = []
    reloaded = []
    dispatched = []

    class StubMediaPlayer:
        async def async_update(self):
            # Cache must already be cleared before async_update runs
            assert coordinator.data.cached_messages == {}
            resynced.append(True)

    hass = SimpleNamespace(
        data={
            DOMAIN: {
                "e-sb": {"speaker": speaker, "coordinator": coordinator},
                "media_entities": {"guid-sb": StubMediaPlayer()},
            }
        },
        config_entries=SimpleNamespace(
            async_get_entry=lambda _eid: entry,
            async_schedule_reload=lambda eid: reloaded.append(eid),
        ),
        verify_event_loop_thread=lambda _name: None,
    )
    monkeypatch.setattr(
        bose,
        "async_dispatcher_send",
        lambda _hass, sig: dispatched.append(sig),
    )

    ticks = 0

    async def fake_sleep(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            # Simulate pybose silently swapping the WebSocket between monitor ticks
            speaker._websocket = ws_new  # noqa: SLF001
        elif ticks >= 2:
            raise StopLoop

    monkeypatch.setattr(bose.asyncio, "sleep", fake_sleep)

    with pytest.raises(StopLoop):
        await bose.reconnection_monitor(hass, entry, None)

    assert resynced == [True]
    assert reloaded == []
    assert len(dispatched) == 1


async def test_media_player_update_respects_power_off_and_clears_stale_group():
    """async_update reflects OFF power state and clears stale group_members."""
    from homeassistant.components.media_player import MediaPlayerState

    speaker = FakeSpeaker(capabilities=("/system/power/control",))

    async def get_power_state():
        return {"power": "OFF"}

    speaker.get_power_state = get_power_state

    class ResyncCoordinator(FakeCoordinator):
        async def get_now_playing(self):
            return {"state": {"status": "PAUSED"}, "source": {"sourceDisplayName": "Chromecast built-in"}}

        async def get_audio_volume(self):
            return {"value": 1, "muted": False}

        async def get_bluetooth_sink_status(self):
            return {}

        async def get_bluetooth_sink_list(self):
            return {}

        async def get_bluetooth_source_status(self):
            return {}

        async def get_sources(self):
            return {"sources": []}

        async def get_active_groups(self):
            return []

    player = object.__new__(BoseMediaPlayer)
    player.hass = FakeHass()
    player.entity_id = "media_player.bose_soundbar_media_player"
    player.speaker = speaker
    player.coordinator = ResyncCoordinator(speaker)
    player._speaker_ip = "10.0.0.2"  # noqa: SLF001
    player._is_on = True  # noqa: SLF001
    player._attr_available = True  # noqa: SLF001
    player._attr_state = MediaPlayerState.PLAYING  # noqa: SLF001
    player._attr_group_members = [  # noqa: SLF001
        "media_player.bose_soundbar_media_player",
        "media_player.bose_portable_media_player",
    ]
    player._active_group_id = "stale-group"  # noqa: SLF001
    player._available_sources = {}  # noqa: SLF001
    player._attr_source_list = []  # noqa: SLF001
    player._linked_media_players = {}  # noqa: SLF001
    player._audio_codec = "LPCM"  # noqa: SLF001
    player.async_write_ha_state = lambda: None

    await player.async_update()

    assert player._attr_state == MediaPlayerState.OFF  # noqa: SLF001
    assert player._attr_group_members == []  # noqa: SLF001
    assert player._active_group_id is None  # noqa: SLF001
    assert player._audio_codec is None  # noqa: SLF001


def test_is_speaker_connected_detects_exited_receiver_task():
    """A finished receiver task with no in-flight connect counts as disconnected."""
    from bose.entity import is_speaker_connected

    alive_task = SimpleNamespace(done=lambda: False)
    dead_task = SimpleNamespace(done=lambda: True)

    alive_speaker = SimpleNamespace(
        is_connected=lambda: True, _receiver_task=alive_task, _connecting=None
    )
    dead_speaker = SimpleNamespace(
        is_connected=lambda: True, _receiver_task=dead_task, _connecting=None
    )
    reconnecting_speaker = SimpleNamespace(
        is_connected=lambda: True, _receiver_task=dead_task, _connecting=alive_task
    )

    assert is_speaker_connected(alive_speaker) is True
    assert is_speaker_connected(dead_speaker) is False
    assert is_speaker_connected(reconnecting_speaker) is True
