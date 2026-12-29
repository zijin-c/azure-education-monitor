"""Use a verified Azure Education portal catalog while its access token is valid."""

import asyncio
import base64
from dataclasses import dataclass, field
import http.client
import json
import math
import re
import time
from urllib.parse import urlsplit

import monitor_config as mcfg
from modules.catalog_reader import InventoryError


HOST = "frontdoor.educationhub.microsoft.com"
BATCH_PATH = "/api/batch"
BATCH_URL = f"https://{HOST}{BATCH_PATH}"
CATALOG_URL = f"https://{HOST}/api/ProductCatalog/GetInitialProductList?locale=en-us"
CATALOG_REQUEST = {"Method": "GET", "Uri": CATALOG_URL}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TOKEN_FORMAT = re.compile(r"Bearer [A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")

# Verified in both with-components accounts: the API returns this row, but
# neither the unfiltered Software grid nor its search displays it.
PORTAL_HIDDEN_PRODUCT = (9185, "Azure DevOps Office Integration 2019 (x86)")


@dataclass
class CatalogSession:
    authorization: str = field(repr=False)
    expires_at: float
    account_type: str
    state_version: tuple[int, int, int]
    products: list[dict]


def state_version(path):
    try:
        stat = path.stat()
        return stat.st_ino, stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


def catalog_names(payload):
    try:
        if type(payload["errorID"]) is not int or payload["errorID"] != 0 or payload["messages"] != []:
            raise ValueError
        rows = payload["value"]["products"]
        if not isinstance(rows, list) or not rows:
            raise ValueError
        names = set()
        for row in rows:
            product_id, name = row["id"], row["name"]
            if type(product_id) is not int or not isinstance(name, str) or not mcfg.pretty_name(name):
                raise ValueError
            if (product_id, name) != PORTAL_HIDDEN_PRODUCT:
                names.add(mcfg.normalize_product_name(name))
        if not names or "" in names:
            raise ValueError
        return names
    except (KeyError, TypeError, ValueError):
        raise InventoryError("Azure 目录接口未返回可确认的完整清单。") from None


def _expires_at(authorization):
    if not authorization or not TOKEN_FORMAT.fullmatch(authorization):
        return 0
    try:
        # This claim only controls cache lifetime. Microsoft validates the token.
        encoded = authorization.split(".")[1]
        expires = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))["exp"]
        return float(expires) if type(expires) in (int, float) and math.isfinite(expires) else 0
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0


async def verify_response(responses, products, account_type, version):
    if version is None:
        return None
    expected = {product["normalized"] for product in products}
    for response in reversed(responses):
        try:
            request = response.request
            data = request.post_data_json
            if (
                response.status != 200 or request.method != "POST"
                or not isinstance(data, dict) or data.keys() != CATALOG_REQUEST.keys()
                or data["Method"].upper() != "GET"
            ):
                continue
            uri = urlsplit(data["Uri"])
            if uri._replace(query=uri.query.casefold()).geturl() != CATALOG_URL:
                continue
            if catalog_names(await response.json()) != expected:
                continue
            authorization = await request.header_value("authorization")
            expires = _expires_at(authorization)
            if expires > time.time() + 60:
                return CatalogSession(authorization, expires, account_type, version, products)
        except Exception:
            # The independently verified browser catalog is still usable.
            continue
    return None


def _request_names(authorization):
    connection = http.client.HTTPSConnection(HOST, timeout=15)
    try:
        connection.request(
            "POST", BATCH_PATH, json.dumps(CATALOG_REQUEST).encode("utf-8"),
            {"Authorization": authorization, "Content-Type": "application/json", "Accept": "application/json"},
        )
        response = connection.getresponse()
        if response.status == 401:
            return None
        if response.status != 200:
            raise InventoryError(f"Azure 目录接口请求失败（HTTP {response.status}）。")
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise InventoryError("Azure 目录接口响应超出大小限制。")
        return catalog_names(json.loads(body))
    except (OSError, http.client.HTTPException, ValueError):
        raise InventoryError("Azure 目录接口连接失败或响应无法解析。") from None
    finally:
        connection.close()


async def read_cached(cache, email, account_type, version):
    session = cache.get(email)
    if session is None:
        return None
    if session.state_version != version or session.account_type != account_type or session.expires_at <= time.time() + 60:
        cache.pop(email, None)
        return None
    names = await asyncio.to_thread(_request_names, session.authorization)
    if names is None:
        cache.pop(email, None)
        return None
    if names != {product["normalized"] for product in session.products}:
        raise InventoryError("Azure 目录接口与最近一次网页清单不一致，等待令牌刷新时复核。")
    return session.products
