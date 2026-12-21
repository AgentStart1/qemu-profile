"""Small GTK application with a live UTC year and a persistent user selection."""
from datetime import datetime, timezone

import gi

gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk


def run():
    window = Gtk.Window(title='Year reminder')
    window.set_border_width(24)
    window.set_default_size(320, 120)
    window.connect('destroy', Gtk.main_quit)
    reminder = Gtk.CheckButton()
    window.add(reminder)

    def refresh():
        label = f'Remind me in {datetime.now(timezone.utc).year}'
        if reminder.get_label() != label:
            reminder.set_label(label)
            reminder.get_accessible().set_name(label)
        return True

    refresh()
    window.show_all()
    GLib.timeout_add(200, refresh)
    Gtk.main()
