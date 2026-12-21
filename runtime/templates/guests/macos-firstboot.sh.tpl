#!/bin/bash
set -euo pipefail
[ ! -f /var/db/qemu-guests-ready ] || exit 0
cd /opt/qemu-guests
if ! id '{{USER}}' >/dev/null 2>&1; then
    /usr/sbin/sysadminctl -addUser '{{USER}}' -fullName Developer -admin \
        -password "$(cat account-password)" >/dev/null 2>&1
fi
install -d -m 700 -o '{{USER}}' -g staff '/Users/{{USER}}'
install -d -m 700 -o '{{USER}}' -g staff '/Users/{{USER}}/.ssh'
install -m 600 -o '{{USER}}' -g staff access.pub '/Users/{{USER}}/.ssh/authorized_keys'
# An installer LaunchDaemon enables the stock SSH service before any user login.
launchctl enable system/com.openssh.sshd
launchctl load -w /System/Library/LaunchDaemons/ssh.plist 2>/dev/null || launchctl kickstart system/com.openssh.sshd
# A pre-existing SSH access group restricts PAM even after a key is accepted.
if dseditgroup -o read com.apple.access_ssh >/dev/null 2>&1; then
    dseditgroup -o edit -a '{{USER}}' -t user com.apple.access_ssh
fi
prefs='/Users/{{USER}}/Library/Preferences/com.apple.SetupAssistant'
install -d -m 700 -o '{{USER}}' -g staff '/Users/{{USER}}/Library/Preferences'
for flag in DidSeeAccessibility DidSeeAppearanceSetup DidSeeCloudSetup DidSeePrivacy DidSeeScreenTime DidSeeSiriSetup DidSeeSyncSetup DidSeeTouchIDSetup DidSeeTrueToneSetup RunNonInteractive; do
    defaults write "$prefs" "$flag" -bool YES
done
defaults write "$prefs" LastSeenCloudProductVersion -string "$(sw_vers -productVersion)"
defaults write "$prefs" LastSeenBuddyBuildVersion -string "$(sw_vers -buildVersion)"
chown '{{USER}}:staff' "$prefs.plist"
# The standard QEMU USB keyboard is ANSI (product 1, vendor 1575, country 0).
# Preserve any other keyboard mappings supplied by an operator.
defaults write /Library/Preferences/com.apple.keyboardtype keyboardtype -dict-add '1-1575-0' -int 40
bash bootstrap.sh
/usr/bin/fdesetup status | grep -Fx 'FileVault is Off.' >/dev/null
# The package builder prepared login-data. Never emit either account file in logs.
/usr/bin/dscl . -authonly '{{USER}}' "$(cat account-password)" >/dev/null 2>&1
test -s login-data
temporary=$(mktemp /etc/.kcpassword.XXXXXXXX)
trap 'rm -f "$temporary"' EXIT
install -m 600 -o root -g wheel login-data "$temporary"
mv -f "$temporary" /etc/kcpassword
trap - EXIT
defaults write /Library/Preferences/com.apple.loginwindow oneTimeAutoLogin -bool false
defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser -string '{{USER}}'
defaults write /Library/Preferences/com.apple.loginwindow autoLoginUserScreenLocked -bool false
[ -s /etc/kcpassword ]
[ "$(defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser)" = '{{USER}}' ]
/usr/bin/pmset -a sleep 0 displaysleep 0
# This dedicated account must not enter its idle screen saver during host tests.
# Keep authentication policies unchanged; an explicitly locked session stays locked.
/usr/bin/sudo -H -u '{{USER}}' /usr/bin/defaults -currentHost write com.apple.screensaver idleTime -int 0
# Sequoia can retain this separate Terms cookie despite startosinstall's
# --agreetolicense. It takes precedence over .AppleSetupDone at loginwindow.
# https://github.com/jamf/Setup-Manager/discussions/96
rm -f /var/db/.AppleSetupTermsOfService
touch /var/db/.AppleSetupDone /var/db/qemu-guests-ready
rm -f account-password login-data
/sbin/shutdown -r now
