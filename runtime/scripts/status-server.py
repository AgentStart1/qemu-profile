# /// script
# requires-python = ">=3.10"
# dependencies = ["openai-mcp-extensions==0.1.0", "mcp==2.2.0", "psutil==7.1.0"]
# ///
"""Local MCP App: VM state, service health, and container list."""
from mcp.server.apps import APP_MIME_TYPE, Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.resources import TextResource
import base64
import json
import os
import re
import subprocess
from mcp_types import ToolAnnotations, CallToolResult, TextContent, Annotations
from openai_mcp_extensions import OpenAIExtensions, OpenAIGlobalEntrypoint, OpenAIThreadEntrypoint, OpenAIUiToolMetadata
from status import ROOT, collect_status
from guest_screen import capture

CLI = os.environ.get('QEMU_PROFILE_CLI')


def catalog():
    # Send only public status metadata to the host. In particular, keep local
    # paths, revision tokens, launch identifiers and diagnostics out of MCP.
    data = json.loads(subprocess.check_output([CLI, 'list', '--json'], timeout=15))
    items = []
    for vm in data['machines']:
        item = {key: vm[key] for key in ('id', 'name', 'os', 'graphical', 'cpus', 'memory',
                                         'state', 'pid', 'screenAvailable', 'diskPresent')}
        item['ssh_port'] = vm['sshPort']
        if vm['engine'] == 'work' and vm['servicePort']:
            item['appiumEndpoint'] = 'http://127.0.0.1:' + str(vm['servicePort'])
        items.append(item)
    return {'state': 'available', 'items': items}


def screen(guest_id):
    if not CLI:
        return capture(guest_id)
    if not re.fullmatch('[0-9a-f]{24}', guest_id):
        raise ValueError('Invalid guest ID')
    data = subprocess.check_output([CLI, 'screenshot', guest_id, '-o', '-'], timeout=15, stderr=subprocess.DEVNULL)
    if not data.startswith(b'\x89PNG\r\n\x1a\n') or len(data) > 8 * 1024 * 1024:
        raise ValueError('Invalid screen')
    return {'guestId': guest_id, 'data': base64.b64encode(data).decode('ascii'), 'mimeType': 'image/png'}


URI = "ui://qemu-guests/status"
apps = Apps()
apps.add_resource(TextResource(
    uri=URI, name="QEMU Docker status panel", mime_type=APP_MIME_TYPE,
    text=(ROOT / "templates/status-panel.html").read_text(encoding="utf-8"),
    meta={"ui": {"csp": {"connectDomains": [], "resourceDomains": []}}},
))


@apps.tool(
    name="qemu_docker_status", title="VM & Containers", resource_uri=URI,
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
    meta={"openai/ui": OpenAIUiToolMetadata(entrypoints=[OpenAIGlobalEntrypoint(), OpenAIThreadEntrypoint()]).model_dump(by_alias=True, exclude_none=True)},
)
def qemu_docker_status() -> CallToolResult:
    """Show QEMU state, service health, system CPU/memory, and container CPU/memory."""
    snapshot = collect_status()
    if CLI:
        try:
            snapshot['workGuests'] = catalog()
        except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
            snapshot['warnings'].append('Profile catalog unavailable. Showing legacy guest registrations only.')
    return CallToolResult(structured_content=snapshot, content=[TextContent(type="text", text=json.dumps(snapshot), annotations=Annotations(audience=["assistant"]))])


@apps.tool(
    name="qemu_guest_screen", title="Work VM screen", resource_uri=URI,
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
    visibility=["app"],
)
def qemu_guest_screen(guest_id: str) -> CallToolResult:
    """Read one PNG frame from a registered graphical work VM; never send input."""
    try:
        frame = screen(guest_id)
        return CallToolResult(structured_content=frame, content=[])
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
        return CallToolResult(is_error=True, content=[TextContent(type="text", text="Work VM screen is unavailable. Refresh guest status.")])


server = MCPServer("qemu-docker-status", extensions=[apps, OpenAIExtensions()])
if __name__ == "__main__":
    server.run(transport="stdio")
