"""Names and numbers of the integration."""

DOMAIN = "sunspot"
CONF_SERVER = "server"
DEFAULT_SERVER = "https://device.sunspot.pet"

# the collar's second endpoint
ENDPOINT = 2
CLUSTER = 0xFC5D
PIECE = 48

# how often one reply is tried before the collar's own repeat takes over
TRIES = 3

SIGNAL_SENT = f"{DOMAIN}_sent"
