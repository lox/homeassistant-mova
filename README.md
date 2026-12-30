# MOVA for Home Assistant

An unofficial Home Assistant integration for MOVA robotic lawn mowers, starting with the LiDAX Ultra 2000 AWD.

The [Home Assistant component](custom_components/mova) shows the lawn map, saved track, mowing totals and maintenance counters, controls the mower: start, pause, dock, resume a paused task and mow one saved zone, and snapshots the TrueGuard front camera. It refreshes every five minutes. It supports one LiDAX Ultra 2000 AWD on an Australian MOVAhome account using the Singapore server.

Use the [standalone checker](tools/status) to verify sign-in and battery status before installing. The component's cloud client and map renderer have read a real mower. We tested the entities and dashboard with Home Assistant Core 2026.12.2.

## Try the checker

Use [mise](https://mise.jdx.dev/) and Bash. On macOS, install mise with `brew install mise`. The tests simulate MOVAhome responses, so you can run them without an account or mower.

```sh
git clone https://github.com/lox/homeassistant-mova.git
cd homeassistant-mova
mise trust
mise install
mise run setup
mise run test
```

`mise install` provides Node.js 24 and npm. If you already have Node.js 22.12+ and npm, you can skip mise and run `npm --prefix tools/status ci --ignore-scripts` followed by `npm --prefix tools/status test`.

## Install in Home Assistant

1. After the setup above, run `mise exec -- node tools/status/prepare.mjs` (or `node tools/status/prepare.mjs`). This generates `client_headers.json` locally from the pinned Homebridge client without signing in. Keep the file private. Node isn't needed on Home Assistant.
2. Copy the whole `custom_components/mova` folder, including the generated file, into Home Assistant's `config/custom_components/`. Restart Home Assistant.
3. Open **Settings → Devices & services → Add integration → MOVA** and enter your MOVAhome email and password. Home Assistant stores them in its config entry. Protect your configuration and backups.

When upgrading, keep your generated headers and existing config entry. Charging and charged both appear as `docked`. A failed status request makes the device unavailable. Missing optional readings appear as `unknown` without hiding activity or battery.

## Use the local cloud add-on

Version 0.8.0 adds a **Use the local cloud add-on** option to setup, reauthentication and **Reconfigure**. Enable it with [lox/dreame-mower-local-ha](https://github.com/lox/dreame-mower-local-ha) 0.6.10 or later, and keep the add-on's broker and API DNS records pointing at the Green. The integration keeps the same 22 entities and Backyard dashboard; the add-on's separately discovered entities can be disabled if duplicates are unwanted.

Local mode uses the same private root as MOVA's cloud and disables hostname matching only for this profile; it does not pin the add-on's shared `CN=client` leaf. The normal cloud profile keeps hostname checks and the original broker leaf pin. API requests and MQTT subscriptions both use the local paths, while OAuth, identity, maps and Tencent video provisioning still relay to the vendor.

Enable `commands` on the add-on before testing start/pause/dock or zones, and `camera` before testing the existing camera entity. `settings_write` is separate. This is not yet full offline operation: other API paths, Tencent IoT on TCP 8883 and STUN on UDP 20002 still use vendor services.

## Add the map card

Edit a dashboard, select **Add card → Manual** and paste [mower-card.yaml](mower-card.yaml). Replace every example entity ID with the corresponding ID from the MOVA device if they differ. The Controls section lists one button per zone of this four-zone lawn; edit the list to match your own zones. The card uses built-in Home Assistant cards. Anyone who can view the map image can see the layout of your yard.

Green shows mowing zones, red marks no-go areas and orange lines connect zones. Blue lines show the saved track, which can be incomplete or from a previous run. The card doesn't track live position. With two lawns the track is hidden because MOVA doesn't identify which lawn it belongs to.

### Two lawns

Use [dual-map-card.yaml](dual-map-card.yaml) to see both lawns side by side. Adjust the example's four Map 1 buttons and one Map 2 button to match your zones. Each image exposes `mapped` (m²), `zones`, `zone_ids`, `exclusions` and `paths`. The original mowing image and area counters follow the active map. If MOVA can't confirm which lawn is active, both saved images remain visible when available, but the active map and zone controls are unavailable.

Home Assistant remembers that a mower has had two lawns, even after a restart. If MOVA can't identify the active lawn, Start and Resume stay blocked until MOVA confirms the target or both the map list and a numbered map show one remaining lawn. An unreadable boundary on the other lawn doesn't prevent mowing a verified zone. Switching requires two readable maps.

**Switch lawn** changes the mower's actual map, including the schedules and settings MOVA applies to it. It doesn't start mowing or move the mower between lawns. Only switch when the dock is valid for the target map. With separate docks, follow MOVA's instructions for moving the mower. The selector requires a docked mower and checks the result against the mower's map list. If it fails, check MOVAhome before continuing.

For an automation, call `select.select_option` on `select.lidax_ultra_2000_awd_mowing_map` with `option: Map 2` or `option: Map 1`. Require `sensor.lidax_ultra_2000_awd_active_map` to match (`"2"` or `"1"`) before pressing that lawn's button. Don't continue on error or switch from MOVAhome at the same time. The mower accepts zone numbers without a map ID, so the check and command cannot be atomic.

## Control the mower

The mower entity supports the standard lawn mower services `start_mowing`, `pause` and `dock`, which also appear as buttons in the entity's dialog and on the card. Starting a paused mower resumes its task where it stopped. Docking first stops any running task, waits for the mower to settle, then sends it home. Commands await the mower's own acknowledgement and fail the service call when the mower does not confirm.

Each saved zone gets a button. **Mow zone N** stays bound to Map 1. **Map 2 mow zone N** targets the second lawn, even when both lawns have a zone 1. Only the active lawn's buttons are available. A press rechecks the map and zone before sending a command.

## Watch the camera live

The camera entity also supports **live streaming**: opening the camera card in Home Assistant plays the TrueGuard camera over HLS or WebRTC. Home Assistant's stream stack reads a loopback HTTP-FLV relay that the entity owns: the first viewer switches the camera on and starts the pinned XP2P worker once, every viewer shares that single connection, and the camera switches off again 15 seconds after the last viewer leaves. Snapshots pull their frame from the same relay, so the mower's single-consumer camera is never opened twice, and the first frame of a cold stream can take up to a few minutes to arrive while the worker connects.

## Snapshot the camera

The **Camera** entity serves frames from the TrueGuard front camera. Home Assistant delivers camera images on a timeout far shorter than one capture takes, so a view starts a capture in the background and is served from the cache: the first view of a mowing session shows no frame yet, and the next view a minute or two later shows the captured one. Each capture provisions the vendor's TX video credentials, switches the camera on (app task 400), starts the pinned XP2P host worker, pulls one JPEG from the local FLV with ffmpeg, and switches the camera off. Captures are throttled to one every two minutes per view demand, the `last_error` attribute names the latest failure, and a docked mower keeps serving its last captured frame, since the mower blocks its stream in the dock.

The MIT worker and its Apache-2.0 AOSP runtime are vendored with the integration. The Tencent XP2P SDK and, on x86_64 hosts, qemu-user-static are downloaded once from their publishers with fixed SHA-256 checks. Supported hosts are aarch64, like Home Assistant Green, and x86_64.

The device also reports mapped area, zone, path and exclusion counts, Wi-Fi and cellular signal, lifetime area mown, mowing time and session count. Blade, brush and maintenance counters show minutes used since reset. Rain protection and delay describe the configured settings, not current rainfall or a countdown.

## Discover other readings

As an administrator, open **Developer tools → Actions**, select `mova.discover` and run it without arguments. It uses the loaded mower's session to request 45 candidate fields in eight sequential batches. This runs once, separately from normal polling. It doesn't change settings, download map files or start the camera.

The response groups readings by status, settings, current run, maintenance, history counters, schedules, maps and camera status. It includes the firmware version if available. Numbers are raw values, not verified units. Strings and structured data show only type and length. `empty`, `omitted` and `rejected` describe this response, not permanent lack of support. `withheld` means the value was outside the report's safe range. If a batch fails, `stopped_at` identifies where the partial report ended. A rejected session stops the action without retrying.

Candidate labels come from [Dreame Lawn Mower's protocol mappings](https://github.com/EvotecIT/homeassistant-dreamelawnmower/tree/main/custom_components/dreame_lawn_mower/dreame_lawn_mower_client). A returned field doesn't prove the corresponding feature works on your firmware.

## Read a real mower

The checker sends **Australia** as the account country and connects to the **Singapore** server. If your account is registered elsewhere, skip this step.

Run the following in a private terminal (or use `npm --prefix tools/status start` without mise). Enter your MOVAhome email and password at the hidden prompts.

```sh
mise run status
```

This is the output from a real LiDAX Ultra 2000 AWD with an Australian account:

```text
MOVAhome: signed in (AU / Singapore)
Found LiDAX Ultra 2000 AWD
State: charged | Battery: 100%
```

The checker uses [homebridge-mova](https://github.com/Gh0str1s3n/homebridge-mova) to sign in once per run. You don't need Homebridge. The checker doesn't save credentials or tokens to disk.

| Result | What it means |
| --- | --- |
| HTTP 401 | MOVA rejected the sign-in. This alone doesn't tell you whether the account, server or client caused it. Avoid repeated attempts. |
| Zero or multiple matches | The checker needs exactly one LiDAX Ultra 2000 AWD (`mova.mower.g2584a`) and won't guess which device to read. |
| `unknown` | The checker couldn't interpret a reading. It exits with a nonzero status rather than reporting a missing battery value as 0%. |

If you [report an issue](https://github.com/lox/homeassistant-mova/issues), include the model, account country and the step that failed. Leave out credentials, account and device IDs, and raw cloud responses.

## Licence

[MIT](LICENSE) © 2026 Lachlan Donald.
