"""Use real wheel installation and loopback HTTP for the release entry points."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime" / "guanjia"
sys.path.insert(0, str(RUNTIME))

from butler_lib.login_broker import LoginBroker, _endpoint
from butler_lib.picker_http import LocalPicker


class ReleaseContractTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("wheel"), "Install the dev extra to build a wheel")
    def test_installed_wheel_assets_and_standalone_workspace_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            source.mkdir()
            for name in ("pyproject.toml", "README.md", "LICENSE"):
                shutil.copyfile(ROOT / name, source / name)
            for name in ("guanjia", "mcp"):
                shutil.copytree(
                    ROOT / "runtime" / name, source / "runtime" / name,
                    ignore=shutil.ignore_patterns("__pycache__", "runs", "workcopies"),
                )
            wheels = base / "wheels"
            installed = base / "installed"
            self._run(
                "-m", "pip", "wheel", "--no-cache-dir", "--no-deps", "--no-build-isolation",
                "--wheel-dir", str(wheels), ".", cwd=source,
            )
            wheel, = wheels.glob("guanjia-*.whl")
            self._run(
                "-m", "pip", "install", "--no-cache-dir", "--no-deps", "--target",
                str(installed), str(wheel), cwd=base,
            )
            home = base / "home"
            data_dir = home / ".guanjia"
            data_dir.mkdir(parents=True)
            allowed = base / "allowed"
            allowed.mkdir()
            config = data_dir / "mcp-allowed-roots.json"
            config.write_text(json.dumps({"allowedRoots": [str(allowed)]}), encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": str(installed), "PYTHONDONTWRITEBYTECODE": "1",
                   "USERPROFILE": str(home)}
            env.pop("GUANJIA_DATA_DIR", None)
            env.pop("GUANJIA_ALLOWED_ROOTS", None)
            self._run(
                "-c", """
import sys
from pathlib import Path
from butler_lib import backends, backend_runtime, panel_assets
from runtime.mcp import guides, mcp_context, mcp_server

installed, config, allowed = map(Path, sys.argv[1:])
assert Path(backends.__file__).is_relative_to(installed)
assert panel_assets.app_version() != 'dev'
assert guides.initialize_instructions()
assert guides.read_resource(guides.TOOLS_URI, tools=mcp_server._tools_for_host()) is not None
for backend in ('qoder', 'qoder_cn', 'qoderwork_cn'):
    bridge, *_ = backends.get_backend(backend).required_paths
    assert Path(bridge).parent == backend_runtime.BRIDGES_DIR and Path(bridge).is_file()
assert (backend_runtime.DRIVERS_DIR / 'qoder_turn.mjs').is_file()
assert (backend_runtime.BRIDGES_DIR / 'hide_windows_preload.cjs').is_file()
panel = mcp_server.PICKER_PAGE
assert 'guanjia-model-picker' in panel_assets.render_panel_html(panel)
for name in ('watch_hidden.py', 'watch_workflow.py'):
    assert (panel.parent.parent / name).is_file()
assert mcp_context.allowed_roots() == ([str(allowed)], str(config)), mcp_context.allowed_roots()
""", str(installed), str(config), str(allowed), cwd=base, env=env,
            )

    def test_login_broker_starts_while_panel_holds_its_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            page = ROOT / "runtime" / "mcp" / "panel" / "index.html"
            panel = LocalPicker(page, {}, port=0)
            panel_port = urlsplit(panel.url).port
            env = {"GUANJIA_DATA_DIR": tmp, "GUANJIA_PICKER_PORT": str(panel_port),
                   "PYTHONPATH": str(RUNTIME), "PYTHONDONTWRITEBYTECODE": "1"}
            try:
                with patch.dict(os.environ, env), subprocess.Popen(
                    [sys.executable, "-X", "utf8", "-c",
                     "from butler_lib.login_broker import serve; serve()"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=os.environ.copy(),
                    text=True, encoding="utf-8",
                ) as broker:
                    try:
                        deadline = time.monotonic() + 10
                        while not _endpoint().is_file() and broker.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.05)
                        if not _endpoint().is_file():
                            self.fail(broker.communicate(timeout=10))
                        address = json.loads(_endpoint().read_text(encoding="utf-8"))["url"]
                        self.assertNotEqual(urlsplit(address).port, panel_port)
                        self.assertEqual(LoginBroker._request({"operation": "active"}),
                                         {"job": None})
                    finally:
                        if broker.poll() is None:
                            broker.terminate()
            finally:
                panel.close()

    def _run(self, *args, cwd, env=None):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", *args], cwd=cwd, env=env,
            capture_output=True, encoding="utf-8", timeout=90,
        )
        self.assertEqual(result.returncode, 0, f"{args}\n{result.stdout}\n{result.stderr}")
