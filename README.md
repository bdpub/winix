
> **This is the bdpub fork of [iprak/winix](https://github.com/iprak/winix).** It tracks upstream releases;
> local changes are tagged `vX.Y.Z-bd.N` (e.g. `v2.0.3-bd.1` = upstream v2.0.3, unchanged).
> Install via Home Assistant → Settings → Marketplace → *Add from a GitHub link* →
> `https://github.com/bdpub/winix`. Don't install this alongside the upstream integration (both use the `winix` domain).
> All credit to the upstream author (iprak); licensed MIT like the original.

![GitHub Release](https://img.shields.io/github/v/release/iprak/winix)
[![License](https://img.shields.io/packagist/l/phplicengine/bitly)](https://packagist.org/packages/phplicengine/bitly)
<a href="https://buymeacoffee.com/leolite1q" target="_blank"><img src="https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png" height="20px"></a>

## Summary

A custom component to interact with Winix air purifiers, dehumidifiers, and air conditioners.

Air purifiers: confirmed on [C545](https://www.winixamerica.com/product/certified-refurbished-c545-air-purifier/), [C610](https://www.winixamerica.com/product/c610/), and [Tower Prime APRM833-JWK](https://www.winix.com/product/1211); reported to work on [AM90](https://www.winixamerica.com/product/am90/), [HR1000](https://www.amazon.com/Winix-HR1000-5-Stage-Enabled-Cleaner/dp/B01FWS0HSY), [C909](https://www.costco.com/winix-c909-4-stage-air-purifier-with-wi-fi-%2526-plasmawave-technology.product.100842491.html), [T800](https://winixeurope.eu/air-purifiers/winix-t800-wifi/), [T810](https://www.winixamerica.com/product/t810/), [5510](http://winixamerica.com/product/5510/), [5520](http://winixamerica.com/product/5520/), [9800](https://www.winixamerica.com/product/9800/), [T500](https://www.winixamerica.com/product/t500/)…
Dehumidifiers: confirmed on [DXWE210](https://www.winix.com/product/1689) (Korean page). Other models in the `DXW*21*` family are likely compatible.

## Installation

This can be installed by copying all the files from `custom_components/winix/` to `<config directory>/custom_components/winix/`. Next add Winix integration from `Add Integration` and use your credentials from Winix mobile app.

### Air Purifier

The integration provides sensors and controls for the purifier:

  <img height="400" alt="Screenshot 2026-11-01 151211" src="https://github.com/user-attachments/assets/86783fdf-4504-475c-9dbd-168befb317cc" />


Sensor entities are created according to the device model, so the available sensors vary. Supported models may expose PM1.0, PM2.5, or PM10 measurements and their corresponding `Good`, `Fair`, `Poor`, or `Very Poor` level; gas sensor readings and levels; ambient brightness; RPM; or CO2. The `Air Purification Index` sensor is available on supported models and reports a percentage. The older `Air QValue` and `AQI` sensors are no longer created.

| Model IDs | Model-specific sensors |
| --------- | ---------------------- |
| `T500_AU`, `ZEROS_EU`, `T500_EU`, `ZEROS_GB`, `T500_GB`, `ZEROS_ID`, `T500_ID`, `TOWER_Q`, `ZEROS_TW`, `T500_TW` | PM10, PM10 Level, Ambient Brightness |
| `C610_AU`, `C5_AU`, `A400_US`, `C610_US`, `C545`, `C909`, `T500_US`, `9800`, `AZSUUS`, `C5_ID`, `T500_JP`, `C5`, `XLC`, `NK105` | Gas Sensor, Gas Sensor Level, Ambient Brightness |
| `T800_AU`, `T1000_AU`, `T800_ID`, `T1000_KR`, `XQLASER`, `XQ20`, `XQ`, `T800_TW`, `TOWERXQ_WA`, `XQPRO_WA` | PM2.5, PM2.5 Level, Gas Sensor, Gas Sensor Level, Ambient Brightness |
| `5520_AU`, `5530_US`, `5520_US`, `5510_US` | Gas Sensor, Gas Sensor Level, Ambient Brightness, RPM |
| `C710_US` | PM2.5, PM2.5 Level, Ambient Brightness, Air Purification Index |
| `T800_US`, `T800_EU`, `T800_GB`, `T800_JP` | PM2.5, PM2.5 Level, Ambient Brightness |
| `T1000_PPS` | PM2.5, PM2.5 Level, Gas Sensor, Gas Sensor Level, Ambient Brightness, CO2 |
| `PRIMEKOR`, `MASTERKOR` | PM1.0, PM1.0 Level, PM2.5, PM2.5 Level, PM10, PM10 Level, Gas Sensor, Gas Sensor Level, Ambient Brightness |
| `AZPUEU`, `TITAN`, `HERA`, `T1` | PM10, PM10 Level, Gas Sensor, Gas Sensor Level, Ambient Brightness |
| `AC100`, `AC101` | Indoor Temperature, Outdoor Temperature, Indoor Fan Speed, Outdoor Fan Speed, Current Compressor Speed, Power Consumption |

The table lists the sensors in each model's profile. A sensor is only created when the device reports its attribute at the time the integration loads, so a device can end up with fewer sensors than listed. For example, some AM90 (`AZSUUS`) units report Gas Sensor Level but not Gas Sensor or Ambient Brightness. If the device returns no data when the integration loads, every sensor in its profile is created. Reload the integration to pick up an attribute the device only starts reporting later.


- `Filter Life` and `Max Filter Life` are additionally created for all air purifiers. The `Filter Life` sensor reports the remaining filter life as a percentage. Its calculation uses the model's filter lifetime, which is 9 months by default and may differ by model. The sensor also exposes `operating_hours` and `filter_replace_date` attributes. `Max Filter Life` reports that lifetime in hours.
- Tower Prime APRM833-JWK exposes its Super Clean mode as the highest fan-speed percentage.

- The fan entity supports speed and preset modes.
- The `Child Lock` switch toggles the device's child lock, exposed only on devices that report support for the feature.
- The integration registers five custom services: `winix.set_state` (below), `winix.plasmawave_off`, `winix.plasmawave_on`, `winix.plasmawave_toggle`, and `winix.remove_stale_entities`. Standard Home Assistant fan controls are also available.
  - `winix.plasmawave_*` skip a purifier whose PlasmaWave already shows that state, so automations can call them on every run without sending commands. They don't refresh the state afterwards (the cloud would still report the old state); the next poll confirms.
  - `winix.remove_stale_entities` removes unavailable Winix entities and their associated devices from Home Assistant's registries.
- Fan actions (`fan.turn_on`, `fan.turn_off`, `fan.set_percentage`, `fan.set_preset_mode`) are always sent, even if Home Assistant already shows that state (it can be stale). They show the requested state right away (in Auto the speed shows as unknown until the cloud reports it); the next poll confirms.
- Commands to one purifier run one at a time (a second command waits for the first to finish); different purifiers don't wait for each other. Each request to the Winix cloud times out after 10 s.
- A purifier shows as unavailable when the cloud reports it offline, or after 3 failed polls in a row (one failed poll doesn't flip it). One purifier's failed poll doesn't stop the others updating.

#### `winix.set_state`

Sends a whole state to one or more purifiers, for automations that need to know what was sent:

```yaml
action: winix.set_state
data:
  entity_id: fan.winix_living_room
  mode: manual        # auto | manual | sleep
  airflow: medium     # low | medium | high | turbo | sleep
  plasmawave: false   # true | false
  # on: true          # true | false
response_variable: result
```

- `entity_id` is required (one or more Winix purifier fans). All other fields are optional; only the fields given are sent, in this order: power, mode, airflow, PlasmaWave. A `mode` or `airflow` turns the purifier on first; an `airflow` without a `mode` sets Manual. `on: false` turns it off (give no other fields with it); `mode: auto` takes no `airflow`.
- **Forced:** every given field is sent, even if Home Assistant already shows that state.
  One exception: power-on is sent only when the purifier isn't known to be on, or when `on: true` is given. On the
  C909 a power-on command turns PlasmaWave back on even when the purifier is already running; pass
  `plasmawave: false` with `on: true` if you want it off.
- **Not optimistic:** the entity doesn't change when the command is sent, only when the cloud reports the new state (next poll, every 30 s; the cloud can take a few minutes to report a change). Nothing is refreshed after the call.
- An unknown or unavailable purifier is an error (a standard fan action would skip an unavailable one silently); nothing is sent then.
- **Response**, per entity: `ok` (all requests succeeded), `steps` (how many cloud requests succeeded) and `error` (`null`, `timeout`, `connection`, `http_<status>` or `unknown`). For example `{"fan.winix_living_room": {"ok": false, "steps": 2, "error": "http_503"}}`: power and mode were sent, the airflow request failed twice, and PlasmaWave wasn't sent. After a `timeout` the outcome of that request is unknown (it may still have reached the purifier). Called without `response_variable`, a failure raises an error instead.
- A command sequence, once started, runs to its end even if the calling automation or script is stopped.
- If the device supports brightness adjustment, a selection entity is available. The brightness level can only be adjusted while the purifier is running.


### Dehumidifier

- DXWE210 will generate 7 entities.

  <img width="200" alt="dehumidifier_entities" src="https://github.com/user-attachments/assets/351e9887-8d8b-4ad7-a360-77662e991473" />

- The `humidifier` entity is the primary control for the dehumidifier device.
  - Powers the device on or off.
    - Treats the `auto-dry` power state as off. It is represented by the `Auto Dry` binary sensor.
  - Sets the operating mode: `Auto`, `Manual`, `Clothes`, `Shoes`, `Quiet`, or `Continuous`.
  - Sets the target humidity, in the 35–70 % range with 5 % steps.
  - Reports the current humidity from the device's sensor.
- The `Fan Speed` select sets the fan to `low`, `high`, or `turbo`.
- The `Auto Dry` binary sensor reflects the internal drying cycle, which runs while the device is powered off.
- The `Water Tank` binary sensor reports a problem state when the tank is full or detached.
- The `Timer` number entity sets an off-timer between 0 and 24 hours.
- The `Child Lock` switch toggles the device's child lock, exposed only on devices that report support for the feature.
- The `UV Sanitize` switch toggles UV sanitization, exposed only on devices that report support for the feature.

### Air Conditioner

- Supports the [AC100](https://www.winix.com/product/list/006) window/portable air conditioner (`productGroup: "Acn01"`).
- The `climate` entity is the primary control for the air conditioner.
  - Powers the device on/off.
  - Sets the operating mode: `Auto`, `Cool`, `Fan only`, or `Dry`. (The device has no heating capability, so `Heat` is intentionally not exposed.)
  - Sets the target temperature, 18–30 °C in 1 °C steps.
  - Reports the current room temperature from the device's sensor.
- The fan mode supports speeds `1`–`5` plus `turbo`.
- Swing mode toggles left-right oscillation.
- Real-time power consumption is exposed as a separate `sensor` entity (device_class `power`).

### General Notes

- For all device types, the data is fetched every 30 seconds.
- If devices are added/removed, then you would have to reload the integration.

- Winix **does not support** simultaneous login from multiple devices. If you logged into the mobile app after configuring HomeAssistant, then the HomeAssistant session gets flagged as invalid and vice-versa.

  - To maintain access to both the app and Home Assistant, you can set up a second account. Use this second account for Home Assistant while keeping your main account logged in on your mobile app.

    Create a second Winix account with no devices linked. Then from your main account, navigate to `Device Settings > Device Sharing > Add a user` and invite the second account.


## One Winix login per Home Assistant (bd fork)
A Winix login sees only its own purifiers, so all of them should be on the login Home Assistant uses. If a new
purifier doesn't appear after a reload, it's on another login: use **Settings → Devices & services → Winix → ⋮ →
Reconfigure** to switch the entry to the login that sees every purifier (existing entities are kept; they're keyed by
each purifier's MAC). Don't add a second Winix entry: it polls shared purifiers twice. The set-up refuses a second
entry for the same login, and every start signs in fresh.

## Language Support

Entity names and states are displayed in the language configured in Home Assistant. English and Korean are verified; German, French, Dutch, and Japanese are machine-translated. Corrections are welcome via pull request.

## Breaking Changes

- Sensor entities are now defined per device model. The older `Air QValue` and `AQI` sensors have been removed and replaced with model-specific sensors; update any automations or dashboards that refer to the old entities.
- [1.1.0](https://github.com/iprak/winix/releases) changed the sensor implementation; older sensor entities may have different IDs.

- [1.0.0](https://github.com/iprak/winix/releases) introduced config flow; the previous YAML-based setup is no longer supported. Remove the old setup and configure the integration as described in the `Installation` section.
