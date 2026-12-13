"""Cold-start a built portable in isolated user data, using its actual launcher."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


def check_bundled_lark_cli(
    root: Path, python: Path, bundled: dict[str, str], env: dict[str, str], home: Path
) -> str:
    command = """
from pathlib import Path
import runpy
import sys

runpy.run_path(sys.argv[1])["_bootstrap"]()
from octop.infra.connectors.gateway.cli_install import cli_install_status
from octop.infra.connectors.gateway.cli_runner import resolve_binary

expected = Path(sys.argv[2])
assert Path(resolve_binary("lark-cli")).samefile(expected)
host_bin = Path.home() / ".local" / "bin"
host_bin.mkdir(parents=True)
(host_bin / expected.name).touch(mode=0o755)
status = cli_install_status("feishu-cli")
assert status["installed"], status
assert Path(status["binary_path"]).samefile(expected), status
assert Path(resolve_binary("lark-cli")).samefile(expected)
assert status["version"] == sys.argv[3], status
print(status["version"])
"""
    return subprocess.check_output(
        [
            str(python),
            "-c",
            command,
            str(root / "launch.py"),
            str(root / bundled["executable"]),
            bundled["version"],
        ],
        cwd=root,
        env={
            **env,
            "OCTOP_CUSTOM_BUILD": "1",
            "PATH": "",
            "HOME": str(home),
            "USERPROFILE": str(home),
            "LARKSUITE_CLI_CONFIG_DIR": str(home / "lark-cli"),
        },
        text=True,
        timeout=60,
    ).strip()


def check_bundled_chrome_devtools(root: Path, bundled: dict[str, str]) -> str:
    node = str(root / bundled["node_executable"])
    env = {
        **os.environ,
        "PATH": "",
        "CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS": "1",
        "CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS": "1",
    }
    version = subprocess.check_output([node, "--version"], env=env, text=True, timeout=30).strip()
    assert version == "v" + bundled["node_version"], version
    cli = subprocess.check_output(
        [node, str(root / bundled["mcp_entry"]), "--version"], env=env, text=True, timeout=30
    ).strip()
    assert cli == bundled["mcp_version"], cli
    return cli


def smoke(root: Path) -> dict[str, object]:
    manifest = json.loads((root / "custom-release-manifest.json").read_text())
    expected_authority = manifest.get("enterprise_authority_url", "")
    chrome_devtools_version = check_bundled_chrome_devtools(
        root, manifest["runtime_dependencies"]["chrome_devtools"]
    )
    python = root / "runtime" / ("python.exe" if os.name == "nt" else "bin/python3")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    # Do not supply the company URL here: the packaged launcher must set it.
    env = {key: value for key, value in os.environ.items() if not key.startswith("OCTOP_")}
    with tempfile.TemporaryDirectory(prefix="octop-startup-smoke-") as temporary:
        env.update(
            OCTOP_HOME=str(Path(temporary) / "user-data"),
            OCTOP_BIND_HOST="127.0.0.1",
            OCTOP_PORT=str(port),
            OCTOP_REQUIRE_SETUP_PASSWORD="false",
            PYTHONNOUSERSITE="1",
            PYTHONPATH="",
            PYTHONUTF8="1",
            PYTHONIOENCODING="utf-8",
        )
        lark_cli_version = check_bundled_lark_cli(
            root, python, manifest["runtime_dependencies"]["lark_cli"], env, Path(temporary)
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def read(path: str) -> dict[str, object]:
            with opener.open(f"http://127.0.0.1:{port}/api/{path}", timeout=2) as response:
                return json.load(response)

        with (Path(temporary) / "startup.log").open("w") as log:
            process = subprocess.Popen(
                [str(python), str(root / "launch.py"), "run"],
                cwd=root,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 90
                while True:
                    if process.poll() is not None:
                        raise RuntimeError(f"Portable exited during startup: {process.returncode}")
                    try:
                        setup = read("setup/status")
                        health = read("health")
                        break
                    except (urllib.error.URLError, TimeoutError, ValueError):
                        if time.monotonic() >= deadline:
                            raise RuntimeError(
                                "Portable startup did not become ready within 90 seconds"
                            )
                        time.sleep(0.25)
                assert health.get("custom_release") == manifest["custom_version"], health
                assert bool(setup.get("enterprise_login")) == bool(expected_authority), setup
                assert setup.get("enterprise_authority_url", "") == expected_authority, setup
                if expected_authority:
                    assert setup.get("database_bound") is True, setup
                    assert setup.get("setup_required") is False, setup
                with opener.open(
                    f"http://127.0.0.1:{port}/api/client-updates/bootstrap"
                    f"?version={manifest['custom_version']}",
                    timeout=3,
                ) as response:
                    assert response.status == 200
                    assert response.headers.get_content_type() == "text/html"
                    assert response.headers.get("Cache-Control") == "no-store"
                    assert "location.replace('/')" in response.read().decode("utf-8")
                return {
                    "custom_release": health["custom_release"],
                    "enterprise_login": bool(setup.get("enterprise_login")),
                    "enterprise_authority_url": expected_authority,
                    "database_bound": setup.get("database_bound"),
                    "bundled_lark_cli_version": lark_cli_version,
                    "bundled_chrome_devtools_version": chrome_devtools_version,
                    "actual_launcher_cold_start": "passed",
                    "first_profile_bootstrap_html": "passed",
                }
            finally:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    print(json.dumps(smoke(Path(sys.argv[1]).resolve())))
