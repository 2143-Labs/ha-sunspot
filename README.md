# Sunspot for Home Assistant

The Home Assistant integration for Sunspot dog collars by 2143 Labs.

It passes a collar's sealed messages to a Sunspot server and brings the server's
replies back to the collar. Home Assistant cannot read either: only the collar and
the server have the key. Each message is kept in Home Assistant's event history,
still sealed. The integration also shows a paired collar's settings and Zigbee
readings, and when a message last reached the server.

## Requirements

- Home Assistant 2026.12.0 or newer with ZHA and a Zigbee coordinator.
- A Sunspot collar paired with ZHA.
- A Sunspot server. The default is `https://device.sunspot.pet`; you can enter the
  address of your own Sunspot server when you add the integration.

Tested with Home Assistant 2026.12.3 (ZHA 2.5.2, zha-quirks 2.5.1).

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
   as it is.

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

## Not yet

- No collar uses LTE or satellite yet. Those settings are stored for later.
- GPS works only on the 2143 Labs test board with a receiver wired to it.

## Support

Report a problem at <https://github.com/2143-Labs/ha-sunspot/issues>.

## License

BSD 2-Clause. See [LICENSE](LICENSE).
