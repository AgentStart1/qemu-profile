[Unit]
Description=Isolated test desktop
After=network.target
[Service]
User={{USER}}
ExecStart=/usr/bin/dbus-run-session -- /bin/bash /opt/qemu-guests/desktop-session.sh
Restart=on-failure
[Install]
WantedBy=multi-user.target
