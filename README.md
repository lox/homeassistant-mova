# MOVA for Home Assistant

An unofficial Home Assistant integration for MOVA robotic lawn mowers, starting with the LiDAX Ultra 2000 AWD.

The [Home Assistant component](custom_components/mova) reads mower activity and battery every five minutes. It can't start, stop or dock the mower. It supports one LiDAX Ultra 2000 AWD on an Australian MOVAhome account using the Singapore server.

The [standalone checker](tools/status) has read a real mower. The component has run in Home Assistant Core 2026.12.2 with a simulated cloud only.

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

Look for a lawn mower and battery sensor on the same device. Charging and charged both appear as `docked`. A missing reading appears as `unknown`; a failed request makes both entities `unavailable` until the next successful refresh.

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
