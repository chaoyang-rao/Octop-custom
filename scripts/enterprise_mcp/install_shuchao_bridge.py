#!/usr/bin/python3
"""Prepare the fixed enterprise-center transport without touching 数巢 tokens.

Run as root on the enterprise center after placing the reviewed .mjs and
.service beside this file. The returned public key must be authorized only
for the existing guarded /opt/aihuishoubi-mcp/run-mcp entry on the data server.
"""

import os
from pathlib import Path
import pwd
import secrets
import shutil
import subprocess


def main():
    assert os.geteuid() == 0
    source = Path(__file__).resolve().parent
    try:
        account = pwd.getpwnam("octop-shuchao")
    except KeyError:
        subprocess.run(
            ["useradd", "--system", "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", "octop-shuchao"],
            check=True,
        )
        account = pwd.getpwnam("octop-shuchao")
    config = Path("/etc/octop-shuchao-bridge")
    config.mkdir(mode=0o700, exist_ok=True)
    os.chown(config, account.pw_uid, account.pw_gid)
    key = config / "id_ed25519"
    if not key.exists():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "octop-shuchao-bridge", "-f", str(key)],
            check=True,
        )
    key.chmod(0o600)
    os.chown(key, account.pw_uid, account.pw_gid)
    known = config / "known_hosts"
    host_key = (source / "shuchao-server-host-key.pub").read_text().strip().split()
    assert host_key[0] == "ssh-ed25519" and len(host_key) >= 2
    expected_host = "101.33.215.112 " + " ".join(host_key[:2]) + "\n"
    if known.exists():
        assert known.read_text() == expected_host, "Server host key changed; verify before replacing"
    known.write_text(expected_host)
    known.chmod(0o644)
    environment = config / "bridge.env"
    if not environment.exists():
        environment.write_text("OCTOP_SHUCHAO_BRIDGE_TOKEN=" + secrets.token_urlsafe(48) + "\n")
        environment.chmod(0o600)
    assert environment.stat().st_mode & 0o077 == 0
    destination = Path("/usr/local/libexec/octop-shuchao-bridge.mjs")
    if destination.exists():
        assert destination.read_bytes() == (source / "shuchao_bridge.mjs").read_bytes()
    shutil.copyfile(source / "shuchao_bridge.mjs", destination)
    destination.chmod(0o644)
    subprocess.run(["/usr/bin/node", "--check", str(destination)], check=True)
    unit = Path("/etc/systemd/system/octop-shuchao-bridge.service")
    if unit.exists():
        assert unit.read_bytes() == (source / "shuchao_bridge.service").read_bytes()
    shutil.copyfile(source / "shuchao_bridge.service", unit)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", unit.name], check=True)
    print(key.with_suffix(".pub").read_text().strip())


if __name__ == "__main__":
    main()
