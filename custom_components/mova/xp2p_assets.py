"""Pinned Tencent XP2P host runtime for the TrueGuard camera.

The AArch64/Bionic worker and the Apache-2.0 AOSP runtime and VNDK libraries
are vendored under ``xp2p/`` next to this file, matching the pinned sources of
EvotecIT/homeassistant-dreamelawnmower's runtime bootstrap. The Tencent XP2P
SDK is downloaded from Maven Central on first use under its binary license,
with a fixed SHA-256, as is qemu-user-static on x86_64 hosts.
"""

import asyncio
import base64
import gzip
import hashlib
import io
import platform
import tarfile
import zipfile
from pathlib import Path

from .xp2p_worker_blob import WORKER_GZIP_BASE64, WORKER_SHA256

ROOT = Path(__file__).parent / "xp2p"

WORKER = "bin/dreame-xp2p-host-runner"

# Vendored files, verified before every stream so a bad copy fails loudly.
PINS = {
    WORKER: WORKER_SHA256,
    "bin/linker64": (
        "dc36b5feed26752e8f0758cff8d6dcdd63b1434c03d6692b58ba5c09399b1d16"
    ),
    "lib/bionic/libc.so": (
        "9f1f93bbd186af5c40a93f6ca4425bfdce82b7f3b9c730e59bb5c7fa598593cf"
    ),
    "lib/bionic/libm.so": (
        "74ec94e6aecf17ab8d56d2da151dd0756e21e8f53e567815cbf43c5266224c5b"
    ),
    "lib/bionic/libdl.so": (
        "7e215e0e68372d779492438d1a8e0e53e63154812d506af830e6c3dbcaeb0607"
    ),
    "lib/ld-android.so": (
        "00dc38b8ce57d92b74c404fb40c37c50527fc558dd497bb484a950e926d63bff"
    ),
    "lib/libstdc++.so": (
        "ae87fa079200affdb3c534c794bcb213397e75120c5e126202b4644acad09629"
    ),
    "lib/liblog.so": (
        "e0099f476029f7443ba1829daa7100becd03ae08a3e3cd957034add9003c6eae"
    ),
    "lib/libz.so": ("68056ee2e644754f7693eb903b6fa51819b6655ff8a82a0c58e56aff3ff48e31"),
}

TENCENT_LIB = "lib/libiot_video_demo.so"
TENCENT_AAR_URL = (
    "https://repo.maven.apache.org/maven2/com/tencent/iot/thirdparty/android/"
    "xp2p-sdk/2.4.50/xp2p-sdk-2.4.50.aar"
)
TENCENT_AAR_SHA256 = "7cbbacdb08861a16d5d9f1db71f2b04d7b9d01e8c71b20e51612100c2098dc37"
TENCENT_LIB_SHA256 = "30fafc9f7b15a29a64622200817248c636133e06affc40479084ca3d8d188649"

QEMU = "bin/qemu-aarch64-static"
QEMU_URL = (
    "https://github.com/multiarch/qemu-user-static/releases/download/"
    "v7.2.0-1/x86_64_qemu-aarch64-static.tar.gz"
)
QEMU_ARCHIVE_SHA256 = "b5dd968d522fd5d615d27c77fb1ca0847455d0b8badd7492647e7ab674339247"
QEMU_BINARY_SHA256 = "dce64b2dc6b005485c7aa735a7ea39cb0006bf7e5badc28b324b2cd0c73d883f"


class VideoAssetsError(RuntimeError):
    """The XP2P host runtime is missing or failed verification."""


def machine() -> str:
    """Return the normalized host machine, or its raw name when unsupported."""
    normalized = platform.machine().lower()
    if normalized in ("arm64", "aarch64"):
        return "aarch64"
    if normalized in ("x86_64", "amd64"):
        return "x86_64"
    return normalized


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_hash(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 16), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _broken(relative: str) -> bool:
    expected = PINS.get(relative)
    if expected is None:
        return False
    return _file_hash(ROOT / relative) != expected


def _write(relative: str, data: bytes) -> None:
    path = ROOT / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o755 if path.parent.name == "bin" else 0o644)


def _install_worker() -> None:
    decoded = gzip.decompress(base64.b64decode("".join(WORKER_GZIP_BASE64)))
    if _digest(decoded) != WORKER_SHA256:
        raise VideoAssetsError("The embedded XP2P worker failed verification.")
    _write(WORKER, decoded)


async def _fetch(session, url: str) -> bytes:
    async with session.get(url) as response:
        response.raise_for_status()
        return await response.read()


def _install_tencent(archive: bytes) -> None:
    if _digest(archive) != TENCENT_AAR_SHA256:
        raise VideoAssetsError("The Tencent XP2P SDK failed verification.")
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        library = bundle.read("jni/arm64-v8a/libiot_video_demo.so")
    if _digest(library) != TENCENT_LIB_SHA256:
        raise VideoAssetsError("The Tencent XP2P library failed verification.")
    _write(TENCENT_LIB, library)


def _install_qemu(archive: bytes) -> None:
    if _digest(archive) != QEMU_ARCHIVE_SHA256:
        raise VideoAssetsError("qemu-user-static failed verification.")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
        qemu = bundle.extractfile("qemu-aarch64-static")
        if qemu is None:
            raise VideoAssetsError("qemu-user-static archive lacked the binary.")
        data = qemu.read()
    if _digest(data) != QEMU_BINARY_SHA256:
        raise VideoAssetsError("The qemu binary failed verification.")
    _write(QEMU, data)


def _runtime_state() -> tuple[list[str], bool, bool]:
    """Check every file off the event loop: (broken, tencent_ok, qemu_ok)."""
    if _broken(WORKER):
        _install_worker()
    # Installs that copy files (Samba, file editors) can drop execute bits.
    for relative in (WORKER, "bin/linker64", QEMU):
        path = ROOT / relative
        if path.is_file():
            path.chmod(0o755)
    broken = [name for name in PINS if _broken(name)]
    tencent_ok = _file_hash(ROOT / TENCENT_LIB) == TENCENT_LIB_SHA256
    qemu_ok = _file_hash(ROOT / QEMU) == QEMU_BINARY_SHA256
    return broken, tencent_ok, qemu_ok


async def ensure(session) -> None:
    """Verify the runtime, installing the licensed parts once when needed."""
    host = machine()
    if host not in ("aarch64", "x86_64"):
        raise VideoAssetsError(f"Unsupported host for camera video: {host}")
    loop = asyncio.get_running_loop()
    broken, tencent_ok, qemu_ok = await loop.run_in_executor(None, _runtime_state)
    if broken:
        raise VideoAssetsError(
            "Vendored XP2P runtime files failed verification: "
            + ", ".join(sorted(broken))
        )
    if not tencent_ok:
        archive = await _fetch(session, TENCENT_AAR_URL)
        await loop.run_in_executor(None, _install_tencent, archive)
    if host == "x86_64" and not qemu_ok:
        archive = await _fetch(session, QEMU_URL)
        await loop.run_in_executor(None, _install_qemu, archive)
    broken, tencent_ok, qemu_ok = await loop.run_in_executor(None, _runtime_state)
    if broken or not tencent_ok or (host == "x86_64" and not qemu_ok):
        raise VideoAssetsError("The XP2P runtime failed verification after install.")


def command() -> tuple[tuple[str, ...], dict[str, str]]:
    """Return the worker command and environment for this host."""
    host = machine()
    if host not in ("aarch64", "x86_64"):
        raise VideoAssetsError(f"Unsupported host for camera video: {host}")
    search = ":".join(str(ROOT / part) for part in ("lib", "lib/bionic"))
    linker = str(ROOT / "bin/linker64")
    worker = str(ROOT / WORKER)
    if host == "x86_64":
        qemu = str(ROOT / QEMU)
        return (
            (qemu, "-cpu", "max", "-E", f"LD_LIBRARY_PATH={search}", linker, worker),
            {},
        )
    return (linker, worker), {"LD_LIBRARY_PATH": search}
