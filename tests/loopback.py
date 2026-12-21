"""Ephemeral non-root SSH/MCP integration test. Loopback and synthetic fixtures only."""
import asyncio, getpass, os, re, shlex, socket, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from medcare_engine import probe, site_config, viewer


def run_loopback():
    if os.getuid() == 0:
        raise RuntimeError("run unprivileged")
    base = viewer.home()
    if not re.fullmatch(r"[/a-zA-Z0-9_.-]+", str(base)):
        raise ValueError("unsafe loopback path")
    for anc in (base, *base.parents):
        st = anc.lstat()
        if anc.is_symlink() or st.st_uid not in (0, os.getuid()) or st.st_mode & 0o022:
            raise PermissionError(f"StrictModes unsafe ancestor: {anc}")
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        d = Path(tmp)
        host = "127.0.0.1"
        for name in ["host", "client"]:
            subprocess.run(["ssh-keygen", "-q", "-N", "", "-t", "ed25519", "-f", str(d / name)], check=True)
        with socket.socket() as s:
            s.bind((host, 0))
            port = s.getsockname()[1]
        (d / "known").write_text(f"[{host}]:{port} " + (d / "host.pub").read_text())
        src_dir = str((Path(__file__).resolve().parents[1] / "src").resolve())
        command = shlex.join([sys.executable, "-m", "medcare_engine.demo"])
        (d / "serve").write_text(
            "#!/bin/sh\n"
            + 'test -z "$SSH_ORIGINAL_COMMAND" || exit 126\n'
            + "export PYTHONPATH=" + shlex.quote(src_dir) + "\n"
            + "exec " + command + "\n"
        )
        (d / "serve").chmod(0o700)
        auth = site_config.server_vm_files("storage:/test", host, d / "client.pub", serve_cmd=str(d / "serve"))["authorized_keys"]
        (d / "keys").write_text(auth)
        (d / "sshd.conf").write_text(f"""Port {port}
ListenAddress {host}
HostKey {d}/host
PidFile {d}/pid
AuthorizedKeysFile {d}/keys
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
AllowUsers {getpass.getuser()}
PermitRootLogin no
DisableForwarding yes
PermitTTY no
PrintMotd no
UseDNS no
""")
        proc = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(d / "sshd.conf")])
        try:
            time.sleep(0.5)
            if proc.poll() is not None:
                raise RuntimeError("sshd failed")
            cfg = site_config.ssh_client(host, d / "client", d / "known", getpass.getuser(), port)
            a = cfg["mcpServers"]["medcare"]
            result = subprocess.run([a["command"], *a["args"], "id"], timeout=15, capture_output=True)
            if result.returncode != 126 or result.stdout:
                raise RuntimeError((result.returncode, result.stderr[:300]))
            out = asyncio.run(asyncio.wait_for(probe.probe(cfg, "synthetic"), 60))
            print(out)
            return out
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    run_loopback()
