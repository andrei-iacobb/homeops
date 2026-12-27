---
name: remote-simulators
description: Run a throwaway Android emulator (phone or tablet) or find out where iOS simulators run. Use for "run the android emulator", "test on android", "open the emulator", "adb connect", "check it on a tablet", "ios simulator" or "test the app on a phone". Not for building APKs.
---

# Simulators and emulators

| You need | Where it runs | How |
| --- | --- | --- |
| Android phone or tablet | the T3OS worker (a VM with KVM) | `droid`, below |
| iOS, iPadOS | Andrei's Mac only | a thread on the Mac, with the T3 device tools |
| A web page at phone size | any worker | headless Chrome with a mobile viewport; no emulator needed |

Alpha and gamma have no `/dev/kvm`, so `droid` does not work there. Hand the Android
part to a thread on the T3OS worker. Do not start an emulator on the cluster, on
devbox (retired) or at `android.iacob.uk` (gone).

## Android with droid

```bash
s=$(droid up mytask --device tablet --ttl 1h)   # phone (default), tablet or small
droid adb mytask install path/to/app.apk
droid adb mytask reverse tcp:8081 tcp:8081      # Metro/Expo on this machine
droid shot mytask out.png                       # then look at the picture
droid down mytask                               # always, when you finish
```

- `droid up` prints the adb serial. The emulator is Android 16 (API 36), headless,
  freshly wiped, and deletes itself at its ttl (2h unless you say otherwise).
- At most 3 run at once. `droid ls` shows them. Only stop the ones you started.
- To tap and type, use agent-device with that serial:
  `agent-device open <package> --platform android --serial $s`, then `snapshot -i`,
  `press @e3`, `fill @e5 "text"`, `screenshot out.png`. `agent-device help` lists the rest.
- Report what you saw with a screenshot, not from the code alone.

## iOS

Apple allows macOS and its simulators only on Apple hardware, so there is none on the
servers. In a thread on the Mac, use `device_list`, then `device_open`. From a worker,
say that the iOS check needs the Mac and leave it for a Mac thread.

A throwaway macOS desktop (not a simulator) also exists on the Mac: `macvm up`,
`macvm sh <name> <cmd>`, `macvm down <name>`. It has no Xcode.
