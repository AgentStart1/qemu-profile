#!/usr/bin/env python3
"""Keep an authenticated loopback Appium tunnel open until interrupted."""
import argparse
import sys
import tempfile
from guest_config import load
from guest_reuse import reserve_guest
from test_cleanup_diagnostics import report_cleanup
from test_cli_lifecycle import CliSignalScope
from test_environment_owner import CleanupUncertain, TestEnvironmentOwner
from test_guest_transport import GuestTransport


class TunnelDisconnected(CleanupUncertain):
    def __init__(self, status):
        self.status = status
        super().__init__('Appium tunnel disconnected; verify remote sessions before reuse')


def connect(config, owner):
    with owner:
        reserve_guest(owner, config)
        logs = owner.enter_context(tempfile.TemporaryDirectory(prefix='appium-tunnel-'))
        transport = GuestTransport(config, logs)
        owner.callback(transport.close)
        port = config['appium']['host_port']
        owner.mark_work('appium')
        tunnel = transport.forward(['-L', f'127.0.0.1:{port}:127.0.0.1:4723'])
        print(f'Appium endpoint: http://127.0.0.1:{port}', flush=True)
        status = owner.wait(tunnel)
        # Ctrl+C may reach SSH and its supervisor in the same wait cycle.
        owner.checkpoint()
        # A lost forward does not close a remote WebDriver session.
        if status:
            raise TunnelDisconnected(status)
        return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile')
    args = parser.parse_args(argv)
    config = load(args.profile)
    if 'appium' not in config:
        parser.error('This guest profile has no Appium endpoint')
    with CliSignalScope() as cli:
        owner = TestEnvironmentOwner(cancellation=cli.cancellation)
        cli.execute(lambda: connect(config, owner))
        result = cli.result(owner)
        report_cleanup(result.cleanup, sys.stderr)
        if isinstance(result.error, TunnelDisconnected):
            return result.error.status
        if result.status is None:
            raise result.error
        return result.status


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f'Appium tunnel failed: {error}')
