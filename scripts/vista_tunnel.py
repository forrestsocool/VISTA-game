#!/usr/bin/env python3
"""Keep authenticated VISTA consoles on public HTTPS (WSL/Linux)."""

from __future__ import annotations

import argparse
import base64
import ctypes
import fcntl
import http.client
import json
import os
import re
import select
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "runs" / "vista-watchdog-tunnel"
URLS = STATE / "urls.json"
PORTS = {"m2": 8765, "m3": 8766}
REALM = 'Basic realm="VISTA Live Console", charset="UTF-8"'
HOST_KEY = "localhost.run ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILVqOuSMnyeGDVO1lG6EaG5In/dXABCchhmHKkuRU2s9"
PUBLIC_HOST = re.compile(r"[a-z0-9-]+\.(?:app\.)?(?:lhr\.life|lhr\.rocks|localhost\.run)")


DEFAULT_PROVIDER = "localhost.run"
CLIENTS = {DEFAULT_PROVIDER: "ssh", "ssh-vps": "ssh", "cpolar": "cpolar", "natapp": "natapp", "frpc": "frpc"}
SSH_OPTIONS = [
    "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2", "-o", "StrictHostKeyChecking=yes",
]
HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
FIXED_HOST = re.compile(rf"(?:{HOST_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
SSH_HOST = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*(?:@[a-zA-Z0-9_][a-zA-Z0-9_.-]*)?")


@dataclass(frozen=True)
class Provider:
    provider: str = DEFAULT_PROVIDER
    domain: str | None = None
    config: str | None = None
    ssh_host: str | None = None
    remote_port: int | None = None

    def command(self, name: str) -> list[str]:
        executable = shutil.which(CLIENTS[self.provider])
        if executable is None:
            raise ValueError(f"{CLIENTS[self.provider]} must be installed in WSL and on PATH")
        if self.provider == DEFAULT_PROVIDER:
            if any(value is not None for value in (self.domain, self.config, self.ssh_host, self.remote_port)):
                raise ValueError(f"{DEFAULT_PROVIDER} takes no provider options")
            return localhost_command(executable, PORTS[name])
        if not self.domain or len(self.domain) > 253 or not FIXED_HOST.fullmatch(self.domain):
            raise ValueError("Supply --domain as a fixed HTTPS hostname without a scheme, path, or port")
        if self.provider == "ssh-vps":
            if self.config or not self.ssh_host or not SSH_HOST.fullmatch(self.ssh_host):
                raise ValueError("ssh-vps requires --ssh-host as an OpenSSH alias or user@host")
            if self.remote_port is None or not 1024 <= self.remote_port <= 65535:
                raise ValueError("ssh-vps requires --remote-port in the range 1024-65535")
            return [
                executable, "-N", *SSH_OPTIONS, "-o", "ControlPath=none",
                "-o", "ForkAfterAuthentication=no",
                "-R", f"127.0.0.1:{self.remote_port}:127.0.0.1:{PORTS[name]}", self.ssh_host,
            ]
        if not self.config or self.ssh_host is not None or self.remote_port is not None:
            raise ValueError(f"{self.provider} requires --config and does not take SSH options")
        config = Path(self.config)
        if not config.is_absolute() or not private_file(config):
            raise ValueError("Supply an absolute WSL --config path to an owner-only regular file (chmod 600)")
        if self.provider == "cpolar":
            return [executable, "start", f"-config={config}", f"vista-{name}"]
        if self.provider == "natapp":
            return [executable, f"-config={config}", "-log=none"]
        return [executable, "-c", str(config)]


def private_file(path: Path) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def process_identity(pid: int) -> str | None:
    try:
        info = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return None
    if info[0] == "Z":
        return None
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return f"{boot}:{info[19]}"


def atomic_write(path: Path, data: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=STATE, delete=False) as pending:
        pending.write(data)
    tmp = Path(pending.name)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def stopped_record(name: str) -> dict:
    return {"port": PORTS[name], "status": "stopped", "pid": None, "url": None}


@contextmanager
def locked_state():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "tunnel.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = json.loads(URLS.read_text(encoding="utf-8")) if URLS.exists() else {}
        records = {}
        for name in PORTS:
            record = before.get(name, {})
            pid = record.get("pid")
            identity = record.get("identity")
            if isinstance(pid, int) and pid > 0 and identity and process_identity(pid) == identity:
                records[name] = record.copy()
            elif pid is None and record.get("provider") == "reverse-proxy" and record.get("url"):
                records[name] = record.copy()
            else:
                records[name] = stopped_record(name)
        yield records
        if records != before or not (STATE / "urls.txt").exists():
            atomic_write(URLS, json.dumps(records, indent=2) + "\n")
            atomic_write(
                STATE / "urls.txt",
                "".join(f"{name}\t{record['url']}\n" for name, record in records.items() if record["url"]),
            )


def show(name: str, record: dict) -> None:
    url = f" {record['url']}" if record["url"] else ""
    pid = f" (PID {record['pid']})" if record["pid"] else ""
    print(f"{name.upper()} :{record['port']} {record['status']}{pid}{url}")


def start(name: str, provider: Provider) -> None:
    with locked_state() as records:
        if not records[name]["pid"]:
            command = provider.command(name)
            with (STATE / f"{name}.log").open("ab") as log:
                worker = subprocess.Popen(
                    [sys.executable, "-u", __file__, "_worker", name, provider.domain or "", *command],
                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            identity = process_identity(worker.pid)
            if identity is None:
                raise RuntimeError(f"{name} worker exited during startup")
            records[name] = dict(
                stopped_record(name), pid=worker.pid, identity=identity,
                status="waiting for auth", provider=provider.provider,
            )
        record = records[name]
    show(name, record)


def stop(name: str) -> None:
    pidfd = None
    try:
        with locked_state() as records:
            record = records[name]
            if record["pid"]:
                try:
                    pidfd = os.pidfd_open(record["pid"])
                    if process_identity(record["pid"]) == record["identity"]:
                        signal.pidfd_send_signal(pidfd, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        if pidfd is not None and not select.select([pidfd], [], [], 25)[0]:
            raise RuntimeError(f"{name} worker has not stopped yet")
    finally:
        if pidfd is not None:
            os.close(pidfd)
    with locked_state() as records:
        record = records[name]
    show(name, record)


def publish(name: str, status: str, url: str | None = None) -> None:
    with locked_state() as records:
        record = records[name]
        if record["pid"] != os.getpid():
            raise RuntimeError(f"Lost ownership of {name} tunnel state")
        if status == "stopped":
            records[name] = stopped_record(name)
        else:
            record.update(status=status, url=url)


class Response(NamedTuple):
    status: int
    challenge: str = ""
    location: str = ""


AUTH_CHALLENGE = Response(401, REALM)


def probe(host: str, port: int, *, tls: bool = False, headers: dict | None = None) -> Response:
    # Direct socket and normal certificate validation. Do not follow redirects.
    connection_type = http.client.HTTPSConnection if tls else http.client.HTTPConnection
    connection = connection_type(host, port, timeout=4 if host != "127.0.0.1" else 1)
    try:
        connection.request("GET", "/", headers=headers or {})
        response = connection.getresponse()
        return Response(
            response.status, response.getheader("WWW-Authenticate", ""), response.getheader("Location", ""),
        )
    except ConnectionRefusedError:
        return Response(-1)
    except (OSError, http.client.HTTPException):
        return Response(0)
    finally:
        connection.close()


def authenticated_origin(port: int) -> bool:
    return probe("127.0.0.1", port) == AUTH_CHALLENGE


def auth_header() -> dict[str, str]:
    path = STATE / "auth.env"
    if not private_file(path):
        raise ValueError("A private auth.env is required to verify a fixed tunnel")
    values = dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)
    user = values.get("VISTA_LIVE_AUTH_USER", "")
    password = values.get("VISTA_LIVE_AUTH_PASSWORD", "")
    if not user or not password:
        raise ValueError("auth.env must contain the live-view username and password")
    encoded = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {encoded}"}


def plaintext_is_safe(host: str, response: Response, *, fixed: bool) -> bool:
    if response.challenge:
        return False
    if response.status == 403 or (fixed and response.status in (-1, 404, 410)):
        return True
    return (
        fixed and response.status in (301, 302, 307, 308)
        and response.location in (f"https://{host}/", f"https://{host}")
    )


def registered_host(line: bytes) -> str | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if isinstance(event, dict) and event.get("type") == "run.localhost.tunnel.registered":
        host = event.get("subject")
        if isinstance(host, str) and PUBLIC_HOST.fullmatch(host):
            return host
    return None


def localhost_command(executable: str, port: int) -> list[str]:
    known_hosts = STATE / "localhost.run.known_hosts"
    return [
        executable, "-F", "/dev/null", *SSH_OPTIONS,
        "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", "GlobalKnownHostsFile=/dev/null", "-o", "HostKeyAlgorithms=ssh-ed25519",
        "-o", "IdentityAgent=none", "-o", "IdentityFile=none",
        "-R", f"80:127.0.0.1:{port}", "nokey@localhost.run",
        "--", "--output", "json", "--inject-http-proxy-headers",
    ]


def ensure_localhost_host_key() -> None:
    known_hosts = STATE / "localhost.run.known_hosts"
    with locked_state():
        if not known_hosts.exists() or known_hosts.read_text(encoding="utf-8") != HOST_KEY + "\n":
            atomic_write(known_hosts, HOST_KEY + "\n")


def run_session(name: str, host: str | None, command: list[str], stopping) -> bool:
    port = PORTS[name]
    fixed = host is not None
    if fixed:
        try:
            headers = auth_header()
        except (ValueError, OSError) as exc:
            print(exc)
            return False
        if probe("127.0.0.1", port, headers=headers).status != 200:
            print("The credentials in auth.env did not authenticate to the local live view.")
            return False
        publish(name, "checking public HTTPS")
    else:
        ensure_localhost_host_key()

    # This worker is single-threaded. Tie the tunnel client to it even on a forced exit.
    parent_pid = os.getpid()
    libc = ctypes.CDLL(None, use_errno=True)

    def exit_with_worker():
        if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != parent_pid:
            os._exit(1)

    try:
        client = subprocess.Popen(
            command, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if fixed else subprocess.PIPE,
            stderr=subprocess.STDOUT, preexec_fn=exit_with_worker,
        )
    except OSError as exc:
        print(f"Could not launch tunnel client: {exc.strerror}.")
        return False
    ready = False
    was_online = False
    failures = 0
    deadline = time.monotonic() + 50
    next_origin_check = next_public_check = 0.0
    buffer = b""
    try:
        with (client.stdout or nullcontext()) as output, selectors.DefaultSelector() as reader:
            if output is not None:
                reader.register(output, selectors.EVENT_READ)
            while not stopping() and client.poll() is None:
                if reader.select(1):
                    chunk = os.read(output.fileno(), 65536)
                    if not chunk:
                        break
                    *lines, buffer = (buffer + chunk).split(b"\n")
                    for line in lines:
                        if len(line) < 500:
                            print(line.decode(errors="replace").rstrip(), flush=True)
                        candidate = registered_host(line)
                        if candidate and candidate != host:
                            host, ready, failures = candidate, False, 0
                            deadline, next_public_check = time.monotonic() + 50, 0.0
                            publish(name, "checking public HTTPS")
                now = time.monotonic()
                if now >= next_origin_check:
                    if not authenticated_origin(port):
                        print(f"Port {port} stopped returning the VISTA Basic Auth challenge.")
                        break
                    next_origin_check = now + 2
                if host and now >= next_public_check:
                    secure = probe(host, 443, tls=True) == AUTH_CHALLENGE
                    if not ready and secure:
                        http_response = probe(host, 80, headers={"X-Forwarded-Proto": "https"})
                        secure = plaintext_is_safe(host, http_response, fixed=fixed)
                        if secure and fixed:
                            secure = plaintext_is_safe(host, probe(host, 80), fixed=True)
                        if secure and fixed and not stopping():
                            secure = probe(host, 443, tls=True, headers=headers).status == 200
                    if secure and not ready:
                        publish(name, "online", f"https://{host}/")
                        ready = was_online = True
                        print(f"Public HTTPS verified: https://{host}/", flush=True)
                    failures = 0 if secure else failures + 1
                    if ready and failures >= 3:
                        print("Public HTTPS failed three checks.")
                        break
                    next_public_check = time.monotonic() + (30 if ready and secure else 3)
                if not ready and now >= deadline:
                    print("Timed out waiting for the public HTTPS endpoint.")
                    break
    finally:
        if client.poll() is None:
            client.terminate()
            try:
                client.wait(timeout=4)
            except subprocess.TimeoutExpired:
                client.kill()
                client.wait()
        print(f"Tunnel client exited with status {client.returncode}.", flush=True)
    return was_online


def supervise(name: str, host: str | None, command: list[str]) -> None:
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    port = PORTS[name]
    retry_delay = 2

    try:
        while not stopping:
            if authenticated_origin(port):
                publish(name, "connecting")
                if run_session(name, host, command, lambda: stopping):
                    retry_delay = 2
                publish(name, "reconnecting")
                for _ in range(retry_delay):
                    if stopping:
                        break
                    time.sleep(1)
                retry_delay = min(30, retry_delay * 2)
            else:
                publish(name, "waiting for auth")
                time.sleep(2)
    finally:
        publish(name, "stopped")


def provider_path(name: str) -> Path:
    return STATE / f"{name}.provider.json"


def saved_provider(name: str) -> Provider:
    path = provider_path(name)
    if not path.exists():
        return Provider()
    return Provider(**json.loads(path.read_text(encoding="utf-8")))


def wait_for_online(name: str, timeout: float = 60) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with locked_state() as records:
            record = records[name]
            if not record["pid"]:
                return False
            if record["status"] == "online":
                show(name, record)
                return True
        time.sleep(1)
    return False


def switch(name: str, provider: Provider) -> None:
    provider.command(name)
    port = PORTS[name]
    if not authenticated_origin(port):
        raise ValueError(f"Start the authenticated live view on port {port} before switching")
    if provider.domain and probe("127.0.0.1", port, headers=auth_header()).status != 200:
        raise ValueError("The credentials in auth.env did not authenticate to the local live view")

    previous = saved_provider(name)
    with locked_state() as records:
        was_running = bool(records[name]["pid"])
    if was_running:
        stop(name)
    switched = False
    try:
        start(name, provider)
        if not wait_for_online(name):
            raise RuntimeError(f"{provider.provider} failed the public HTTPS checks")
        atomic_write(provider_path(name), json.dumps(asdict(provider), indent=2) + "\n")
        switched = True
    finally:
        if not switched:
            stop(name)
            if was_running:
                print(f"Restoring {previous.provider}.", flush=True)
                start(name, previous)
                if not wait_for_online(name):
                    print(f"{previous.provider} is still reconnecting.", flush=True)


def main() -> int:
    if len(sys.argv) >= 5 and sys.argv[1] == "_worker" and sys.argv[2] in PORTS:
        supervise(sys.argv[2], sys.argv[3] or None, sys.argv[4:])
        return 0

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Fixed-provider setup (M2 targets 127.0.0.1:8765, M3 targets 127.0.0.1:8766):\n"
            "  cpolar   Use a reserved hostname, a private YAML config and a vista-m2/vista-m3\n"
            "           HTTP tunnel with inspect disabled and bind_tls or redirect_https enabled.\n"
            "  natapp   Bind a fixed HTTPS domain in the dashboard and supply a private INI config.\n"
            "  ssh-vps  Use a verified SSH host key and a VPS HTTPS proxy to the remote loopback port.\n"
            "           Configure sshd GatewayPorts as no or clientspecified.\n"
            "  frpc     Supply a private config for one instance and an HTTPS endpoint on the server.\n"
            "switch remembers a verified provider for later start commands."
        ),
    )
    parser.add_argument("action", choices=("start", "status", "stop", "switch"))
    parser.add_argument("instance", choices=(*PORTS, "all"), nargs="?", default="all")
    parser.add_argument("--provider", choices=CLIENTS)
    parser.add_argument("--domain", help="Reserved HTTPS hostname")
    parser.add_argument("--config", help="Absolute path to a private provider config for this instance")
    parser.add_argument("--ssh-host", help="OpenSSH alias or user@host for ssh-vps")
    parser.add_argument("--remote-port", type=int, help="Loopback port on the VPS for its HTTPS reverse proxy")
    args = parser.parse_args()
    if args.action == "switch":
        if args.instance == "all" or args.provider is None:
            parser.error("switch requires one instance and --provider")
    elif any(value is not None for value in (args.provider, args.domain, args.config, args.ssh_host, args.remote_port)):
        parser.error("provider options are used with switch")

    names = PORTS if args.instance == "all" else (args.instance,)
    try:
        if args.action == "status":
            with locked_state() as records:
                for name in names:
                    show(name, records[name])
            return 0

        STATE.mkdir(parents=True, exist_ok=True)
        with (STATE / "control.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for name in names:
                if args.action == "start":
                    start(name, saved_provider(name))
                elif args.action == "stop":
                    stop(name)
                else:
                    config = str(Path(args.config).expanduser().absolute()) if args.config else None
                    domain = args.domain.lower() if args.domain else None
                    switch(name, Provider(args.provider, domain, config, args.ssh_host, args.remote_port))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
