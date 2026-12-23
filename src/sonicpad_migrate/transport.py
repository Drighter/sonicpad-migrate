"""Transport primitives for SSH streaming and Moonraker HTTP API calls.

Designed around Python's standard library and the native ``ssh`` client so the
tool requires zero third-party packages on Windows, macOS, or Linux.
"""

from __future__ import annotations

import base64
import concurrent.futures
import json
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable


class TransportError(RuntimeError):
    """Raised when an SSH or Moonraker HTTP operation fails."""


@dataclass
class SSHConfig:
    """Connection parameters for an SSH target."""

    host: str
    user: str = "root"
    port: int = 22
    identity_file: str | None = None
    connect_timeout: int = 10
    extra_options: list[str] = field(default_factory=list)


@dataclass
class SSHResult:
    """Result returned from executing a remote command over SSH."""

    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def stdout_text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")

    @property
    def stderr_text(self) -> str:
        return self.stderr.decode("utf-8", errors="replace")


def _shell_single_quote(text: str) -> str:
    """Wrap text in POSIX single quotes safely."""
    return "'" + text.replace("'", "'\"'\"'") + "'"


class SSHClient:
    """Executes batched commands and single-connection tar streams over OpenSSH."""

    LEGACY_RSA_OPTIONS = (
        "HostKeyAlgorithms=+ssh-rsa",
        "PubkeyAcceptedAlgorithms=+ssh-rsa",
    )

    def __init__(self, config: SSHConfig, ssh_binary: str | None = None) -> None:
        self.config = config
        self.ssh_binary = ssh_binary or shutil.which("ssh") or "ssh"

    def _base_cmd(self) -> list[str]:
        cmd = [
            self.ssh_binary,
            "-p",
            str(self.config.port),
            "-o",
            f"ConnectTimeout={self.config.connect_timeout}",
            "-o",
            "StrictHostKeyChecking=accept-new",
        ]
        if self.config.identity_file:
            cmd.extend(["-i", self.config.identity_file])
        for opt in self.config.extra_options:
            cmd.extend(["-o", opt])
        cmd.append(f"{self.config.user}@{self.config.host}")
        return cmd

    def _maybe_enable_legacy_compat(self, stderr_text: str) -> list[str]:
        """Detect OpenSSH legacy negotiation failures and append compatible options.

        Returns the list of newly added ``-o`` options (empty if nothing changed).
        """
        lower = stderr_text.lower()
        added: list[str] = []
        if "no matching host key type" in lower or (
            "unable to negotiate" in lower and "ssh-rsa" in lower
        ):
            for opt in self.LEGACY_RSA_OPTIONS:
                if opt not in self.config.extra_options:
                    self.config.extra_options.append(opt)
                    added.append(opt)

        if "no matching key exchange method" in lower:
            marker = "their offer:"
            pos = lower.find(marker)
            if pos != -1:
                offered = stderr_text[pos + len(marker) :].strip().splitlines()[0]
                first_kex = offered.split(",")[0].strip()
                if first_kex:
                    opt = f"KexAlgorithms=+{first_kex}"
                    if opt not in self.config.extra_options:
                        self.config.extra_options.append(opt)
                        added.append(opt)
        return added

    def _exec_once(
        self,
        remote_cmd: str,
        *,
        stdin_bytes: bytes | None,
        timeout: int | None,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> SSHResult:
        cmd = self._base_cmd() + [remote_cmd]
        if progress_cb is None or not stdin_bytes:
            try:
                proc = subprocess.run(
                    cmd,
                    input=stdin_bytes,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    check=False,
                )
            except FileNotFoundError as exc:
                raise TransportError(
                    f"OpenSSH client '{self.ssh_binary}' not found in PATH. "
                    "Install OpenSSH Client or specify --ssh-bin."
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise TransportError(
                    f"SSH command to {self.config.user}@{self.config.host} timed out after {timeout}s."
                ) from exc

            return SSHResult(
                returncode=proc.returncode,
                stdout=proc.stdout or b"",
                stderr=proc.stderr or b"",
            )

        # Stream large payloads in chunks with throttled progress updates after SSH auth completes.
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise TransportError(
                f"OpenSSH client '{self.ssh_binary}' not found in PATH. "
                "Install OpenSSH Client or specify --ssh-bin."
            ) from exc

        stdout_buf: list[bytes] = []
        stderr_buf: list[bytes] = []

        def _drain(stream: Any, out: list[bytes]) -> None:
            try:
                if stream is not None:
                    out.append(stream.read())
            finally:
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass

        def _feed_stdin() -> None:
            assert proc.stdin is not None
            total = len(stdin_bytes)
            chunk_size = 65536
            sent = 0
            last_report = 0.0
            try:
                while sent < total:
                    chunk = stdin_bytes[sent : sent + chunk_size]
                    proc.stdin.write(chunk)
                    proc.stdin.flush()
                    sent += len(chunk)
                    now = time.monotonic()
                    # Wait until >256 KiB has been accepted (past OS pipe buffer & SSH password prompt).
                    if sent >= 262144 and (sent == total or now - last_report >= 3.0):
                        last_report = now
                        try:
                            progress_cb(sent, total)
                        except Exception:
                            pass
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_buf), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_buf), daemon=True)
        t_in = threading.Thread(target=_feed_stdin, daemon=True)
        t_out.start()
        t_err.start()
        t_in.start()

        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            t_in.join(timeout=2.0)
            raise TransportError(
                f"SSH command to {self.config.user}@{self.config.host} timed out after {timeout}s."
            ) from exc

        t_in.join(timeout=5.0)
        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)
        return SSHResult(
            returncode=proc.returncode,
            stdout=b"".join(stdout_buf),
            stderr=b"".join(stderr_buf),
        )

    def run_command(
        self,
        remote_cmd: str,
        *,
        stdin_bytes: bytes | None = None,
        timeout: int | None = 120,
        check: bool = True,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> SSHResult:
        """Execute a remote shell command, automatically retrying legacy ssh-rsa if needed."""
        exec_kwargs: dict[str, Any] = {"stdin_bytes": stdin_bytes, "timeout": timeout}
        if progress_cb is not None:
            exec_kwargs["progress_cb"] = progress_cb
        result = self._exec_once(remote_cmd, **exec_kwargs)

        # Stock Sonic Pad OpenWrt/Dropbear often offers only ssh-rsa; retry seamlessly once.
        if result.returncode != 0:
            added = self._maybe_enable_legacy_compat(result.stderr_text)
            if added:
                print(
                    f"Note: {self.config.host} requires legacy SSH negotiation "
                    f"({', '.join(added)}); retrying automatically..."
                )
                result = self._exec_once(remote_cmd, **exec_kwargs)

        if check and result.returncode != 0:
            err = result.stderr_text.strip()
            hint = ""
            if "no matching host key type" in err.lower() or "ssh-rsa" in err.lower():
                hint = (
                    " Hint: older Sonic Pad OpenWrt firmware may require "
                    "--ssh-opt HostKeyAlgorithms=+ssh-rsa --ssh-opt PubkeyAcceptedAlgorithms=+ssh-rsa"
                )
            raise TransportError(
                f"SSH failed (exit {result.returncode}) on {self.config.user}@{self.config.host}: "
                f"{err or '(no stderr)'}{hint}"
            )
        return result

    def run_script(
        self,
        posix_script: str,
        *,
        timeout: int | None = 180,
        check: bool = True,
    ) -> SSHResult:
        """Execute a multiline POSIX ``sh`` script in a single SSH connection."""
        return self.run_command(
            "sh -s",
            stdin_bytes=posix_script.encode("utf-8"),
            timeout=timeout,
            check=check,
        )

    def download_tar_stream(
        self,
        posix_script: str,
        *,
        timeout: int | None = 300,
    ) -> bytes:
        """Run a remote script that writes a tar stream to stdout and return its bytes."""
        result = self.run_script(posix_script, timeout=timeout, check=True)
        return result.stdout

    def upload_tar_stream(
        self,
        tar_bytes: bytes,
        remote_unpack_script: str,
        *,
        timeout: int | None = 300,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> SSHResult:
        """Stream a tar archive over stdin into a remote unpack script in one SSH session.

        The remote unpack script is base64-encoded into a single-line ASCII command so
        Windows OpenSSH never mangles embedded newlines, heredocs, or nested quotes,
        while preserving SSH stdin directly for ``tar -xzf -``.
        """
        b64_script = base64.b64encode(remote_unpack_script.encode("utf-8")).decode("ascii")
        remote_cmd = (
            f"S=$(mktemp) && printf %s {b64_script} | base64 -d > $S && "
            f"sh $S; R=$?; rm -f $S; exit $R"
        )
        return self.run_command(
            remote_cmd,
            stdin_bytes=tar_bytes,
            timeout=timeout,
            check=True,
            progress_cb=progress_cb,
        )

    def test_connection(self) -> bool:
        """Return True if SSH connectivity succeeds."""
        res = self.run_command("echo sonicpad-migrate-ok", timeout=self.config.connect_timeout + 5, check=False)
        return res.returncode == 0 and "sonicpad-migrate-ok" in res.stdout_text


class MoonrakerClient:
    """Minimal zero-dependency HTTP client for the Moonraker REST API."""

    def __init__(
        self,
        host: str,
        port: int = 7125,
        *,
        scheme: str = "http",
        api_key: str | None = None,
        timeout: float = 8.0,
        use_system_proxy: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.scheme = scheme
        self.api_key = api_key
        self.timeout = timeout
        self.base_url = f"{scheme}://{host}:{port}"
        self._opener = (
            urllib.request.build_opener()
            if use_system_proxy
            else urllib.request.build_opener(urllib.request.ProxyHandler({}))
        )

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"User-Agent": "sonicpad-migrate/1.0"}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        if extra:
            headers.update(extra)
        return headers

    def _request_bytes(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> bytes:
        url = f"{self.base_url}{path}"
        data: bytes | None = None
        extra_headers: dict[str, str] = {}
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            extra_headers["Content-Type"] = "application/json"

        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(extra_headers),
            method=method,
        )
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            raise TransportError(f"Moonraker HTTP {exc.code} on {method} {url}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportError(f"Moonraker request failed for {url}: {exc}") from exc

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        raw = self._request_bytes(method, path, json_body=json_body, timeout=timeout)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise TransportError(f"Invalid JSON returned from Moonraker {path}: {exc}") from exc
        if isinstance(payload, dict) and "result" in payload:
            return payload["result"]
        return payload

    def is_reachable(self) -> bool:
        try:
            self.get_server_info(timeout=3.0)
            return True
        except TransportError:
            return False

    def get_server_info(self, *, timeout: float | None = None) -> dict[str, Any]:
        return dict(self._request_json("GET", "/server/info", timeout=timeout))

    def get_printer_info(self, *, timeout: float | None = None) -> dict[str, Any]:
        return dict(self._request_json("GET", "/printer/info", timeout=timeout))

    def get_system_info(self) -> dict[str, Any]:
        return dict(self._request_json("GET", "/machine/system_info"))

    def list_files(self, root: str = "config") -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"root": root})
        result = self._request_json("GET", f"/server/files/list?{q}")
        return list(result) if isinstance(result, list) else []

    def download_file(self, root: str, rel_path: str) -> bytes:
        encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in rel_path.split("/"))
        return self._request_bytes("GET", f"/server/files/{root}/{encoded}", timeout=30.0)

    def list_db_namespaces(self) -> list[str]:
        result = self._request_json("GET", "/server/database/list")
        if isinstance(result, dict):
            return [str(ns) for ns in result.get("namespaces", [])]
        return []

    def get_db_namespace(self, namespace: str) -> Any:
        q = urllib.parse.urlencode({"namespace": namespace})
        result = self._request_json("GET", f"/server/database/item?{q}")
        if isinstance(result, dict) and "value" in result:
            return result["value"]
        return result

    def post_db_item(self, namespace: str, key: str, value: Any) -> Any:
        return self._request_json(
            "POST",
            "/server/database/item",
            json_body={"namespace": namespace, "key": key, "value": value},
        )

    def query_configfile(self) -> dict[str, Any]:
        result = self._request_json("GET", "/printer/objects/query?configfile")
        if isinstance(result, dict):
            return result
        return {}

    def restart_klipper(self) -> None:
        self._request_json("POST", "/printer/restart")

    def firmware_restart(self) -> None:
        self._request_json("POST", "/printer/firmware_restart")

    def restart_service(self, service_name: str) -> None:
        q = urllib.parse.urlencode({"service": service_name})
        self._request_json("POST", f"/machine/services/restart?{q}")


def discover_moonraker_ports(
    host: str,
    ports: tuple[int, ...] = (7125, 7126, 7127, 7128),
    *,
    api_key: str | None = None,
    timeout: float = 2.5,
) -> list[int]:
    """Probe candidate Moonraker ports concurrently and return those that respond."""
    if not ports:
        return []

    def _check(port: int) -> int | None:
        client = MoonrakerClient(host, port, api_key=api_key, timeout=timeout)
        return port if client.is_reachable() else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ports)) as pool:
        results = list(pool.map(_check, ports))
    return [p for p in results if p is not None]
