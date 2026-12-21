"""Read-only desktop and optional runtime acceptance; no container backend is required."""
import json
import urllib.request
from pathlib import Path
import re
import subprocess
if {{DESKTOP}}:
    import desktop_session
    desktop_session.verify()
    subprocess.run(['pgrep', '-u', '{{USER}}', '-x', 'xfce4-session'], check=True, capture_output=True)
    requirements = json.loads(Path('/opt/qemu-guests/runtime-requirements.json').read_text())
    if 'java' in requirements:
        version = subprocess.check_output(['java', '-version'], stderr=subprocess.STDOUT).decode()
        assert int(re.search(r'version "(\d+)', version)[1]) == requirements['java'], 'Java runtime version mismatch'
if {{GPU}}:
    subprocess.run(['python3', '/opt/qemu-guests/verify-gpu.py'], check=True, timeout=10)
if {{APPIUM}}:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:4723/status', timeout=3) as response:
        assert json.load(response)['value']['ready'], 'Appium not ready'
