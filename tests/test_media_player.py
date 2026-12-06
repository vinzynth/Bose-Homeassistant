"""Tests for the Bose media player entity."""

from types import SimpleNamespace

from bose import media_player
from bose.const import SIGNAL_OPTIONS_UPDATED
from bose.media_player import BoseMediaPlayer

from .conftest import FakeSpeaker


async def test_options_update_survives_a_failing_refresh():
    """A failed refresh must not become an unretrieved task exception.

    The speaker may reject a fresh token until its clock catches up (issue #78).
    """
    player = object.__new__(BoseMediaPlayer)
    player.entity_id = "media_player.test"
    player._load_linked_media_players = lambda: None  # noqa: SLF001
    player._setup_linked_player_listeners = lambda: None  # noqa: SLF001
    written = []
    player.async_write_ha_state = lambda: written.append(True)

    async def failing_update():
        raise ValueError(
            "'GET /content/nowPlaying' returned 401: JWT not before check failed"
        )

    player.async_update = failing_update

    # Must not raise, and the state write still happens.
    await player._async_options_updated()  # noqa: SLF001
    assert written


async def test_options_signal_refreshes_the_player(monkeypatch):
    """Option changes arrive as a signal, not through an update listener (issue #127).

    Home Assistant 2026.12 only allows update listeners that schedule a reload,
    and 2026.11 already refuses to reauthenticate an entry that has one.
    """
    connected = {}

    def fake_connect(hass, signal, target):
        connected[signal] = target
        return lambda: connected.pop(signal)

    monkeypatch.setattr(media_player, "async_dispatcher_connect", fake_connect)
    player = object.__new__(BoseMediaPlayer)
    player.hass = object()
    player.speaker = FakeSpeaker()
    player._config_entry = SimpleNamespace(entry_id="entry-1")  # noqa: SLF001
    refreshed = []

    async def options_updated():
        refreshed.append(True)

    player._async_options_updated = options_updated  # noqa: SLF001

    await player.async_added_to_hass()

    signal = SIGNAL_OPTIONS_UPDATED.format("entry-1")
    await connected[signal]()
    assert refreshed

    # Removing the entity stops listening.
    for remove in player._on_remove:  # noqa: SLF001
        remove()
    assert signal not in connected


async def test_removal_closes_the_chromecast_connection():
    """Removing the entity disconnects Chromecast, which nothing else does (#125)."""
    calls = []

    class Hass:
        async def async_add_executor_job(self, func, *args):
            return func(*args)

    class Cast:
        def disconnect(self, timeout):
            calls.append(timeout)

    player = object.__new__(BoseMediaPlayer)
    player.hass = Hass()
    player._chromecast_device = Cast()  # noqa: SLF001
    player._media_controller = object()  # noqa: SLF001

    await player.async_will_remove_from_hass()

    assert calls == [5]
    assert player._chromecast_device is None  # noqa: SLF001


def _make_grouping_player(monkeypatch, *, entity_id="media_player.soundbar"):
    """Build a minimal BoseMediaPlayer wired with a fake entity registry."""
    from bose.const import DOMAIN

    class FakeRegistry:
        def __init__(self, entries):
            self._entries = entries

        def async_get(self, eid):
            return self._entries.get(eid)

    class GroupingSpeaker:
        def __init__(self):
            self.calls = []
            self.add_error = None
            self.set_error = None
            self.stop_error = None
            self.remove_error = None

        async def add_to_active_group(self, group_id, guids):
            self.calls.append(("add", group_id, list(guids)))
            if self.add_error:
                raise self.add_error

        async def set_active_group(self, guids):
            self.calls.append(("set", list(guids)))
            if self.set_error:
                raise self.set_error

        async def stop_active_groups(self):
            self.calls.append(("stop",))
            if self.stop_error:
                raise self.stop_error

        async def remove_from_active_group(self, group_id, guids):
            self.calls.append(("remove", group_id, list(guids)))
            if self.remove_error:
                raise self.remove_error

        async def get_active_groups(self):
            self.calls.append(("get_active_groups",))
            return list(getattr(self, "active_groups", []))

    soundbar_speaker = GroupingSpeaker()
    portable_speaker = GroupingSpeaker()

    registry = FakeRegistry(
        {
            "media_player.soundbar": SimpleNamespace(config_entry_id="entry-sb"),
            "media_player.portable": SimpleNamespace(config_entry_id="entry-pt"),
        }
    )
    monkeypatch.setattr(media_player.er, "async_get", lambda _hass: registry)

    hass = SimpleNamespace(
        data={
            DOMAIN: {
                "entry-sb": {
                    "speaker": soundbar_speaker,
                    "system_info": {"guid": "guid-sb"},
                },
                "entry-pt": {
                    "speaker": portable_speaker,
                    "system_info": {"guid": "guid-pt"},
                },
            }
        }
    )

    player = object.__new__(BoseMediaPlayer)
    player.hass = hass
    player.entity_id = entity_id
    player._device_id = "guid-sb" if entity_id == "media_player.soundbar" else "guid-pt"  # noqa: SLF001
    player.speaker = soundbar_speaker if entity_id == "media_player.soundbar" else portable_speaker
    player._attr_group_members = []  # noqa: SLF001
    player._active_group_id = None  # noqa: SLF001
    player._written = 0  # noqa: SLF001
    player.async_write_ha_state = lambda: setattr(player, "_written", player._written + 1)

    return player, soundbar_speaker, portable_speaker


async def test_join_no_changes_error_17_is_noop(monkeypatch):
    """Error #17 'No changes to active group' on join succeeds without recreating."""
    from pybose.BoseSpeaker import BoseRequestException

    player, sb, _ = _make_grouping_player(monkeypatch)
    player._active_group_id = "grp-1"  # noqa: SLF001
    player._attr_group_members = ["media_player.soundbar", "media_player.portable"]  # noqa: SLF001
    sb.add_error = BoseRequestException(
        "PUT",
        "/grouping/activeGroups",
        {},
        500,
        17,
        "No changes to active group. No products added/removed, no role changes",
    )

    await player.async_join_players(["media_player.portable"])

    assert sb.calls == [("add", "grp-1", ["guid-pt"])]
    assert player._active_group_id == "grp-1"  # noqa: SLF001


async def test_join_stale_group_error_17_recreates_group(monkeypatch):
    """Stale activeGroupId Error #17 on join clears state and falls back to set_active_group."""
    from pybose.BoseSpeaker import BoseRequestException

    player, sb, _ = _make_grouping_player(monkeypatch)
    player._active_group_id = "stale-grp"  # noqa: SLF001
    player._attr_group_members = ["media_player.soundbar", "media_player.portable"]  # noqa: SLF001
    sb.add_error = BoseRequestException(
        "PUT",
        "/grouping/activeGroups",
        {},
        500,
        17,
        "activeGroupId stale-grp does not correspond to any known group! Dropping!",
    )

    await player.async_join_players(["media_player.portable"])

    assert sb.calls == [
        ("add", "stale-grp", ["guid-pt"]),
        ("set", ["guid-pt"]),
    ]
    assert player._active_group_id is None  # noqa: SLF001
    assert player._attr_group_members == []  # noqa: SLF001


async def test_join_non_17_error_still_raises(monkeypatch):
    """Non-Error-#17 failures during join must surface."""
    import pytest
    from pybose.BoseSpeaker import BoseRequestException

    player, sb, _ = _make_grouping_player(monkeypatch)
    player._active_group_id = "grp-1"  # noqa: SLF001
    sb.add_error = BoseRequestException(
        "PUT", "/grouping/activeGroups", {}, 503, 99, "speaker busy"
    )

    with pytest.raises(BoseRequestException):
        await player.async_join_players(["media_player.portable"])


async def test_unjoin_when_not_in_group_is_idempotent(monkeypatch):
    """Unjoining an already-ungrouped speaker is a clean no-op."""
    player, sb, _ = _make_grouping_player(monkeypatch)

    await player.async_unjoin_player()

    assert sb.calls == []
    assert player._attr_group_members == []  # noqa: SLF001


async def test_unjoin_error_17_clears_stale_group_state(monkeypatch):
    """Any Error #17 on teardown converges HA group state to empty."""
    from pybose.BoseSpeaker import BoseRequestException

    player, sb, _ = _make_grouping_player(monkeypatch)
    player._active_group_id = "stale-grp"  # noqa: SLF001
    player._attr_group_members = ["media_player.soundbar", "media_player.portable"]  # noqa: SLF001
    sb.stop_error = BoseRequestException(
        "DELETE",
        "/grouping/activeGroups",
        {},
        500,
        17,
        "request not supported in grouping hsm top state",
    )

    await player.async_unjoin_player()

    assert sb.calls == [("stop",)]
    assert player._attr_group_members == []  # noqa: SLF001
    assert player._active_group_id is None  # noqa: SLF001
    assert player._written >= 1  # noqa: SLF001


def test_parse_grouping_ignores_unregistered_guids():
    """Grouping notifications during boot must not crash on missing peer entities."""
    from bose.const import DOMAIN

    player = object.__new__(BoseMediaPlayer)
    player.hass = SimpleNamespace(
        data={
            DOMAIN: {
                "media_entities": {
                    "guid-sb": SimpleNamespace(entity_id="media_player.soundbar")
                }
            }
        }
    )
    player._attr_group_members = []  # noqa: SLF001
    player._active_group_id = None  # noqa: SLF001

    player._parse_grouping(  # noqa: SLF001
        {
            "activeGroups": [
                {
                    "activeGroupId": "grp-1",
                    "groupMasterId": "guid-sb",
                    "products": [
                        {"productId": "guid-sb"},
                        {"productId": "guid-not-yet-loaded"},
                    ],
                }
            ]
        }
    )

    assert player._attr_group_members == ["media_player.soundbar"]  # noqa: SLF001
    assert player._active_group_id == "grp-1"  # noqa: SLF001


async def test_join_recovers_from_is_create_for_existing_group(monkeypatch):
    """Error #17 IsCreateForExistingGroup refreshes live groups and converges cleanly."""
    from bose.const import DOMAIN
    from pybose.BoseSpeaker import BoseRequestException

    player, sb, _ = _make_grouping_player(monkeypatch)
    player.hass.data[DOMAIN]["media_entities"] = {
        "guid-sb": SimpleNamespace(entity_id="media_player.soundbar"),
        "guid-pt": SimpleNamespace(entity_id="media_player.portable"),
    }
    sb.set_error = BoseRequestException(
        "POST",
        "/grouping/activeGroups",
        {},
        500,
        17,
        "IsCreateForExistingGroup: Attempted re-creation of an existing active group!",
    )
    sb.active_groups = [
        {
            "activeGroupId": "existing-grp",
            "groupMasterId": "guid-sb",
            "products": [
                {"productId": "guid-sb"},
                {"productId": "guid-pt"},
            ],
        }
    ]
    sb.add_error = BoseRequestException(
        "PUT",
        "/grouping/activeGroups",
        {},
        500,
        17,
        "No changes to active group. No products added/removed, no role changes",
    )

    await player.async_join_players(["media_player.portable"])

    assert sb.calls == [
        ("set", ["guid-pt"]),
        ("get_active_groups",),
        ("add", "existing-grp", ["guid-pt"]),
    ]
    assert player._active_group_id == "existing-grp"  # noqa: SLF001
    assert player._attr_group_members == [  # noqa: SLF001
        "media_player.soundbar",
        "media_player.portable",
    ]
