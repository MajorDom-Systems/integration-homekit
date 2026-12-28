import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
from typing import Any, override
from uuid import UUID

from aiohomekit.controller.abstract import (
    AbstractController,
    AbstractDiscovery,
    AbstractPairing,
)
from aiohomekit.controller.abstract.discovery import FinishPairing
from aiohomekit.controller.relay import Controller as AioHomeKitController
from aiohomekit.controller.relay import controller as controller_module
from aiohomekit.controller.zeroconf.ip.discovery import IpDiscovery
from aiohomekit.exceptions import AccessoryDisconnectedError, AccessoryNotFoundError, AuthenticationError
from aiohomekit.model.characteristics import CharacteristicKey
from aiohomekit.model.characteristics.characteristic_key import CharacteristicKeyValue
from aiohomekit.model.characteristics.permissions import CharacteristicPermissions
from aiohomekit.model.typed_dicts import HKDeviceID, PairingData, Response
from majordom_integration_sdk import (
    CommandRejectedError,
    DeviceNotFoundError,
    DeviceRepositoryProtocol,
    DeviceUnreachableError,
    NoSettings,
    Platform,
)
from majordom_integration_sdk.capabilities import ZEROCONF
from majordom_integration_sdk.controller import (
    AbstractController as MajorDomController,  # avoid collision with aiohomekit
)
from majordom_integration_sdk.schemas.base import NonEmptyStr
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import (
    CredentialsType,
    Discovery,
    ProductIdentity,
    ProvidedCredentials,
)
from majordom_integration_sdk.schemas.event import DeviceParameterChange

from .characteristics_storage import (
    HKCharacteristicsStorageMajorDom,
    fill_from_accessories_state,
    parameters_from_accessories_state,
)
from .homekit_spec import CATEGORIES
from .mapper import HKMajorDomMapper
from .models import HKDevice, HKDeviceIntegrationData, HKDeviceState, HKParameter
from .pairings_storage import HKPairingsStorageMajorDom

logger = logging.getLogger(__name__)

PAIR_SETUP_TIMEOUT = 30  # seconds for each pair-setup step: SRP takes several on a slow accessory MCU
FETCH_TIMEOUT = 30  # seconds
UNREACHABLE_ERRORS = (AccessoryDisconnectedError, AccessoryNotFoundError, TimeoutError)

# TODO: make a better way to pass this
controller_module.BLE_TRANSPORT_SUPPORTED = False
controller_module.COAP_TRANSPORT_SUPPORTED = False
controller_module.IP_TRANSPORT_SUPPORTED = True

# TODO: what are Accessory.needs_polling chars? handle them


class HomeKitController(MajorDomController[HKDevice, HKParameter, Any, HKDeviceState]):
    """Bridges the Hub to HomeKit (HAP) accessories over IP via aiohomekit.

    aiohomekit owns the HAP protocol, discovery, pairing crypto, and the live connection;
    this controller adapts it to the Hub's AbstractController contract and persists HomeKit
    state in the Hub DB through the two storage adapters. See readme.md.
    """

    def __init__(self, platform: Platform, *, settings: NoSettings | None = None):
        super().__init__(platform, settings=settings)
        # A single mapper, wired with the framework's UUID generators, is shared with both
        # storage adapters so every HAP id maps to the same MajorDom UUID everywhere.
        self.mapper = HKMajorDomMapper(device_uuid=self.device_uuid, parameter_uuid=self.parameter_uuid)
        self._storage_lock = asyncio.Lock()
        self.hk_char_storage = HKCharacteristicsStorageMajorDom(self._storage_repository, self.mapper)
        self.hk_pairing_data_storage = HKPairingsStorageMajorDom(self._storage_repository, self.mapper)
        self._majordom_discoveries: dict[UUID, Discovery] = dict()
        self._hap_discoveries: dict[UUID, AbstractDiscovery] = dict()
        self._availability: dict[UUID, bool] = dict()  # physical_id -> last signalled availability
        # Each pairing observed once, however often it's rediscovered; a re-paired accessory gets a new pairing
        self._characteristics_observers: dict[AbstractPairing, Callable[[], None]] = dict()
        self._subscribed: dict[AbstractPairing, set[CharacteristicKey]] = dict()  # what each pairing's events cover
        self._aiohomekit_controller: AioHomeKitController | None = None
        self._availability_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()  # what aiohomekit's callbacks handle in the background
        self._run: object | None = None  # from start() to stop(): a pairing finishing in another run adopts nothing

    # -------------------------------------------------------------------------
    # AbstractController interface
    # -------------------------------------------------------------------------

    name = "HomeKit"
    needs = [ZEROCONF]  # aiohomekit browses with the runtime's zeroconf

    @property
    def discoveries(self) -> dict[UUID, Discovery]:
        return self._majordom_discoveries

    # device_type / parameter_type let the Hub deserialize into our typed subclasses.

    @property
    @override
    def device_type(self) -> type[HKDevice]:
        return HKDevice

    @property
    @override
    def parameter_type(self) -> type[HKParameter]:
        return HKParameter

    @property
    @override
    def device_state_type(self) -> type[HKDeviceState]:
        return HKDeviceState

    # -------------------------------------------------------------------------
    # Lifecycle
    # -------------------------------------------------------------------------

    async def start(self):
        self._run = object()
        # aiohomekit already registers the `_hap._tcp` mDNS browser itself (given our
        # shared AsyncZeroconf below), so we don't register it on the zeroconf peripheral here.

        # TODO: BLE discovery and pairing (aiohomekit supports it; the hub only wires IP for now)

        zeroconf = self.peripherals.instance(ZEROCONF)
        # aiohomekit would open one of its own, never closed
        if zeroconf is None or (async_zeroconf := zeroconf.async_zeroconf) is None:
            raise RuntimeError("zeroconf isn't running")
        self._aiohomekit_controller = AioHomeKitController(
            zeroconf_instance=async_zeroconf,
            char_cache=self.hk_char_storage,
            pairing_data_storage=self.hk_pairing_data_storage,
        )
        self._aiohomekit_controller.on_discovery(self._aiohomekit_did_discover)
        await self._aiohomekit_controller.start()

        # aiohomekit only pushes "became available"; it never pushes "became unavailable"
        # (see AbstractPairing.add_observer_for_availability). So we poll each paired
        # accessory's connection state to catch both directions — mid-session drops and
        # reconnects — and reconcile it through _set_availability.
        self._availability_task = asyncio.create_task(self._availability_loop())

    async def stop(self):
        self._run = None
        for task in self._tasks:
            task.cancel()
        if self._availability_task:
            self._availability_task.cancel()
            self._availability_task = None
        self._majordom_discoveries.clear()
        self._hap_discoveries.clear()
        self._availability.clear()
        for stop_observing in self._characteristics_observers.values():
            stop_observing()
        self._characteristics_observers.clear()
        self._subscribed.clear()
        if aiohomekit_controller := self._aiohomekit_controller:
            self._aiohomekit_controller = None
            await aiohomekit_controller.stop()

    @property
    def _aiohomekit(self) -> AioHomeKitController:
        if self._aiohomekit_controller is None:
            raise RuntimeError(f"{self.name} isn't running")
        return self._aiohomekit_controller

    # -------------------------------------------------------------------------
    # Public device operations (Hub -> device)
    # -------------------------------------------------------------------------

    async def pair_device(
        self, discovery: Discovery, draft: HKDeviceState, credentials: ProvidedCredentials | None
    ) -> HKDeviceState:
        if not credentials or credentials.type not in discovery.expected_credentials_options:
            raise ValueError(
                f"Credentials type {credentials.type if credentials else None!r} is not one of the "
                f"types this discovery advertised: {discovery.expected_credentials_options}"
            )

        hap_discovery = self._hap_discoveries[discovery.id]
        hk_id = hap_discovery.description.id.lower()
        # The HAP id is the physical id (see the mapper), and the accessory refuses a new pair-setup until its
        # pairing is removed, so a taken id has to be known before the setup
        draft.physical_id = self.mapper.hap_id_to_uuid(hk_id)
        await self.check_device_id(draft.physical_id, draft)
        # A picked record may carry the data of an earlier pairing: it isn't this one to undo
        draft.integration_data = HKDeviceIntegrationData()

        run = self._run
        aiohomekit = self._aiohomekit  # a stop drops it from the controller, and what it started needs undoing
        pairing_data: PairingData | None = None
        try:
            # A retry may find the pairing an earlier attempt left (no rollback reached it): confirmed, not set up again
            if pairing := aiohomekit.pairings.get(hk_id):
                draft.integration_data.pairing_data = pairing.pairing_data
            else:
                finish_pairing = await self._start_pairing(hap_discovery)
                self._refuse_if_stopped(run)
                # TODO: check if pairing steps need to be split
                try:
                    async with asyncio.timeout(PAIR_SETUP_TIMEOUT):
                        pairing_data = await finish_pairing(str(credentials.value or ""))
                finally:
                    # Even when it fails past the setup (it fetches too): the Hub's rollback, unpair(draft), then
                    # removes the pairing from the accessory, which refuses a new setup until then
                    if pairing := aiohomekit.pairings.get(hk_id):
                        draft.integration_data.pairing_data = pairing.pairing_data
            self._refuse_if_stopped(run)
            # aiohomekit saves through the storages only what has a row, and the draft has none yet
            pairing = aiohomekit.pairings[hk_id]
            await pairing.fetch_accessories_and_characteristics()
            self._refuse_if_stopped(run)
        except BaseException:
            if not self._is_current(run):  # nobody is left to roll it back: the Hub never saved it
                await self._undo_pairing(aiohomekit, hk_id, pairing_data)
            raise
        fill_from_accessories_state(draft, pairing.accessories_state, self.mapper)  # the parameters are fetch's
        draft.available = True  # it just answered; the Hub signals the connect after saving
        self._availability[draft.physical_id] = True
        return draft  # still offered until the Hub saves it and fetches it: a rolled back one pairs again

    async def _start_pairing(self, hap_discovery: AbstractDiscovery) -> FinishPairing:
        # aiohomekit updates the description on a zeroconf change, but its connection keeps
        # the address it was built with
        if isinstance(hap_discovery, IpDiscovery) and not self._connects_to_description(hap_discovery):
            logger.info(f"{hap_discovery!r} moved: connecting to its current address")
            await self._rebuild_connection(hap_discovery)
        try:
            async with asyncio.timeout(PAIR_SETUP_TIMEOUT):
                return await hap_discovery.start_pairing()
        except (TimeoutError, OSError, AccessoryDisconnectedError) as error:
            reason = self._describe_connection_failure(hap_discovery)
            if isinstance(hap_discovery, IpDiscovery):
                await self._rebuild_connection(hap_discovery)  # its connector would keep retrying on its own
            raise DeviceUnreachableError(reason) from error

    @staticmethod
    def _connects_to_description(hap_discovery: IpDiscovery) -> bool:
        connection, description = hap_discovery.connection, hap_discovery.description
        return connection.hosts == description.addresses and connection.port == description.port

    @staticmethod
    async def _rebuild_connection(hap_discovery: IpDiscovery):
        await hap_discovery.connection.close()
        hap_discovery.setup()

    @staticmethod
    def _describe_connection_failure(hap_discovery: AbstractDiscovery) -> str:
        description = hap_discovery.description
        name = f'"{description.name}"'
        if not isinstance(hap_discovery, IpDiscovery):
            return f"{name} didn't answer the pairing"
        connection = hap_discovery.connection
        address = f"{', '.join(connection.hosts)} port {connection.port}"
        if connection.is_connected:
            return f"{name} at {address} connected but didn't finish the pair setup in {PAIR_SETUP_TIMEOUT} s"
        cause = repr(connection.last_connector_error) if connection.last_connector_error else "no answer"
        return f"Can't connect to {name} at {address}: {cause}"

    async def unpair(self, device: HKDevice):
        # Also the Hub's rollback of a failed or unsaved pairing: its draft may stop before the pair-setup, then
        # there is nothing on the accessory
        if not (pairing_data := device.integration_data.pairing_data):
            self._availability.pop(device.physical_id, None)
            return
        aiohomekit = self._aiohomekit
        # aiohomekit drops its pairing on any unpair, also one that didn't reach the accessory: the device's own data
        # brings it back, and an accessory unpaired already refuses it
        loaded = aiohomekit.pairings.get(device.hk_id)
        pairing = loaded or await aiohomekit.load_pairing(pairing_data)
        try:
            await aiohomekit.remove_pairing(device.hk_id)
        except AuthenticationError as error:  # a reset accessory, or one unpaired already, holds no pairing with us
            logger.info(f'"{device.name}" holds no pairing with {self.name} any more: {error!r}')
        except (AccessoryDisconnectedError, AccessoryNotFoundError) as error:
            # Still paired: kept as it was, the user decides whether to keep it or forget it and reset it by hand
            if loaded:
                await aiohomekit.load_pairing(loaded.pairing_data)
            raise DeviceUnreachableError(f'"{device.name}" is unreachable to unpair') from error
        finally:
            # aiohomekit drops the pairing before it reaches the accessory, and leaves a failed one reconnecting
            if pairing:
                if stop_observing := self._characteristics_observers.pop(pairing, None):
                    stop_observing()
                self._subscribed.pop(pairing, None)
                await pairing.shutdown()
            self._availability.pop(device.physical_id, None)  # paired again, it keeps its HAP id, so its physical id

    def _refuse_if_stopped(self, run: object | None):
        """A pairing that finishes after stop() takes nothing, also once HomeKit runs again (that run may have other
        settings): the next start() loads what the Hub saved anew."""
        if not self._is_current(run):
            raise ConnectionError(f"{self.name} stopped while pairing")

    def _is_current(self, run: object | None) -> bool:
        return run is not None and run is self._run

    async def _undo_pairing(
        self, aiohomekit: AioHomeKitController, hk_id: HKDeviceID, pairing_data: PairingData | None
    ):
        """Remove from the accessory what a refused pairing set up: it refuses a new setup until then."""
        try:
            # A stop drops the pairings, also the one finished in it: the setup's own data brings it back
            if hk_id not in aiohomekit.pairings and pairing_data:
                await aiohomekit.load_pairing(pairing_data)
            if hk_id in aiohomekit.pairings:
                await aiohomekit.remove_pairing(hk_id)  # also cleans up the storage and the session
        except Exception as error:
            logger.warning(
                f"{self.name} can't undo the pairing with {hk_id} that finished after it stopped, "
                f"so the accessory may need a reset before it pairs again: {error!r}"
            )

    async def identify(self, device: HKDevice, seconds: int = 5):
        """However long the accessory does it for: HomeKit's identify characteristic takes no time."""
        await self._aiohomekit.identify(device.hk_id)

    async def fetch(self, device: HKDevice) -> HKDeviceState | None:
        # The Hub saved it (it fetches only then): it is offered no more
        self._hap_discoveries.pop(device.physical_id, None)
        self._majordom_discoveries.pop(device.physical_id, None)
        if not (pairing := self._aiohomekit.pairings.get(device.hk_id)):
            raise RuntimeError(
                f"Unexpected Error: Pairing {device.hk_id} for '{device.id}' aka '{device.name}' not found"
            )
        try:
            async with asyncio.timeout(FETCH_TIMEOUT):
                # aiohomekit loads a stored pairing without connecting; without a cached data model this fetches it
                await pairing.fetch_accessories_and_characteristics()
                # subscribes only if this pairing isn't observed yet (aiohomekit re-subscribes after a reconnect by
                # itself)
                await self._observe_characteristics(pairing)
                values = await pairing.get_characteristics(
                    self._get_all_characteristics_keys(pairing, {CharacteristicPermissions.paired_read})
                )
        except UNREACHABLE_ERRORS:
            return None
        self._availability[device.physical_id] = True  # the Hub signals the connect from what this returns
        parameters = parameters_from_accessories_state(
            device.physical_id, pairing.accessories_state, values, self.mapper
        )
        state = HKDeviceState.model_validate({**device.model_dump(), "parameters": parameters, "available": True})
        state.integration_data.pairing_data = pairing.pairing_data  # with the address it was last found at
        fill_from_accessories_state(state, pairing.accessories_state, self.mapper)
        return state

    async def send_command(self, command: DeviceCommand, device: HKDevice, parameter: HKParameter):
        hk_value = self.mapper.mj_value_to_hap(command.value)

        pairing = self._aiohomekit.pairings.get(device.hk_id)

        if not pairing:
            raise DeviceNotFoundError(f'"{device.name}" has no pairing with {self.name}')

        key = CharacteristicKey(parameter.integration_data.aid, parameter.integration_data.iid)
        try:
            response = await pairing.put_characteristics([CharacteristicKeyValue(*key, hk_value)])
        except (*UNREACHABLE_ERRORS, OSError) as error:
            raise DeviceUnreachableError(f'"{device.name}" didn\'t answer') from error
        except AuthenticationError as error:
            raise CommandRejectedError("Pairing rejected, pair the device again") from error
        # A status comes back only for what failed: the written value reaches the Hub as an event
        if (failure := response.get(key)) and failure["status"] != 0:
            raise CommandRejectedError(
                f'{device.name} refused {command.value!r} for characteristic "{key.aid}.{key.iid}": '
                f'status "{failure["status"]}", description: {failure.get("description", "none")}'
            )

    # -------------------------------------------------------------------------
    # Device -> Hub: discovery (aiohomekit delegate)
    # -------------------------------------------------------------------------

    def _aiohomekit_did_discover(self, controller: AbstractController, hk_discovery: AbstractDiscovery):
        self._run_in_background(self._async_aiohomekit_did_discover(controller, hk_discovery))

    async def _async_aiohomekit_did_discover(self, controller: AbstractController, hk_discovery: AbstractDiscovery):
        # Already paired to us -> a reconnect, not a new discovery.
        if hk_discovery.description.id in controller.pairings:
            logger.debug(f"{self.name} Discovered paired device...")
            await self._handle_connected_pairing(hk_discovery.description.id)
            return

        # Paired to some other controller -> can't offer for pairing here.
        if hk_discovery.paired:
            # TODO: handle this case
            # If device supports only one controller, show as unreachable (requires unpairing)
            # Some protocols support multiple controllers (like Matter, some HomeKit, Zigbee green with hacks, etc.)
            # In this case, accessory might need to be put in pairing mode using the first
            # controller to allow a second pairing with this controller
            logger.info(f'Device "{hk_discovery.description.name}" is paired to another controller')
            return

        # A new, unpaired accessory -> surface it as a discovery.
        logger.info(f"{self.name} Discovered new device...")
        desc = hk_discovery.description
        discovery_uuid = self.mapper.hap_id_to_uuid(hk_discovery.description.id)
        mj_discovery_info = Discovery(
            # technical
            id=discovery_uuid,
            integration=NonEmptyStr(self.key),
            expected_credentials_options=[CredentialsType.code.with_mask("DDD-DD-DDD")],
            expiration=None,  # TODO:
            # UX
            transport=NonEmptyStr("IP"),
            device_name=desc.name,
            device_manufacturer=None,  # looks like it needs device to be paired first
            device_category=CATEGORIES.get(desc.category),
            device_icon=None,  # will be implemented later
            # device_model_id = None,
            product=ProductIdentity(namespace="homekit", model=desc.model or None),
        )
        self._hap_discoveries[discovery_uuid] = hk_discovery
        self._majordom_discoveries[discovery_uuid] = mj_discovery_info
        await self.output.controller_did_receive_discovery(self, mj_discovery_info)

        # TODO: dismiss Discovery if discovery disapperd or expired

    # -------------------------------------------------------------------------
    # Device -> Hub: parameter events & availability
    # -------------------------------------------------------------------------

    def _run_handle_accessory_response(self, hk_device_id: HKDeviceID, responses: Response):
        self._run_in_background(self._handle_accessory_response(hk_device_id, responses))

    async def _handle_accessory_response(self, hk_device_id: HKDeviceID, responses: Response):
        # TODO: review, test
        parameter_changed_events = []
        for (aid, iid), response in responses.items():
            if "value" in response:
                hk_value = response["value"]
                physical_id = self.mapper.hap_id_to_uuid(hk_device_id)
                device_parameter_id = self.mapper.hap_iid_to_param_uuid(hk_device_id, aid, iid)
                parameter_changed_events.append(
                    DeviceParameterChange(
                        physical_id=physical_id,
                        parameter_id=device_parameter_id,
                        value=hk_value,  # TODO: self.mapper.hap_value_to_mj(pairing.characteristic_for_key((aid, iid)))
                    )
                )
            if "status" in response and response["status"] != 0:
                # the other values of the batch still count
                logger.warning(
                    f'Something\'s wrong with characteristic "{aid}.{iid}": '
                    f'status "{response["status"]}", description: {response.get("description", "none")}'
                )

        await self.output.controller_did_receive_events(self, parameter_changed_events)

    async def _set_availability(self, physical_id: UUID, available: bool):
        """Single funnel for availability transitions — dedupes so the Hub is only told on an
        actual change, and translates it into the framework's connect / lose callbacks."""
        if self._availability.get(physical_id) == available:
            return
        self._availability[physical_id] = available
        if available:
            await self.output.controller_did_connect_device(self, physical_id=physical_id)
        else:
            await self.output.controller_did_lose_device(self, physical_id=physical_id)

    async def _availability_loop(self, interval: float = 30):
        while True:
            await asyncio.sleep(interval)
            try:
                for hk_id, pairing in list(self._aiohomekit.pairings.items()):
                    await self._set_availability(self.mapper.hap_id_to_uuid(hk_id), pairing.is_available)
            except Exception:
                logger.exception(f"{self.name} availability poll failed")

    # -------------------------------------------------------------------------
    # Private helpers: connection setup
    # -------------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _storage_repository(self) -> AsyncIterator[DeviceRepositoryProtocol]:
        # Both storages rewrite the whole integration_data (pairing data, data model); aiohomekit saves the data
        # model from a task of its own while pair_device saves the pairing, so one at a time or one drops the other
        async with self._storage_lock, self.platform.device_repository(self) as repository:
            yield repository

    async def _handle_connected_pairing(self, pairing_id: HKDeviceID, resubscribe: bool = False):
        pairing = self._aiohomekit.pairings[pairing_id.lower()]
        # aiohomekit loads a stored pairing without connecting; without a cached data model this fetches it
        await pairing.fetch_accessories_and_characteristics()
        # subscribe to events
        await self._observe_characteristics(pairing, resubscribe)
        # update state
        state = await pairing.get_characteristics(
            self._get_all_characteristics_keys(pairing, {CharacteristicPermissions.paired_read})
        )
        # Only a read reached it: the cached data model and its mDNS records answer while it's off or hung
        await self._set_availability(self.mapper.hap_id_to_uuid(pairing_id), True)
        await self._handle_accessory_response(pairing_id, state)

    async def _observe_characteristics(self, pairing: AbstractPairing, resubscribe: bool = False):
        if pairing in self._characteristics_observers:
            if not resubscribe:
                return
        else:
            stop_observing_characteristics = pairing.add_observer_for_characteristics(
                self._run_handle_accessory_response
            )
            stop_observing_config = pairing.add_observer_for_config(self._run_config_did_change)

            def stop_observing():
                stop_observing_characteristics()
                stop_observing_config()

            self._characteristics_observers[pairing] = stop_observing

        # NOTE: intentionally NOT using pairing.add_observer_for_availability. In aiohomekit that
        # observer (`_callback_availability_changed`) is only ever fired with True — on (re)connect,
        # across IP/BLE/CoAP. A dropped connection (`_connection_lost`) silently clears the transport
        # and starts a reconnector without notifying, so the observer would surface "came back" but
        # never "went away". `pairing.is_available` (== connection.is_connected) DOES flip both ways,
        # so `_availability_loop` polls it as the single source of truth. If you ever wire the
        # observer, keep it only as a *supplement* for faster up-detection — never as the sole
        # availability signal, or devices will appear stuck online after they drop.

        events = set(self._get_all_characteristics_keys(pairing, {CharacteristicPermissions.events}))
        if resubscribe and events == self._subscribed.get(pairing):
            return  # a new c# that left the events as they were, e.g. the first one after a pairing
        # aiohomekit re-subscribes after each reconnect to everything subscribed, so what a new data model dropped
        # has to be unsubscribed or it stays on that list
        if dropped := self._subscribed.get(pairing, set()) - events:
            await pairing.unsubscribe_characteristics(dropped)
        self._subscribed[pairing] = events
        response = await pairing.subscribe_characteristics(events)
        await self._handle_accessory_response(pairing.id, response)

    def _run_config_did_change(self, hk_device_id: HKDeviceID, config_num: int):
        self._run_in_background(self._handle_config_change(hk_device_id))

    async def _handle_config_change(self, hk_device_id: HKDeviceID):
        """The accessory advertised a higher c# (after a firmware update) and aiohomekit fetched its new data model."""
        pairing_id = hk_device_id.lower()
        if self._aiohomekit_controller is None or pairing_id not in self._aiohomekit.pairings:
            return
        # aiohomekit saves it from a task of its own, maybe after the values below reach the Hub for the new parameters
        await self.hk_char_storage.save(pairing_id, self._aiohomekit.pairings[pairing_id].accessories_state)
        async with asyncio.timeout(FETCH_TIMEOUT):
            await self._handle_connected_pairing(pairing_id, resubscribe=True)

    def _run_in_background(self, coroutine: Coroutine[Any, Any, None]):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)  # kept until it ends, so it isn't collected mid-run and stop() cancels it
        task.add_done_callback(self._background_task_did_end)

    def _background_task_did_end(self, task: asyncio.Task[None]):
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.error(f"{self.name} failed in the background: {error!r}", exc_info=error)

    def _get_all_characteristics_keys(
        self, pairing: AbstractPairing, perms: set[CharacteristicPermissions]
    ) -> Iterable[CharacteristicKey]:
        for accessory in pairing.accessories_state.accessories:
            for service in accessory.services:
                for characteristic in service.characteristics:
                    if perms.issubset(characteristic.perms):
                        yield CharacteristicKey(accessory.aid, characteristic.iid)
