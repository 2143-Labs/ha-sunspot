"""Names and numbers of the integration."""

DOMAIN = "sunspot"
VERSION = "0.3.0"
SOFTWARE = f"{DOMAIN} {VERSION}"
CONF_SERVER = "server"
DEFAULT_SERVER = "https://device.sunspot.pet"

# the collar's second endpoint
ENDPOINT = 2
CLUSTER = 0xFC5D
PIECE = 48

# how often one reply is tried before the collar's own repeat takes over
TRIES = 3

SIGNAL_SENT = f"{DOMAIN}_sent"

# a family linked for a Home Assistant config subentry
SUBENTRY_FAMILY = "family"
CONF_ADDRESS = "address"
CONF_CODE = "code"
CONF_TOKEN = "token"
CONF_FAMILY_ID = "family_id"
DEFAULT_APP = "https://app.sunspot.pet"
LINK_POLL_SECS = 30

# private store for carrier identity, counters, address switch and packet log
TRACE_STORE_KEY = f"{DOMAIN}.trace"
TRACE_STORE_VERSION = 1
CONF_TRACE_OWNER = "owner"
CONF_SEND_ADDRESS = "send_address"
OWNER_NONE = "none"
