#!/bin/bash
# Run inside the new macOS once SSH is on: ssh admin@... 'bash -s' < prepare.sh
# Turns a fresh install into the image `thinair mac` clones.
echo admin | sudo -S -p "" sh -c 'echo "admin ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/admin; chmod 440 /etc/sudoers.d/admin'
sudo pmset -a sleep 0 displaysleep 0 disksleep 0 powernap 0
sudo systemsetup -settimezone Europe/London >/dev/null 2>&1
# log in to the desktop by itself (password "admin" in Apple's kcpassword encoding)
/usr/bin/perl -e '@k=(0x7d,0x89,0x52,0x23,0xd2,0xbc,0xdd,0xea,0xa3,0xb9,0x1f);@p=unpack("C*","admin");push@p,0 while @p%12;print pack("C*",map{$p[$_]^$k[$_%11]}0..$#p)' | sudo tee /etc/kcpassword >/dev/null
sudo chmod 600 /etc/kcpassword
sudo defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser admin
defaults -currentHost write com.apple.screensaver idleTime 0
sudo sysadminctl -screenLock off -password admin 2>&1 | tail -1
# no updates, no analytics, no indexing: clones live for hours
sudo softwareupdate --schedule off
for k in AutomaticDownload AutomaticallyInstallMacOSUpdates ConfigDataInstall CriticalUpdateInstall; do
  sudo defaults write /Library/Preferences/com.apple.SoftwareUpdate $k -bool false
done
sudo defaults write "/Library/Application Support/CrashReporter/DiagnosticMessagesHistory.plist" AutoSubmit -bool false
sudo mdutil -a -i off >/dev/null
# macOS asks to identify QEMU's keyboard at every login, whatever is saved: close it
mkdir -p ~/Library/LaunchAgents
cat > ~/Library/LaunchAgents/uk.iacob.no-keyboard-assistant.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>uk.iacob.no-keyboard-assistant</string>
<key>RunAtLoad</key><true/>
<key>ProgramArguments</key><array><string>/bin/bash</string><string>-c</string>
<string>for i in {1..120}; do pkill -x KeyboardSetupAssistant; sleep 1; done</string></array>
</dict></plist>
PLIST
plutil -lint ~/Library/LaunchAgents/uk.iacob.no-keyboard-assistant.plist
sudo safaridriver --enable
sudo launchctl enable system/com.openssh.sshd
defaults write com.apple.dock launchanim -bool false
defaults write NSGlobalDomain NSAutomaticWindowAnimationsEnabled -bool false
defaults write com.apple.loginwindow TALLogoutSavesState -bool false
pkill -x Terminal; rm -rf ~/Library/Saved\ Application\ State/*
# git and clang (Homebrew no longer supports Intel)
touch /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
clt=$(softwareupdate -l 2>/dev/null | sed -n 's/^\* Label: \(Command Line Tools.*\)/\1/p' | tail -1)
sudo softwareupdate -i "$clt" --agree-to-license
rm -f /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
git --version
