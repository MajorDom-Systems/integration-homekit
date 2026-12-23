"""Static HAP classification data: what the protocol names by number and the Hub by its own words."""

from aiohomekit.model.categories import Category
from majordom_integration_sdk.schemas.device import DeviceCategory

# An accessory's category, as it advertises it (`ci`). Not here: OTHER, which says nothing of what it is and stands for
# a missing one too; OUTLET and SWITCH, since what they drive may be a garage door: the app tells it by the name
CATEGORIES: dict[int, DeviceCategory] = {
    Category.LIGHTBULB: DeviceCategory.light,
    Category.FAN: DeviceCategory.climate,
    Category.THERMOSTAT: DeviceCategory.climate,
    Category.AIR_PURIFIER: DeviceCategory.climate,
    Category.HEATER: DeviceCategory.climate,
    Category.AIR_CONDITIONER: DeviceCategory.climate,
    Category.HUMIDIFIER: DeviceCategory.climate,
    Category.DEHUMIDIFER: DeviceCategory.climate,
    Category.APPLE_TV: DeviceCategory.multimedia,
    Category.HOMEPOD: DeviceCategory.multimedia,
    Category.SPEAKER: DeviceCategory.multimedia,
    Category.TELEVISION: DeviceCategory.multimedia,
    Category.REMOTE: DeviceCategory.multimedia,
    34: DeviceCategory.multimedia,  # audio receiver; aiohomekit's list ends at 33
    35: DeviceCategory.multimedia,  # TV set-top box
    36: DeviceCategory.multimedia,  # TV streaming stick
    Category.GARAGE: DeviceCategory.security,
    Category.DOOR_LOCK: DeviceCategory.security,
    Category.SECURITY_SYSTEM: DeviceCategory.security,
    Category.DOOR: DeviceCategory.security,
    Category.WINDOW: DeviceCategory.security,
    Category.WINDOW_COVERING: DeviceCategory.security,
    Category.IP_CAMERA: DeviceCategory.security,
    Category.VIDEO_DOOR_BELL: DeviceCategory.security,
    Category.SENSOR: DeviceCategory.sensors,
    Category.SPRINKLER: DeviceCategory.leak_protection,
    Category.FAUCET: DeviceCategory.leak_protection,
    Category.SHOWER_HEAD: DeviceCategory.leak_protection,
    Category.BRIDGE: DeviceCategory.other,
    Category.PROGRAMMABLE_SWITCH: DeviceCategory.other,
    Category.RANGE_EXTENDER: DeviceCategory.other,
    Category.AIRPORT: DeviceCategory.other,
    Category.ROUTER: DeviceCategory.other,
}
