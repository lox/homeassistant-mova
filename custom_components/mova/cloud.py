"""Read one Australian LiDAX via the Singapore MOVAhome service."""

import asyncio
import hashlib
import json
import re
import ssl
import time
from pathlib import Path

from aiohttp import (
    ClientConnectorDNSError,
    ClientError,
    ClientSession,
    ClientSSLError,
    ClientTimeout,
)

BASE = "https://sg.iot.mova-tech.com:13267"
MODEL = "mova.mower.g2584a"

# Mower service 5 actions, as the app sends them: start, stop, dock, pause.
ACTIONS = {"start": (5, 1), "stop": (5, 2), "dock": (5, 3), "pause": (5, 4)}

# App task operations multiplexed on action 2.50, like the app's own controls.
RESUME_TASK = 5
ZONE_TASK = 102
SWITCH_MAP = 200

# Control.switchVideo, the app's camera on/off.
CAMERA_TASK = 400

LEAF_SHA256 = "4c0c54787c23cde27885dbf5fed6c30fc73d5b9a4f988587c483d017280b7a71"
VENDOR_ROOT = Path(__file__).parent / "certs" / "vendor-root.pem"


def ssl_context(local_cloud=False):
    """Vendor-chain verification, with the add-on's CN=client exception scoped to local mode."""
    if local_cloud:
        # No public CAs: the local endpoints use MOVA's private root, and
        # hostname matching cannot work with the shared CN=client leaf.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.verify_mode = ssl.CERT_REQUIRED
        context.check_hostname = False
    else:
        context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    context.load_verify_locations(cadata=VENDOR_ROOT.read_text())
    return context


def leaf_matches(transport, expected):
    """True when a TLS transport's leaf has the exact expected DER SHA-256."""
    if transport is None:
        return False
    der = transport.get_extra_info("ssl_object").getpeercert(binary_form=True)
    return hashlib.sha256(der).hexdigest() == expected


class CloudError(Exception):
    """MOVA is unreachable or returned an unusable response."""


class Rejected(CloudError):
    """MOVA rejected the account or session."""


class InventoryError(CloudError):
    """Cannot select exactly one supported mower."""


def load_headers():
    return json.loads(Path(__file__).with_name("client_headers.json").read_text())


def _find_text(value, keys):
    """Depth-first search for the first non-empty text under any listed key."""
    if isinstance(value, dict):
        for key in keys:
            found = value.get(key)
            if isinstance(found, str) and found.strip():
                return found
        for child in value.values():
            found = _find_text(child, keys)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_text(child, keys)
            if found:
                return found
    return None


class Cloud:
    def __init__(
        self,
        session: ClientSession,
        headers: dict,
        email: str,
        password: str,
        local_cloud=False,
    ):
        self.session = session
        self.headers = headers
        self.email = email
        self.password = password
        self.local_cloud = local_cloud is True
        self.expires = 0
        self.shard = None
        self.firmware = None
        self.uid = None
        self._request_id = int(time.time() * 1000) % 10000
        # Commands and the poller share this client; rediscovery runs once.
        self._route_lock = asyncio.Lock()
        self._token = ""
        self._host = None

    async def close(self):
        """Close this client's dedicated local session; the shared HA session is left alone."""
        if self.local_cloud:
            await self.session.close()

    @property
    def token(self) -> str:
        """The current access token, also the live channel's password."""
        return self._token

    @property
    def shard_host(self) -> str | None:
        """The per-device host carrying both the API and the MQTT broker."""
        return self._host

    async def refresh(self):
        """Sign in again for a fresh token when the live channel is refused."""
        self.expires = 0
        await self._login()

    async def _post(self, path, headers=None, **kwargs):
        try:
            async with self.session.post(
                BASE + path,
                headers=headers or self.headers,
                allow_redirects=False,
                timeout=ClientTimeout(total=20),
                **kwargs,
            ) as response:
                if response.status in (401, 403):
                    raise Rejected
                if response.status != 200:
                    raise CloudError(f"HTTP {response.status}")
                body = await response.json(content_type=None)
        except TimeoutError:
            raise CloudError("request timed out") from None
        except ClientConnectorDNSError:
            raise CloudError("DNS lookup failed") from None
        except ClientSSLError:
            raise CloudError("TLS connection failed") from None
        except ClientError:
            raise CloudError("connection failed") from None
        except ValueError:
            raise CloudError("invalid JSON") from None
        if not isinstance(body, dict):
            raise CloudError("unexpected response format")
        return body

    async def _login(self):
        # The login itself carries a bare bearer; the shared headers only
        # move to the new token once it exists, so a concurrent request
        # never borrows half a refresh.
        headers = dict(self.headers, **{"dreame-auth": "bearer"})
        # MOVAhome's password grant uses a fixed suffix, as in homebridge-mova.
        digest = hashlib.md5((self.password + "RAylYC%fmSKp7%Tq").encode()).hexdigest()
        login = await self._post(
            "/dreame-auth/oauth/token",
            headers=headers,
            data={
                "grant_type": "password",
                "scope": "all",
                "platform": "IOS",
                "type": "account",
                "username": self.email,
                "password": digest,
                "country": "AU",
                "lang": "en",
            },
        )
        token = login.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise Rejected
        ttl = login.get("expires_in", 3600)
        if isinstance(ttl, str) and re.fullmatch(r"[0-9]{1,10}", ttl):
            ttl = int(ttl)
        if type(ttl) not in (int, float) or ttl <= 0:
            raise CloudError("invalid session lifetime")
        self.headers["dreame-auth"] = f"bearer {token}"
        self._token = token
        # The live channel signs in as the account, not as the device owner.
        account_uid = login.get("uid")
        if isinstance(account_uid, str) and account_uid.strip():
            self.account_uid = account_uid
        self.expires = time.monotonic() + ttl * 0.9

    async def discover(self):
        if time.monotonic() >= self.expires:
            await self._login()
        reply = await self._post(
            "/dreame-user-iot/iotuserbind/device/listV2",
            json={
                "sharedStatus": 1,
                "current": 1,
                "size": 100,
                "lang": "en",
                "timestamp": int(time.time() * 1000),
            },
        )
        try:
            data = reply["data"]
            page = data.get("page") or data["data"]["page"]
            records = page["records"]
            if not isinstance(records, list):
                raise CloudError("invalid device list")
            total = page.get("total", len(records))
            if isinstance(total, str) and re.fullmatch(r"[0-9]{1,10}", total):
                total = int(total)
            if type(total) is not int or total < len(records):
                raise CloudError("invalid device count")
            matches = [d for d in records if d.get("model") == MODEL]
            if len(matches) != 1 or total > len(records):
                raise InventoryError
            device = matches[0]
            if not device.get("did"):
                raise InventoryError
            shard = (device.get("bindDomain") or "").split(".")[0]
        except (KeyError, AttributeError, TypeError):
            raise CloudError("unexpected device list format") from None
        self.shard = shard if re.fullmatch(r"[0-9]+", shard) else "20000"
        self._host = (device.get("bindDomain") or "").strip() or None
        version = device.get("ver") or device.get("fw_ver")
        self.firmware = (
            version
            if isinstance(version, str)
            and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){2}(?:_[0-9]{1,6})?", version)
            else None
        )
        uid = device.get("masterUid")
        # The TX video identity call wants the owning account's user id.
        self.uid = str(uid) if isinstance(uid, str) and uid.strip() else None
        return str(device["did"])

    async def _rpc(self, did, method, params):
        self._request_id = (self._request_id + 1) % 10000
        request_id = self._request_id
        reply = await self._post(
            f"/dreame-iot-com-{self.shard}/device/sendCommand",
            json={
                "did": did,
                "id": request_id,
                "data": {
                    "did": did,
                    "id": request_id,
                    "method": method,
                    "params": params,
                },
            },
        )
        data = reply.get("data")
        if reply.get("code") != 0 or not isinstance(data, dict):
            raise CloudError
        return data.get("result")

    async def _route(self, did):
        """Reuse the command shard, or rediscover when the session may have expired.

        The shard keeps its value until a new one is confirmed, so a request
        racing rediscovery never posts through a half-cleared route.
        """
        if self.shard is not None and time.monotonic() < self.expires:
            return
        async with self._route_lock:
            stale = self.shard is None or time.monotonic() >= self.expires
            if stale and await self.discover() != did:
                self.shard = None
                raise InventoryError

    async def properties(self, did, keys):
        await self._route(did)
        params = [{"did": did, "siid": s, "piid": p} for s, p in keys]
        rows = await self._rpc(did, "get_properties", params)
        if not isinstance(rows, list):
            raise CloudError
        return [
            r
            for r in rows
            if isinstance(r, dict)
            and str(r.get("did", did)) == did
            and type(r.get("siid")) is int
            and type(r.get("piid")) is int
            and (r["siid"], r["piid"]) in keys
        ]

    async def status(self, did):
        rows = await self.properties(did, ((2, 1), (3, 1), (1, 1)))
        values = {r["siid"]: r.get("value") for r in rows if r.get("code", 0) == 0}
        battery = values.get(3)
        result = {
            "activity": values.get(2) if type(values.get(2)) is int else None,
            "battery": battery
            if type(battery) is int and 0 <= battery <= 100
            else None,
        }
        frame = values.get(1)
        if (
            isinstance(frame, list)
            and len(frame) == 20
            and frame[0] == frame[-1] == 206
            and all(type(v) is int and 0 <= v <= 255 for v in frame)
        ):
            for key, raw in zip(("wifi", "cellular"), frame[17:19], strict=True):
                if raw > 128:
                    result[key] = raw - 256
        return result

    async def read(self, did):
        result = await self.status(did)
        totals = await self._get_app_data(did, "MIHIS")
        for key in ("area", "time", "count"):
            value = totals.get(key)
            if (
                type(value) is int or (key == "area" and type(value) is float)
            ) and 0 <= value < 10**12:
                result[key] = value
        config = await self._get_app_data(did, "CFG")
        usage = config.get("CMS")
        if isinstance(usage, list):
            for key, value in zip(
                ("blade", "brush", "maintenance"), usage, strict=False
            ):
                if type(value) is int and 0 <= value < 10**9:
                    result[key] = value
        rain = config.get("WRP")
        if isinstance(rain, list) and len(rain) >= 2:
            if type(rain[0]) is int and rain[0] in (0, 1):
                result["rain"] = bool(rain[0])
            if type(rain[1]) is int and 0 <= rain[1] <= 24:
                result["delay"] = rain[1]
        return result

    async def _get_app_data(self, did, kind):
        # The app multiplexes reads and controls on action 2.50. Only 'g' reads.
        try:
            reply = await self._rpc(
                did,
                "action",
                {"did": did, "siid": 2, "aiid": 50, "in": [{"m": "g", "t": kind}]},
            )
        except Rejected:
            raise
        except CloudError:
            return {}
        if isinstance(reply, list) and len(reply) == 1:
            reply = reply[0]
        if (
            not isinstance(reply, dict)
            or reply.get("code", 0) != 0
            or str(reply.get("did", did)) != did
        ):
            return {}
        out = reply.get("out")
        if not isinstance(out, list) or not out or not isinstance(out[0], dict):
            return {}
        item = out[0]
        if (
            item.get("r") != 0
            or item.get("t", kind) != kind
            or not isinstance(item.get("d"), list if kind == "MAPL" else dict)
        ):
            return {}
        return item["d"]

    async def map_inventory(self, did):
        """Read the app's zero-based [index, current, created, backup, ...] rows."""
        await self._route(did)
        rows = await self._get_app_data(did, "MAPL")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 2:
            return {}
        seen = set()
        inventory = {}
        for row in rows:
            if (
                not isinstance(row, list)
                or len(row) < 4
                or any(type(v) is not int or v not in (0, 1) for v in row[:3])
                or row[0] in seen
                or (row[1] and not row[2])
            ):
                return {}
            index, current, created = row[:3]
            seen.add(index)
            if created:
                inventory[index] = bool(current)
        # Created slots still matter when the current flags disagree.
        return inventory

    @staticmethod
    def _acked(item):
        # The mower reports its own result in r; success is zero.
        return (
            isinstance(item, dict)
            and item.get("r") == 0
            and (not isinstance(item.get("d"), dict) or item["d"].get("r") in (None, 0))
        )

    async def command(self, did, name):
        """Run one mower service 5 action and require its acknowledgement."""
        siid, aiid = ACTIONS[name]
        await self._route(did)
        result = await self._rpc(
            did, "action", {"did": did, "siid": siid, "aiid": aiid, "in": []}
        )
        # The mower answers with a per-action envelope: r inside each out value.
        ok = (
            isinstance(result, dict)
            and result.get("code") == 0
            and isinstance(result.get("out"), list)
            and result["out"]
            and all(
                isinstance(entry, dict)
                and entry.get("code") == 0
                and self._acked(entry.get("value"))
                for entry in result["out"]
            )
        )
        if not ok:
            raise CloudError

    async def task(self, did, operation, data=None):
        """Run one app task control on the multiplexed action 2.50."""
        payload = {"m": "a", "p": 0, "o": operation}
        if data is not None:
            payload["d"] = data
        await self._route(did)
        reply = await self._rpc(
            did, "action", {"did": did, "siid": 2, "aiid": 50, "in": [payload]}
        )
        if isinstance(reply, list) and len(reply) == 1 and isinstance(reply[0], dict):
            reply = reply[0]
        if (
            isinstance(reply, dict)
            and isinstance(reply.get("out"), list)
            and reply["out"]
        ):
            first = reply["out"][0]
            reply = first if isinstance(first, dict) else {}
        if not self._acked(reply):
            raise CloudError

    async def camera(self, did, on):
        """Switch the TrueGuard camera on or off."""
        await self.task(did, CAMERA_TASK, {"on": bool(on)})

    def _tx_payload(self, reply):
        # TX video replies nest the real payload: {"code":0,"data":{"data":...}}.
        if not isinstance(reply, dict) or reply.get("code") != 0:
            raise CloudError
        data = reply.get("data")
        if not isinstance(data, dict):
            raise CloudError
        inner = data.get("data")
        return inner if isinstance(inner, dict) else data

    async def video_credentials(self, did):
        """Read the app's TX video provisioning for the mower camera.

        Returns the identity fields plus the p2p info string, which the
        mower only publishes while it can stream (not docked).
        """
        await self._route(did)
        access = self._tx_payload(
            await self._post("/dreame-third-video/tx/user/accesstoken", json={"os": 1})
        )
        token = _find_text(access, ("accessToken", "accesstoken", "token"))
        if not token:
            raise CloudError
        identity = self._tx_payload(
            await self._post(
                "/dreame-third-video/tx/mgr/dev/getIdentity",
                json={
                    "did": did,
                    "os": 1,
                    "accesstoken": token,
                    "accessToken": token,
                    "uid": self.uid,
                    "model": MODEL,
                },
            )
        )
        p2p = self._tx_payload(
            await self._post(
                "/dreame-third-video/tx/dev/getP2PInfo",
                json={
                    "did": did,
                    "os": 1,
                    "accesstoken": token,
                    "accessToken": token,
                },
            )
        )
        result = {
            "channel_id": _find_text(identity, ("channelId", "deviceId")),
            "product_id": _find_text(identity, ("productId",)),
            "device_name": _find_text(identity, ("deviceName",)),
            "secret_id": _find_text(identity, ("secretId",)),
            "secret_key": _find_text(identity, ("secretKey",)),
            "p2p_info": _find_text(
                p2p, ("p2pInfo", "xp2pInfo", "initStringApp", "apiLicense")
            ),
        }
        if not all(result[key] for key in ("channel_id", "product_id", "device_name")):
            raise CloudError
        return result

    async def map_data(self, did):
        reply = await self._post(
            "/dreame-user-iot/iotuserdata/getDeviceData", json={"did": did, "model": []}
        )
        if reply.get("code") != 0 or not isinstance(reply.get("data"), dict):
            raise CloudError
        return reply["data"]
