"""Read one Australian LiDAX via the Singapore MOVAhome service."""

import hashlib
import json
import re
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


class CloudError(Exception):
    """MOVA is unreachable or returned an unusable response."""


class Rejected(CloudError):
    """MOVA rejected the account or session."""


class InventoryError(CloudError):
    """Cannot select exactly one supported mower."""


def load_headers():
    return json.loads(Path(__file__).with_name("client_headers.json").read_text())


class Cloud:
    def __init__(
        self, session: ClientSession, headers: dict, email: str, password: str
    ):
        self.session = session
        self.headers = headers
        self.email = email
        self.password = password
        self.expires = 0
        self.shard = None

    async def _post(self, path, **kwargs):
        try:
            async with self.session.post(
                BASE + path,
                headers=self.headers,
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
        self.headers["dreame-auth"] = "bearer"
        # MOVAhome's password grant uses a fixed suffix, as in homebridge-mova.
        digest = hashlib.md5((self.password + "RAylYC%fmSKp7%Tq").encode()).hexdigest()
        login = await self._post(
            "/dreame-auth/oauth/token",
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
        self.expires = time.monotonic() + ttl * 0.9

    async def discover(self):
        self.shard = None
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
        return str(device["did"])

    async def read(self, did):
        refresh = self.shard is None or time.monotonic() >= self.expires
        if refresh and await self.discover() != did:
            self.shard = None
            raise InventoryError
        request_id = int(time.time() * 1000) % 10000
        params = [{"did": did, "siid": i, "piid": 1} for i in (2, 3)]
        reply = await self._post(
            f"/dreame-iot-com-{self.shard}/device/sendCommand",
            json={
                "did": did,
                "id": request_id,
                "data": {
                    "did": did,
                    "id": request_id,
                    "method": "get_properties",
                    "params": params,
                },
            },
        )
        data = reply.get("data")
        if (
            reply.get("code") != 0
            or not isinstance(data, dict)
            or not isinstance(data.get("result"), list)
        ):
            raise CloudError
        values = {
            r["siid"]: r["value"]
            for r in data["result"]
            if isinstance(r, dict)
            and str(r.get("did", did)) == did
            and r.get("code", 0) == 0
            and r.get("piid") == 1
            and r.get("siid") in (2, 3)
            and type(r.get("value")) is int
        }
        battery = values.get(3)
        if battery is not None and not 0 <= battery <= 100:
            battery = None
        return values.get(2), battery
