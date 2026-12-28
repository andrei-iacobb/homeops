---
name: remote-simulators
description: Boot a throwaway iPhone or iPad simulator, Android phone, Android tablet or macOS VM with Xcode, or run a dev server at an internal URL. Use for "run the android emulator", "test on android", "run the ios simulator", "test on iphone", "adb connect", "check it on a tablet", "I need a mac", "test in Safari", "run the dev server", "give me a preview URL". Not for building APKs.
---

# Throwaway VMs: `thinair`

Every worker and the Mac have `thinair`. Everything it starts runs in the home
cluster, gets a live URL (open it on the home network, Authentik login) and
deletes itself at its ttl. Always run `thinair down NAME` when you finish.

| You need | Command |
| --- | --- |
| Android 14 phone | `thinair phone mytask` |
| Android 14 tablet | `thinair tablet mytask` |
| iPhone 16, iOS 18.3 | `thinair iphone mytask` |
| iPad Pro 11, iOS 18.3 | `thinair ipad mytask` |
| macOS 14 with Xcode 16.2 | `thinair mac mytask` |
| A dev server with a URL | `thinair dev path/to/app` |
| A clean Linux box | `thinair up mytask`, then `thinair sh mytask 'cmd'` |
| Newer iOS or Xcode, Metal, a real iPhone | not here: a thread on Andrei's Mac, with the T3 device tools |
| A page at phone width | headless Chrome with a mobile viewport; no VM needed |

`phone`, `tablet`, `iphone`, `ipad` and `mac` print the VM's name, then its live screen URL. Give the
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

## iPhone and iPad

`thinair iphone` boots a Mac with the simulator open on its screen (2 to 3 minutes).
Everything runs inside that Mac, through `thinair ssh`:

```bash
thinair iphone mytask
thinair ssh mytask 'xcrun simctl openurl booted https://example.com'
git archive HEAD | thinair ssh mytask 'mkdir -p app && tar -xf - -C app'   # then build there with xcodebuild
thinair ssh mytask 'xcrun simctl install booted path/My.app && xcrun simctl launch booted com.example.app'
thinair ssh mytask 'xcrun simctl io booted screenshot /tmp/s.png >&2; cat /tmp/s.png' > out.png
thinair ssh mytask 'agent-device open com.example.app --platform ios; agent-device snapshot -i --platform ios'
thinair ssh mytask 'agent-device press @e4 --platform ios'     # retry once if it times out
thinair down mytask
```

- Build for `x86_64` simulators: an arm64-only `.app` or library does not run.
- No Metal, so games, 3D, some blurs and the wallpaper stay black or crash. Slow or
  black for the first seconds after an app starts is normal: wait and look again.
- Push notifications from Apple do not arrive. Crash reports are off on the Mac; turn
  them on with `launchctl enable gui/501/com.apple.ReportCrash`, or use
  `xcrun simctl launch --console booted ID`.
- Node is installed; CocoaPods is not.

## macOS

```bash
thinair mac mytask                     # about a minute, ends on a logged-in desktop
thinair ssh mytask 'sw_vers; git --version'
thinair ssh mytask 'cat > /tmp/a.sh' < a.sh
thinair ssh mytask 'open -a Safari https://example.com'
thinair shot mytask out.png            # then look at the picture
thinair down mytask
```

User `admin`, password `admin`, sudo without a password. Intel macOS with Xcode 16.2, git
and Node, no Homebrew (it dropped Intel), no GPU acceleration: fine for Safari, shell
scripts, x86_64 or universal apps and installers. It cannot run arm64-only apps. For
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
secrets in them. A few run at once, but only two Macs (iPhones and iPads count); `thinair ls` shows them. Only stop your own.
