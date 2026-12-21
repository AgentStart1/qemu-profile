"""Run an opt-in real pointer and accessibility test in an isolated Ubuntu display."""
import os
from pathlib import Path
import subprocess
import sys
import time


ARCHIVE = Path(sys.argv[0]).resolve()


def verify_rollover():
    import gi
    gi.require_version('Atspi', '2.0')
    from gi.repository import Atspi, GLib

    library = Path('/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1')
    if not library.is_file():
        raise RuntimeError('Ubuntu amd64 libfaketime is required')
    Atspi.init()
    desktop = Atspi.get_desktop(0)
    # Only the application sees a simulated date. Test deadlines and D-Bus use real time.
    environment = dict(os.environ, LD_PRELOAD=str(library), FAKETIME='@2030-12-31 23:59:45',
                       FAKETIME_DONT_FAKE_MONOTONIC='1', TZ='UTC', GIO_USE_VFS='local')
    app = subprocess.Popen([sys.executable, '-I', '-B', ARCHIVE, '--window'], env=environment)
    try:
        def await_state(year, checked, seconds):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if app.poll() is not None:
                    raise RuntimeError('GTK application exited before verification')
                while GLib.MainContext.default().iteration(False):
                    pass
                for index in range(desktop.get_child_count()):
                    application = desktop.get_child_at_index(index)
                    if application is None or application.get_process_id() != app.pid:
                        continue
                    for number in range(application.get_child_count()):
                        window = application.get_child_at_index(number)
                        if window.get_name() != 'Year reminder' or not window.get_child_count():
                            continue
                        control = window.get_child_at_index(0)
                        control.clear_cache()
                        states = control.get_state_set()
                        if (control.get_role() == Atspi.Role.CHECK_BOX
                                and control.get_name() == f'Remind me in {year}'
                                and states.contains(Atspi.StateType.SHOWING)
                                and bool(states.contains(Atspi.StateType.CHECKED)) == checked):
                            print(f'AT-SPI checkbox year={year} checked={checked}', flush=True)
                            return control
                time.sleep(.1)
            raise AssertionError(f'Missing AT-SPI checkbox year={year} checked={checked}')

        control = await_state(2030, False, 10)
        box = control.get_extents(Atspi.CoordType.SCREEN)
        if box.width <= 0 or box.height <= 0:
            raise AssertionError('Checkbox has no clickable area')
        subprocess.run(['xdotool', 'mousemove', str(box.x + box.width // 2),
                        str(box.y + box.height // 2), 'click', '1'], check=True, timeout=3)
        await_state(2030, True, 4)
        await_state(2031, True, 22)
    finally:
        if app.poll() is None:
            app.terminate()
        app.wait(timeout=5)


def main():
    if sys.argv[1:] == ['--window']:
        from year_window import run
        return run()

    os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
    import pytest

    # Collect the precompiled test directly, without extracting or rewriting Python sources.
    class DesktopSmoke(pytest.File):
        def collect(self):
            yield pytest.Function.from_parent(self, name='test_click_across_year', callobj=verify_rollover)

    class ArchivePlugin:
        def pytest_collect_file(self, file_path, parent):
            if file_path.resolve() == ARCHIVE:
                return DesktopSmoke.from_parent(parent, path=file_path)

    return pytest.main(['-p', 'no:cacheprovider', '--assert=plain', '--tb=short',
                        '--junitxml=smoke.xml', *sys.argv[1:], str(ARCHIVE)], plugins=[ArchivePlugin()])


if __name__ == '__main__':
    sys.exit(main())
