# Sunspot for Home Assistant

The Home Assistant integration for Sunspot dog collars by 2143 Labs.

It passes a collar's sealed messages to a Sunspot server and brings the server's
replies back to the collar. Home Assistant cannot read either: only the collar and
the server have the key. Each message is kept in Home Assistant's event history,
still sealed. The integration also shows a paired collar's settings and Zigbee
readings, and when a message last reached the server.

## Requirements

- Home Assistant 2026.12.0 or newer.
- ZHA and a Zigbee coordinator for collars and for a Sunspot base station over
  Zigbee.
- The Matter integration for a Sunspot base station over Matter. Until the base
  station is certified it uses a test vendor ID, so Home Assistant needs its
  test-device switch on.
- A Sunspot collar paired with ZHA, or a Sunspot base station paired with ZHA or
  Matter.
- A Sunspot server. The default is `https://device.sunspot.pet`; you can enter the
  address of your own Sunspot server when you add the integration.

Tested with Home Assistant 2026.12.3 (ZHA 2.5.2, zha-quirks 2.5.1, Matter
`matter-python-client` 1.6.1).

## Installing

1. Add this repository as a custom repository and install it:

   - On Home Assistant 2026.11 or newer: **Settings** > **Marketplace** > **Add
     from link**, enter `https://github.com/2143-Labs/ha-sunspot`, then install
     **Sunspot** from its page.
   - On Home Assistant 2026.10 or older: in HACS, open **Integrations**, choose
     **Custom repositories** from the three dots menu, enter
     `https://github.com/2143-Labs/ha-sunspot` as an Integration, then install
     **Sunspot** from its page.
   - Without HACS or the Marketplace, copy `custom_components/sunspot` into
     `custom_components/sunspot` in Home Assistant's configuration directory.

2. Add this to `configuration.yaml`. If there is a `zha:` entry already, add only
   the second line to it:

   ```yaml
   zha:
     custom_quirks_path: /config/custom_components/sunspot/quirks
   ```

   ZHA takes one such directory. If you have your own quirks in another one, copy
   this integration's `quirks/sunspot_collar.py` there instead and leave the line
   as it is. When upgrading to 0.3.0, copy `quirks/sunspot_collar.py` again so
   the collar's packet log pieces (`0x0101`) are forwarded.

3. Restart Home Assistant. All Zigbee devices are away for a few minutes.
4. Go to **Settings** > **Devices & services** > **Add integration** >
   **Sunspot**. Leave the server as it is, or enter your own.
5. Pair the collar with ZHA as a Zigbee device. A collar that was paired before
   step 3 needs a restart of Home Assistant, not a new pairing.

## What you get

Each paired collar has its Sunspot settings as controls: how often the handheld
beacon is asked for, when it counts as lost, how often it reports its position and
its Zigbee network, and whether a lost collar may use LTE or satellite. The same
settings can be changed from the Sunspot app; the latest change wins. Zones are
drawn in the app only.

The diagnostics also show the collar's Zigbee channel, network and link quality,
the chip temperature, and **Last sent to Sunspot**: when the server last took a
message through this Home Assistant.

A Sunspot base station appears as its own device, over Zigbee or over Matter. Its
On/Off switch lets collars join for 180 seconds and turns itself off afterwards.
Collars behind a base station do not appear in Home Assistant; change their
settings in the Sunspot app. The base's Zigbee readings and **Last sent to
Sunspot** are on its device page.

## Show my collars in Home Assistant

You can also link a family so Home Assistant shows its collars and base
stations and records its own packet history. On the Sunspot integration's page
choose **Add subentry** (or **Add Family**) and **Show my collars in Home
Assistant**. Enter the Sunspot app address, usually `https://app.sunspot.pet`,
and an eight-character code from the family page in the Sunspot app. `http://`
is allowed only for `localhost` and private addresses.

Home Assistant then reads the family every 30 seconds and creates:

- For each collar: a **device tracker** with its newest position and accuracy
  (GPS, no battery) and a **Last heard** time sensor.
- For each base station: a **Last heard** time sensor and a **Radio problem**
  sensor (on when its radio does not answer, unknown when not told).

A collar or base station that leaves the family disappears. The link cannot
change collar settings; change settings in the Sunspot app.

For the **first linked family** (you can change which family or choose **None**
in the integration's **Options**), Home Assistant also sends its own packet
history to that family's Sunspot account: hop records and sealed log chunks
containing Zigbee network readings (PAN ID, extended PAN ID, channel,
coordinator IEEE address, radio type — never the network key), signal and link
quality, Home Assistant's name and instance ID, and connection addresses and
round-trip times. The packet log sent to that family's Sunspot account contains
the identity, message type, counter, size and time of every collar and base
station this Home Assistant relays, including those of other families. Home
Assistant's web address is sent only if you switch it on in **Options**; turning
it off or choosing another family deletes it from Sunspot. Without a linked
family, Home Assistant still passes a collar's own sealed packet log chunks
through to Sunspot.

Several families can be linked, each as its own subentry. If the link stops,
Home Assistant shows the repair issue **Link this family again**; make a new
code in the app and use **Reconfigure** on the family subentry.

## Not yet

- No collar uses LTE or satellite yet. Those settings are stored for later.
- GPS works only on the 2143 Labs test board with a receiver wired to it.

## Support

Report a problem at <https://github.com/2143-Labs/ha-sunspot/issues>.

## License

BSD 2-Clause. See [LICENSE](LICENSE).
