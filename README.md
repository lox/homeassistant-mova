# MOVA for Home Assistant

The first goal is to show a LiDAX Ultra 2000 AWD’s state and battery in Home Assistant. There’s no installable integration yet. The [read-only status checker](tools/status) tests MOVAhome access independently, so you can diagnose sign-in without restarting Home Assistant.

The checker uses an Australian account country and the Singapore server. That combination still needs verification with a real mower.

## Try it offline

Use Node.js 22 or newer, npm and Bash. The tests simulate cloud responses and need no account.

```sh
npm --prefix tools/status ci --ignore-scripts
npm --prefix tools/status test
```

## Check your mower

Run `npm --prefix tools/status start` in a private terminal. Enter your MOVAhome email and password at the hidden prompts. The checker uses [homebridge-mova](https://github.com/Gh0str1s3n/homebridge-mova) to sign in once. It does not save credentials or tokens to disk.

Example from the offline test:

```text
MOVAhome: signed in (AU / Singapore)
Found LiDAX Ultra 2000 AWD
State: charging | Battery: 73%
```

The checker stops if it cannot identify exactly one `mova.mower.g2584a`. A missing reading prints `unknown` and exits with a nonzero status. If you get HTTP 401, stop rather than retrying repeatedly. The status alone cannot distinguish account rejection from a client compatibility problem.
