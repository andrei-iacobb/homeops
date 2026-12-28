---
name: remote-simulators
description: Boot a throwaway Android phone, Android tablet or macOS VM, or run a dev server at an internal URL. Use for "run the android emulator", "test on android", "adb connect", "check it on a tablet", "I need a mac", "test in Safari", "run the dev server", "give me a preview URL". Not for building APKs.
---

# Throwaway VMs: `thinair`

Every worker and the Mac have `thinair`. Everything it starts runs in the home
cluster, gets a live URL (open it on the home network, Authentik login) and
deletes itself at its ttl. Always run `thinair down NAME` when you finish.

| You need | Command |
| --- | --- |
| Android 14 phone | `thinair phone mytask` |
| Android 14 tablet | `thinair tablet mytask` |
| macOS 14 | `thinair mac mytask` |
| A dev server with a URL | `thinair dev path/to/app` |
| A clean Linux box | `thinair up mytask`, then `thinair sh mytask 'cmd'` |
| iOS, iPadOS simulator | not here: a thread on Andrei's Mac, with the T3 device tools |
| A page at phone width | headless Chrome with a mobile viewport; no VM needed |

`phone`, `tablet` and `mac` print the VM's name, then its live screen URL. Give the
URL to the user so they can watch. Default ttl 2h (`--ttl 30m`, `thinair extend NAME 2h`).

## Android

```bash
thinair phone mytask
thinair adb mytask install app.apk
thinair adb mytask shell monkey -p com.example.app 1
thinair shot mytask out.png            # then look at the picture
serial=$(thinair connect mytask)       # keeps adb connected, for agent-device,
adb -s "$serial" reverse tcp:8081 tcp:8081   # Metro/Expo on this machine
thinair down mytask
```

`thinair` puts `adb` on PATH the first time it needs it. To tap by label instead of
coordinates, use agent-device after `connect`:

```bash
export AGENT_DEVICE_STATE_DIR=/tmp/agent-device-$(id -u); mkdir -p -m 700 "$AGENT_DEVICE_STATE_DIR"
npx -y agent-device@latest open settings --platform android --serial "$serial"
npx -y agent-device@latest snapshot -i --platform android --serial "$serial"
```

## macOS

```bash
thinair mac mytask                     # about a minute, ends on a logged-in desktop
thinair ssh mytask 'sw_vers; git --version'
thinair ssh mytask 'cat > /tmp/a.sh' < a.sh
thinair ssh mytask 'open -a Safari https://example.com'
thinair shot mytask out.png            # then look at the picture
thinair down mytask
```

User `admin`, password `admin`, sudo without a password. Intel macOS with git and
clang, no Homebrew (it dropped Intel), no GPU acceleration: fine for Safari, shell
scripts, x86_64 or universal apps and installers. It cannot run arm64-only apps, and has
no Xcode or iOS simulator. For
clicking and typing in Safari use WebDriver: `safaridriver -p 4444` inside the VM is
already allowed. `screencapture` over SSH shows an empty desktop, so use `thinair shot`.

## Dev servers

```bash
thinair dev .                          # installs, runs `dev`, prints https://3000-dev-xxxxx.iacob.uk
thinair dev apps/web --port 5173 --env .env.local
thinair dev . -- sh -c 'npm run build && npm start'   # production build
thinair logs NAME
```

Git-ignored files are not copied, so pass an env file with `--env` when the app
needs one. The server must listen on 0.0.0.0.

## Limits

VMs reach the public internet on 80/443 only: no LAN, no cluster services. Put no
secrets in them. A few run at once; `thinair ls` shows them. Only stop your own.
