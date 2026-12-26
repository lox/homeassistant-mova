"""TrueGuard camera stills through the Tencent XP2P host worker."""

import os
import select
import struct
import subprocess
import tempfile
import time

REQUEST_MAGIC = b"DXP1"
RESPONSE_MAGIC = b"DXR1"
FIELDS = 20
FLV_PATH = "ipc.flv?action=live&channel=0&quality=high&_crypto=on"
STATUS_COMMAND = (
    "action=inner_define&channel=0&cmd=get_device_st&type=live&quality=standard"
)
LIVE_COMMAND = "action=live"
# Defaults the app falls back to without a Tencent device config.
DEFAULT_STUN = "43.158.113.38:20002"
# The worker retries its connection under its own budget; emulation on
# x86_64 makes startup much slower than the Green's native aarch64.
START_TIMEOUT = 300.0


class VideoError(RuntimeError):
    """The camera stream could not be started or read."""


def build_request(library, stun_file, credentials):
    """Frame the worker's binary stdin request from the video credentials."""
    service_id = f"{credentials['product_id']}/{credentials['device_name']}"
    fields = (
        str(library),
        str(stun_file),
        service_id,
        credentials["channel_id"] or service_id,
        credentials["product_id"],
        credentials["device_name"],
        credentials.get("p2p_info") or "",
        credentials.get("secret_id") or "",
        credentials.get("secret_key") or "",
        FLV_PATH,
        STATUS_COMMAND,
        LIVE_COMMAND,
        "",
        "",
        "20002",
        "2",
        "0",
        "cloud",
        "",
        "",
    )
    payload = bytearray(REQUEST_MAGIC)
    payload.extend(struct.pack("!I", len(fields)))
    for value in fields:
        raw = value.encode()
        payload.extend(struct.pack("!I", len(raw)))
        payload.extend(raw)
    payload.extend(struct.pack("!QIIII", 7_500_000, 60, 500, 60, 500))
    return bytes(payload)


def _read_exact(stream, count, deadline):
    # Read the raw file object when there is one: a BufferedReader would
    # swallow the payload behind the header, where select() cannot see it.
    target = getattr(stream, "raw", stream)
    data = b""
    while len(data) < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise VideoError("The XP2P worker did not answer in time.")
        try:
            fileno = target.fileno()
        except (AttributeError, OSError, ValueError):
            pass  # In-memory streams need no waiting; the worker's pipe does.
        else:
            ready, _, _ = select.select([fileno], [], [], remaining)
            if not ready:
                raise VideoError("The XP2P worker did not answer in time.")
        chunk = target.read(count - len(data))
        if not chunk:
            raise VideoError("The XP2P worker closed its output.")
        data += chunk
    return data


def read_response(stream, timeout=START_TIMEOUT):
    """Read one DXR1 response: magic, status, length, payload."""
    deadline = time.monotonic() + timeout
    header = _read_exact(stream, 12, deadline)
    magic, status, length = struct.unpack("!4sII", header)
    if magic != RESPONSE_MAGIC or length > 65536:
        raise VideoError("Unexpected XP2P worker response.")
    return status, _read_exact(stream, length, deadline)


def decode_url(payload):
    """Decode the FLV URL, accepting the route-mode prefix."""
    text = payload.decode("utf-8", "replace").strip()
    first, separator, rest = text.partition("\n")
    if separator and first in {"0", "62", "63"}:
        text = rest.strip()
    if not text.startswith("http://127.0.0.1:"):
        raise VideoError("The XP2P worker exposed no local stream.")
    return text


class Stream:
    """One live XP2P session: the worker process and its local FLV url."""

    def __init__(self, command, env, credentials, library):
        self._command = tuple(command)
        self._env = env
        self._credentials = credentials
        self._library = library
        self._process = None
        self._stopped = False
        self._stun_path = None
        self.url = None

    def start(self):
        self._stopped = False
        with tempfile.NamedTemporaryFile(
            "w", prefix="mova-stun-", suffix=".conf", delete=False
        ) as stun:
            stun.write(f"{DEFAULT_STUN}\n")
        self._stun_path = stun.name
        try:
            request = build_request(self._library, self._stun_path, self._credentials)
            self._process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=self._env,
            )
            if self._stopped:
                # stop() ran while the process was starting.
                raise VideoError("The stream was stopped during startup.")
            self._process.stdin.write(request)
            self._process.stdin.flush()
            status, payload = read_response(self._process.stdout)
            if status != 0:
                raise VideoError(f"The XP2P worker failed with status {status}.")
            self.url = decode_url(payload)
        except BaseException:
            self.stop()
            raise

    def still(self, timeout=25):
        """Grab one JPEG frame from the local FLV stream."""
        if not self.url:
            raise VideoError("The XP2P stream is not running.")
        try:
            frame = subprocess.check_output(
                (
                    "ffmpeg",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-i",
                    self.url,
                    "-an",
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "-q:v",
                    "2",
                    "-",
                ),
                stderr=subprocess.DEVNULL,
                timeout=timeout,
            )
        except (
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            OSError,
        ) as exc:
            raise VideoError(f"The frame extraction failed: {exc}") from exc
        if not frame:
            raise VideoError("The frame extraction produced no image.")
        return frame

    def stop(self):
        """Shut the worker down and remove its transient STUN file."""
        self._stopped = True
        process, self._process = self._process, None
        if process is not None:
            try:
                if process.stdin is not None:
                    process.stdin.write(b"\0")
                    process.stdin.flush()
            except OSError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self._stun_path:
            os.unlink(self._stun_path)
            self._stun_path = None
        self.url = None
