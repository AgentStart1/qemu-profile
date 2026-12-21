#!/usr/bin/env python3
"""Run a foreground Ubuntu test with prebuilt files in a private user service."""
import argparse
from pathlib import Path
import shlex
import sys

from guest_config import load
from guest_packages import ensure_packages
from guest_reports import collect, digest, manifest, validate_files, verify_delivery
import guest_reuse
from process_identity import write_record
from test_cleanup_diagnostics import report_cleanup
from test_cli_lifecycle import CliSignalScope
from test_environment_owner import TestEnvironmentOwner
from test_guest_transport import GuestTransport


def run(args, owner):
    config = load(args.profile)
    if config['os'] != 'ubuntu' or not args.command or not 1 <= args.timeout <= 86400:
        raise ValueError('An Ubuntu profile, test command and timeout in 1..86400 seconds are required')
    sources = args.input + args.executable
    validate_files(sources, args.report)
    output = args.output_dir.resolve()
    with owner:
        session = guest_reuse.reserve_guest(owner, config)
        output.mkdir(mode=0o700)
        transport = GuestTransport(config, output / 'transport')
        owner.own_transport(transport)

        def verify():
            if guest_reuse.ready_record(config) != session:
                raise RuntimeError('Guest session changed during native test')

        def checked_command(command):
            verify()
            return [*transport.ssh(), transport.target, command]

        def shell(command, timeout=30):
            return transport.run(checked_command(command), timeout=timeout).strip()

        shell('systemctl --user show --property=Version >/dev/null && systemd-run --help | grep -q expand-environment')
        ensure_packages(transport, args.package, owner)
        owner.checkpoint()
        # Know the exact target even if SSH loses the mkdir acknowledgement.
        token = owner.token
        plan = manifest(token, output, args.report)
        root, unit = plan['directory'], plan['unit']
        recovery = output / 'recovery.json'
        reports_pending = False
        delivered = {}

        def cleanup():
            active = f'systemctl --user list-units --all --no-legend --plain {unit}'
            if shell(active):
                shell(f'systemctl --user stop {unit}')
                if shell(active):
                    raise RuntimeError('Native test unit is still present')
            if reports_pending:
                raise RuntimeError('Report transfer incomplete; preserve the private guest directory')
            if delivered:
                verify_delivery(output, plan, delivered)
            if not owner.cleanup_uncertain:
                owner.mark_work('native-cleanup', **delivered)
            shell(f'rm -rf -- {root}')
            recovery.unlink(missing_ok=True)

        create = checked_command(f'mkdir -m 700 -- {root} && printf %s {root}')
        write_record(recovery, plan)
        owner.mark_work('native-staging')
        with owner.guest_mutation():
            if transport.run(create, timeout=30).strip() != root.encode():
                raise RuntimeError('Unconfirmed private guest directory')
            # A collision or ambiguous response never authorizes deletion.
            owner.callback(cleanup)
        for source in sources:
            target = root + '/' + source.name
            expected = digest(source)
            transport.upload(source.resolve(), target)
            if shell('sha256sum -- ' + target).split()[0].decode() != expected:
                raise RuntimeError('Prebuilt file checksum mismatch')
            if source in args.executable:
                shell('chmod u+x -- ' + target)

        # A transient per-test cgroup bounds descendants even on SSH interruption.
        # argv crosses SSH as quoted arguments. The service runs as the guest user.
        command = ['systemd-run', '--user', '--quiet', '--wait', '--pipe', '--collect',
                   '--expand-environment=no', '--unit=' + unit, '--working-directory=' + root,
                   '-p', 'RuntimeMaxSec=' + str(args.timeout), '-p', 'TimeoutStopSec=10',
                   '--', '/usr/bin/env', '-u', 'AT_SPI_BUS_ADDRESS', '-u', 'NO_AT_BRIDGE',
                   '-u', 'DISPLAY', '-u', 'WAYLAND_DISPLAY', 'XDG_RUNTIME_DIR=' + root + '/runtime',
                   *args.command]
        shell(f'mkdir -m 700 {root}/runtime')
        owner.mark_work('native', reports=args.report, destination=plan['destination'])
        reports_pending = True
        raw_status = shell(f'cd {root} || exit 1\n' + shlex.join(command)
                           + ' </dev/null >stdout.log 2>stderr.log\nrc=$?\n'
                           + 'printf "%d" "$rc" >exit-code.txt && mkdir -m 700 -- .finished && printf "%d" "$rc"',
                           args.timeout + 60)
        delivered = collect(output, plan, raw_status, transport, shell, verify)
        reports_pending = False
        return delivered['status']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', type=Path)
    parser.add_argument('--input', type=Path, action='append', default=[])
    parser.add_argument('--executable', type=Path, action='append', default=[])
    parser.add_argument('--package', action='append', default=[])
    parser.add_argument('--report', action='append', default=[])
    parser.add_argument('--output-dir', type=Path, required=True, help='New private directory for this run')
    parser.add_argument('--timeout', type=int, default=300)
    parser.add_argument('command', nargs='+')
    args = parser.parse_args(argv)
    with CliSignalScope() as cli:
        owner = TestEnvironmentOwner(cancellation=cli.cancellation)
        cli.execute(lambda: run(args, owner))
        result = cli.result(owner)
        report_cleanup(result.cleanup, sys.stderr)
        if result.status is None:
            raise result.error
        return result.status


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f'Native guest operation failed: {error}')
