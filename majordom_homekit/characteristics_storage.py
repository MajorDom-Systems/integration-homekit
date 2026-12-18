"""
HomeKit-specific storage adapter.
TLDR;
aiohomekit manages pairing and characteristics data internally, but delegates persistence to a
pluggable storage interface.
This class implements that interface on top of MajorDom's DeviceRepository, so HomeKit state is
stored in the Hub's database.
"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import UUID

from aiohomekit.model.accessories import AccessoriesState
from aiohomekit.model.characteristics import CharacteristicKey
from aiohomekit.model.typed_dicts import HKDeviceID, Response
from aiohomekit.storage.characteristics_storage import CharacteristicsStorageProtocol
from majordom_integration_sdk.repository import DeviceRepositoryProtocol
from majordom_integration_sdk.schemas.device import ProductIdentity

from .mapper import HKMajorDomMapper
from .models import HKDevice, HKDeviceIntegrationData, HKParameterState


def fill_from_accessories_state(device: HKDevice, item: AccessoriesState, mapper: HKMajorDomMapper):
    if not device.integration_data:
        device.integration_data = HKDeviceIntegrationData()

    # fill only the unique data from AccessoryState that isn't already passed from
    # Discovery or DeviceCreate by the core
    # TODO: check these values with real devices

    accessory = item.accessories[0]  # TODO: add later support for multiple accessories
    device.manufacturer = accessory.manufacturer
    # Manufacturer-provided, read-only description — the HAP accessory model.
    device.description = getattr(accessory, "model", None)
    device.product = ProductIdentity(namespace="homekit", model=device.description, manufacturer=device.manufacturer)
    device.integration_data.characteristics_cache = item


def parameters_from_accessories_state(
    physical_id: UUID, item: AccessoriesState, values: Response, mapper: HKMajorDomMapper
) -> list[HKParameterState]:
    """All homekit characteristics as majordom parameters, valued as read: one not read has none, so the Hub keeps
    its last known value."""
    parameters = []
    for accessory in item.accessories:
        for service in accessory.services:
            for characteristic in service.characteristics:
                parameter = mapper.hap_char_to_majordom_parameter(physical_id, accessory.aid, characteristic)
                parameter.value = values.get(CharacteristicKey(accessory.aid, characteristic.iid), {}).get("value")
                parameters.append(parameter)
    return parameters


class HKCharacteristicsStorageMajorDom(CharacteristicsStorageProtocol):
    def __init__(
        self,
        make_device_repository: Callable[[], AbstractAsyncContextManager[DeviceRepositoryProtocol]],
        mapper: HKMajorDomMapper,
    ):
        self.make_device_repository = make_device_repository
        self.mapper = mapper

    # CharacteristicsStorageProtocol Implementation

    async def get_all(self) -> dict[HKDeviceID, AccessoriesState]:
        all = {}
        async with self.make_device_repository() as device_repository:
            for device in await device_repository.get_all(as_=HKDevice):
                if accessory := device.integration_data.characteristics_cache:
                    all[device.hk_id] = accessory
        return all

    async def get(self, id: HKDeviceID) -> AccessoriesState | None:
        uuid = self.mapper.hap_id_to_uuid(id)
        async with self.make_device_repository() as device_repository:
            if (device := await device_repository.get(physical_id=uuid, as_=HKDevice)) and (
                accessory := device.integration_data.characteristics_cache
            ):
                return accessory
        return None

    async def save(self, id: HKDeviceID, item: AccessoriesState):
        # NOTE: aiohomekit calls this only when data model (characteristics) is updated
        # which is detected by a change of config_num
        # usually after the accessory's software update; pair_device fills the first one into the draft
        async with self.make_device_repository() as device_repository:
            physical_id = self.mapper.hap_id_to_uuid(id)
            # No row while pairing: the draft isn't saved yet
            if not (device := await device_repository.get(physical_id=physical_id, as_=HKDevice)):
                return
            # The data model only: the parameters reach the Hub through fetch
            fill_from_accessories_state(device, item, self.mapper)
            await device_repository.save(device)

    async def delete(self, id: HKDeviceID):
        # TODO: check usage, remove vs unpair, allow fast re-pairing
        # The Hub alone deletes what it keeps of a device: aiohomekit deletes on any unpair, also one that didn't
        # reach the accessory, which keeps it paired
        pass
