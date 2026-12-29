---
name: remote-simulators
description: Boot a throwaway iPhone or iPad simulator, Android phone, Android tablet or macOS VM with Xcode, or run a dev server at an internal URL. Use for "run the android emulator", "test on android", "run the ios simulator", "test on iphone", "adb connect", "check it on a tablet", "I need a mac", "test in Safari", "run the dev server", "give me a preview URL". Not for building APKs.
---

# Throwaway VMs: `thinair`

Run `thinair` on a fleet worker or the Mac with the home-cluster kubeconfig.
On the Mac, run `export KUBECONFIG=$HOME/homeops/kubeconfig` if needed. All sandboxes
run on `home-cluster` and expire automatically. Open screen and dev URLs on
the home network and sign in with Authentik. Run `thinair down NAME` when done.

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
thinair phone mytask                    # claims the warm phone when available
thinair adb phone-mytask install app.apk
serial=$(thinair connect phone-mytask) # keep adb connected for agent-device
adb -s "$serial" reverse tcp:8081 tcp:8081 # optional Metro on this machine
thinair down phone-mytask
```

Use the full name printed by `thinair`, for example `phone-mytask` or
`tablet-mytask`. Tablets boot on demand. `thinair adb` installs platform tools
if needed. In T3 Code, open the connected Android device in the Device panel
and use its bound `agent-device` command for opening apps, taps and screenshots.

In a shell outside T3 Code, use the serial from `thinair connect`.

```bash
npx -y agent-device@latest open settings --platform android --serial "$serial"
npx -y agent-device@latest snapshot -i --platform android --serial "$serial"
npx -y agent-device@latest press @e1 --platform android --serial "$serial"
thinair shot phone-mytask out.png      # look at this image
```

## iPhone and iPad

`thinair iphone` boots a Mac with the simulator open on its screen (about 90 s). The first app or
page you open takes about another minute while iOS settles: wait, do not restart it.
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
thinair dev . --watch                  # print a URL and sync edits in the foreground
thinair dev apps/web --port 5173 --env .env.local
thinair dev . -- sh -c 'npm run build && npm start'
thinair logs dev-NAME
thinair down dev-NAME
```

`dev` runs the project's `dev` script with the selected package manager by
default. The default port is 3000. Vite receives host and port flags automatically.
Other servers and custom commands must listen on `0.0.0.0` and honor `PORT`.
For a checkout containing multiple apps, sync starts at the checkout root and
the server runs from the app directory.

Re-run the same command to sync and reuse the sandbox and its dependencies.
Use `--name NAME` to run a second sandbox from the same checkout. The first
successful launch and each subsequent invocation set a 4h TTL by default.
Pressing Ctrl-C after the URL appears stops sync and leaves the server running.
`thinair down dev-NAME` removes the sandbox and its dependency cache.

The client needs `rg` and `python3`. Sync includes regular files selected by
ripgrep's ignore rules and propagates their edits and deletions. Add large
generated directories to `.gitignore`. Symlinks, `node_modules`, and env files
are excluded. For an app that needs local configuration, pass a file with
`--env` to copy it as `.env.local`. Keep credentials out of the sandbox.

## Limits

VMs reach the public internet on 80/443. The whole fleet shares **one Mac at a time**
(iPhones and iPads count) and up to two or three Android devices. If a start is
refused, someone else has the slot: wait or ask, do not stop theirs. Run `thinair ls` to see current claims and their expiry times.
Only stop your own.
