"""Thin Zettle API client (OAuth code flow, products, purchases)."""

import ipaddress
import os
import re
from urllib.parse import urlencode, urljoin, urlsplit

import httpx

AUTH_URL = "https://oauth.zettle.com/authorize"
TOKEN_URL = "https://oauth.zettle.com/token"
PRODUCTS_URL = "https://products.izettle.com/organizations/self/products/v2"
PURCHASES_URL = "https://purchase.izettle.com/purchases/v2"
SCOPES = "READ:PURCHASE READ:PRODUCT"

ALLOWED_ZETTLE_IMAGE_DOMAINS = ("izettle.com", "zettle.com")
MAX_IMAGE_REDIRECTS = 3
_HOSTNAME_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*$")


class ZettleError(Exception):
    pass


def is_allowed_zettle_image_url(url: str) -> bool:
    """Return True only for HTTPS URLs on izettle.com or zettle.com (SSRF guard)."""
    if not isinstance(url, str) or not url:
        return False
    if url != url.strip():
        return False
    if any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    netloc = parsed.netloc or ""
    if not netloc or "@" in netloc or "\\" in netloc:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host.endswith("."):
        host = host[:-1]
    if not host or not _HOSTNAME_RE.fullmatch(host):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    return any(
        host == domain or host.endswith(f".{domain}")
        for domain in ALLOWED_ZETTLE_IMAGE_DOMAINS
    )


def download_zettle_image(
    url: str,
    *,
    timeout: float = 8.0,
    http: httpx.Client | None = None,
) -> bytes:
    """Download a Zettle product image with strict URL, redirect, and byte-size checks."""
    if not is_allowed_zettle_image_url(url):
        raise ValueError(f"Disallowed Zettle image URL: {url!r}")

    from shared.media import RAW_MAX_IMAGE_BYTES

    own = http is None
    client = http or httpx.Client(timeout=timeout, follow_redirects=False)
    current_url = url
    try:
        for hop in range(MAX_IMAGE_REDIRECTS + 1):
            with client.stream(
                "GET",
                current_url,
                follow_redirects=False,
                timeout=timeout,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    if hop >= MAX_IMAGE_REDIRECTS:
                        raise ValueError("Too many redirects while downloading Zettle image.")
                    location = (resp.headers.get("location") or "").strip()
                    if not location:
                        raise ValueError(
                            f"Redirect response missing Location header ({resp.status_code})."
                        )
                    next_url = urljoin(current_url, location)
                    if not is_allowed_zettle_image_url(next_url):
                        raise ValueError(
                            f"Disallowed redirect target for Zettle image: {next_url!r}"
                        )
                    current_url = next_url
                    continue

                if resp.status_code != 200:
                    raise ZettleError(
                        f"Zettle image download failed ({resp.status_code})."
                    )

                raw_cl = (resp.headers.get("content-length") or "").strip()
                if raw_cl.isdigit() and int(raw_cl) > RAW_MAX_IMAGE_BYTES:
                    raise ValueError(
                        f"Zettle image exceeds maximum allowed size ({RAW_MAX_IMAGE_BYTES} bytes)."
                    )

                buf = bytearray()
                limit = RAW_MAX_IMAGE_BYTES + 1
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) >= limit:
                        raise ValueError(
                            f"Zettle image exceeds maximum allowed size ({RAW_MAX_IMAGE_BYTES} bytes)."
                        )
                if not buf:
                    raise ValueError("Zettle image response is empty.")
                return bytes(buf)
        raise ValueError("Too many redirects while downloading Zettle image.")
    finally:
        if own:
            client.close()


def client_id() -> str:
    return os.environ.get("ZETTLE_CLIENT_ID", "")


def client_secret() -> str:
    return os.environ.get("ZETTLE_CLIENT_SECRET", "")


def configured() -> bool:
    return bool(client_id() and client_secret())


def build_authorize_url(redirect_uri: str, state: str) -> str:
    return AUTH_URL + "?" + urlencode(
        {
            "response_type": "code",
            "client_id": client_id(),
            "redirect_uri": redirect_uri,
            "scope": SCOPES,
            "state": state,
        }
    )


def _token_request(data: dict, http: httpx.Client | None) -> dict:
    payload = {"client_id": client_id(), "client_secret": client_secret(), **data}
    own = http is None
    http = http or httpx.Client(timeout=20)
    try:
        resp = http.post(TOKEN_URL, data=payload)
    finally:
        if own:
            http.close()
    if resp.status_code != 200:
        raise ZettleError(f"Token request failed ({resp.status_code}).")
    return resp.json()


def exchange_code(code: str, redirect_uri: str, http: httpx.Client | None = None) -> dict:
    return _token_request(
        {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
        http,
    )


def refresh_access_token(refresh_token: str, http: httpx.Client | None = None) -> dict:
    return _token_request(
        {"grant_type": "refresh_token", "refresh_token": refresh_token}, http
    )


class ZettleClient:
    def __init__(self, access_token: str, http: httpx.Client | None = None):
        self._custom_http = http
        self._http = http or httpx.Client(timeout=30)
        self._headers = {"Authorization": f"Bearer {access_token}"}

    def _get(self, url: str, params: dict | None = None):
        resp = self._http.get(url, headers=self._headers, params=params)
        if resp.status_code != 200:
            raise ZettleError(f"GET {url} failed ({resp.status_code}).")
        return resp.json()

    def products(self) -> list[dict]:
        data = self._get(PRODUCTS_URL)
        return data.get("products", []) if isinstance(data, dict) else data

    def purchases(self, start_date_iso: str, limit: int = 100):
        """Yield purchases newest-first from start_date, following hash pagination."""
        last_hash = None
        while True:
            params = {"startDate": start_date_iso, "limit": limit, "descending": "true"}
            if last_hash:
                params["lastPurchaseHash"] = last_hash
            data = self._get(PURCHASES_URL, params)
            batch = data.get("purchases", [])
            yield from batch
            last_hash = data.get("lastPurchaseHash")
            if not batch or len(batch) < limit or not last_hash:
                return
