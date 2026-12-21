# /// script
# requires-python = ">=3.10"
# dependencies = ["playwright==1.62.0", "psutil==7.2.2", "pywinauto==0.6.9"]
# ///
"""Exercise the built Windows app on an isolated, disposable library and QEMU disk."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import psutil
from pywinauto import Application, win32defines
from urllib.request import build_opener, ProxyHandler

from playwright.sync_api import expect, sync_playwright


def browser_endpoint(process, port):
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f'Application exited with {process.returncode}')
        try:
            with opener.open(f'http://127.0.0.1:{port}/json/version', timeout=1) as response:
                return json.load(response)['webSocketDebuggerUrl']
        except OSError:
            time.sleep(.1)
    raise TimeoutError('Local test WebView2 not available')


def main(binary, output):
    gui = binary / 'qemu-profile-gui.exe'
    cli = binary / 'qemu-profile.exe'
    with tempfile.TemporaryDirectory(prefix='qp-') as base:
        root = Path(base)
        env = dict(os.environ, QEMU_PROFILE_HOME=str(root / 'lib'),
                   QEMU_GUESTS_REGISTRY_DIR=str(root / 'reg'), QEMU_ALPINE_BASE_DIR=str(root / 'alpine'),
                   WEBVIEW2_USER_DATA_FOLDER=str(root / 'webview'))
        def run(*args):
            return subprocess.check_output([cli, *args], env=env, cwd=base, timeout=30)
        for preset, name in [('windows', 'windows-dev'), ('ubuntu', 'ubuntu-server'), ('macos-kvm', 'macos-lab')]:
            run('create', '--preset', preset, '--name', name)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        env['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'] = f'--remote-debugging-port={port}'
        process = subprocess.Popen([gui], cwd=base, env=env)
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.connect_over_cdp(browser_endpoint(process, port))
                ctx = browser.contexts[0]
                page = ctx.pages[0] if ctx.pages else ctx.wait_for_event('page', timeout=10000)
                page.set_default_timeout(12000)
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))

                def snap(name):
                    if output:
                        output.mkdir(exist_ok=True, parents=True)
                        page.screenshot(path=output / (name + '.png'))
                def click(name):
                    page.get_by_role('button', name=name, exact=True).click()

                expect(page.get_by_text('ubuntu-server', exact=True)).to_be_visible()
                snap('library')
                click('新建虚拟机')
                snap('presets')
                page.get_by_role('region', name='容器后端预设').get_by_role('button', name='Alpine Docker').click()
                expect(page.get_by_label('虚拟机名称')).to_have_value('alpine-docker')
                expect(page.get_by_label('结束端口')).to_have_value('auto')
                snap('backend-editor')
                click('检查配置')
                expect(page.get_by_text('20000 – 20127', exact=True)).to_be_visible()
                click('保存配置')
                expect(page.get_by_role('heading', name='alpine-docker')).to_be_visible()
                expect(page.get_by_title('复制 Docker API 地址')).to_be_visible()
                expect(page.get_by_text('虚拟机画面', exact=True)).to_have_count(0)
                expect(page.get_by_text('20000 – 20127', exact=True)).to_be_visible()
                if output:
                    expect(page.get_by_role('status')).to_have_count(0, timeout=6000)
                snap('backend-details')
                click('返回虚拟机')
                backend = page.get_by_role('region', name='容器后端', exact=True)
                expect(backend.get_by_role('article')).to_have_count(1)
                expect(page.get_by_role('region', name='工作虚拟机', exact=True).get_by_role('article')).to_have_count(3)
                snap('backend-overview')
                click('列表视图')
                expect(backend.get_by_role('button', name='管理后端')).to_be_visible()
                snap('backend-list')
                click('卡片视图')
                width, height = page.evaluate('() => [innerWidth,innerHeight]')
                page.set_viewport_size({'width': 820, 'height': 600})
                assert page.locator('main').evaluate('(e) => e.scrollWidth <= e.clientWidth')
                snap('backend-narrow')
                page.set_viewport_size({'width': width, 'height': height})
                click('新建虚拟机')
                page.get_by_role('button', name='QEMU · QCOW2 / RAW').click()
                page.get_by_label('虚拟机名称').fill('smoke')
                page.get_by_label('内存（MiB）').fill('512')
                page.get_by_label('磁盘大小').fill('64M')
                click('编辑 JSON')
                assert json.loads(page.get_by_label('原始 JSON').input_value())['name'] == 'smoke'
                click('表单模式')
                snap('editor')
                click('检查配置')
                click('保存配置')
                expect(page.get_by_role('heading', name='smoke')).to_be_visible()
                click('编辑配置')
                page.get_by_label('处理器（核）').fill('1')
                click('检查配置')
                click('保存配置')
                expect(page.get_by_text('1 vCPU', exact=True)).to_be_visible()
                click('启动')
                click('确认启动')
                img = page.get_by_alt_text('smoke 当前画面')
                expect(img).to_be_visible(timeout=25000)
                expect(img).to_have_js_property('complete', True)
                assert img.evaluate('(i) => i.naturalWidth') > 0
                stamp = page.locator('.live')
                expect(stamp).not_to_have_text(stamp.inner_text(), timeout=8000)
                snap('screen')
                click('返回虚拟机')
                snap('running')
                click('列表视图')
                page.get_by_role('searchbox').fill('smoke')
                expect(page.get_by_role('article')).to_have_count(1)
                click('smoke')
                click('强制退出')
                click('确认强制退出')
                expect(page.get_by_text('已停止', exact=True)).to_be_visible()
                # Use the OS picker owned by this test process. No system-wide input.
                source = root / 'source.json'
                source.write_text(json.dumps({'name': 'imported', 'os': 'ubuntu', 'ssh_port': 25432,
                    'state_dir': 'fixture', 'access_key': 'local-key', 'base_image': 'test.img'}))
                click('导入配置')
                app = Application(backend='win32').connect(process=process.pid)
                picker = app.window(class_name='#32770')
                picker.wait('visible', timeout=8)
                edit = picker.child_window(class_name='ComboBox', control_id=1148).child_window(class_name='Edit')
                edit.wait('visible enabled', timeout=6)
                edit.set_edit_text(str(source))
                assert edit.window_text() == str(source)
                # Invoke this dialog's Open button without relying on pointer coordinates.
                submit = picker.child_window(control_id=1, class_name='Button')
                submit.wait('visible enabled', timeout=3)
                submit.post_message(win32defines.BM_CLICK)
                picker.wait_not('visible', timeout=6)
                expect(page.get_by_label('虚拟机名称')).to_have_value('imported')
                click('检查配置')
                click('保存配置')
                expect(page.get_by_role('heading', name='imported')).to_be_visible()
                assert not (root / 'fixture').exists()
                assert not errors, errors
                print('PASS: WebView2 + Tauri IPC + QEMU screen')
                browser.close()
            except BaseException:
                if 'page' in locals() and not page.is_closed():
                    print(page.locator('body').inner_text()[-1100:])
                    snap('failure')
                raise
            finally:
                subprocesses = []
                if process.poll() is None:
                    subprocesses = psutil.Process(process.pid).children(recursive=True)
                    process.terminate()
                process.wait(timeout=10)
                psutil.wait_procs([p for p in subprocesses if p.is_running() and p.name().lower() == 'msedgewebview2.exe'], timeout=10)
                for item in json.loads(run('list', '--json'))['machines']:
                    if item['name'] == 'smoke' and item['launch']:
                        run('stop', 'smoke', '--if-launch', item['launch'], '--force')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bin', type=Path, default=Path('target/release'))
    parser.add_argument('--output', type=Path)
    options = parser.parse_args()
    main(options.bin.resolve(), options.output)
