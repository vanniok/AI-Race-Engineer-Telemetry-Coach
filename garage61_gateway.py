# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Bounded Garage 61 v1 client with encrypted personal access tokens.

Access always follows the official API privacy and application restrictions.
CSV bytes are returned unchanged; no channel names or units are guessed.
Injected transport: callable(request, *, timeout, max_bytes) -> Garage61Response.
It must not automatically forward credentials to a redirected origin.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
import time
from typing import Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from credential_store import CredentialStore, CredentialStoreError, validate_token

API_BASE_URL = "https://garage61.net/api/v1"
DOCUMENTATION_URL = "https://garage61.net/developer/endpoints/v1/findLaps"
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_CSV_BYTES = 32 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 15.0
MAX_REDIRECTS = 3
MAX_CATALOG_ITEMS = 10000


class Garage61Error(RuntimeError):
    """Safe error; no remote body, credential, or transport exception is kept."""

    def __init__(self, code: str, message: str, *, http_status: int | None = None,
                 retry_after: int | None = None):
        self.code = code
        self.http_status = http_status
        self.retry_after = retry_after
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class Garage61Status:
    state: str = "not_configured"
    message: str = "Configure a Garage 61 personal access token to connect."
    documentation_url: str = DOCUMENTATION_URL
    configured: bool = False


@dataclass(frozen=True, slots=True)
class Garage61Response:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    body: bytes = field(default=b"", repr=False)
    url: str | None = field(default=None, repr=False)


class _NoAutomaticRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return str(value)
    return None


def _same_origin(url: str) -> bool:
    try:
        value = urlsplit(url)
        return (value.scheme == "https" and value.hostname == "garage61.net"
                and value.port in (None, 443) and value.username is None
                and value.password is None and not value.fragment)
    except (ValueError, TypeError):
        return False


class _UrllibTransport:
    def __init__(self):
        self._opener = build_opener(_NoAutomaticRedirect())

    def __call__(self, request: Request, *, timeout: float, max_bytes: int) -> Garage61Response:
        deadline = time.monotonic() + timeout
        try:
            stream = self._opener.open(request, timeout=timeout)
        except HTTPError as error:
            stream = error
        with stream:
            status = int(stream.code)
            headers = dict(stream.headers.items())
            # No error body is needed; an error page might echo the credential.
            if not 200 <= status < 300:
                return Garage61Response(status, headers)
            declared = _header(headers, "Content-Length")
            if declared is not None:
                try:
                    too_large = int(declared) > max_bytes
                except ValueError:
                    too_large = False
                if too_large:
                    raise Garage61Error("response_too_large", "Garage 61 response exceeded the download limit.")
            chunks = []
            size = 0
            # read1 performs at most one underlying buffered read, so slow
            # trickle responses are checked against the deadline between reads.
            read = getattr(stream, "read1", stream.read)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Garage61Error("timeout", "Garage 61 request timed out. Try again later.")
                # urllib's HTTPResponse owns this SocketIO on CPython. Reduce
                # the socket timeout to the remaining overall request budget.
                socket = getattr(getattr(getattr(stream, "fp", None), "raw", None), "_sock", None)
                if socket is not None:
                    socket.settimeout(remaining)
                chunk = read(min(64 * 1024, max_bytes + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > max_bytes:
                    raise Garage61Error("response_too_large", "Garage 61 response exceeded the download limit.")
            return Garage61Response(status, headers, b"".join(chunks), stream.geturl())


class Garage61Gateway:
    def __init__(self, token_provider=None, transport=None, credential_store=None):
        self._store = CredentialStore() if credential_store is None else credential_store
        self._token_provider = self._store.load_token if token_provider is None else token_provider
        self._transport = _UrllibTransport() if transport is None else transport
        self._state = "configured"
        self._message = "Garage 61 token is configured. Check the connection to verify access."

    def __repr__(self) -> str:
        return "<Garage61Gateway>"

    def _token(self) -> str:
        try:
            value = self._token_provider()
        except Exception:
            raise Garage61Error("credential_error", "Could not unlock the Garage 61 credential for this Windows user.") from None
        if value is None or value == "":
            raise Garage61Error("not_configured", "Configure a Garage 61 personal access token to connect.")
        try:
            return validate_token(value)
        except Exception:
            raise Garage61Error("credential_error", "Could not unlock the Garage 61 credential for this Windows user.") from None

    def status(self) -> Garage61Status:
        try:
            self._token()
        except Garage61Error as error:
            return Garage61Status(error.code, str(error), configured=False)
        return Garage61Status(self._state, self._message, configured=True)

    def set_token(self, token: str) -> None:
        try:
            self._store.save_token(token)
        except Exception:
            raise Garage61Error("credential_error", "Could not save the encrypted Garage 61 credential.") from None
        self._token_provider = self._store.load_token
        self._state = "configured"
        self._message = "Garage 61 token is configured. Check the connection to verify access."

    def clear_token(self) -> None:
        try:
            self._store.delete_token()
        except Exception:
            raise Garage61Error("credential_error", "Could not remove the encrypted Garage 61 credential.") from None
        self._token_provider = self._store.load_token
        self._state = "configured"
        self._message = "Garage 61 token is configured. Check the connection to verify access."

    @staticmethod
    def _lap_id(value: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
            raise Garage61Error("invalid_request", "Select a valid Garage 61 lap ID.")
        return value

    @staticmethod
    def _content_id(value, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not re.fullmatch(r"[1-9][0-9]{0,18}", str(value)):
            raise Garage61Error("invalid_request", "Select a valid Garage 61 " + label + " ID.")
        result = int(value)
        if result >= 2**63:
            raise Garage61Error("invalid_request", "Select a valid Garage 61 " + label + " ID.")
        return result

    def _request(self, path: str, *, query=None, csv: bool = False) -> bytes:
        try:
            return self._perform_request(path, query=query, csv=csv)
        except Garage61Error as error:
            self._state, self._message = error.code, str(error)
            raise

    def _perform_request(self, path: str, *, query=None, csv: bool = False) -> bytes:
        token = self._token()
        url = API_BASE_URL + path
        if query:
            url += "?" + urlencode(query)
        limit = MAX_CSV_BYTES if csv else MAX_JSON_BYTES
        deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
        for redirect in range(MAX_REDIRECTS + 1):
            if not _same_origin(url):
                raise Garage61Error("unsafe_redirect", "Garage 61 redirected outside its secure API origin; request stopped.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Garage61Error("timeout", "Garage 61 request timed out. Try again later.")
            request = Request(url, method="GET", headers={
                "Authorization": "Bearer " + token,
                "Accept": "text/csv" if csv else "application/json",
                "Accept-Encoding": "identity", "User-Agent": "Local-Telemetry-Coach/1.0",
            })
            try:
                response = self._transport(request, timeout=remaining, max_bytes=limit)
            except Garage61Error as error:
                # Only fixed messages from the built-in transport are needed;
                # injected transport exceptions must not echo credentials.
                if error.code == "response_too_large":
                    raise Garage61Error("response_too_large", "Garage 61 response exceeded the download limit.") from None
                if error.code == "timeout":
                    raise Garage61Error("timeout", "Garage 61 request timed out. Try again later.") from None
                raise Garage61Error("network_error", "Could not reach Garage 61 securely. Check the connection and try again.") from None
            except TimeoutError:
                raise Garage61Error("timeout", "Garage 61 request timed out. Try again later.") from None
            except URLError as error:
                if isinstance(error.reason, TimeoutError):
                    raise Garage61Error("timeout", "Garage 61 request timed out. Try again later.") from None
                raise Garage61Error("network_error", "Could not reach Garage 61 securely. Check the connection and try again.") from None
            except Exception:
                raise Garage61Error("network_error", "Could not reach Garage 61 securely. Check the connection and try again.") from None
            if not isinstance(response, Garage61Response) or not isinstance(response.body, bytes):
                raise Garage61Error("invalid_response", "Garage 61 returned an invalid response.")
            if response.url is not None and not _same_origin(response.url):
                raise Garage61Error("unsafe_redirect", "Garage 61 redirected outside its secure API origin; request stopped.")
            if 300 <= response.status < 400:
                location = _header(response.headers, "Location")
                if not location or redirect == MAX_REDIRECTS:
                    raise Garage61Error("unsafe_redirect", "Garage 61 returned an unsupported redirect; request stopped.")
                url = urljoin(url, location)
                continue
            if response.status == 401:
                raise Garage61Error("authentication_failed", "Garage 61 rejected the token. Update the personal access token.", http_status=401)
            if response.status == 403:
                raise Garage61Error("access_denied", "Garage 61 denied access. Check driving_data permission, lap privacy, plan, and application approval.", http_status=403)
            if response.status == 429:
                raw = _header(response.headers, "Retry-After")
                retry_after = int(raw) if raw and re.fullmatch(r"[0-9]{1,7}", raw) else None
                raise Garage61Error("rate_limited", "Garage 61 rate limit reached. Wait before trying again.", http_status=429, retry_after=retry_after)
            if response.status == 404:
                raise Garage61Error("not_found", "The Garage 61 lap or resource is unavailable.", http_status=404)
            if not 200 <= response.status < 300:
                raise Garage61Error("service_error", "Garage 61 could not complete the request. Try again later.", http_status=response.status)
            if len(response.body) > limit:
                raise Garage61Error("response_too_large", "Garage 61 response exceeded the download limit.")
            encoding = _header(response.headers, "Content-Encoding")
            if encoding and encoding.lower() != "identity":
                raise Garage61Error("invalid_response", "Garage 61 returned an unsupported response encoding.")
            media_type = (_header(response.headers, "Content-Type") or "").split(";", 1)[0].strip().lower()
            if csv and media_type not in ("text/csv", "application/csv", "application/octet-stream", ""):
                raise Garage61Error("invalid_response", "Garage 61 did not return telemetry CSV.")
            if not csv and media_type not in ("application/json", ""):
                raise Garage61Error("invalid_response", "Garage 61 did not return JSON data.")
            self._state = "connected"
            self._message = "Connected to Garage 61. Access follows your permissions and lap privacy."
            return response.body
        raise Garage61Error("unsafe_redirect", "Garage 61 returned too many redirects; request stopped.")

    def _json(self, path: str, *, query=None) -> dict:
        content = self._request(path, query=query)
        try:
            def reject_constant(value):
                raise ValueError
            def finite_float(value):
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError
                return number
            def unique_object(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError
                    result[key] = value
                return result
            result = json.loads(content.decode("utf-8-sig"), parse_constant=reject_constant,
                                parse_float=finite_float, object_pairs_hook=unique_object)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, UnicodeError, RecursionError):
            self._state, self._message = "invalid_response", "Garage 61 returned invalid JSON data."
            raise Garage61Error("invalid_response", "Garage 61 returned invalid JSON data.") from None

    def _items(self, path: str, *, query=None, limit=MAX_CATALOG_ITEMS) -> list[dict]:
        data = self._json(path, query=query)
        items = data.get("items")
        if not isinstance(items, list) or len(items) > limit or any(not isinstance(item, dict) for item in items):
            self._state, self._message = "invalid_response", "Garage 61 returned an invalid item list."
            raise Garage61Error("invalid_response", "Garage 61 returned an invalid item list.")
        return items

    def check_connection(self) -> dict:
        data = self._json("/me")
        token = self._token()
        def safe_text(value, maximum=200):
            if not isinstance(value, str):
                return ""
            return " ".join(value.split())[:maximum].replace(token, "[redacted]")
        permissions = data.get("apiPermissions", [])
        identity = {"id": safe_text(data.get("id")), "slug": safe_text(data.get("slug")),
                    "display_name": safe_text(data.get("nickName")) or " ".join(filter(None, (
                        safe_text(data.get("firstName")), safe_text(data.get("lastName"))))),
                    "api_permissions": [safe_text(value, 100) for value in permissions[:100]
                                        if isinstance(value, str)] if isinstance(permissions, list) else []}
        if not identity["id"]:
            self._state, self._message = "invalid_response", "Garage 61 returned invalid account information."
            raise Garage61Error("invalid_response", "Garage 61 returned invalid account information.")
        self._state, self._message = "connected", "Connected to Garage 61. Access follows your permissions and lap privacy."
        return identity

    def find_cars(self) -> list[dict]:
        return self._items("/cars")

    def find_tracks(self) -> list[dict]:
        return self._items("/tracks")

    def find_laps(self, *, game_id: str = "iracing", car_id, track_id, limit: int = 20) -> list[dict]:
        if game_id != "iracing":
            raise Garage61Error("unsupported_game", "Garage 61 import is currently enabled for iRacing only.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise Garage61Error("invalid_request", "Garage 61 lap limit must be between 1 and 100.")
        return self._items("/laps", query={"tracks": self._content_id(track_id, "track"),
                                          "cars": self._content_id(car_id, "car"), "limit": limit}, limit=limit)

    def get_lap(self, lap_id: str) -> dict:
        return self._json("/laps/" + self._lap_id(lap_id))

    def download_lap(self, lap_id: str) -> bytes:
        return self._request("/laps/" + self._lap_id(lap_id) + "/csv", csv=True)
