"""Unit tests driving HomeKitController directly (no Hub).

Each asserts on both sides: what the controller reported back via the recording output, and
what actually happened on the virtual accessory / in the repository.
"""

import asyncio
from dataclasses import replace
from typing import Any
from unittest.mock import ANY, AsyncMock, patch
from uuid import UUID as _UUID
from uuid import uuid5

import pytest
from aiohomekit.controller.zeroconf.ip import IpPairing
from aiohomekit.exceptions import AccessoryDisconnectedError, AuthenticationError
from aiohomekit.model.categories import Category
from aiohomekit.model.characteristics import CharacteristicKey, CharacteristicsTypes
from aiohomekit.model.services import ServicesTypes
from aiohomekit.model.transport_type import TransportType
from aiohomekit.testing.mock_zeroconf import (
    AsyncServiceBrowserStub,
    DNSCache,
    MockedAsyncServiceInfo,
    install_mock_service_info,
)
from aiohomekit.testing.utils import next_available_port
from conftest import (
    BRIGHTNESS_PARAM_ID,
    DEVICE_ID,
    HAP_TYPE_TCP,
    HK_ID,
    ON_PARAM_ID,
    PAIRING_DATA,
    PHYSICAL_ID,
    get_mock_service_info,
    provisional_device,
)
from majordom_integration_sdk import (
    CommandRejectedError,
    DeviceIdTakenError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    Peripherals,
)
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import CredentialsType, ProductIdentity, ProvidedCredentials
from majordom_integration_sdk.testing import FakeZeroconf

from majordom_homekit import HomeKitController
from majordom_homekit.homekit_spec import CATEGORIES
from majordom_homekit.models import (
    HKDevice,
    HKDeviceIntegrationData,
    HKDeviceState,
    HKParameter,
    HKParameterIntegrationData,
)

UUID_ONE = _UUID(int=1)
CONNECT_TIMEOUT = "aiohomekit.controller.zeroconf.ip.pairing.asyncio_timeout"  # its 10 s wait for an accessory


async def _wait_for(predicate, timeout: float = 2.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


def _reconnect_loops() -> list[asyncio.Task[Any]]:
    return [task for task in asyncio.all_tasks() if "_reconnect" in repr(task.get_coro())]


async def _cut_off(server, pairing):
    """The accessory's HAP server is gone (unplugged, hung), its mDNS records are not."""
    await _wait_for(lambda: pairing.is_connected)
    server.shutdown()
    server.server_close()
    pairing.connection.transport.close()
    await _wait_for(lambda: not pairing.is_connected)


def test_has_no_discoveries_before_it_starts(platform):
    # The runtime starts it only once its zeroconf runs; the Hub may list discoveries before.
    assert HomeKitController(platform).discoveries == {}


async def test_stops_after_a_start_that_failed_early(platform):
    # The runtime stops it after any failed start; here its zeroconf was never bound
    controller = HomeKitController(platform)
    with pytest.raises(RuntimeError, match="zeroconf"):
        await controller.start()
    await controller.stop()


async def test_refuses_a_zeroconf_that_isnt_running(platform):
    controller = HomeKitController(platform)
    controller.peripherals = Peripherals({"mdns": FakeZeroconf().endpoint})  # holds no AsyncZeroconf
    with patch("aiohomekit.controller.relay.controller.AsyncZeroconf") as own:  # what aiohomekit opens instead
        own.return_value.zeroconf.cache = DNSCache()
        own.return_value.zeroconf.listeners = [AsyncServiceBrowserStub()]
        own.return_value.async_close = AsyncMock()
        with pytest.raises(RuntimeError, match="zeroconf"):
            await controller.start()
        await controller.stop()
    assert not own.called


async def test_restarts_on_the_same_instance(paired_server, controller, output, repository):
    # what the runtime does on a restart, a retry or zeroconf coming back
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    before = controller._aiohomekit.pairings[HK_ID]
    await controller.stop()
    output.connected_devices.clear()

    await controller.start()
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    assert controller._aiohomekit.pairings[HK_ID] is not before
    async with repository() as repo:
        device = await repo.state(physical_id=PHYSICAL_ID, as_=HKDeviceState)
    assert device is not None
    ids = [p.id for p in device.parameters]
    assert len(ids) == len(set(ids))


async def test_stop_closes_the_accessory_sessions(paired_server, controller, output):
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    pairing = controller._aiohomekit.pairings[HK_ID]
    await _wait_for(lambda: pairing.is_connected)

    await controller.stop()
    assert not pairing.is_connected  # each restart would open one more of the accessory's few sessions


async def test_starts_with_a_paired_accessory_offline(platform, zeroconf, output, repository):
    async with repository() as repo:
        await repo.save(provisional_device({**PAIRING_DATA, "AccessoryPort": next_available_port()}))  # none there
    controller = HomeKitController(platform)
    controller.output = output
    controller.peripherals = Peripherals({"mdns": zeroconf.endpoint})

    async with asyncio.timeout(2):  # its reachability is the device's state, not the start's
        await controller.start()
    await controller.stop()
    assert PHYSICAL_ID not in output.connected_devices


async def test_discovers_unpaired_accessory(unpaired_server, controller, output):
    await unpaired_server()

    await _wait_for(lambda: bool(output.received_discoveries))

    assert PHYSICAL_ID in controller.discoveries
    discovery = controller.discoveries[PHYSICAL_ID]
    assert discovery.integration == "homekit"
    assert discovery.transport == "IP"
    assert discovery.device_name == "Testlicht"
    assert CredentialsType.code in discovery.expected_credentials_options
    assert output.received_discoveries[-1].id == PHYSICAL_ID
    assert discovery.product == ProductIdentity(namespace="homekit", model="Demoserver")


@pytest.mark.parametrize(
    "advertised, category",
    [
        (b"5", "light"),
        (b"6", "security"),
        (b"4", "security"),
        (b"10", "sensors"),  # a door lock's number in Matter
        (b"21", "climate"),  # and a contact sensor's
        (b"30", "leak_protection"),
        (b"36", "multimedia"),
        (b"2", "other"),
        (b"7", None),  # an outlet or a switch: what it drives may be a garage door
        (b"8", None),
        (b"1", None),
        (b"99", None),
    ],
)
async def test_offers_an_accessory_under_its_own_category(controller, output, mock_zeroconf, advertised, category):
    info = get_mock_service_info(next_available_port(), is_paired=False, category=advertised)
    await controller.stop()
    with install_mock_service_info(mock_zeroconf, info):
        await controller.start()
        await _wait_for(lambda: bool(output.received_discoveries))

    assert output.received_discoveries[-1].device_category == category


def test_every_accessory_category_that_tells_what_it_is_is_mapped():
    unknown = {Category.OTHER, Category.OUTLET, Category.SWITCH}
    # iterating a flag skips the members that aren't a single bit
    assert set(Category.__members__.values()) - CATEGORIES.keys() == unknown


CODE = ProvidedCredentials(type=CredentialsType.code, value="031-45-154")


async def test_pairs_a_discovered_device(unpaired_server, controller, output, repository):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)

    discovery = controller.discoveries[PHYSICAL_ID]
    device = await controller.pair_device(discovery, provisional_device(), CODE)

    # device side: the accessory is now paired
    assert server.data.is_paired
    # the draft comes back with its identity and trust: pairing data, data model; its parameters are fetch's
    assert device.physical_id == PHYSICAL_ID and device.id == DEVICE_ID and device.available
    assert device.name == "Testlicht"  # the user's fields stay
    assert device.integration_data.pairing_data
    assert device.integration_data.pairing_data["AccessoryPairingID"] == "12:34:56:00:01:0A"
    assert device.integration_data.characteristics_cache
    assert device.parameters == []
    assert device.product == ProductIdentity(namespace="homekit", model="Demoserver", manufacturer="lusiardi.de")
    assert PHYSICAL_ID in controller.discoveries  # until the Hub saves it: a rolled back one pairs again
    # nothing is reported or saved: the Hub does both after its write
    assert output.connected_devices == [] and output.events == []
    async with repository() as repo:
        assert await repo.get(physical_id=PHYSICAL_ID, as_=HKDevice) is None


async def test_pairing_a_picked_record_takes_the_discovery_id_and_drops_its_stale_pairing(unpaired_server, controller):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    picked = provisional_device({**PAIRING_DATA, "AccessoryPairingID": "aa:aa:aa:aa:aa:aa"}).model_copy(
        update={"id": _UUID(int=7), "physical_id": _UUID(int=8)}
    )

    device = await controller.pair_device(controller.discoveries[PHYSICAL_ID], picked, CODE)

    assert device.physical_id == PHYSICAL_ID and device.id == _UUID(int=7)
    assert device.integration_data.pairing_data["AccessoryPairingID"] == "12:34:56:00:01:0A"


async def test_pairs_an_accessory_slower_than_a_second(unpaired_server, controller):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    hap_discovery = controller._hap_discoveries[PHYSICAL_ID]
    start_pairing = hap_discovery.start_pairing

    async def slow_start_pairing():  # SRP takes seconds on a slow accessory MCU
        await asyncio.sleep(1.2)
        return await start_pairing()

    with patch.object(hap_discovery, "start_pairing", slow_start_pairing):
        discovery = controller.discoveries[PHYSICAL_ID]
        await controller.pair_device(discovery, provisional_device(), CODE)
    assert server.data.is_paired


async def test_pairing_that_cant_connect_names_the_address_and_the_cause(unpaired_server, controller):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    hap_discovery = controller._hap_discoveries[PHYSICAL_ID]
    dead_port = next_available_port()  # nothing listens there: a real connection refusal
    hap_discovery._update_from_discovery(replace(hap_discovery.description, addresses=["127.0.0.1"], port=dead_port))

    with (
        patch("majordom_homekit.controller.PAIR_SETUP_TIMEOUT", 1),
        pytest.raises(DeviceUnreachableError) as raised,
    ):
        await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)

    assert f"127.0.0.1 port {dead_port}" in str(raised.value)
    assert "Testlicht" in str(raised.value)
    assert "ConnectionError" in str(raised.value)  # aiohomekit's last connector error, DEBUG-only otherwise
    assert not _reconnect_loops()


async def test_a_pairing_that_connected_but_never_finished_says_so(unpaired_server, controller):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    hap_discovery = controller._hap_discoveries[PHYSICAL_ID]

    async def stuck():
        await hap_discovery.connection.ensure_connection()
        await asyncio.sleep(5)

    with (
        patch("majordom_homekit.controller.PAIR_SETUP_TIMEOUT", 1),
        patch.object(hap_discovery, "start_pairing", stuck),
        pytest.raises(DeviceUnreachableError, match="connected but didn't finish the pair setup"),
    ):
        await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)


async def test_pairing_connects_to_the_address_the_accessory_moved_to(unpaired_server, controller):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    hap_discovery = controller._hap_discoveries[PHYSICAL_ID]
    stale_connection = hap_discovery.connection
    old_port = stale_connection.port
    moved = replace(hap_discovery.description, addresses=["127.0.0.2"], port=old_port + 1)
    hap_discovery._update_from_discovery(moved)  # what aiohomekit does on a zeroconf update

    with (
        patch.object(hap_discovery, "start_pairing", AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)

    assert hap_discovery.connection is not stale_connection
    assert (hap_discovery.connection.hosts, hap_discovery.connection.port) == (["127.0.0.2"], old_port + 1)


async def test_a_taken_id_refuses_before_the_pair_setup(unpaired_server, controller):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    taken = DeviceIdTakenError(PHYSICAL_ID, _UUID(int=9), "Other", True)

    with (
        patch.object(controller, "check_device_id", AsyncMock(side_effect=taken)) as check,
        pytest.raises(DeviceIdTakenError),
    ):
        await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)

    check.assert_awaited_once_with(PHYSICAL_ID, ANY)
    assert not server.data.is_paired  # an irreversible setup would have locked the accessory


async def _hub_saves(controller, repository, device: HKDeviceState):
    """What the Hub does with a returned device: save it, then fetch it."""
    async with repository() as repo:
        await repo.save(device)
    await controller.fetch(HKDevice.model_validate(device.model_dump()))


async def test_rolling_back_a_failure_after_the_pair_setup_frees_the_accessory(unpaired_server, controller, repository):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    draft = provisional_device()
    fetch = AsyncMock(side_effect=AccessoryDisconnectedError("gone"))
    with (
        patch.object(IpPairing, "fetch_accessories_and_characteristics", fetch),
        pytest.raises(AccessoryDisconnectedError),
    ):
        await controller.pair_device(controller.discoveries[PHYSICAL_ID], draft, CODE)
    assert server.data.is_paired

    await controller.unpair(
        HKDevice.model_validate(draft.model_dump())
    )  # the Hub's rollback, the draft being all it has

    assert not server.data.is_paired and HK_ID not in controller._aiohomekit.pairings
    device = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)
    await _hub_saves(controller, repository, device)
    assert server.data.is_paired and PHYSICAL_ID not in controller.discoveries


async def test_rolling_back_an_unsaved_pairing_frees_the_accessory(unpaired_server, controller, repository):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    draft = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)

    await controller.unpair(draft)  # the Hub failed to save it

    assert not server.data.is_paired
    device = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)
    await _hub_saves(controller, repository, device)
    assert server.data.is_paired


async def test_rolling_back_an_unreachable_pairing_forgets_it_here(unpaired_server, controller):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    draft = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)
    unreachable = AsyncMock(side_effect=AccessoryDisconnectedError("gone"))

    with patch.object(controller._aiohomekit, "remove_pairing", unreachable), pytest.raises(DeviceUnreachableError):
        await controller.unpair(draft)

    assert PHYSICAL_ID in controller.discoveries


async def test_rolling_back_a_draft_before_the_pair_setup_does_nothing(unpaired_server, controller):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    draft = provisional_device()
    draft.integration_data = HKDeviceIntegrationData()

    await controller.unpair(draft)

    assert not server.data.is_paired


async def test_a_retry_confirms_the_pairing_an_earlier_attempt_left(unpaired_server, controller, repository):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)  # no rollback

    device = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)

    assert device.integration_data.pairing_data["AccessoryPairingID"] == "12:34:56:00:01:0A"
    await _hub_saves(controller, repository, device)
    assert server.data.is_paired


async def test_rolling_back_twice_does_nothing_more(unpaired_server, controller):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    draft = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)
    await controller.unpair(draft)

    await controller.unpair(draft)

    assert not server.data.is_paired


async def _stop_around_the_setup_finish(controller, *, restart: bool, before_load: bool):
    """Makes the controller stop (and start again) while the pair-setup finishes: the accessory is paired by then."""
    hap_discovery = controller._hap_discoveries[PHYSICAL_ID]
    finished = hap_discovery._pairing_finished_callback

    async def restart_around(pairing_data):
        if before_load:
            await controller.stop()
        await finished(pairing_data)
        if not before_load:
            await controller.stop()
        if restart:
            await controller.start()

    return patch.object(hap_discovery, "_pairing_finished_callback", restart_around)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("before_load", [True, False])
async def test_a_pairing_that_finishes_after_stop_is_refused_and_undone(
    unpaired_server, controller, repository, restart, before_load
):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    aiohomekit_controller = controller._aiohomekit
    draft = provisional_device()

    with (
        await _stop_around_the_setup_finish(controller, restart=restart, before_load=before_load),
        pytest.raises(ConnectionError),
    ):
        await controller.pair_device(controller.discoveries[PHYSICAL_ID], draft, CODE)

    assert not server.data.is_paired  # the Hub never saved this pairing, so the accessory must not keep it
    assert HK_ID not in aiohomekit_controller.pairings
    assert not _reconnect_loops()
    async with repository() as repo:
        assert await repo.get(physical_id=PHYSICAL_ID, as_=HKDevice) is None


async def test_a_pairing_refused_after_stop_that_cant_be_undone_is_logged(unpaired_server, controller, caplog):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    unreachable = AsyncMock(side_effect=AccessoryDisconnectedError("gone"))

    with (
        await _stop_around_the_setup_finish(controller, restart=False, before_load=True),
        patch.object(controller._aiohomekit, "remove_pairing", unreachable),
        pytest.raises(ConnectionError),
    ):
        await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)

    assert "can't undo" in caplog.text


async def test_pair_device_rejects_wrong_credentials_type(unpaired_server, controller):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    discovery = controller.discoveries[PHYSICAL_ID]
    with pytest.raises(ValueError):
        await controller.pair_device(
            discovery, provisional_device(), ProvidedCredentials(type=CredentialsType.qr, value="x")
        )


async def test_drops_its_discoveries_when_it_stops(unpaired_server, controller):
    server = await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    discovery = controller.discoveries[PHYSICAL_ID]

    await controller.stop()
    assert controller.discoveries == {}
    # a discovery the Hub still holds can't pair through the stopped controller
    with pytest.raises(KeyError):
        await controller.pair_device(discovery, provisional_device(), CODE)
    assert not server.data.is_paired


async def test_stop_cancels_a_discovery_still_being_handled(unpaired_server, controller, output):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    (discovery,) = controller._aiohomekit.discoveries.values()
    output.received_discoveries.clear()

    controller._aiohomekit_did_discover(controller._aiohomekit, discovery)  # aiohomekit's callback, handled in a task
    await controller.stop()
    await asyncio.sleep(0.1)
    assert output.received_discoveries == [] and controller.discoveries == {}


async def test_ignores_a_discovery_aiohomekit_resolves_after_the_stop(unpaired_server, controller, output):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    output.received_discoveries.clear()

    class SlowInfo(MockedAsyncServiceInfo):
        async def async_request(self, *args, **kwargs):
            await asyncio.sleep(0.3)  # the accessory answers late; aiohomekit waits up to 3 s
            return await super().async_request(*args, **kwargs)

    # what aiohomekit spawns, untracked, for a zeroconf update whose records aren't all cached
    transport = controller._aiohomekit._transports[TransportType.IP]
    info = SlowInfo(HAP_TYPE_TCP, f"Testlicht.{HAP_TYPE_TCP}")
    resolving = asyncio.create_task(transport._handle_discovery_service(info))
    await asyncio.sleep(0.05)
    await controller.stop()
    await resolving
    await asyncio.sleep(0.1)
    assert output.received_discoveries == [] and controller.discoveries == {}


async def test_logs_what_fails_in_the_background(controller, output, caplog):
    output.controller_did_receive_events = AsyncMock(side_effect=RuntimeError("the Hub is gone"))
    controller._run_handle_accessory_response(PAIRING_DATA["AccessoryPairingID"], {(1, 9): {"value": True}})
    await _wait_for(lambda: output.controller_did_receive_events.await_count == 1)
    await asyncio.sleep(0)
    assert any(r.name == "majordom_homekit.controller" and "the Hub is gone" in r.getMessage() for r in caplog.records)


def _brightness_parameter() -> HKParameter:
    return HKParameter(
        id=BRIGHTNESS_PARAM_ID,
        name="Brightness",
        data_type="integer",
        unit="plain",
        role="control",
        visibility="user",
        integration_data=HKParameterIntegrationData(type=UUID_ONE, aid=1, iid=10),
    )


def _hk_device(pairing_data) -> HKDevice:
    return HKDevice(
        id=DEVICE_ID,
        physical_id=PHYSICAL_ID,
        name="Testlicht",
        room_id=UUID_ONE,
        transport="IP",
        integration=HomeKitController.slug(),
        manufacturer="lusiardi.de",
        integration_data=HKDeviceIntegrationData(pairing_data=pairing_data, characteristics_cache=None),
    )


async def _stored_keys(repository) -> tuple[Any, bool]:
    """The pairing data and whether a data model is kept in the device's record."""
    async with repository() as repo:
        device = await repo.get(physical_id=PHYSICAL_ID, as_=HKDevice)
    assert device is not None and device.integration_data.pairing_data
    return device.integration_data.pairing_data, device.integration_data.characteristics_cache is not None


async def test_unpairs_a_device(paired_server, controller, output, repository):
    server, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    assert server.data.is_paired

    keys = await _stored_keys(repository)

    await controller.unpair(_hk_device(pairing_data))
    assert not server.data.is_paired
    assert HK_ID not in controller._aiohomekit.pairings
    assert await _stored_keys(repository) == keys  # the Hub alone decides what happens to its record


async def test_keeps_an_accessory_it_cant_reach_to_unpair(paired_server, controller, output, repository):
    server, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    await _cut_off(server, controller._aiohomekit.pairings[HK_ID])  # the bulb broke or went in the bin
    keys = await _stored_keys(repository)

    with patch(CONNECT_TIMEOUT, lambda _: asyncio.timeout(0.3)), pytest.raises(DeviceUnreachableError):
        await controller.unpair(_hk_device(pairing_data))  # the user deletes it in the app

    # the user decides: keep it, and it works again once it's back, or forget it and reset it by hand
    assert HK_ID in controller._aiohomekit.pairings
    assert await _stored_keys(repository) == keys


async def test_unpairs_an_accessory_it_couldnt_reach_once_it_is_back(paired_server, controller, output):
    server, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    with (
        patch.object(IpPairing, "remove_pairing", AsyncMock(side_effect=AccessoryDisconnectedError("gone"))),
        pytest.raises(DeviceUnreachableError),
    ):
        await controller.unpair(_hk_device(pairing_data))

    await controller.unpair(_hk_device(pairing_data))  # the user tries again

    assert not server.data.is_paired


async def test_unpairs_an_accessory_that_no_longer_knows_it(paired_server, controller, output, repository, caplog):
    server, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    pairing = controller._aiohomekit.pairings[HK_ID]
    server.data.remove_peer(PAIRING_DATA["iOSDeviceId"].encode())  # factory-reset: it answers, but not to us
    pairing.connection.transport.close()
    await _wait_for(lambda: not pairing.is_connected)

    keys = await _stored_keys(repository)

    await controller.unpair(_hk_device(pairing_data))  # the user deletes it in the app
    assert "AuthenticationError" in caplog.text
    assert _reconnect_loops() == []
    assert HK_ID not in controller._aiohomekit.pairings
    assert await _stored_keys(repository) == keys


async def test_pairs_again_after_an_unpair(unpaired_server, controller):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    device = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)
    await controller.unpair(device)
    assert controller._characteristics_observers == {}

    (discovery,) = controller._aiohomekit.discoveries.values()
    await controller._async_aiohomekit_did_discover(controller._aiohomekit, discovery)  # offered again
    again = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)
    assert again.physical_id == PHYSICAL_ID  # it keeps its HAP id, so its physical id


async def test_sends_a_command_to_the_device(paired_server, controller, output):
    _, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)

    value = 42
    brightness = _brightness_parameter()

    await controller.send_command(
        DeviceCommand(device_id=DEVICE_ID, parameter_id=BRIGHTNESS_PARAM_ID, value=value),
        _hk_device(pairing_data),
        brightness,
    )
    # device side: the accessory actually took the new brightness
    got = await IpPairing(pairing_data).get_characteristics([CharacteristicKey(1, 10)])
    assert got == {CharacteristicKey(1, 10): {"value": value}}


async def test_a_command_the_device_refuses_fails(paired_server, controller, output):
    _, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)

    with pytest.raises(CommandRejectedError, match="1.10"):
        await controller.send_command(
            DeviceCommand(device_id=DEVICE_ID, parameter_id=BRIGHTNESS_PARAM_ID, value=1000),  # brightness is 0-100
            _hk_device(pairing_data),
            _brightness_parameter(),
        )


async def test_names_a_device_whose_pairing_isnt_loaded(controller):
    device = _hk_device(PAIRING_DATA)  # e.g. its stored pairing failed to load
    with pytest.raises(RuntimeError, match=HK_ID):
        await controller.fetch(device)


async def test_a_command_for_a_device_whose_pairing_isnt_loaded_isnt_found(controller):
    command = DeviceCommand(device_id=DEVICE_ID, parameter_id=BRIGHTNESS_PARAM_ID, value=1)
    with pytest.raises(DeviceNotFoundError):
        await controller.send_command(command, _hk_device(PAIRING_DATA), _brightness_parameter())


async def test_a_command_to_an_accessory_that_doesnt_answer_is_unreachable(paired_server, controller, output):
    _, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    pairing = controller._aiohomekit.pairings[HK_ID]
    command = DeviceCommand(device_id=DEVICE_ID, parameter_id=BRIGHTNESS_PARAM_ID, value=1)

    for error in (AccessoryDisconnectedError("gone"), TimeoutError(), ConnectionResetError()):
        with (
            patch.object(pairing, "put_characteristics", AsyncMock(side_effect=error)),
            pytest.raises(DeviceUnreachableError) as raised,
        ):
            await controller.send_command(command, _hk_device(pairing_data), _brightness_parameter())
        assert raised.value.__cause__ is error


async def test_a_command_the_pairing_keys_are_rejected_for_is_refused(paired_server, controller, output):
    _, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    pairing = controller._aiohomekit.pairings[HK_ID]
    command = DeviceCommand(device_id=DEVICE_ID, parameter_id=BRIGHTNESS_PARAM_ID, value=1)

    with (
        patch.object(pairing, "put_characteristics", AsyncMock(side_effect=AuthenticationError("no"))),
        pytest.raises(CommandRejectedError, match="pair the device again"),
    ):
        await controller.send_command(command, _hk_device(pairing_data), _brightness_parameter())


async def test_reports_the_good_values_of_a_batch_with_a_bad_status(controller, output, caplog):
    await controller._handle_accessory_response(
        PAIRING_DATA["AccessoryPairingID"], {(1, 9): {"value": True}, (1, 10): {"status": -70402}}
    )
    assert [(e.parameter_id, e.value) for e in output.events] == [(ON_PARAM_ID, True)]
    assert '"1.10"' in caplog.text


async def test_reports_device_state_as_events_on_connect(paired_server, controller, output):
    # The device -> Hub reporting path: on connecting to a paired accessory the controller
    # reads its characteristics and reports each as a DeviceParameterChange. (This is what the
    # Hub's e2e test_events actually exercises — it uses value == the initial, so it never
    # distinguished a pushed change; the mock accessory server doesn't deliver async pushes
    # to the observer in-process. The reporting *channel* is what matters and is covered here.)
    _, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)

    await _wait_for(lambda: any(e.parameter_id == ON_PARAM_ID for e in output.events))
    on_events = [e for e in output.events if e.parameter_id == ON_PARAM_ID]
    assert on_events[-1].value is False  # the accessory's ON characteristic starts False


async def test_reports_an_accessory_connected_only_once_it_answers(paired_server, controller, output):
    server, _ = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    await _cut_off(server, controller._aiohomekit.pairings[HK_ID])
    await controller._set_availability(PHYSICAL_ID, False)  # what the availability poll reports within 30 s
    output.connected_devices.clear()

    (discovery,) = controller._aiohomekit.discoveries.values()
    with patch(CONNECT_TIMEOUT, lambda _: asyncio.timeout(0.3)), pytest.raises(AccessoryDisconnectedError):
        await controller._async_aiohomekit_did_discover(controller._aiohomekit, discovery)  # its mDNS answers on
    assert PHYSICAL_ID not in output.connected_devices


async def test_reports_a_pushed_change_once_however_often_rediscovered(paired_server, controller, output):
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    (discovery,) = controller._aiohomekit.discoveries.values()
    for _ in range(3):  # each zeroconf update of the accessory (s#, c#, address) reports it again
        await controller._async_aiohomekit_did_discover(controller._aiohomekit, discovery)

    pairing = controller._aiohomekit.pairings[HK_ID]
    pairing._callback_characteristic_changed({CharacteristicKey(1, 9): {"value": True}})  # what a push from it runs
    await _wait_for(lambda: any(e.parameter_id == ON_PARAM_ID and e.value is True for e in output.events))
    await asyncio.sleep(0.1)
    assert [e.value for e in output.events if e.parameter_id == ON_PARAM_ID].count(True) == 1


async def test_saves_the_data_model_but_no_parameters(paired_server, controller, output, repository):
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    accessories = controller._aiohomekit.pairings[HK_ID].accessories_state
    # aiohomekit saves it on every newer c# of the accessory, e.g. after each start
    await controller.hk_char_storage.save(HK_ID, accessories)

    async with repository() as repo:
        device = await repo.state(physical_id=PHYSICAL_ID, as_=HKDeviceState)
    assert device is not None and device.integration_data.characteristics_cache
    assert device.parameters == []  # fetch's to return, the Hub's to save


async def test_storage_deletes_nothing(paired_server, controller, output, repository):
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    keys = await _stored_keys(repository)

    # aiohomekit deletes them on any unpair, also one that didn't reach the accessory
    await controller.hk_char_storage.delete(HK_ID)
    await controller.hk_pairing_data_storage.delete(HK_ID)

    assert await _stored_keys(repository) == keys


async def _update_firmware(server, pairing):
    """The accessory gains a characteristic and advertises a higher c#, as after a firmware update."""
    lightbulb = server.accessories[0].services.first(service_type=ServicesTypes.LIGHTBULB)
    hue = lightbulb.add_char(CharacteristicsTypes.HUE, value=0)
    pairing.process_description_update(replace(pairing.description, config_num=pairing.config_num + 1))
    return CharacteristicKey(1, hue.iid), uuid5(PHYSICAL_ID, f"1.{hue.iid}")


async def test_a_higher_config_number_refreshes_the_data_model_and_resubscribes(
    paired_server, controller, output, repository
):
    server, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    pairing = controller._aiohomekit.pairings[HK_ID]
    output.events.clear()

    with patch.object(pairing, "subscribe_characteristics", wraps=pairing.subscribe_characteristics) as subscribe:
        hue_key, hue_param_id = await _update_firmware(server, pairing)
        await _wait_for(lambda: any(e.parameter_id == hue_param_id for e in output.events))

    # still subscribed to what it was, and now to what it gained
    assert hue_key in subscribe.await_args_list[-1].args[0]
    assert CharacteristicKey(1, 9) in subscribe.await_args_list[-1].args[0]
    async with repository() as repo:
        device = await repo.state(physical_id=PHYSICAL_ID, as_=HKDeviceState)
    assert device is not None and device.parameters == []  # the data model only: the parameters are fetch's
    assert (cache := device.integration_data.characteristics_cache)
    assert hue_key.iid in {c.iid for s in cache.accessories[0].services for c in s.characteristics}
    state = await controller.fetch(_hk_device(pairing_data))
    assert state is not None and hue_param_id in {p.id for p in state.parameters}


async def test_a_firmware_update_unsubscribes_what_the_accessory_dropped(paired_server, controller, output):
    server, _ = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    pairing = controller._aiohomekit.pairings[HK_ID]
    lightbulb = server.accessories[0].services.first(service_type=ServicesTypes.LIGHTBULB)
    brightness = lightbulb.characteristics.first(char_types=[CharacteristicsTypes.BRIGHTNESS])
    lightbulb.characteristics._characteristics.remove(brightness)  # aiohomekit's model can only grow
    lightbulb.characteristics._iid_to_characteristic.pop(brightness.iid)

    with patch.object(pairing, "unsubscribe_characteristics", wraps=pairing.unsubscribe_characteristics) as unsubscribe:
        pairing.process_description_update(replace(pairing.description, config_num=pairing.config_num + 1))
        await _wait_for(lambda: unsubscribe.await_count)

    assert CharacteristicKey(1, brightness.iid) in unsubscribe.await_args_list[-1].args[0]


async def test_a_config_change_after_the_stop_does_nothing(paired_server, controller, output):
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    await controller.stop()
    output.events.clear()

    controller._run_config_did_change(HK_ID, 2)
    await asyncio.sleep(0.1)

    assert output.events == []


async def test_fetch_returns_the_device_state(paired_accessory, controller, output, repository):
    # Not advertised: aiohomekit loads stored pairings without connecting, so this read fetches the data model first
    _, pairing_data = paired_accessory
    state = await controller.fetch(_hk_device(pairing_data))

    assert state is not None and state.id == DEVICE_ID and state.available
    assert state.integration_data.pairing_data
    assert state.integration_data.pairing_data["AccessoryLTPK"] == pairing_data["AccessoryLTPK"]
    assert state.integration_data.characteristics_cache
    values = {p.id: p.value for p in state.parameters}
    assert values[ON_PARAM_ID] is False and values[BRIGHTNESS_PARAM_ID] == 0
    assert state.parameters[0].integration_data.aid == 1
    # nothing reported nor saved: the Hub keeps what fetch returns and tells what changed
    assert output.events == [] and output.connected_devices == []
    async with repository() as repo:
        stored = await repo.state(physical_id=PHYSICAL_ID, as_=HKDeviceState)
    assert stored is not None and stored.parameters == []


async def test_fetch_returns_none_when_the_device_doesnt_answer(paired_accessory, controller, output):
    server, pairing_data = paired_accessory
    server.shutdown()
    server.server_close()

    with patch(CONNECT_TIMEOUT, lambda _: asyncio.timeout(0.3)):
        assert await controller.fetch(_hk_device(pairing_data)) is None


async def test_fetch_after_pairing_subscribes_once(unpaired_server, controller, output):
    await unpaired_server()
    await _wait_for(lambda: PHYSICAL_ID in controller.discoveries)
    device = await controller.pair_device(controller.discoveries[PHYSICAL_ID], provisional_device(), CODE)
    pairing = controller._aiohomekit.pairings[HK_ID]
    assert pairing not in controller._characteristics_observers  # pair_device reports nothing, so it observes nothing

    with patch.object(pairing, "subscribe_characteristics", wraps=pairing.subscribe_characteristics) as subscribe:
        await controller.fetch(device)
        state = await controller.fetch(device)  # idempotent

    assert subscribe.await_count == 1
    assert pairing in controller._characteristics_observers
    assert output.connected_devices == []  # the Hub fired the connect itself
    assert state is not None and {p.id: p.value for p in state.parameters}[ON_PARAM_ID] is False


async def test_identify(paired_server, controller, output):
    _, pairing_data = paired_server
    await _wait_for(lambda: PHYSICAL_ID in output.connected_devices)
    # smoke: identify reaches the accessory without error
    await controller.identify(_hk_device(pairing_data))
    await controller.identify(_hk_device(pairing_data), seconds=20)
