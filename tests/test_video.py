"""Unit tests for the XP2P request framing and response decoding."""

import io
import os
import struct

import pytest

from custom_components.mova import xp2p_assets
from custom_components.mova.video import (
    VideoError,
    build_request,
    decode_url,
    read_response,
)

CREDENTIALS = {
    "channel_id": "ch1",
    "product_id": "p1",
    "device_name": "dn1",
    "p2p_info": "p2p-text",
    "secret_id": "sid",
    "secret_key": "skey",
}


def unpack_fields(data):
    assert data[:4] == b"DXP1"
    count = struct.unpack("!I", data[4:8])[0]
    pos = 8
    fields = []
    for _ in range(count):
        length = struct.unpack("!I", data[pos : pos + 4])[0]
        pos += 4
        fields.append(data[pos : pos + length].decode())
        pos += length
    return fields, pos


def test_request_framing():
    data = build_request("/l/lib.so", "/tmp/stun", CREDENTIALS)
    fields, pos = unpack_fields(data)
    assert len(fields) == 20
    assert fields[0] == "/l/lib.so"
    assert fields[1] == "/tmp/stun"
    # The service id is the Tencent SDK shape: product id over device name.
    assert fields[2] == "p1/dn1"
    assert fields[3] == "ch1"
    assert fields[4] == "p1"
    assert fields[5] == "dn1"
    assert fields[6] == "p2p-text"
    assert fields[7] == "sid"
    assert fields[8] == "skey"
    assert fields[9].startswith("ipc.flv?")
    assert fields[11] == "action=live"
    assert fields[12:14] == ["", ""]
    assert fields[14:18] == ["20002", "2", "0", "cloud"]
    assert fields[18:] == ["", ""]
    assert struct.unpack("!QIIII", data[pos : pos + 24]) == (
        7_500_000,
        60,
        500,
        60,
        500,
    )
    assert len(data) == pos + 24


def test_request_framing_defaults_missing_credentials():
    sparse = {**CREDENTIALS, "secret_id": None, "secret_key": "", "p2p_info": None}
    fields, _ = unpack_fields(build_request("/l/lib.so", "/tmp/stun", sparse))
    assert fields[6:9] == ["", "", ""]


def test_response_roundtrip_with_mode_line():
    payload = b"0\nhttp://127.0.0.1:1234/ipc.flv"
    stream = io.BytesIO(b"DXR1" + struct.pack("!II", 0, len(payload)) + payload)
    status, body = read_response(stream)
    assert status == 0
    assert decode_url(body) == "http://127.0.0.1:1234/ipc.flv"


def test_response_legacy_url_without_mode():
    payload = b"http://127.0.0.1:99/x.flv"
    stream = io.BytesIO(b"DXR1" + struct.pack("!II", 0, len(payload)) + payload)
    status, body = read_response(stream)
    assert status == 0
    assert decode_url(body) == "http://127.0.0.1:99/x.flv"


def test_response_rejects_bad_magic_and_remote_urls():
    stream = io.BytesIO(b"XXXX" + struct.pack("!II", 0, 1) + b"x")
    with pytest.raises(VideoError):
        read_response(stream)
    with pytest.raises(VideoError):
        decode_url(b"http://192.168.1.5:80/ipc.flv")
    with pytest.raises(VideoError):
        decode_url(b"62\nnot-a-url")


def test_read_exact_times_out_on_silence():
    read_fd, write_fd = os.pipe()
    try:
        with (
            os.fdopen(read_fd, "rb", closefd=False) as stream,
            pytest.raises(VideoError),
        ):
            read_response(stream, timeout=0.1)
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_response_when_the_reply_is_already_buffered():
    # A buffered reader over a pipe holding the whole reply: select() alone
    # cannot see bytes already swallowed into Python's buffer.
    payload = b"0\nhttp://127.0.0.1:9/ipc.flv"
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"DXR1" + struct.pack("!II", 0, len(payload)) + payload)
    try:
        with os.fdopen(read_fd, "rb", closefd=False) as stream:
            status, body = read_response(stream, timeout=1.0)
        assert status == 0
        assert body == payload
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_stop_during_start_tears_down_the_worker():
    from unittest.mock import MagicMock, patch

    from custom_components.mova.video import Stream

    stream = Stream(
        ("/bin/true",),
        {},
        {"channel_id": "c", "product_id": "p", "device_name": "d", "p2p_info": "x"},
        "/l/lib.so",
    )
    process = MagicMock()

    def racing_popen(*args, **kwargs):
        stream.stop()  # stop() runs while start() is between Popen and its check
        return process

    with (
        patch(
            "custom_components.mova.video.subprocess.Popen", side_effect=racing_popen
        ),
        pytest.raises(VideoError),
    ):
        stream.start()
    process.stdin.write.assert_called()
    process.wait.assert_called()


def test_still_rejects_an_empty_frame():
    from unittest.mock import patch

    from custom_components.mova.video import Stream, VideoError

    stream = Stream(
        ("/bin/true",),
        {},
        {"channel_id": "c", "product_id": "p", "device_name": "d", "p2p_info": "x"},
        "/l/lib.so",
    )
    stream.url = "http://127.0.0.1:9/ipc.flv"
    with (
        patch("custom_components.mova.video.subprocess.check_output", return_value=b""),
        pytest.raises(VideoError),
    ):
        stream.still()


def test_vendored_runtime_files_verify():
    names = [name for name in xp2p_assets.PINS if xp2p_assets._broken(name)]
    # The worker is regenerated from its embedded blob on first use.
    assert names in ([], [xp2p_assets.WORKER])


def test_worker_installs_from_blob(tmp_path, monkeypatch):
    import os
    import shutil
    from pathlib import Path

    shutil.rmtree(tmp_path)
    shutil.copytree(
        Path(__file__).parent.parent / "custom_components" / "mova" / "xp2p", tmp_path
    )
    monkeypatch.setattr(xp2p_assets, "ROOT", tmp_path)
    (tmp_path / xp2p_assets.WORKER).unlink(missing_ok=True)
    assert xp2p_assets._broken(xp2p_assets.WORKER)
    # A copy that drops execute bits still runs: the state check restores them.
    (tmp_path / "bin" / "linker64").chmod(0o644)
    broken, _, _ = xp2p_assets._runtime_state()
    assert broken == []
    assert os.access(tmp_path / "bin" / "linker64", os.X_OK)
    assert not xp2p_assets._broken(xp2p_assets.WORKER)
    command, env = xp2p_assets.command()
    assert command[-2].endswith("linker64") and command[-1].endswith(
        "dreame-xp2p-host-runner"
    )
    assert not env or set(env) == {"LD_LIBRARY_PATH"}
