#!/bin/sh
set -eu
export TEST_DESKTOP_USER='{{USER}}'
cd /opt/qemu-guests
if [ "{{APPIUM}}" = 1 ]; then
    if [ "$(uname -s)" = Darwin ]; then
        ditto -xk appium-runtime.zip appium
    else
        python3 -m zipfile -e appium-runtime.zip appium
    fi
    chmod 755 appium/node
    ./appium/node relocate-runtime.cjs
    if [ -f setup-hooks.json ]; then
        ./appium/node run-setup-hooks.cjs
    fi
    chown -R {{USER}} appium
    chmod 644 appium-run.cjs
fi
if [ "$(uname -s)" = Darwin ]; then
    if [ "{{APPIUM}}" = 1 ]; then
        install -d -o {{USER}} /Users/{{USER}}/Library/LaunchAgents
        install -m 644 -o {{USER}} appium.plist /Users/{{USER}}/Library/LaunchAgents/com.me.qemu-guests.appium.plist
    fi
    exit 0
fi
if [ "{{APPIUM}}" = 1 ]; then
    install -m 644 appium.service /etc/systemd/system/qemu-guests-appium.service
fi
if [ -f desktop.json ]; then
    install -d -o {{USER}} -m 700 /opt/qemu-guests/state
    chmod 644 desktop-session.sh desktop_session.py desktop.json
    if [ "{{APPIUM}}" = 1 ]; then
        systemctl disable --now qemu-guests-appium.service
    fi
    if [ -f graphics.json ]; then
        chmod 644 verify-gpu.py
        account_home=$(getent passwd '{{USER}}' | cut -d: -f6)
        test -n "$account_home"
        install -d -m 700 -o {{USER}} "$account_home/.config" "$account_home/.config/autostart"
        install -m 644 -o {{USER}} desktop-autostart.desktop "$account_home/.config/autostart/qemu-guests-desktop.desktop"
    else
        install -m 644 desktop.service /etc/systemd/system/qemu-guests-desktop.service
        systemctl daemon-reload
        systemctl enable --now qemu-guests-desktop.service
    fi
elif [ "{{APPIUM}}" = 1 ]; then
    systemctl daemon-reload
    systemctl enable --now qemu-guests-appium.service
fi
