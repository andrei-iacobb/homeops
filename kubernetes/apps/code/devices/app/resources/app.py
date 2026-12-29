#!/usr/bin/env python3
"""devices: single-page web console at https://devices.iacob.uk.

Pure Python 3 standard library, single file, no framework, no database.
Creates the same SandboxClaim objects as scripts/thinair in namespaces
thinair-vm and thinair, boots iPhone/iPad simulators via K8s pods/portforward
+ SSH, installs Android .apk files via K8s pods/portforward + native ADB
protocol (no pods/exec, no adb binary), and fails closed when home-cluster
is under pressure, quota is full, or health metrics/quota cannot be read.
"""
import base64
import datetime as dt
import json
import os
import re
import secrets
import select
import shlex
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
NODE_NAME = os.environ.get("NODE_NAME", "home-cluster")
VM_NAMESPACE = os.environ.get("VM_NAMESPACE", "thinair-vm")
DEV_NAMESPACE = os.environ.get("DEV_NAMESPACE", "thinair")
CODE_NAMESPACE = os.environ.get("CODE_NAMESPACE", "code")
DOMAIN = os.environ.get("DOMAIN", "iacob.uk")
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "").rstrip("/")
BETA_HEALTH_URL = os.environ.get(
    "BETA_HEALTH_URL",
    f"http://beta-vm.{CODE_NAMESPACE}.svc.cluster.local:3773/.well-known/t3/environment",
)
SSH_ASKPASS = os.environ.get("SSH_ASKPASS", "/app/askpass.sh")
MAX_APK_BYTES = int(os.environ.get("MAX_APK_BYTES", str(256 * 1024 * 1024)))
MAX_CONCURRENT_REQUESTS = int(os.environ.get("MAX_CONCURRENT_REQUESTS", "32"))
REQUEST_TIMEOUT_SEC = float(os.environ.get("REQUEST_TIMEOUT_SEC", "30"))
MAX_EXTEND_HOURS = 48
PRESSURE_MEM_PCT = float(os.environ.get("PRESSURE_MEM_PCT", "82"))
PRESSURE_MIN_FREE_GIB = float(os.environ.get("PRESSURE_MIN_FREE_GIB", "16"))
PRESSURE_CPU_PCT = float(os.environ.get("PRESSURE_CPU_PCT", "85"))
PRESSURE_FLEET_DISK_PCT = float(os.environ.get("PRESSURE_FLEET_DISK_PCT", "85"))
PRESSURE_IO_STALL_PCT = float(os.environ.get("PRESSURE_IO_STALL_PCT", "20"))

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
CLAIM_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

ALLOWED_SIMULATORS = frozenset({"iPhone 16", "iPad Pro 11-inch (M4)"})

DEVICE_KINDS = {
    "iphone": {
        "pool": "mac",
        "label": "iPhone",
        "detail": "iOS 18.3 (iPhone 16)",
        "simulator": "iPhone 16",
        "est": "~2 min",
        "aspect": "portrait",
        "default_mem_gib": 15.0,
        "default_cpu": 6.0,
    },
    "ipad": {
        "pool": "mac",
        "label": "iPad",
        "detail": "iOS 18.3 (iPad Pro 11)",
        "simulator": "iPad Pro 11-inch (M4)",
        "est": "~2 min",
        "aspect": "landscape",
        "default_mem_gib": 15.0,
        "default_cpu": 6.0,
    },
    "phone": {
        "pool": "phone",
        "label": "Android phone",
        "detail": "Android 14 (Pixel 7)",
        "simulator": "",
        "est": "~1 min",
        "aspect": "portrait",
        "default_mem_gib": 6.0,
        "default_cpu": 4.0,
    },
    "tablet": {
        "pool": "tablet",
        "label": "Android tablet",
        "detail": "Android 14 (Pixel Tablet)",
        "simulator": "",
        "est": "~1 min",
        "aspect": "landscape",
        "default_mem_gib": 6.0,
        "default_cpu": 4.0,
    },
    "mac": {
        "pool": "mac",
        "label": "Mac",
        "detail": "macOS 14 with Xcode 16.2",
        "simulator": "",
        "est": "~1 min",
        "aspect": "landscape",
        "default_mem_gib": 15.0,
        "default_cpu": 6.0,
    },
}

TTL_SECONDS = {"1h": 3600, "2h": 7200, "4h": 14400}
DEV_SANDBOX_PORTS = [3000, 3001, 5173, 4173, 4321, 8000, 8080, 8081, 4000, 5000, 3400, 8888, 9000]
WORKER_DEV_PORTS = [3002, 3003, 3004, 3005, 3400, 4000, 4173, 4321, 5000, 5173, 5174, 8000, 8080, 8081, 8888]
WORKERS = ("alpha", "beta", "gamma")

# In-memory simulator boot job tracker (keyed by SandboxClaim name).
_sim_lock = threading.Lock()
_sim_jobs: dict[str, dict] = {}

# Serializes preflight capacity check + SandboxClaim creation.
_create_lock = threading.Lock()

# Ensures only one APK upload/install runs at a time (bounds /tmp and RAM).
_apk_upload_lock = threading.Lock()

# Short-lived caches so /api/state stays fast (<200ms).
_probe_lock = threading.Lock()
_probe_cache: dict[str, tuple[float, list[int]]] = {}
_beta_health_cache: tuple[float, bool, str] = (0.0, False, "Unreachable")
_PROBE_TTL_SEC = 5.0

# Separate executors so outer API refreshes never compete with inner TCP probes.
_api_executor = ThreadPoolExecutor(max_workers=12)
_probe_executor = ThreadPoolExecutor(max_workers=16)


def log(msg: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} {msg}", flush=True)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def fmt_rfc3339(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_rfc3339(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def sanitize_label(raw: str, default: str = "web") -> str:
    s = re.sub(r"[^a-z0-9._-]+", "-", (raw or "").strip().lower())
    s = re.sub(r"-+", "-", s).strip("-._")
    if not s:
        return default
    return s[:63].rstrip("-._") or default


def parse_cpu(val: str | int | float | None) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return 0.0
    if s.endswith("n"):
        return float(s[:-1]) / 1e9
    if s.endswith("u"):
        return float(s[:-1]) / 1e6
    if s.endswith("m"):
        return float(s[:-1]) / 1e3
    return float(s)


def parse_mem_bytes(val: str | int | float | None) -> int:
    if val is None:
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val).strip()
    if not s:
        return 0
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)$", s)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2)
    mult = {
        "": 1,
        "Ki": 1024,
        "Mi": 1024**2,
        "Gi": 1024**3,
        "Ti": 1024**4,
        "Pi": 1024**5,
        "k": 1000,
        "K": 1000,
        "M": 1000**2,
        "G": 1000**3,
        "T": 1000**4,
        "m": 1e-3,
    }.get(unit, 1)
    return int(num * mult)


def bytes_to_gib(b: int | float) -> float:
    return round(float(b) / (1024**3), 1)


# ───────────────────────────── Kubernetes Client ─────────────────────────────


class K8sError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class K8sClient:
    def __init__(self) -> None:
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        self.base_url = os.environ.get("KUBE_API_URL", "").rstrip("/")
        if not self.base_url and host:
            self.base_url = f"https://{host}:{port}"
        self.ca_path = os.environ.get("KUBE_CA_PATH", os.path.join(SA_DIR, "ca.crt"))
        self.token_path = os.environ.get("KUBE_TOKEN_PATH", os.path.join(SA_DIR, "token"))
        self.static_token = os.environ.get("KUBE_TOKEN", "")
        self.insecure = os.environ.get("KUBE_INSECURE", "0") == "1"

    def token(self) -> str:
        if self.static_token:
            return self.static_token
        try:
            with open(self.token_path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def ssl_context(self) -> ssl.SSLContext:
        if self.insecure:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        if os.path.exists(self.ca_path):
            return ssl.create_default_context(cafile=self.ca_path)
        return ssl.create_default_context()

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        content_type: str = "application/json",
        timeout: float = 5.0,
    ) -> dict:
        if not self.base_url:
            raise K8sError(503, "Kubernetes API endpoint is not configured")
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        tok = self.token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        if data is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            ctx = self.ssl_context() if url.startswith("https://") else None
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as e:
            msg = f"HTTP {e.code}"
            try:
                err_obj = json.loads(e.read().decode("utf-8", errors="replace"))
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    msg = str(err_obj["message"])
            except Exception:
                pass
            raise K8sError(e.code, msg) from None
        except Exception as e:
            raise K8sError(503, f"Kubernetes API unreachable: {type(e).__name__}") from None

    def get(self, path: str, timeout: float = 5.0) -> dict:
        return self.request("GET", path, timeout=timeout)

    def post(self, path: str, body: dict, timeout: float = 8.0) -> dict:
        return self.request("POST", path, body=body, timeout=timeout)

    def patch(self, path: str, body: dict, timeout: float = 8.0) -> dict:
        return self.request(
            "PATCH",
            path,
            body=body,
            content_type="application/merge-patch+json",
            timeout=timeout,
        )

    def delete(self, path: str, timeout: float = 8.0) -> dict:
        return self.request("DELETE", path, timeout=timeout)


k8s = K8sClient()


# ──────────────────── Pure-Python K8s WebSocket PortForward ──────────────────


class K8sPortForward:
    """Direct stream to pod 127.0.0.1:<port> via K8s v4.channel.k8s.io WebSocket."""

    def __init__(self, namespace: str, pod: str, port: int, timeout: float = 15.0) -> None:
        self.namespace = namespace
        self.pod = pod
        self.port = int(port)
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self._buf = bytearray()
        self._data_inited = False
        self._err_inited = False
        self._closed = False
        self._connect()

    def _connect(self) -> None:
        parsed = urllib.parse.urlparse(k8s.base_url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            raise RuntimeError("Kubernetes API URL missing host")
        raw = socket.create_connection((host, port), timeout=self.timeout)
        if parsed.scheme == "https":
            ctx = k8s.ssl_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        raw.settimeout(self.timeout)
        self.sock = raw

        ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        path = f"/api/v1/namespaces/{self.namespace}/pods/{self.pod}/portforward?ports={self.port}"
        hdrs = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Connection: Upgrade",
            "Upgrade: websocket",
            "Sec-WebSocket-Version: 13",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Protocol: v4.channel.k8s.io",
        ]
        tok = k8s.token()
        if tok:
            hdrs.append(f"Authorization: Bearer {tok}")
        raw.sendall(("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii"))

        resp = bytearray()
        while b"\r\n\r\n" not in resp:
            chunk = raw.recv(4096)
            if not chunk:
                raise RuntimeError("Port-forward handshake closed unexpectedly")
            resp.extend(chunk)
            if len(resp) > 65536:
                raise RuntimeError("Port-forward handshake headers too large")
        head, tail = resp.split(b"\r\n\r\n", 1)
        self._buf.extend(tail)
        status_line = head.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if " 101 " not in status_line:
            raise RuntimeError(f"Port-forward upgrade failed: {status_line}")

    def _read_exact(self, n: int) -> bytes:
        assert self.sock is not None
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("Port-forward socket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_ws_frame(self, opcode: int, payload: bytes) -> None:
        assert self.sock is not None
        mask = secrets.token_bytes(4)
        n = len(payload)
        header = bytearray([0x80 | opcode])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_data(self, data: bytes) -> None:
        if not data or self._closed:
            return
        for i in range(0, len(data), 32768):
            self._send_ws_frame(0x2, b"\x00" + data[i : i + 32768])

    def _recv_ws_message(self) -> tuple[int, bytes]:
        chunks = bytearray()
        first_op = None
        while True:
            b0, b1 = self._read_exact(2)
            fin = (b0 & 0x80) != 0
            op = b0 & 0x0F
            masked = (b1 & 0x80) != 0
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if op == 0x9:  # Ping -> Pong
                self._send_ws_frame(0xA, payload)
                continue
            if op == 0xA:  # Pong
                continue
            if op == 0x8:  # Close
                self._closed = True
                return 0x8, payload
            if first_op is None:
                first_op = op
            chunks.extend(payload)
            if fin:
                return first_op, bytes(chunks)

    def has_pending(self) -> bool:
        if self._buf:
            return True
        if self.sock and isinstance(self.sock, ssl.SSLSocket):
            return self.sock.pending() > 0
        return False

    def recv_one_step(self) -> bytes | None:
        """Process one WebSocket message. Returns payload bytes, b'' for control/init, or None on EOF."""
        if self._closed:
            return None
        try:
            op, payload = self._recv_ws_message()
        except EOFError:
            self._closed = True
            return None
        if op == 0x8:
            return None
        if not payload:
            return b""
        ch = payload[0]
        body = payload[1:]
        if ch == 0:
            if not self._data_inited:
                self._data_inited = True
                body = body[2:]  # strip 2-byte LE port header
            return body
        if ch == 1:
            if not self._err_inited:
                self._err_inited = True
                body = body[2:]
            if body:
                raise RuntimeError(f"Pod port-forward error: {body.decode('utf-8', errors='replace')}")
        return b""

    def recv_data(self) -> bytes:
        """Read next raw data chunk from channel 0; returns b'' on clean EOF."""
        while not self._closed:
            res = self.recv_one_step()
            if res is None:
                return b""
            if res:
                return res
        return b""

    def close(self) -> None:
        self._closed = True
        if self.sock:
            try:
                self._send_ws_frame(0x8, b"")
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


class LocalPortForwardBridge:
    """Local 127.0.0.1 TCP listener bridged to a pod port over K8s WebSocket portforward."""

    def __init__(self, namespace: str, pod: str, remote_port: int, timeout: float = 20.0) -> None:
        self.namespace = namespace
        self.pod = pod
        self.remote_port = remote_port
        self.timeout = timeout
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self.local_port = self._srv.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> "LocalPortForwardBridge":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def _serve(self) -> None:
        self._srv.settimeout(0.5)
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._pump, args=(conn,), daemon=True).start()

    def _pump(self, conn: socket.socket) -> None:
        pf = None
        try:
            pf = K8sPortForward(self.namespace, self.pod, self.remote_port, timeout=self.timeout)
            assert pf.sock is not None
            pf.sock.settimeout(30.0)
            conn.settimeout(30.0)
            client_eof = False
            while not self._stop.is_set():
                if pf.has_pending():
                    data = pf.recv_one_step()
                    if data is None:
                        break
                    if data:
                        conn.sendall(data)
                    continue
                rlist = [pf.sock] if client_eof else [conn, pf.sock]
                ready, _, _ = select.select(rlist, [], [], 0.5)
                if pf.sock in ready:
                    data = pf.recv_one_step()
                    if data is None:
                        break
                    if data:
                        conn.sendall(data)
                if conn in ready:
                    chunk = conn.recv(32768)
                    if not chunk:
                        client_eof = True
                        break
                    pf.send_data(chunk)
        except Exception as e:
            log(f"port-forward bridge {self.pod}:{self.remote_port} failed: {e}")
        finally:
            if pf:
                pf.close()
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass


# ──────────────────── Pure-Python ADB Protocol (APK Install) ─────────────────

ADB_CNXN = 0x4E584E43
ADB_AUTH = 0x48545541
ADB_OPEN = 0x4E45504F
ADB_OKAY = 0x59414B4F
ADB_CLSE = 0x45534C43
ADB_WRTE = 0x45545257


class AdbStream:
    """Minimal ADB TCP client over K8sPortForward (for unauthenticated emulator adbd)."""

    def __init__(self, pf: K8sPortForward) -> None:
        self.pf = pf
        self._buf = bytearray()
        self.maxdata = 65536
        self._next_local_id = 1
        self._handshake()

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.pf.recv_data()
            if not chunk:
                raise EOFError("ADB connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_pkt(self, cmd: int, arg0: int, arg1: int, data: bytes = b"") -> None:
        crc = sum(data) & 0xFFFFFFFF
        hdr = struct.pack("<6I", cmd, arg0, arg1, len(data), crc, cmd ^ 0xFFFFFFFF)
        self.pf.send_data(hdr + data)

    def _recv_pkt(self) -> tuple[int, int, int, bytes]:
        hdr = self._read_exact(24)
        cmd, arg0, arg1, length, _crc, magic = struct.unpack("<6I", hdr)
        if (cmd ^ 0xFFFFFFFF) != magic:
            raise RuntimeError("Corrupt ADB packet header")
        data = self._read_exact(length) if length else b""
        return cmd, arg0, arg1, data

    def _handshake(self) -> None:
        self._send_pkt(ADB_CNXN, 0x01000000, 65536, b"host::\x00")
        cmd, _arg0, arg1, _data = self._recv_pkt()
        if cmd == ADB_AUTH:
            raise RuntimeError("Android ADB requested authorization (unexpected on emulator)")
        if cmd != ADB_CNXN:
            raise RuntimeError(f"Unexpected ADB handshake reply: 0x{cmd:08x}")
        if arg1 > 0:
            self.maxdata = min(arg1, 256 * 1024)

    def _open(self, destination: str) -> tuple[int, int]:
        lid = self._next_local_id
        self._next_local_id += 1
        self._send_pkt(ADB_OPEN, lid, 0, destination.encode("utf-8") + b"\x00")
        while True:
            cmd, arg0, arg1, _data = self._recv_pkt()
            if cmd == ADB_OKAY and arg1 == lid:
                return lid, arg0
            if cmd == ADB_CLSE and arg1 == lid:
                raise RuntimeError(f"ADB rejected stream {destination}")

    def _write_stream(self, lid: int, rid: int, data: bytes) -> None:
        step = max(4096, min(self.maxdata, 65536))
        for i in range(0, len(data), step):
            self._send_pkt(ADB_WRTE, lid, rid, data[i : i + step])
            while True:
                cmd, arg0, arg1, _d = self._recv_pkt()
                if cmd == ADB_OKAY and arg1 == lid:
                    break
                if cmd == ADB_CLSE and arg1 == lid:
                    raise RuntimeError("ADB stream closed during write")

    def push_file(self, local_path: str, remote_path: str) -> None:
        lid, rid = self._open("sync:")
        spec = f"{remote_path},33188".encode("utf-8")
        self._write_stream(lid, rid, b"SEND" + struct.pack("<I", len(spec)) + spec)
        chunk_max = min(65536, max(4096, self.maxdata - 16))
        with open(local_path, "rb") as f:
            while True:
                buf = f.read(chunk_max)
                if not buf:
                    break
                self._write_stream(lid, rid, b"DATA" + struct.pack("<I", len(buf)) + buf)
        self._write_stream(lid, rid, b"DONE" + struct.pack("<I", int(time.time())))

        reply = bytearray()
        while len(reply) < 8:
            cmd, arg0, arg1, data = self._recv_pkt()
            if cmd == ADB_WRTE and arg1 == lid:
                reply.extend(data)
                self._send_pkt(ADB_OKAY, lid, rid)
            elif cmd == ADB_CLSE and arg1 == lid:
                break
        if reply[:4] == b"FAIL":
            n = struct.unpack("<I", reply[4:8])[0]
            msg = reply[8 : 8 + n].decode("utf-8", errors="replace")
            raise RuntimeError(f"ADB sync failed: {msg}")
        if reply[:4] != b"OKAY":
            raise RuntimeError(f"ADB sync unexpected status: {bytes(reply[:8])!r}")
        try:
            self._write_stream(lid, rid, b"QUIT\x00\x00\x00\x00")
            self._send_pkt(ADB_CLSE, lid, rid)
        except Exception:
            pass

    def shell(self, command: str) -> str:
        lid, rid = self._open(f"shell:{command}")
        out = bytearray()
        while True:
            cmd, arg0, arg1, data = self._recv_pkt()
            if cmd == ADB_WRTE and arg1 == lid:
                out.extend(data)
                self._send_pkt(ADB_OKAY, lid, rid)
            elif cmd == ADB_CLSE and arg1 == lid:
                self._send_pkt(ADB_CLSE, lid, rid)
                break
        return out.decode("utf-8", errors="replace")


def install_apk_on_pod(pod: str, apk_path: str) -> tuple[bool, str]:
    remote = f"/data/local/tmp/console-upload-{secrets.token_hex(4)}.apk"
    pf = K8sPortForward(VM_NAMESPACE, pod, 5555, timeout=30.0)
    try:
        adb = AdbStream(pf)
        adb.push_file(apk_path, remote)
        out = adb.shell(f"pm install -r {remote}; rc=$?; rm -f {remote}; echo __RC=$rc")
        lines = [ln.strip() for ln in out.replace("\r", "").splitlines() if ln.strip()]
        rc = None
        clean = []
        for ln in lines:
            if ln.startswith("__RC="):
                try:
                    rc = int(ln.split("=", 1)[1])
                except ValueError:
                    pass
            else:
                clean.append(ln)
        text = "\n".join(clean) or "Installed"
        ok = (rc == 0) or ("Success" in text and "Failure" not in text)
        if not ok and len(text) > 280:
            caused = [ln for ln in clean if "Caused by:" in ln or "Failure" in ln or "Error:" in ln]
            summary = " — ".join(caused[:2]) if caused else clean[0]
            text = summary[:280]
        return ok, text
    finally:
        pf.close()


# ──────────────────── macOS iPhone / iPad Simulator Boot ─────────────────────

SIM_BOOT_SCRIPT = r"""set -eu
sim="$1"
for _ in $(seq 1 60); do pgrep -x Dock >/dev/null && break; sleep 1; done
pgrep -x Dock >/dev/null || { echo "Mac desktop did not start within 60s" >&2; exit 1; }
# Call the bundled simctl: on a fresh clone xcrun spends 40+ s looking up the SDK.
simctl=/Applications/Xcode.app/Contents/Developer/usr/bin/simctl
device=$("$simctl" list devices available | grep -F "    $sim (" | head -1 || true)
udid=$(printf '%s\n' "$device" | grep -oE '[0-9A-F-]{36}' || true)
[ -n "$udid" ] || { echo "$sim is missing from installed simulator runtimes" >&2; exit 1; }
case "$device" in
  *"(Booted)"*) ;;
  *) "$simctl" boot "$udid" --disabledJob=com.apple.apsd ;;
esac
open /Applications/Xcode.app/Contents/Developer/Applications/Simulator.app
perl -e 'alarm 300; exec @ARGV' "$simctl" bootstatus "$udid" >/dev/null || {
  echo "$sim failed to finish booting (5m limit)" >&2; exit 1
}
# Done when its window is on the screen, not when the app has been asked to open.
for _ in {1..60}; do
  [ "$(osascript -l JavaScript -e 'ObjC.import("CoreGraphics"); (ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1, 0))) || []).filter(w => w.kCGWindowOwnerName == "Simulator" && w.kCGWindowBounds.Height > 300).length > 0' 2>/dev/null)" = true ] && break
  sleep 1
done
echo "Booted $sim ($udid)"
"""


def _set_sim_job(claim_name: str, **updates) -> None:
    with _sim_lock:
        cur = _sim_jobs.setdefault(claim_name, {})
        cur.update(updates)
        cur["updated_at"] = time.time()


def _get_sim_job(claim_name: str) -> dict | None:
    with _sim_lock:
        j = _sim_jobs.get(claim_name)
        return dict(j) if j else None


def _clear_sim_job(claim_name: str) -> None:
    with _sim_lock:
        _sim_jobs.pop(claim_name, None)


def start_simulator_job(claim_name: str, sim_name: str) -> None:
    if sim_name not in ALLOWED_SIMULATORS:
        raise ValueError(f"Unsupported simulator: {sim_name}")
    with _sim_lock:
        existing = _sim_jobs.get(claim_name)
        if existing and existing.get("status") in ("waiting_pod", "waiting_desktop", "booting_sim"):
            return
        _sim_jobs[claim_name] = {
            "simulator": sim_name,
            "status": "waiting_pod",
            "stage": "Waiting for macOS pod",
            "detail": "",
            "started_at": time.time(),
            "updated_at": time.time(),
        }
    t = threading.Thread(target=_run_simulator_job, args=(claim_name, sim_name), daemon=True)
    t.start()


def _run_simulator_job(claim_name: str, sim_name: str) -> None:
    if sim_name not in ALLOWED_SIMULATORS:
        _set_sim_job(claim_name, status="error", stage="Invalid simulator", detail="Not in allow-list.")
        return
    deadline = time.time() + 420
    pod_name = ""
    try:
        while time.time() < deadline:
            try:
                claim = k8s.get(
                    f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{VM_NAMESPACE}/sandboxclaims/{claim_name}"
                )
            except K8sError as e:
                if e.status == 404:
                    _clear_sim_job(claim_name)
                    return
                time.sleep(3)
                continue
            pod_name = ((claim.get("status") or {}).get("sandbox") or {}).get("name") or ""
            if pod_name:
                try:
                    pod = k8s.get(f"/api/v1/namespaces/{VM_NAMESPACE}/pods/{pod_name}")
                    if _pod_is_ready(pod):
                        break
                except K8sError:
                    pass
            time.sleep(2.5)
        else:
            _set_sim_job(
                claim_name,
                status="error",
                stage="macOS did not finish booting",
                detail="Timed out waiting for macOS SSH readiness (7 min).",
            )
            return

        _set_sim_job(
            claim_name,
            status="booting_sim",
            stage=f"Starting {sim_name} simulator",
            detail="Waiting for macOS Dock and booting simulator...",
        )
        env = dict(os.environ)
        env["SSH_ASKPASS"] = SSH_ASKPASS
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = "none"

        # OpenSSH joins remote command args with spaces; quote the allow-listed simulator name.
        with LocalPortForwardBridge(VM_NAMESPACE, pod_name, 2222, timeout=20.0) as br:
            cmd = [
                "ssh",
                "-p",
                str(br.local_port),
                "-o",
                "ConnectTimeout=15",
                "-o",
                "ServerAliveInterval=10",
                "-o",
                "ServerAliveCountMax=3",
                "-o",
                "LogLevel=ERROR",
                "-o",
                "PubkeyAuthentication=no",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "admin@127.0.0.1",
                "bash",
                "-s",
                "--",
                shlex.quote(sim_name),
            ]
            res = subprocess.run(
                cmd,
                input=SIM_BOOT_SCRIPT.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=360,
            )
        if res.returncode != 0:
            err = (res.stderr or res.stdout).decode("utf-8", errors="replace").strip()
            _set_sim_job(
                claim_name,
                status="error",
                stage=f"{sim_name} simulator failed",
                detail=err[-400:] if err else f"SSH exited with code {res.returncode}",
            )
            log(f"sim boot failed for {claim_name} ({sim_name}): {err}")
            return

        _set_sim_job(
            claim_name,
            status="ready",
            stage="Ready",
            detail=res.stdout.decode("utf-8", errors="replace").strip(),
        )
        log(f"sim boot ready for {claim_name} ({sim_name})")
    except Exception as e:
        _set_sim_job(
            claim_name,
            status="error",
            stage=f"{sim_name} simulator failed",
            detail=str(e),
        )
        log(f"sim boot exception for {claim_name}: {e}")


# ─────────────────────────── Cluster State & Probes ──────────────────────────


def _pod_is_ready(pod: dict | None) -> bool:
    if not pod:
        return False
    if (pod.get("status") or {}).get("phase") != "Running":
        return False
    for c in (pod.get("status") or {}).get("conditions") or []:
        if c.get("type") == "Ready" and c.get("status") == "True":
            return True
    return False


def _probe_host_ports(host: str, ports: list[int]) -> list[int]:
    if not host:
        return []
    now = time.time()
    with _probe_lock:
        cached = _probe_cache.get(host)
        if cached and (now - cached[0]) < _PROBE_TTL_SEC:
            return list(cached[1])

    def check(p: int) -> int | None:
        try:
            with socket.create_connection((host, p), timeout=0.15):
                return p
        except OSError:
            return None

    open_ports: list[int] = []
    futs = [_probe_executor.submit(check, p) for p in ports]
    for f in futs:
        try:
            r = f.result(timeout=0.5)
            if r is not None:
                open_ports.append(r)
        except Exception:
            pass
    open_ports.sort()
    with _probe_lock:
        _probe_cache[host] = (time.time(), open_ports)
    return open_ports


def _probe_beta_health() -> tuple[bool, str]:
    global _beta_health_cache
    now = time.time()
    with _probe_lock:
        ts, ready, detail = _beta_health_cache
        if (now - ts) < _PROBE_TTL_SEC:
            return ready, detail
    ready = False
    detail = "Unreachable"
    try:
        req = urllib.request.Request(BETA_HEALTH_URL, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if 200 <= resp.status < 300:
                ready = True
                detail = "Running"
            else:
                detail = f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        detail = f"HTTP {e.code}"
    except Exception:
        detail = "Unreachable"
    with _probe_lock:
        _beta_health_cache = (time.time(), ready, detail)
    return ready, detail


def _prom_scalar(query: str) -> float | None:
    if not PROMETHEUS_URL:
        return None
    q = urllib.parse.urlencode({"query": query})
    req = urllib.request.Request(f"{PROMETHEUS_URL}/api/v1/query?{q}", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=2.0) as r:
            d = json.load(r)
        res = (d.get("data") or {}).get("result") or []
        if res:
            return float(res[0]["value"][1])
    except Exception:
        return None
    return None


def _parse_quota(qobj: dict | None) -> dict:
    st = (qobj or {}).get("status") or {}
    hard = st.get("hard") or ((qobj or {}).get("spec") or {}).get("hard") or {}
    used = st.get("used") or {}
    mem_hard = parse_mem_bytes(hard.get("limits.memory") or hard.get("requests.memory"))
    mem_used = parse_mem_bytes(used.get("limits.memory") or used.get("requests.memory"))
    cpu_hard = parse_cpu(hard.get("limits.cpu") or hard.get("requests.cpu"))
    cpu_used = parse_cpu(used.get("limits.cpu") or used.get("requests.cpu"))
    return {
        "present": qobj is not None,
        "pods_used": int(used.get("pods", 0) or 0),
        "pods_hard": int(hard.get("pods", 0) or 0),
        "mem_used_gib": bytes_to_gib(mem_used),
        "mem_hard_gib": bytes_to_gib(mem_hard),
        "cpu_used": round(cpu_used, 1),
        "cpu_hard": round(cpu_hard, 1),
        "kvm_used": int(used.get("requests.thinair.iacob.uk/kvm", 0) or 0),
        "kvm_hard": int(hard.get("requests.thinair.iacob.uk/kvm", 0) or 0),
    }


def _template_resources(templates: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for tpl in templates:
        name = (tpl.get("metadata") or {}).get("name")
        containers = (((tpl.get("spec") or {}).get("podTemplate") or {}).get("spec") or {}).get("containers") or []
        if not name or not containers:
            continue
        res = containers[0].get("resources") or {}
        lim = res.get("limits") or {}
        req = res.get("requests") or {}
        mem_b = parse_mem_bytes(lim.get("memory") or req.get("memory"))
        cpu = parse_cpu(lim.get("cpu") or req.get("cpu"))
        kvm = int(req.get("thinair.iacob.uk/kvm") or lim.get("thinair.iacob.uk/kvm") or 0)
        out[name] = {
            "mem_gib": bytes_to_gib(mem_b),
            "cpu": round(cpu, 1),
            "kvm": kvm,
        }
    return out


def _detect_device_kind(claim: dict) -> tuple[str, str, str]:
    """Return (kind, pool, simulator) for a SandboxClaim in thinair-vm.

    Simulator names are strictly resolved against ALLOWED_SIMULATORS; arbitrary
    annotation strings are never accepted or passed to SSH.
    """
    meta = claim.get("metadata") or {}
    ann = meta.get("annotations") or {}
    name = meta.get("name") or ""
    pool = ((claim.get("spec") or {}).get("warmPoolRef") or {}).get("name") or ""
    if not pool:
        for p in ("phone", "tablet", "mac"):
            if name.startswith(p + "-"):
                pool = p
                break
    kind = ann.get("thinair.iacob.uk/device") or ""
    if kind in DEVICE_KINDS:
        sim = DEVICE_KINDS[kind]["simulator"]
        return kind, DEVICE_KINDS[kind]["pool"], sim
    raw_sim = (ann.get("thinair.iacob.uk/simulator") or "").strip()
    if raw_sim in ALLOWED_SIMULATORS:
        k = "ipad" if "ipad" in raw_sim.lower() else "iphone"
        return k, "mac", raw_sim
    if pool in DEVICE_KINDS:
        return pool, pool, ""
    return "mac", pool or "mac", ""


def _describe_pod_progress(
    claim: dict,
    pod: dict | None,
    events_by_pod: dict[str, list[dict]],
    kind: str,
    pool: str,
    simulator: str,
) -> tuple[str, str, str]:
    """Return (phase, stage, detail) honestly from K8s state + sim job."""
    meta = claim.get("metadata") or {}
    name = meta.get("name") or ""
    if meta.get("deletionTimestamp"):
        return "stopping", "Stopping", ""

    created = parse_rfc3339(meta.get("creationTimestamp"))
    age = int((now_utc() - created).total_seconds()) if created else 0

    if not pod:
        for c in (claim.get("status") or {}).get("conditions") or []:
            if c.get("status") == "False" and c.get("message"):
                return "scheduling", c.get("reason") or "Waiting for slot", c["message"]
        return "claiming", f"Claiming {pool} slot ({age}s)", ""

    pstatus = pod.get("status") or {}
    pphase = pstatus.get("phase") or "Pending"
    pname = (pod.get("metadata") or {}).get("name") or ""
    pod_events = events_by_pod.get(pname) or []
    warn_msg = ""
    for ev in reversed(pod_events):
        if ev.get("type") == "Warning" and ev.get("message"):
            warn_msg = ev["message"]
            break

    if pphase == "Failed":
        return "error", "Pod failed", warn_msg or pstatus.get("message") or ""

    if pphase == "Pending":
        for c in pstatus.get("conditions") or []:
            if c.get("type") == "PodScheduled" and c.get("status") == "False":
                return "scheduling", "Waiting for node resources", c.get("message") or warn_msg
        for cs in pstatus.get("containerStatuses") or []:
            w = (cs.get("state") or {}).get("waiting") or {}
            if w.get("reason"):
                return "starting", f"{w['reason']} ({age}s)", w.get("message") or warn_msg
        return "scheduling", f"Scheduling pod ({age}s)", warn_msg

    if not _pod_is_ready(pod):
        for cs in pstatus.get("containerStatuses") or []:
            w = (cs.get("state") or {}).get("waiting") or {}
            if w.get("reason"):
                return "starting", f"{w['reason']} ({age}s)", w.get("message") or warn_msg
        os_name = "macOS" if pool == "mac" else "Android"
        return "booting", f"Booting {os_name} ({age}s)", ""

    if simulator:
        sj = _get_sim_job(name)
        if sj:
            st = sj.get("status")
            if st == "ready":
                return "ready", "Ready", ""
            if st == "error":
                return "error", sj.get("stage") or "Simulator failed", sj.get("detail") or ""
            return "sim_booting", sj.get("stage") or f"Starting {simulator}", sj.get("detail") or ""
        return (
            "ready",
            "Mac ready (simulator status unknown after restart)",
            "Use Retry simulator if it is not open on screen.",
        )

    return "ready", "Ready", ""


def evaluate_state(user: str) -> dict:
    now = now_utc()
    api_errors: list[str] = []

    def safe_get(path: str, required: bool = False):
        try:
            return k8s.get(path)
        except K8sError as e:
            if required:
                api_errors.append(f"{path.split('/')[-1]}: {e.message}")
            return None

    futs = {
        "node": _api_executor.submit(safe_get, f"/api/v1/nodes/{NODE_NAME}", True),
        "node_metrics": _api_executor.submit(safe_get, f"/apis/metrics.k8s.io/v1beta1/nodes/{NODE_NAME}", False),
        "vm_quota": _api_executor.submit(safe_get, f"/api/v1/namespaces/{VM_NAMESPACE}/resourcequotas/vms", True),
        "vm_templates": _api_executor.submit(
            safe_get, f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{VM_NAMESPACE}/sandboxtemplates", True
        ),
        "vm_pools": _api_executor.submit(
            safe_get, f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{VM_NAMESPACE}/sandboxwarmpools", False
        ),
        "vm_claims": _api_executor.submit(
            safe_get, f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{VM_NAMESPACE}/sandboxclaims", True
        ),
        "vm_pods": _api_executor.submit(safe_get, f"/api/v1/namespaces/{VM_NAMESPACE}/pods", True),
        "vm_events": _api_executor.submit(safe_get, f"/api/v1/namespaces/{VM_NAMESPACE}/events", False),
        "dev_quota": _api_executor.submit(safe_get, f"/api/v1/namespaces/{DEV_NAMESPACE}/resourcequotas/sandboxes", False),
        "dev_claims": _api_executor.submit(
            safe_get, f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{DEV_NAMESPACE}/sandboxclaims", False
        ),
        "dev_pods": _api_executor.submit(safe_get, f"/api/v1/namespaces/{DEV_NAMESPACE}/pods", False),
        "code_pods": _api_executor.submit(safe_get, f"/api/v1/namespaces/{CODE_NAMESPACE}/pods", False),
        "beta_health": _api_executor.submit(_probe_beta_health),
        "fleet_avail": _api_executor.submit(
            _prom_scalar, 'node_filesystem_avail_bytes{mountpoint="/var/mnt/fleet",fstype!="tmpfs"}'
        ),
        "fleet_size": _api_executor.submit(
            _prom_scalar, 'node_filesystem_size_bytes{mountpoint="/var/mnt/fleet",fstype!="tmpfs"}'
        ),
        "prom_mem_avail": _api_executor.submit(_prom_scalar, 'node_memory_MemAvailable_bytes{instance=~".*192.168.1.85.*"}'),
        "prom_mem_total": _api_executor.submit(_prom_scalar, 'node_memory_MemTotal_bytes{instance=~".*192.168.1.85.*"}'),
        "prom_cpu_pct": _api_executor.submit(
            _prom_scalar,
            '100 - (avg(rate(node_cpu_seconds_total{instance=~".*192.168.1.85.*",mode="idle"}[2m])) * 100)',
        ),
        "prom_io_stall_pct": _api_executor.submit(
            _prom_scalar,
            'rate(node_pressure_io_stalled_seconds_total{instance=~".*192.168.1.85.*"}[2m]) * 100',
        ),
    }
    res = {k: f.result() for k, f in futs.items()}

    # ── Cluster & pressure evaluation (FAIL CLOSED on missing telemetry/quota) ──
    node = res["node"] or {}
    alloc = (node.get("status") or {}).get("allocatable") or {}
    node_cpu_total = round(parse_cpu(alloc.get("cpu")), 1)
    node_mem_total_b = parse_mem_bytes(alloc.get("memory"))
    node_mem_total_gib = bytes_to_gib(node_mem_total_b)

    conds = {"MemoryPressure": False, "DiskPressure": False, "PIDPressure": False}
    node_ready = False
    for c in (node.get("status") or {}).get("conditions") or []:
        t = c.get("type")
        if t == "Ready":
            node_ready = c.get("status") == "True"
        elif t in conds:
            conds[t] = c.get("status") == "True"

    nm = res["node_metrics"] or {}
    nm_usage = nm.get("usage") or {}
    mem_used_gib: float | None = None
    mem_pct: float | None = None
    cpu_used: float | None = None
    cpu_pct: float | None = None

    if nm_usage.get("memory") and node_mem_total_b > 0:
        ub = parse_mem_bytes(nm_usage.get("memory"))
        mem_used_gib = bytes_to_gib(ub)
        mem_pct = round((ub / node_mem_total_b) * 100.0, 1)
    elif res["prom_mem_avail"] is not None and res["prom_mem_total"]:
        tot = float(res["prom_mem_total"])
        used_b = max(0.0, tot - float(res["prom_mem_avail"]))
        node_mem_total_gib = bytes_to_gib(tot)
        mem_used_gib = bytes_to_gib(used_b)
        mem_pct = round((used_b / tot) * 100.0, 1)

    if nm_usage.get("cpu") and node_cpu_total > 0:
        cpu_used = round(parse_cpu(nm_usage.get("cpu")), 1)
        cpu_pct = round((cpu_used / node_cpu_total) * 100.0, 1)
    elif res["prom_cpu_pct"] is not None and node_cpu_total > 0:
        cpu_pct = round(float(res["prom_cpu_pct"]), 1)
        cpu_used = round(node_cpu_total * (cpu_pct / 100.0), 1)

    fleet_disk_used_gib = None
    fleet_disk_total_gib = None
    fleet_disk_pct = None
    if res["fleet_avail"] is not None and res["fleet_size"]:
        fsize = float(res["fleet_size"])
        fused = max(0.0, fsize - float(res["fleet_avail"]))
        fleet_disk_total_gib = bytes_to_gib(fsize)
        fleet_disk_used_gib = bytes_to_gib(fused)
        fleet_disk_pct = round((fused / fsize) * 100.0, 1)

    vm_quota = _parse_quota(res["vm_quota"])
    dev_quota = _parse_quota(res["dev_quota"])
    tpl_res = _template_resources((res["vm_templates"] or {}).get("items") or [])

    pressure_reasons: list[str] = []
    if api_errors:
        pressure_reasons.append(f"Cluster API read failed ({api_errors[0]})")
    elif not node_ready:
        pressure_reasons.append(f"Node {NODE_NAME} is NotReady")
    for cname, active in conds.items():
        if active:
            pressure_reasons.append(f"Node {NODE_NAME} reports {cname}")

    # Fail closed if required safety metrics or VM quota are missing.
    if mem_used_gib is None or mem_pct is None or node_mem_total_gib <= 0:
        pressure_reasons.append("Node memory metrics unavailable")
    elif mem_pct >= PRESSURE_MEM_PCT:
        pressure_reasons.append(
            f"Node memory is busy ({mem_used_gib} / {node_mem_total_gib} GiB, {mem_pct}%)"
        )

    if cpu_used is None or cpu_pct is None:
        pressure_reasons.append("Node CPU metrics unavailable")
    elif cpu_pct >= PRESSURE_CPU_PCT:
        pressure_reasons.append(
            f"Node CPU is busy ({cpu_used} / {node_cpu_total} vCPU, {cpu_pct}%)"
        )

    if fleet_disk_pct is None:
        pressure_reasons.append("Fleet disk (/var/mnt/fleet) metrics unavailable")
    elif fleet_disk_pct >= PRESSURE_FLEET_DISK_PCT:
        pressure_reasons.append(
            f"Fleet disk /var/mnt/fleet is {fleet_disk_pct}% full ({fleet_disk_used_gib} / {fleet_disk_total_gib} GiB)"
        )

    io_stall_pct = round(float(res["prom_io_stall_pct"]), 1) if res["prom_io_stall_pct"] is not None else None
    if io_stall_pct is not None and io_stall_pct >= PRESSURE_IO_STALL_PCT:
        pressure_reasons.append(
            f"Node disk IO stall is {io_stall_pct}% (limit {PRESSURE_IO_STALL_PCT:g}%)"
        )

    if not vm_quota["present"] or vm_quota["pods_hard"] <= 0 or vm_quota["mem_hard_gib"] <= 0:
        pressure_reasons.append("VM ResourceQuota (thinair-vm/vms) unavailable")
    if not tpl_res:
        pressure_reasons.append("VM templates unavailable")

    under_pressure = len(pressure_reasons) > 0

    # ── Warm pools & active Mac count ────────────────────────────────────────
    warm_pools: dict[str, dict] = {
        "phone": {"desired": 0, "ready": 0},
        "tablet": {"desired": 0, "ready": 0},
        "mac": {"desired": 0, "ready": 0},
    }
    for wp in (res["vm_pools"] or {}).get("items") or []:
        wname = (wp.get("metadata") or {}).get("name")
        if wname in warm_pools:
            warm_pools[wname] = {
                "desired": int((wp.get("spec") or {}).get("replicas") or 0),
                "ready": int((wp.get("status") or {}).get("readyReplicas") or 0),
            }

    vm_claims_items = (res["vm_claims"] or {}).get("items") or []
    vm_pods_items = (res["vm_pods"] or {}).get("items") or []
    vm_pods_by_name = {(p.get("metadata") or {}).get("name"): p for p in vm_pods_items}

    active_mac_claims = 0
    for cl in vm_claims_items:
        meta = cl.get("metadata") or {}
        if meta.get("deletionTimestamp"):
            continue
        _k, pool, _s = _detect_device_kind(cl)
        if pool == "mac":
            active_mac_claims += 1
    active_mac_pods = 0
    for p in vm_pods_items:
        meta = p.get("metadata") or {}
        if meta.get("deletionTimestamp"):
            continue
        phase = (p.get("status") or {}).get("phase") or ""
        if phase in ("Failed", "Succeeded"):
            continue
        tpl_lbl = (meta.get("labels") or {}).get("thinair.iacob.uk/template") or ""
        pname = meta.get("name") or ""
        if tpl_lbl == "mac" or pname.startswith(("mac-", "test-mac-")):
            active_mac_pods += 1
    active_macs = max(active_mac_claims, active_mac_pods)

    # ── Per-device availability (warm and cold starts run the SAME checks) ───
    availability: dict[str, dict] = {}
    free_node_mem = (
        round(node_mem_total_gib - mem_used_gib, 1)
        if (mem_used_gib is not None and node_mem_total_gib > 0)
        else None
    )

    for kind, cfg in DEVICE_KINDS.items():
        pool = cfg["pool"]
        tinfo = tpl_res.get(pool) or {}
        req_mem = float(tinfo.get("mem_gib") or cfg["default_mem_gib"])
        req_cpu = float(tinfo.get("cpu") or cfg["default_cpu"])
        req_kvm = int(tinfo.get("kvm") or 1)
        wp = warm_pools.get(pool) or {"desired": 0, "ready": 0}
        warm_ready = wp["ready"] > 0

        # Claiming a warm pod triggers a replacement pod of the same size whenever
        # the pool replenishes (desired > 0), so both warm and cold starts check
        # the full replacement pod cost against quota and node headroom.
        can_start = True
        reason = ""

        if under_pressure:
            can_start = False
            reason = f"Paused: {pressure_reasons[0]}."
        elif pool == "mac" and active_macs >= 1:
            can_start = False
            reason = "Only one Mac / iOS simulator can run at a time. Stop the running Mac first."
        elif free_node_mem is None or (free_node_mem - req_mem) < PRESSURE_MIN_FREE_GIB:
            can_start = False
            reason = (
                f"Node RAM low: {free_node_mem} GiB free on {NODE_NAME}; "
                f"{cfg['label']} needs {req_mem:g} GiB plus {PRESSURE_MIN_FREE_GIB:g} GiB live-site headroom."
            )
        elif vm_quota["pods_used"] + 1 > vm_quota["pods_hard"]:
            can_start = False
            reason = f"VM limit reached ({vm_quota['pods_used']}/{vm_quota['pods_hard']} pods). Stop a device first."
        elif vm_quota["kvm_hard"] > 0 and vm_quota["kvm_used"] + req_kvm > vm_quota["kvm_hard"]:
            can_start = False
            reason = f"KVM limit reached ({vm_quota['kvm_used']}/{vm_quota['kvm_hard']}). Stop a device first."
        elif (vm_quota["mem_used_gib"] + req_mem) > vm_quota["mem_hard_gib"] + 0.05:
            left = max(0.0, round(vm_quota["mem_hard_gib"] - vm_quota["mem_used_gib"], 1))
            can_start = False
            reason = (
                f"Needs {req_mem:g} GiB RAM ({left:g} GiB left of {vm_quota['mem_hard_gib']:g} GiB VM quota). "
                "Stop a device first."
            )
        elif vm_quota["cpu_hard"] > 0 and (vm_quota["cpu_used"] + req_cpu) > vm_quota["cpu_hard"] + 0.05:
            left_c = max(0.0, round(vm_quota["cpu_hard"] - vm_quota["cpu_used"], 1))
            can_start = False
            reason = (
                f"Needs {req_cpu:g} vCPU ({left_c:g} vCPU left of {vm_quota['cpu_hard']:g} VM quota). "
                "Stop a device first."
            )

        availability[kind] = {
            "can_start": can_start,
            "instant": warm_ready and not cfg["simulator"],
            "reason": reason,
            "est": "Instant (warm)" if (warm_ready and not cfg["simulator"]) else cfg["est"],
            "req_mem_gib": req_mem,
            "req_cpu": req_cpu,
        }

    # ── Running VM devices (thinair-vm SandboxClaims) ────────────────────────
    events_by_pod: dict[str, list[dict]] = {}
    for ev in (res["vm_events"] or {}).get("items") or []:
        inv = ev.get("involvedObject") or {}
        if inv.get("kind") == "Pod" and inv.get("name"):
            events_by_pod.setdefault(inv["name"], []).append(ev)

    active_claim_names = set()
    devices: list[dict] = []
    for cl in vm_claims_items:
        meta = cl.get("metadata") or {}
        cname = meta.get("name") or ""
        active_claim_names.add(cname)
        kind, pool, sim = _detect_device_kind(cl)
        cfg = DEVICE_KINDS.get(kind, DEVICE_KINDS["mac"])
        owner = (meta.get("labels") or {}).get("thinair.iacob.uk/owner") or "unknown"
        pod_name = ((cl.get("status") or {}).get("sandbox") or {}).get("name") or ""
        pod = vm_pods_by_name.get(pod_name) if pod_name else None
        created_at = meta.get("creationTimestamp") or ""
        shutdown_time = ((cl.get("spec") or {}).get("lifecycle") or {}).get("shutdownTime") or ""
        c_dt = parse_rfc3339(created_at)
        s_dt = parse_rfc3339(shutdown_time)
        age_sec = max(0, int((now - c_dt).total_seconds())) if c_dt else 0
        rem_sec = max(0, int((s_dt - now).total_seconds())) if s_dt else 0

        phase, stage, detail = _describe_pod_progress(cl, pod, events_by_pod, kind, pool, sim)
        pod_running = bool(pod and (pod.get("status") or {}).get("phase") == "Running")
        pod_ready = _pod_is_ready(pod)

        screen_url = ""
        if pod_name and pod_running:
            if pool == "mac":
                screen_url = f"https://8006-{pod_name}.{DOMAIN}/vnc.html?autoconnect=1&resize=scale"
            else:
                screen_url = f"https://6080-{pod_name}.{DOMAIN}/vnc.html?autoconnect=1&resize=scale"

        sj = _get_sim_job(cname)
        can_retry_sim = bool(sim and pod_ready and (not sj or sj.get("status") == "error"))
        label = sim if sim else cfg["label"]
        devices.append(
            {
                "name": cname,
                "kind": kind,
                "pool": pool,
                "label": label,
                "simulator": sim,
                "owner": owner,
                "pod": pod_name,
                "created_at": created_at,
                "shutdown_time": shutdown_time,
                "remaining_sec": rem_sec,
                "age_sec": age_sec,
                "phase": phase,
                "stage": stage,
                "detail": detail,
                "screen_url": screen_url,
                "screen_ready": pod_ready,
                "can_apk": bool(pool in ("phone", "tablet") and pod_ready),
                "can_retry_sim": can_retry_sim,
                "aspect": cfg["aspect"],
            }
        )
    devices.sort(key=lambda d: d["created_at"], reverse=True)

    # A failed or older claim list must not make a booting simulator look finished.
    if res["vm_claims"] is not None:
        with _sim_lock:
            for stale, job in list(_sim_jobs.items()):
                if stale not in active_claim_names and time.time() - job["updated_at"] > 600:
                    _sim_jobs.pop(stale, None)

    # ── Dev servers (thinair sandboxes + alpha/beta/gamma devports) ──────────
    dev_pods_by_name = {
        (p.get("metadata") or {}).get("name"): p
        for p in ((res["dev_pods"] or {}).get("items") or [])
    }
    dev_sandboxes: list[dict] = []
    sandbox_probe_futs = []
    for cl in (res["dev_claims"] or {}).get("items") or []:
        meta = cl.get("metadata") or {}
        cname = meta.get("name") or ""
        owner = (meta.get("labels") or {}).get("thinair.iacob.uk/owner") or "unknown"
        project = (meta.get("annotations") or {}).get("thinair.iacob.uk/project") or ""
        pod_name = ((cl.get("status") or {}).get("sandbox") or {}).get("name") or ""
        pod = dev_pods_by_name.get(pod_name) if pod_name else None
        pod_ip = ((pod or {}).get("status") or {}).get("podIP") or ""
        pod_ready = _pod_is_ready(pod)
        shutdown_time = ((cl.get("spec") or {}).get("lifecycle") or {}).get("shutdownTime") or ""
        s_dt = parse_rfc3339(shutdown_time)
        rem_sec = max(0, int((s_dt - now).total_seconds())) if s_dt else 0
        entry = {
            "name": cname,
            "project": project,
            "owner": owner,
            "pod": pod_name,
            "phase": "ready" if pod_ready else "starting",
            "shutdown_time": shutdown_time,
            "remaining_sec": rem_sec,
            "ports": [],
        }
        dev_sandboxes.append(entry)
        if pod_ready and (pod_ip or pod_name):
            target = pod_ip or f"{pod_name}.{DEV_NAMESPACE}.svc.cluster.local"
            sandbox_probe_futs.append(
                (entry, pod_name, _api_executor.submit(_probe_host_ports, target, DEV_SANDBOX_PORTS))
            )

    worker_probe_futs = [
        (w, _api_executor.submit(_probe_host_ports, f"{w}-devports.{CODE_NAMESPACE}.svc.cluster.local", WORKER_DEV_PORTS))
        for w in WORKERS
    ]

    for entry, pod_name, fut in sandbox_probe_futs:
        try:
            ports = fut.result(timeout=1.0)
        except Exception:
            ports = []
        entry["ports"] = [{"port": p, "url": f"https://{p}-{pod_name}.{DOMAIN}"} for p in ports]
    dev_sandboxes.sort(key=lambda s: s["name"])

    worker_devs: list[dict] = []
    for w, fut in worker_probe_futs:
        try:
            ports = fut.result(timeout=1.0)
        except Exception:
            ports = []
        for p in ports:
            worker_devs.append({"worker": w, "port": p, "url": f"https://{p}-{w}.{DOMAIN}"})

    # ── Workspaces (alpha, beta, gamma) ──────────────────────────────────────
    code_pods = (res["code_pods"] or {}).get("items") or []
    beta_ready, beta_detail = res["beta_health"]
    workspaces = []
    for w in WORKERS:
        if w == "beta":
            ready, detail = beta_ready, beta_detail
        else:
            ready = False
            detail = "Not ready"
            for p in code_pods:
                pname = (p.get("metadata") or {}).get("name") or ""
                if pname == f"{w}-0" or pname.startswith(f"{w}-0-"):
                    ready = _pod_is_ready(p)
                    detail = "Running" if ready else ((p.get("status") or {}).get("phase") or "Starting")
                    break
        workspaces.append(
            {
                "name": w,
                "url": f"https://{w}.{DOMAIN}",
                "desktop_url": f"https://{w}-desktop.{DOMAIN}",
                "ready": ready,
                "detail": detail,
            }
        )

    return {
        "user": user,
        "now": fmt_rfc3339(now),
        "api_error": api_errors[0] if api_errors else "",
        "cluster": {
            "node": NODE_NAME,
            "ready": node_ready,
            "conditions": conds,
            "mem_used_gib": mem_used_gib,
            "mem_total_gib": node_mem_total_gib,
            "mem_pct": mem_pct,
            "cpu_used": cpu_used,
            "cpu_total": node_cpu_total,
            "cpu_pct": cpu_pct,
            "fleet_disk_used_gib": fleet_disk_used_gib,
            "fleet_disk_total_gib": fleet_disk_total_gib,
            "fleet_disk_pct": fleet_disk_pct,
            "io_stall_pct": io_stall_pct,
            "under_pressure": under_pressure,
            "pressure_reasons": pressure_reasons,
        },
        "quota": {"vm": vm_quota, "dev": dev_quota},
        "warm_pools": warm_pools,
        "availability": availability,
        "devices": devices,
        "dev_servers": {"sandboxes": dev_sandboxes, "workers": worker_devs},
        "workspaces": workspaces,
    }


# ──────────────────────────────── HTTP Server ────────────────────────────────


HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Devices</title>
<style>
  :root {
    --bg: #f6f6f3;
    --surface: #ffffff;
    --surface-2: #f1f1ec;
    --border: #dfdfd8;
    --border-strong: #c8c8be;
    --text: #18181b;
    --muted: #52525b;
    --ok-bg: #e7f5ec;
    --ok-fg: #14532d;
    --warn-bg: #fef3c7;
    --warn-fg: #78350f;
    --err-bg: #fee2e2;
    --err-fg: #7f1d1d;
    --info-bg: #eef2f6;
    --info-fg: #334155;
    --btn-bg: #18181b;
    --btn-fg: #ffffff;
    --radius: 8px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 15px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
  }
  a { color: inherit; }
  .wrap {
    max-width: 1080px;
    margin: 0 auto;
    padding: 16px 16px 48px;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding-bottom: 14px;
    border-bottom: 1px solid var(--border);
    flex-wrap: wrap;
  }
  header h1 {
    margin: 0;
    font-size: 20px;
    font-weight: 600;
    letter-spacing: -0.01em;
  }
  .meta-right {
    display: flex;
    align-items: center;
    gap: 10px;
    font-size: 13px;
    color: var(--muted);
    flex-wrap: wrap;
  }
  .btn-ghost {
    appearance: none;
    background: var(--surface);
    color: var(--text);
    border: 1px solid var(--border-strong);
    border-radius: 6px;
    padding: 7px 12px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    min-height: 36px;
    text-decoration: none;
    display: inline-flex;
    align-items: center;
    justify-content: center;
  }
  .btn-ghost:hover:not(:disabled) { background: var(--surface-2); }
  .btn-ghost:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-danger {
    color: var(--err-fg);
    border-color: #f5b5b5;
    background: #fff8f8;
  }
  .btn-danger:hover:not(:disabled) { background: var(--err-bg); }
  .btn-primary {
    appearance: none;
    background: var(--btn-bg);
    color: var(--btn-fg);
    border: 1px solid var(--btn-bg);
    border-radius: 6px;
    padding: 8px 14px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    min-height: 36px;
    text-decoration: none;
    display: inline-flex;
    align-items: center;
    justify-content: center;
  }
  .btn-primary:hover:not(:disabled) { background: #27272a; }
  .btn-primary:disabled { opacity: 0.45; cursor: not-allowed; }

  .capacity {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 8px;
    margin-top: 14px;
  }
  .stat {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 10px 12px;
  }
  .stat-k {
    font-size: 12px;
    color: var(--muted);
    margin-bottom: 2px;
  }
  .stat-v {
    font-size: 14px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
  }
  .stat.warn { border-color: #d97706; background: var(--warn-bg); }
  .stat.err { border-color: #dc2626; background: var(--err-bg); }

  .banner {
    margin-top: 12px;
    padding: 11px 14px;
    border-radius: var(--radius);
    border: 1px solid var(--border);
    font-size: 14px;
    display: none;
  }
  .banner.show { display: block; }
  .banner.warn { background: var(--warn-bg); border-color: #e5b869; color: var(--warn-fg); }
  .banner.err { background: var(--err-bg); border-color: #f0a8a8; color: var(--err-fg); }
  .banner.ok { background: var(--ok-bg); border-color: #a3d9b5; color: var(--ok-fg); }

  section { margin-top: 24px; }
  .sec-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 10px;
    flex-wrap: wrap;
  }
  .sec-head h2 {
    margin: 0;
    font-size: 14px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
  }
  .ttl-group {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    font-size: 13px;
    color: var(--muted);
  }
  .ttl-btn {
    appearance: none;
    background: var(--surface);
    border: 1px solid var(--border-strong);
    color: var(--text);
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 13px;
    cursor: pointer;
    min-height: 32px;
  }
  .ttl-btn.active {
    background: var(--btn-bg);
    color: var(--btn-fg);
    border-color: var(--btn-bg);
  }

  .launch-grid {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 10px;
  }
  .launch-btn {
    appearance: none;
    text-align: left;
    background: var(--surface);
    border: 1px solid var(--border-strong);
    border-radius: var(--radius);
    padding: 14px;
    cursor: pointer;
    color: var(--text);
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-height: 88px;
    transition: background-color 0.1s ease, border-color 0.1s ease;
  }
  .launch-btn:hover:not(:disabled) {
    background: var(--surface-2);
    border-color: var(--text);
  }
  .launch-btn:disabled {
    opacity: 0.55;
    cursor: not-allowed;
    background: var(--surface-2);
  }
  .launch-title { font-size: 16px; font-weight: 600; }
  .launch-sub { font-size: 12px; color: var(--muted); }
  .launch-est {
    margin-top: auto;
    padding-top: 6px;
    font-size: 12px;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }
  .launch-est.instant { color: var(--ok-fg); font-weight: 500; }
  .launch-reason { font-size: 12px; color: var(--err-fg); margin-top: 4px; }

  .cards { display: flex; flex-direction: column; gap: 12px; }
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 14px 16px;
  }
  .card-top {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  .card-title-row {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .card-title { font-size: 16px; font-weight: 600; }
  .mono { font-family: var(--mono); font-size: 12px; color: var(--muted); }
  .pill {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 500;
    background: var(--info-bg);
    color: var(--info-fg);
  }
  .pill.ready { background: var(--ok-bg); color: var(--ok-fg); }
  .pill.booting { background: var(--warn-bg); color: var(--warn-fg); }
  .pill.error { background: var(--err-bg); color: var(--err-fg); }

  .card-meta {
    margin-top: 4px;
    font-size: 13px;
    color: var(--muted);
    display: flex;
    gap: 12px;
    flex-wrap: wrap;
    font-variant-numeric: tabular-nums;
  }
  .card-detail {
    margin-top: 8px;
    font-size: 13px;
    color: var(--muted);
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 8px 10px;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .card-detail.err {
    background: var(--err-bg);
    border-color: #f0a8a8;
    color: var(--err-fg);
  }
  .actions {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 12px;
    flex-wrap: wrap;
  }
  .screen-wrap {
    margin-top: 12px;
    border: 1px solid var(--border-strong);
    border-radius: 6px;
    background: #111111;
    overflow: hidden;
  }
  .screen-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 6px 10px;
    background: var(--surface-2);
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    color: var(--muted);
    flex-wrap: wrap;
  }
  .screen-frame {
    width: 100%;
    border: 0;
    display: block;
    background: #111111;
  }
  .screen-frame.portrait { height: min(74vh, 680px); }
  .screen-frame.landscape { height: min(68vh, 620px); }

  .apk-drop {
    margin-top: 10px;
    border: 1px dashed var(--border-strong);
    border-radius: 6px;
    padding: 10px 12px;
    font-size: 13px;
    color: var(--muted);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    background: var(--bg);
  }
  .apk-drop.dragover {
    border-color: var(--text);
    background: var(--surface-2);
    color: var(--text);
  }
  .apk-status { font-size: 12px; margin-top: 4px; width: 100%; }

  .list-table {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    overflow: hidden;
  }
  .list-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 11px 14px;
    border-top: 1px solid var(--border);
    flex-wrap: wrap;
  }
  .list-row:first-child { border-top: 0; }
  .links-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .link-chip {
    display: inline-flex;
    align-items: center;
    padding: 5px 10px;
    border: 1px solid var(--border-strong);
    border-radius: 6px;
    background: var(--surface);
    text-decoration: none;
    font-size: 13px;
    font-family: var(--mono);
    min-height: 34px;
  }
  .link-chip:hover { background: var(--surface-2); border-color: var(--text); }

  .workers-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 10px;
  }
  .worker-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 12px 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .worker-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .worker-name { font-weight: 600; font-size: 15px; }
  .empty {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px;
    color: var(--muted);
    font-size: 14px;
  }

  @media (max-width: 820px) {
    .capacity { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .launch-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .launch-btn:last-child { grid-column: 1 / -1; min-height: 68px; }
    .workers-grid { grid-template-columns: 1fr; }
  }
  @media (max-width: 520px) {
    .wrap { padding: 12px 12px 40px; }
    .capacity { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .capacity .stat:last-child { grid-column: 1 / -1; }
    .launch-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    .launch-btn { padding: 12px; min-height: 82px; min-width: 0; }
    .launch-btn:last-child { grid-column: 1 / -1; min-height: 64px; }
    .launch-title { font-size: 15px; }
    .btn-primary, .btn-ghost { min-height: 40px; }
    .apk-drop { flex-direction: column; align-items: flex-start; }
    .screen-frame.portrait { height: 66vh; }
    .screen-frame.landscape { height: 52vh; }
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Devices</h1>
    <div class="meta-right">
      <span id="user-label"></span>
      <span id="updated-label">Loading...</span>
      <button type="button" class="btn-ghost" id="refresh-btn">Refresh</button>
    </div>
  </header>

  <div class="banner warn" id="pressure-banner" role="status"></div>
  <div class="banner" id="notice-banner" role="status"></div>

  <section aria-label="Start a device">
    <div class="sec-head">
      <h2>Start a device</h2>
      <div class="ttl-group" role="group" aria-label="Duration">
        <span>Keep for</span>
        <button type="button" class="ttl-btn" data-ttl="1h">1h</button>
        <button type="button" class="ttl-btn active" data-ttl="2h">2h</button>
        <button type="button" class="ttl-btn" data-ttl="4h">4h</button>
      </div>
    </div>
    <div class="launch-grid" id="launch-grid"></div>
  </section>

  <section aria-label="Running devices">
    <div class="sec-head">
      <h2>Running devices</h2>
      <span class="mono" id="warm-note"></span>
    </div>
    <div class="cards" id="devices-list"></div>
  </section>

  <section aria-label="Dev servers">
    <div class="sec-head">
      <h2>Dev servers</h2>
    </div>
    <div id="dev-list"></div>
  </section>

  <section aria-label="Workspaces">
    <div class="sec-head">
      <h2>Workspaces</h2>
    </div>
    <div class="workers-grid" id="workers-list"></div>
  </section>

  <section aria-label="Room left">
    <div class="sec-head">
      <h2>Room left</h2>
    </div>
    <div class="capacity" id="capacity-bar"></div>
  </section>
</div>

<script>
(function () {
  const KINDS = [
    { id: "iphone", title: "iPhone", sub: "iOS 18.3" },
    { id: "ipad", title: "iPad", sub: "iOS 18.3" },
    { id: "phone", title: "Android phone", sub: "Android 14" },
    { id: "tablet", title: "Android tablet", sub: "Android 14" },
    { id: "mac", title: "Mac", sub: "macOS 14 + Xcode" },
  ];

  let state = null;
  let selectedTtl = "2h";
  let openScreens = new Set();
  let autoOpenClaims = new Set();
  let confirmStop = new Set();
  let busyLaunch = null;
  let apkStatus = {};
  let lastFetchMs = 0;
  let pollTimer = null;

  const $ = (id) => document.getElementById(id);

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtLeft(sec) {
    if (sec <= 0) return "Expiring";
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (h > 0) return h + "h " + m + "m left";
    if (m > 0) return m + "m left";
    return sec + "s left";
  }

  function showNotice(kind, text) {
    const el = $("notice-banner");
    if (!text) {
      el.className = "banner";
      el.textContent = "";
      return;
    }
    el.className = "banner show " + kind;
    el.textContent = text;
  }

  async function api(method, path, body) {
    const opts = {
      method,
      headers: { "X-Requested-With": "devices-console" },
    };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(path, opts);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      throw new Error(data.error || ("Request failed (" + r.status + ")"));
    }
    return data;
  }

  async function refresh() {
    try {
      const data = await api("GET", "/api/state");
      state = data;
      lastFetchMs = Date.now();
      for (const d of (state.devices || [])) {
        if (autoOpenClaims.has(d.name) && d.screen_url && d.screen_ready) {
          openScreens.add(d.name);
          autoOpenClaims.delete(d.name);
        }
      }
      render();
    } catch (e) {
      showNotice("err", "Could not load state: " + e.message);
    }
    schedulePoll();
  }

  function schedulePoll() {
    if (pollTimer) clearTimeout(pollTimer);
    const booting = state && (state.devices || []).some((d) => d.phase !== "ready");
    pollTimer = setTimeout(refresh, booting ? 3000 : 8000);
  }

  function render() {
    if (!state) return;
    $("user-label").textContent = state.user ? ("Signed in as " + state.user) : "";
    updateClock();
    renderCapacity();
    renderLaunch();
    renderDevices();
    renderDevServers();
    renderWorkers();
  }

  function updateClock() {
    if (!lastFetchMs) return;
    const s = Math.max(0, Math.round((Date.now() - lastFetchMs) / 1000));
    $("updated-label").textContent = s < 2 ? "Updated just now" : ("Updated " + s + "s ago");
  }

  function renderCapacity() {
    const c = state.cluster || {};
    const q = (state.quota || {}).vm || {};
    const stats = [
      {
        k: "VMs",
        v: q.pods_hard ? (q.pods_used + " / " + q.pods_hard) : "—",
        cls: q.pods_hard && q.pods_used >= q.pods_hard ? "warn" : "",
      },
      {
        k: "VM RAM",
        v: q.mem_hard_gib ? (q.mem_used_gib + " / " + q.mem_hard_gib + " GiB") : "—",
        cls: q.mem_hard_gib && q.mem_used_gib >= q.mem_hard_gib ? "warn" : "",
      },
      {
        k: "VM CPU",
        v: q.cpu_hard ? (q.cpu_used + " / " + q.cpu_hard + " vCPU") : "—",
        cls: q.cpu_hard && q.cpu_used >= q.cpu_hard ? "warn" : "",
      },
      {
        k: "Node RAM",
        v: c.mem_used_gib != null ? (c.mem_used_gib + " / " + c.mem_total_gib + " GiB") : "Unavailable",
        cls: c.mem_pct == null || c.mem_pct >= 82 ? "err" : (c.mem_pct >= 72 ? "warn" : ""),
      },
      {
        k: "Fleet disk",
        v: c.fleet_disk_pct != null ? (c.fleet_disk_pct + "% (" + c.fleet_disk_used_gib + " GiB)") : "Unavailable",
        cls: c.fleet_disk_pct == null || c.fleet_disk_pct >= 85 ? "err" : (c.fleet_disk_pct >= 75 ? "warn" : ""),
      },
    ];
    $("capacity-bar").innerHTML = stats
      .map((s) => '<div class="stat ' + s.cls + '"><div class="stat-k">' + esc(s.k) + '</div><div class="stat-v">' + esc(s.v) + "</div></div>")
      .join("");

    const pb = $("pressure-banner");
    if (c.under_pressure && (c.pressure_reasons || []).length) {
      pb.className = "banner show warn";
      pb.textContent = "New starts paused: " + c.pressure_reasons.join(" · ");
    } else {
      pb.className = "banner";
      pb.textContent = "";
    }

    const wp = (state.warm_pools || {}).phone || {};
    $("warm-note").textContent = wp.ready > 0 ? (wp.ready + " warm phone ready") : "";
  }

  function renderLaunch() {
    const avail = state.availability || {};
    const html = KINDS.map((k) => {
      const a = avail[k.id] || { can_start: false, reason: "Unavailable", est: "" };
      const disabled = !a.can_start || busyLaunch !== null;
      const busy = busyLaunch === k.id;
      return (
        '<button type="button" class="launch-btn" data-kind="' + k.id + '"' + (disabled ? " disabled" : "") + ">" +
          '<span class="launch-title">' + esc(k.title) + "</span>" +
          '<span class="launch-sub">' + esc(k.sub) + "</span>" +
          (busy
            ? '<span class="launch-est">Starting...</span>'
            : (a.can_start
                ? '<span class="launch-est ' + (a.instant ? "instant" : "") + '">' + esc(a.est) + "</span>"
                : '<span class="launch-reason">' + esc(a.reason) + "</span>")) +
        "</button>"
      );
    }).join("");
    $("launch-grid").innerHTML = html;
  }

  function pillClass(phase) {
    if (phase === "ready") return "pill ready";
    if (phase === "error") return "pill error";
    return "pill booting";
  }

  function renderDevices() {
    const list = state.devices || [];
    const el = $("devices-list");
    if (!list.length) {
      el.innerHTML = '<div class="empty">No devices running. Pick one above to start.</div>';
      return;
    }

    const existingFrames = {};
    el.querySelectorAll("[data-screen-claim]").forEach((node) => {
      existingFrames[node.getAttribute("data-screen-claim")] = node;
    });

    const frag = document.createDocumentFragment();
    for (const d of list) {
      const card = document.createElement("div");
      card.className = "card";
      card.setAttribute("data-claim", d.name);

      const isOpen = openScreens.has(d.name) && Boolean(d.screen_url);
      const isConfirming = confirmStop.has(d.name);

      let actionsHtml = "";
      if (d.screen_url) {
        actionsHtml += '<button type="button" class="btn-primary" data-act="toggle-screen" data-name="' + esc(d.name) + '">' +
          (isOpen ? "Hide screen" : "Watch screen") + "</button>";
        actionsHtml += '<a class="btn-ghost" href="' + esc(d.screen_url) + '" target="_blank" rel="noopener">Open full screen</a>';
      }
      if (d.can_retry_sim) {
        actionsHtml += '<button type="button" class="btn-ghost" data-act="retry-sim" data-name="' + esc(d.name) + '">Retry simulator</button>';
      }
      actionsHtml += '<button type="button" class="btn-ghost" data-act="extend" data-min="60" data-ns="thinair-vm" data-name="' + esc(d.name) + '">+1h</button>';
      actionsHtml += '<button type="button" class="btn-ghost" data-act="extend" data-min="120" data-ns="thinair-vm" data-name="' + esc(d.name) + '">+2h</button>';
      if (isConfirming) {
        actionsHtml += '<button type="button" class="btn-ghost btn-danger" data-act="confirm-stop" data-ns="thinair-vm" data-name="' + esc(d.name) + '">Confirm stop</button>';
        actionsHtml += '<button type="button" class="btn-ghost" data-act="cancel-stop" data-name="' + esc(d.name) + '">Cancel</button>';
      } else {
        actionsHtml += '<button type="button" class="btn-ghost btn-danger" data-act="ask-stop" data-name="' + esc(d.name) + '">Stop</button>';
      }

      const apkMsg = apkStatus[d.name] || "";
      const apkHtml = d.can_apk
        ? '<div class="apk-drop" data-apk-claim="' + esc(d.name) + '">' +
            '<span>Drop an .apk here to install on this device</span>' +
            '<label class="btn-ghost" style="cursor:pointer;">Choose .apk<input type="file" accept=".apk,application/vnd.android.package-archive" data-apk-input="' + esc(d.name) + '" style="display:none;"></label>' +
            (apkMsg ? '<div class="apk-status mono">' + esc(apkMsg) + "</div>" : "") +
          "</div>"
        : "";

      card.innerHTML =
        '<div class="card-top">' +
          "<div>" +
            '<div class="card-title-row">' +
              '<span class="card-title">' + esc(d.label) + "</span>" +
              '<span class="' + pillClass(d.phase) + '">' + esc(d.stage) + "</span>" +
              '<span class="mono">' + esc(d.name) + "</span>" +
            "</div>" +
            '<div class="card-meta">' +
              "<span>Started by " + esc(d.owner) + "</span>" +
              "<span>" + esc(fmtLeft(d.remaining_sec)) + "</span>" +
              (d.pod ? ('<span class="mono">' + esc(d.pod) + "</span>") : "") +
            "</div>" +
          "</div>" +
        "</div>" +
        (d.detail ? ('<div class="card-detail' + (d.phase === "error" ? " err" : "") + '">' + esc(d.detail) + "</div>") : "") +
        '<div class="actions">' + actionsHtml + "</div>" +
        apkHtml;

      if (isOpen) {
        let wrap = existingFrames[d.name];
        if (!wrap || wrap.getAttribute("data-screen-url") !== d.screen_url) {
          wrap = document.createElement("div");
          wrap.className = "screen-wrap";
          wrap.setAttribute("data-screen-claim", d.name);
          wrap.setAttribute("data-screen-url", d.screen_url);
          wrap.innerHTML =
            '<div class="screen-bar">' +
              "<span>Live screen</span>" +
              '<span>If blank, use <a href="' + esc(d.screen_url) + '" target="_blank" rel="noopener" style="text-decoration:underline;">Open full screen</a></span>' +
            "</div>" +
            '<iframe class="screen-frame ' + (d.aspect === "portrait" ? "portrait" : "landscape") + '" src="' + esc(d.screen_url) + '" title="' + esc(d.label) + ' screen" allow="clipboard-read; clipboard-write"></iframe>';
        }
        card.appendChild(wrap);
      }

      frag.appendChild(card);
    }
    el.innerHTML = "";
    el.appendChild(frag);
  }

  function renderDevServers() {
    const ds = state.dev_servers || {};
    const sandboxes = ds.sandboxes || [];
    const workers = ds.workers || [];
    const el = $("dev-list");
    if (!sandboxes.length && !workers.length) {
      el.innerHTML = '<div class="empty">No dev servers running.</div>';
      return;
    }
    let rows = "";
    for (const s of sandboxes) {
      const links = (s.ports || []).length
        ? s.ports.map((p) => '<a class="link-chip" href="' + esc(p.url) + '" target="_blank" rel="noopener">:' + p.port + "</a>").join("")
        : '<span class="mono">' + (s.phase === "ready" ? "No listening port" : "Starting") + "</span>";
      rows +=
        '<div class="list-row">' +
          "<div>" +
            '<div><strong>' + esc(s.project || s.name) + '</strong> <span class="mono">' + esc(s.name) + "</span></div>" +
            '<div class="card-meta"><span>Started by ' + esc(s.owner) + "</span><span>" + esc(fmtLeft(s.remaining_sec)) + "</span></div>" +
          "</div>" +
          '<div class="links-row">' +
            links +
            '<button type="button" class="btn-ghost" data-act="extend" data-min="120" data-ns="thinair" data-name="' + esc(s.name) + '">+2h</button>' +
            '<button type="button" class="btn-ghost btn-danger" data-act="confirm-stop" data-ns="thinair" data-name="' + esc(s.name) + '">Stop</button>' +
          "</div>" +
        "</div>";
    }
    for (const w of workers) {
      rows +=
        '<div class="list-row">' +
          "<div>" +
            "<div><strong>" + esc(w.worker) + "</strong> <span class=\"mono\">port " + w.port + "</span></div>" +
          "</div>" +
          '<div class="links-row">' +
            '<a class="link-chip" href="' + esc(w.url) + '" target="_blank" rel="noopener">' + esc(w.url.replace("https://", "")) + "</a>" +
          "</div>" +
        "</div>";
    }
    el.innerHTML = '<div class="list-table">' + rows + "</div>";
  }

  function renderWorkers() {
    const ws = state.workspaces || [];
    $("workers-list").innerHTML = ws
      .map(
        (w) =>
          '<div class="worker-card">' +
            '<div class="worker-head">' +
              '<span class="worker-name">' + esc(w.name) + "</span>" +
              '<span class="pill ' + (w.ready ? "ready" : "booting") + '">' + esc(w.detail) + "</span>" +
            "</div>" +
            '<div class="links-row">' +
              '<a class="btn-primary" href="' + esc(w.url) + '" target="_blank" rel="noopener">Open T3</a>' +
              '<a class="btn-ghost" href="' + esc(w.desktop_url) + '" target="_blank" rel="noopener">Desktop</a>' +
            "</div>" +
          "</div>"
      )
      .join("");
  }

  async function startDevice(kind) {
    busyLaunch = kind;
    showNotice("", "");
    renderLaunch();
    try {
      const res = await api("POST", "/api/devices", { kind, ttl: selectedTtl });
      if (res.name) autoOpenClaims.add(res.name);
      showNotice("ok", "Started " + res.label + " (" + res.name + ").");
    } catch (e) {
      showNotice("err", e.message);
    } finally {
      busyLaunch = null;
      await refresh();
    }
  }

  async function uploadApk(claimName, file) {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".apk")) {
      apkStatus[claimName] = "Only .apk files can be installed.";
      renderDevices();
      return;
    }
    apkStatus[claimName] = "Uploading and installing " + file.name + "...";
    renderDevices();
    try {
      const r = await fetch("/api/devices/" + encodeURIComponent(claimName) + "/install-apk", {
        method: "POST",
        headers: {
          "X-Requested-With": "devices-console",
          "Content-Type": "application/octet-stream",
          "X-Filename": file.name,
        },
        body: file,
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        apkStatus[claimName] = "Install failed: " + (data.error || r.status);
      } else {
        apkStatus[claimName] = file.name + ": " + (data.output || "Installed");
      }
    } catch (e) {
      apkStatus[claimName] = "Install failed: " + e.message;
    }
    renderDevices();
  }

  document.addEventListener("click", async (ev) => {
    const ttlBtn = ev.target.closest(".ttl-btn");
    if (ttlBtn) {
      selectedTtl = ttlBtn.getAttribute("data-ttl") || "2h";
      document.querySelectorAll(".ttl-btn").forEach((b) => b.classList.toggle("active", b === ttlBtn));
      return;
    }
    const launchBtn = ev.target.closest(".launch-btn");
    if (launchBtn && !launchBtn.disabled) {
      await startDevice(launchBtn.getAttribute("data-kind"));
      return;
    }
    const actBtn = ev.target.closest("[data-act]");
    if (!actBtn) return;
    const act = actBtn.getAttribute("data-act");
    const name = actBtn.getAttribute("data-name");
    const ns = actBtn.getAttribute("data-ns") || "thinair-vm";
    if (act === "toggle-screen") {
      if (openScreens.has(name)) openScreens.delete(name);
      else openScreens.add(name);
      renderDevices();
      return;
    }
    if (act === "ask-stop") {
      confirmStop.add(name);
      renderDevices();
      return;
    }
    if (act === "cancel-stop") {
      confirmStop.delete(name);
      renderDevices();
      return;
    }
    if (act === "confirm-stop") {
      confirmStop.delete(name);
      openScreens.delete(name);
      actBtn.disabled = true;
      try {
        await api("DELETE", "/api/devices/" + encodeURIComponent(name) + "?ns=" + encodeURIComponent(ns));
        showNotice("ok", "Stopped " + name + ".");
      } catch (e) {
        showNotice("err", e.message);
      }
      await refresh();
      return;
    }
    if (act === "extend") {
      const mins = Number(actBtn.getAttribute("data-min") || "60");
      actBtn.disabled = true;
      try {
        await api("POST", "/api/devices/" + encodeURIComponent(name) + "/extend", {
          add_minutes: mins,
          namespace: ns,
        });
        showNotice("ok", "Extended " + name + " by +" + (mins / 60) + "h.");
      } catch (e) {
        showNotice("err", e.message);
      }
      await refresh();
      return;
    }
    if (act === "retry-sim") {
      actBtn.disabled = true;
      try {
        await api("POST", "/api/devices/" + encodeURIComponent(name) + "/boot-simulator", {});
        showNotice("ok", "Starting simulator on " + name + ".");
      } catch (e) {
        showNotice("err", e.message);
      }
      await refresh();
      return;
    }
  });

  document.addEventListener("change", (ev) => {
    const inp = ev.target.closest("[data-apk-input]");
    if (inp && inp.files && inp.files[0]) {
      uploadApk(inp.getAttribute("data-apk-input"), inp.files[0]);
      inp.value = "";
    }
  });

  document.addEventListener("dragover", (ev) => {
    const dz = ev.target.closest("[data-apk-claim]");
    if (dz) {
      ev.preventDefault();
      dz.classList.add("dragover");
    }
  });
  document.addEventListener("dragleave", (ev) => {
    const dz = ev.target.closest("[data-apk-claim]");
    if (dz) dz.classList.remove("dragover");
  });
  document.addEventListener("drop", (ev) => {
    const dz = ev.target.closest("[data-apk-claim]");
    if (!dz) return;
    ev.preventDefault();
    dz.classList.remove("dragover");
    const f = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
    if (f) uploadApk(dz.getAttribute("data-apk-claim"), f);
  });

  $("refresh-btn").addEventListener("click", refresh);
  setInterval(updateClock, 1000);
  refresh();
})();
</script>
</body>
</html>
"""


class BoundedHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with bounded concurrent requests and per-socket timeouts."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass):
        super().__init__(server_address, RequestHandlerClass)
        self._sem = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)

    def process_request(self, request, client_address) -> None:
        if not self._sem.acquire(blocking=False):
            try:
                request.settimeout(2.0)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain\r\n"
                    b"Content-Length: 12\r\nConnection: close\r\n\r\nServer busy\n"
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        t = threading.Thread(target=self._run_bounded, args=(request, client_address), daemon=True)
        t.start()

    def _run_bounded(self, request, client_address) -> None:
        try:
            request.settimeout(REQUEST_TIMEOUT_SEC)
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self._sem.release()


class DevicesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        pass

    def _user(self) -> str:
        for h in ("X-Authentik-Username", "X-Authentik-Name"):
            v = (self.headers.get(h) or "").strip()
            if v:
                return v
        return ""

    def _require_user(self, as_json: bool = True) -> str | None:
        user = self._user()
        if user:
            return user
        if as_json:
            self._send_json(401, {"error": "Authentication required (missing gateway identity header)."})
        else:
            raw = b"401 Unauthorized: access this console through https://devices.iacob.uk.\n"
            self.send_response(401)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        return None

    def _check_csrf(self) -> bool:
        return (self.headers.get("X-Requested-With") or "").strip() == "devices-console"

    def _send_json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, code: int, body: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self, max_bytes: int = 65536) -> dict:
        cl = int(self.headers.get("Content-Length") or "0")
        if cl < 0 or cl > max_bytes:
            raise ValueError("Invalid request body size")
        if cl == 0:
            return {}
        raw = self.rfile.read(cl)
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("Expected JSON object")
        return obj

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/healthz":
            raw = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/":
            if not self._require_user(as_json=False):
                return
            self._send_html(200, HTML_PAGE)
            return
        if parsed.path == "/api/state":
            user = self._require_user(as_json=True)
            if not user:
                return
            try:
                st = evaluate_state(user)
                self._send_json(200, st)
            except Exception as e:
                log(f"GET /api/state failed: {e}")
                self._send_json(500, {"error": str(e)})
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        user = self._require_user(as_json=True)
        if not user:
            return
        if not self._check_csrf():
            self._send_json(403, {"error": "Missing X-Requested-With header"})
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/devices":
            self._handle_create_device(user)
            return

        m = re.match(r"^/api/devices/([a-z0-9][a-z0-9-]{0,62})/extend$", path)
        if m:
            self._handle_extend(m.group(1), user)
            return

        m = re.match(r"^/api/devices/([a-z0-9][a-z0-9-]{0,62})/boot-simulator$", path)
        if m:
            self._handle_retry_sim(m.group(1))
            return

        m = re.match(r"^/api/devices/([a-z0-9][a-z0-9-]{0,62})/install-apk$", path)
        if m:
            self._handle_install_apk(m.group(1), user)
            return

        self._send_json(404, {"error": "Not found"})

    def do_DELETE(self) -> None:
        user = self._require_user(as_json=True)
        if not user:
            return
        if not self._check_csrf():
            self._send_json(403, {"error": "Missing X-Requested-With header"})
            return
        parsed = urllib.parse.urlparse(self.path)
        m = re.match(r"^/api/devices/([a-z0-9][a-z0-9-]{0,62})$", parsed.path)
        if not m:
            self._send_json(404, {"error": "Not found"})
            return
        name = m.group(1)
        qs = urllib.parse.parse_qs(parsed.query)
        ns = (qs.get("ns") or [VM_NAMESPACE])[0]
        if ns not in (VM_NAMESPACE, DEV_NAMESPACE):
            self._send_json(400, {"error": "Invalid namespace"})
            return
        try:
            k8s.delete(
                f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{ns}/sandboxclaims/{name}"
            )
            _clear_sim_job(name)
            log(f"deleted sandboxclaim {ns}/{name} by {user}")
            self._send_json(200, {"ok": True, "name": name})
        except K8sError as e:
            if e.status == 404:
                _clear_sim_job(name)
                self._send_json(200, {"ok": True, "name": name})
                return
            self._send_json(e.status if 400 <= e.status < 600 else 500, {"error": e.message})

    def _handle_create_device(self, user: str) -> None:
        try:
            body = self._read_json()
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        kind = str(body.get("kind") or "").strip().lower()
        ttl = str(body.get("ttl") or "2h").strip().lower()
        if kind not in DEVICE_KINDS:
            self._send_json(400, {"error": "Unsupported device kind"})
            return
        if ttl not in TTL_SECONDS:
            self._send_json(400, {"error": "TTL must be 1h, 2h, or 4h"})
            return
        cfg = DEVICE_KINDS[kind]

        with _create_lock:
            st = evaluate_state(user)
            if st["cluster"]["under_pressure"]:
                self._send_json(
                    503,
                    {"error": "Refused: " + "; ".join(st["cluster"]["pressure_reasons"]) + "."},
                )
                return
            av = (st.get("availability") or {}).get(kind) or {}
            if not av.get("can_start"):
                self._send_json(409, {"error": av.get("reason") or "Not enough capacity right now."})
                return

            pool = cfg["pool"]
            stamp = now_utc().strftime("%H%M%S")
            claim_name = f"{pool}-{stamp}-{secrets.token_hex(2)}"
            if not CLAIM_NAME_RE.match(claim_name):
                self._send_json(400, {"error": "Invalid generated claim name"})
                return

            shutdown = fmt_rfc3339(now_utc() + dt.timedelta(seconds=TTL_SECONDS[ttl]))
            annotations = {
                "thinair.iacob.uk/device": kind,
                "thinair.iacob.uk/source": "devices-web",
            }
            if cfg["simulator"]:
                annotations["thinair.iacob.uk/simulator"] = cfg["simulator"]

            claim = {
                "apiVersion": "extensions.agents.x-k8s.io/v1beta1",
                "kind": "SandboxClaim",
                "metadata": {
                    "name": claim_name,
                    "labels": {
                        "thinair.iacob.uk/owner": sanitize_label(user, "web"),
                    },
                    "annotations": annotations,
                },
                "spec": {
                    "warmPoolRef": {"name": pool},
                    "lifecycle": {
                        "shutdownPolicy": "Delete",
                        "shutdownTime": shutdown,
                    },
                },
            }
            try:
                k8s.post(
                    f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{VM_NAMESPACE}/sandboxclaims",
                    claim,
                )
                log(f"created sandboxclaim {VM_NAMESPACE}/{claim_name} ({kind}, ttl={ttl}) by {user}")
                if cfg["simulator"]:
                    start_simulator_job(claim_name, cfg["simulator"])
                self._send_json(
                    201,
                    {"ok": True, "name": claim_name, "label": cfg["simulator"] or cfg["label"]},
                )
            except K8sError as e:
                self._send_json(e.status if 400 <= e.status < 600 else 500, {"error": e.message})

    def _handle_extend(self, name: str, user: str) -> None:
        try:
            body = self._read_json()
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        ns = str(body.get("namespace") or VM_NAMESPACE)
        if ns not in (VM_NAMESPACE, DEV_NAMESPACE):
            self._send_json(400, {"error": "Invalid namespace"})
            return
        try:
            add_min = int(body.get("add_minutes", 60))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Invalid add_minutes"})
            return
        if add_min < 15 or add_min > 240:
            self._send_json(400, {"error": "Extension must be between 15 and 240 minutes"})
            return
        try:
            path = f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{ns}/sandboxclaims/{name}"
            cl = k8s.get(path)
            now = now_utc()
            cur_s = ((cl.get("spec") or {}).get("lifecycle") or {}).get("shutdownTime")
            base = max(now, parse_rfc3339(cur_s) or now)
            new_t = base + dt.timedelta(minutes=add_min)
            if new_t > now + dt.timedelta(hours=MAX_EXTEND_HOURS):
                self._send_json(
                    400,
                    {"error": f"Cannot extend past {MAX_EXTEND_HOURS}h from now (current expiry is already near or past the limit)."},
                )
                return
            new_s = fmt_rfc3339(new_t)
            k8s.patch(path, {"spec": {"lifecycle": {"shutdownTime": new_s}}})
            log(f"extended {ns}/{name} to {new_s} by {user}")
            self._send_json(200, {"ok": True, "name": name, "shutdown_time": new_s})
        except K8sError as e:
            self._send_json(e.status if 400 <= e.status < 600 else 500, {"error": e.message})

    def _handle_retry_sim(self, name: str) -> None:
        try:
            cl = k8s.get(
                f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{VM_NAMESPACE}/sandboxclaims/{name}"
            )
        except K8sError as e:
            self._send_json(e.status if 400 <= e.status < 600 else 500, {"error": e.message})
            return
        _kind, pool, sim = _detect_device_kind(cl)
        if pool != "mac" or sim not in ALLOWED_SIMULATORS:
            self._send_json(400, {"error": "This device does not have an allow-listed iOS simulator configured."})
            return
        start_simulator_job(name, sim)
        self._send_json(200, {"ok": True, "simulator": sim})

    def _handle_install_apk(self, name: str, user: str) -> None:
        try:
            cl_len = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length header."})
            return
        if cl_len <= 0 or cl_len > MAX_APK_BYTES:
            self._send_json(400, {"error": f"APK must be between 1 byte and {MAX_APK_BYTES // (1024*1024)} MiB."})
            return
        if not _apk_upload_lock.acquire(blocking=False):
            self._send_json(503, {"error": "Another APK install is already in progress. Wait a moment and try again."})
            return

        tmp_path = ""
        try:
            try:
                claim = k8s.get(
                    f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{VM_NAMESPACE}/sandboxclaims/{name}"
                )
            except K8sError as e:
                self._send_json(e.status if 400 <= e.status < 600 else 500, {"error": e.message})
                return
            _kind, pool, _sim = _detect_device_kind(claim)
            if pool not in ("phone", "tablet"):
                self._send_json(400, {"error": "APK install is only supported on Android phones and tablets."})
                return
            pod_name = ((claim.get("status") or {}).get("sandbox") or {}).get("name") or ""
            if not pod_name:
                self._send_json(409, {"error": "Device is not bound to a running pod yet."})
                return

            fd, tmp_path = tempfile.mkstemp(prefix="apk-", suffix=".apk", dir="/tmp")
            remaining = cl_len
            first_bytes = b""
            with os.fdopen(fd, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    if not first_bytes:
                        first_bytes = chunk[:4]
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining != 0:
                self._send_json(400, {"error": "Upload interrupted before completion."})
                return
            if not first_bytes.startswith(b"PK\x03\x04"):
                self._send_json(400, {"error": "Uploaded file is not a valid .apk (ZIP header missing)."})
                return
            ok, output = install_apk_on_pod(pod_name, tmp_path)
            log(f"apk install on {name} ({pod_name}) ok={ok} by {user}")
            if ok:
                self._send_json(200, {"ok": True, "output": output})
            else:
                self._send_json(422, {"error": output})
        except Exception as e:
            log(f"apk install failed on {name}: {e}")
            self._send_json(500, {"error": str(e)})
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            _apk_upload_lock.release()


def main() -> None:
    srv = BoundedHTTPServer(("0.0.0.0", PORT), DevicesHandler)
    log(f"devices console listening on :{PORT} (node={NODE_NAME})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
