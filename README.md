# MOVA for Home Assistant

An unofficial Home Assistant integration for MOVA robotic lawn mowers, starting with the LiDAX Ultra 2000 AWD.

**There’s no Home Assistant component to install yet.** The [standalone checker](tools/status) lets you test MOVAhome sign-in, mower discovery and battery reporting without changing your Home Assistant setup. It only reads state and battery. It can't start, stop or dock the mower.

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

The successful test simulates this result:

```text
MOVAhome: signed in (AU / Singapore)
Found LiDAX Ultra 2000 AWD
State: charging | Battery: 73%
```

## Read a real mower

The checker currently sends **Australia** as the account country and connects to the **Singapore** server. This combination hasn’t been verified with a real mower. If your account is registered elsewhere, skip this step.

Run the following in a private terminal (or use `npm --prefix tools/status start` without mise). Enter your MOVAhome email and password at the hidden prompts.

```sh
mise run status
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
