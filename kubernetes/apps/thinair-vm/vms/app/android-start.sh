#!/usr/bin/env bash
# Boots one Android emulator as a plain user, no sudo and no capabilities.
# adb is 127.0.0.1:5555 (kubectl port-forward reaches it), the live screen is
# noVNC on :6080, cropped to the device.
set -eu
export HOME=/data ANDROID_AVD_HOME=/data/avd ANDROID_EMULATOR_HOME=/data/.android DISPLAY=:0
W=${LCD%x*} H=${LCD#*x}
mkdir -p "$ANDROID_AVD_HOME" "$ANDROID_EMULATOR_HOME" /tmp/.X11-unix "$HOME/.config/Android Open Source Project"
printf '[General]\nshowNestedWarning=false\n' >"$HOME/.config/Android Open Source Project/Emulator.conf"
img=$(cd "$ANDROID_HOME" && find system-images -mindepth 3 -maxdepth 3 -type d | head -1 | tr / ';')
echo no | avdmanager create avd -n dev -k "$img" -d "$DEVICE" -p "$ANDROID_AVD_HOME/dev.avd" >/dev/null
cat >>"$ANDROID_AVD_HOME/dev.avd/config.ini" <<CFG
hw.keyboard=yes
hw.ramSize=3072
hw.cpu.ncore=4
hw.lcd.width=$W
hw.lcd.height=$H
disk.dataPartition.size=6G
showDeviceFrame=no
CFG
Xvfb :0 -screen 0 "$((W + 200))x$((H + 200))x24" -nolisten tcp &
until [ -S /tmp/.X11-unix/X0 ]; do sleep 0.2; done
# Without a window manager the emulator opens at +100+100.
x11vnc -display :0 -forever -shared -nopw -localhost -rfbport 5900 -clip "${W}x${H}+100+100" -quiet -bg -o /tmp/x11vnc.log
/opt/noVNC/utils/novnc_proxy --vnc 127.0.0.1:5900 --listen 6080 --web /opt/noVNC >/tmp/novnc.log 2>&1 &
exec emulator -avd dev -port 5554 -no-audio -no-boot-anim -no-snapshot -no-metrics -gpu swiftshader_indirect -accel on -fixed-scale
