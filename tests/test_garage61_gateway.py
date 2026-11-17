# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Documented endpoints and credential/error boundaries, using fake HTTP only."""
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import garage61_gateway as gateway
from garage61_gateway import Garage61Gateway, Garage61Error, Garage61Response

FAKE_TOKEN = "offline-only-synthetic-token"


def response(data, status=200, headers=None):
    return Garage61Response(status, headers or {"Content-Type": "application/json"},
                            json.dumps(data).encode())


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, *, timeout, max_bytes):
        self.requests.append((request, timeout, max_bytes))
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class MemoryStore:
    def __init__(self):
        self.token = None

    def save_token(self, token):
        self.token = token

    def load_token(self):
        return self.token

    def delete_token(self):
        self.token = None


class Garage61GatewayTests(unittest.TestCase):
    def client(self, *responses, provider=None):
        transport = FakeTransport(*responses)
        client = Garage61Gateway(token_provider=provider or (lambda: FAKE_TOKEN), transport=transport)
        return client, transport

    def test_unconfigured_does_not_make_any_http_request(self):
        client = Garage61Gateway(credential_store=MemoryStore(), transport=FakeTransport())
        self.assertEqual(client.status().state, "not_configured")
        self.assertFalse(client.status().configured)
        with self.assertRaises(Garage61Error) as raised:
            client.find_cars()
        self.assertEqual(raised.exception.code, "not_configured")

    def test_connection_returns_only_minimal_account_and_exact_permissions(self):
        client, transport = self.client(response({"id": "own-id", "slug": "own-slug", "firstName": "Sample",
            "lastName": "Driver", "apiPermissions": ["driving_data"], "teams": [{"private": "ignored"}],
            "subscriptionPlan": "ignored", "other": FAKE_TOKEN}))
        self.assertEqual(client.check_connection(), {"id": "own-id", "slug": "own-slug",
            "display_name": "Sample Driver", "api_permissions": ["driving_data"]})
        self.assertEqual(client.status().state, "connected")
        request, timeout, cap = transport.requests[0]
        self.assertEqual(request.full_url, gateway.API_BASE_URL + "/me")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + FAKE_TOKEN)
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, gateway.REQUEST_TIMEOUT_SECONDS)
        self.assertEqual(cap, gateway.MAX_JSON_BYTES)
        self.assertNotIn(FAKE_TOKEN, repr(client))

    def test_catalog_and_laps_preserve_official_nested_schema(self):
        car = {"id": 3, "name": "Synthetic car", "platform": "iracing", "platform_id": "42"}
        track = {"id": 7, "name": "Synthetic circuit", "variant": "Grand Prix", "platform": "iracing"}
        lap = {"id": "lap_1", "car": car, "track": track, "lapTime": 92.5, "trackTemp": 30}
        client, transport = self.client(response({"items": [car], "total": 1}),
            response({"items": [track], "total": 1}), response({"items": [lap], "total": 1}), response(lap))
        self.assertEqual(client.find_cars(), [car])
        self.assertEqual(client.find_tracks(), [track])
        self.assertEqual(client.find_laps(car_id="3", track_id=7), [lap])
        self.assertEqual(client.get_lap("lap_1"), lap)
        query = parse_qs(urlsplit(transport.requests[2][0].full_url).query)
        self.assertEqual(query, {"cars": ["3"], "tracks": ["7"], "limit": ["20"]})

    def test_csv_is_returned_unchanged_without_invented_units(self):
        csv = b"UnknownChannel;CustomUnit\r\n1;2\r\n"
        client, transport = self.client(Garage61Response(200, {"Content-Type": "text/csv; charset=utf-8"}, csv))
        self.assertEqual(client.download_lap("lap-1"), csv)
        request, _, cap = transport.requests[0]
        self.assertTrue(request.full_url.endswith("/laps/lap-1/csv"))
        self.assertEqual(cap, gateway.MAX_CSV_BYTES)

    def test_auth_access_rate_and_service_errors_are_sanitized_no_retry(self):
        for status, code in ((401, "authentication_failed"), (403, "access_denied"),
                             (429, "rate_limited"), (404, "not_found"), (500, "service_error")):
            with self.subTest(status=status):
                client, transport = self.client(Garage61Response(status, {"Retry-After": "17"}, FAKE_TOKEN.encode()))
                with self.assertRaises(Garage61Error) as raised:
                    client.find_cars()
                error = raised.exception
                self.assertEqual(error.code, code)
                self.assertEqual(error.http_status, status)
                self.assertNotIn(FAKE_TOKEN, str(error))
                self.assertNotIn(FAKE_TOKEN, repr(error))
                self.assertEqual(len(transport.requests), 1)
                self.assertEqual(client.status().state, code)
                if status == 429:
                    self.assertEqual(error.retry_after, 17)

    def test_transport_errors_and_bad_credentials_cannot_echo_secrets(self):
        for failure, code in ((RuntimeError(FAKE_TOKEN), "network_error"),
                              (TimeoutError(FAKE_TOKEN), "timeout"),
                              (Garage61Error("unexpected", FAKE_TOKEN), "network_error"),
                              (URLError(TimeoutError(FAKE_TOKEN)), "timeout")):
            client, _ = self.client(failure)
            with self.assertRaises(Garage61Error) as raised:
                client.find_cars()
            self.assertEqual(raised.exception.code, code)
            self.assertNotIn(FAKE_TOKEN, str(raised.exception))
        def broken_provider():
            raise RuntimeError(FAKE_TOKEN)
        client, _ = self.client(provider=broken_provider)
        self.assertEqual(client.status().state, "credential_error")
        self.assertNotIn(FAKE_TOKEN, repr(client.status()))

    def test_cross_origin_downgrade_userinfo_and_bad_port_redirects_stop_before_second_call(self):
        for location in ("https://other.example/api", "http://garage61.net/api/v1/cars",
                         "https://garage61.net:8443/api", "https://user@garage61.net/api"):
            client, transport = self.client(Garage61Response(302, {"Location": location}))
            with self.assertRaises(Garage61Error) as raised:
                client.find_cars()
            self.assertEqual(raised.exception.code, "unsafe_redirect")
            self.assertEqual(len(transport.requests), 1)

    def test_same_origin_https_redirect_is_bounded_and_authenticated(self):
        client, transport = self.client(Garage61Response(307, {"Location": "/api/v1/cars?new=1"}),
                                        response({"items": [], "total": 0}))
        self.assertEqual(client.find_cars(), [])
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(transport.requests[1][0].get_header("Authorization"), "Bearer " + FAKE_TOKEN)
        self.assertLessEqual(transport.requests[1][1], transport.requests[0][1])
        client, transport = self.client(*[Garage61Response(302, {"Location": "/api/v1/cars"})] * 4)
        with self.assertRaises(Garage61Error):
            client.find_cars()
        self.assertEqual(len(transport.requests), 4)

    def test_unexpected_transport_redirect_is_rejected(self):
        client, _ = self.client(Garage61Response(200, {}, b'{}', "https://other.example/"))
        with self.assertRaises(Garage61Error) as raised:
            client.get_lap("lap1")
        self.assertEqual(raised.exception.code, "unsafe_redirect")

    def test_invalid_response_encoding_media_json_lists_and_size_are_rejected(self):
        invalid = (Garage61Response(200, {}, b'NaN'), Garage61Response(200, {}, b'[]'),
                   Garage61Response(200, {}, b'{"items":[],"x":1e999}'),
                   Garage61Response(200, {}, b'{"items":[],"items":[]}'),
                   response({"items": [1]}), response({"items": {}}),
                   Garage61Response(200, {"Content-Type": "text/html"}, b'{}'),
                   Garage61Response(200, {"Content-Encoding": "gzip"}, b'{}'))
        for value in invalid:
            client, _ = self.client(value)
            with self.assertRaises(Garage61Error) as raised:
                client.find_cars()
            self.assertEqual(raised.exception.code, "invalid_response")
            self.assertEqual(client.status().state, "invalid_response")
        client, _ = self.client(Garage61Response(200, {}, b"x" * 30))
        with patch.object(gateway, "MAX_JSON_BYTES", 20), self.assertRaises(Garage61Error) as raised:
            client.find_cars()
        self.assertEqual(raised.exception.code, "response_too_large")

    def test_invalid_ids_games_and_limits_do_not_call_transport(self):
        client, transport = self.client()
        for lap_id in ("../lap", "x?token=abc", "https://other.example", "", 1, True):
            with self.assertRaises(Garage61Error):
                client.download_lap(lap_id)
        for changes in ({"game_id": "ac"}, {"car_id": -1}, {"track_id": "../1"},
                        {"car_id": True}, {"limit": 101}, {"limit": False}, {"limit": 1.5}):
            kwargs = {"car_id": 1, "track_id": 2, **changes}
            with self.assertRaises(Garage61Error):
                client.find_laps(**kwargs)
        self.assertEqual(transport.requests, [])

    def test_configure_clear_uses_only_store_and_no_network(self):
        store = MemoryStore()
        transport = FakeTransport()
        client = Garage61Gateway(credential_store=store, transport=transport)
        client.set_token(FAKE_TOKEN)
        self.assertTrue(client.status().configured)
        self.assertEqual(client.status().state, "configured")
        client.clear_token()
        self.assertEqual(client.status().state, "not_configured")
        self.assertEqual(transport.requests, [])

    def test_builtin_transport_never_reads_error_bodies_or_auto_redirects(self):
        transport = gateway._UrllibTransport()
        fake = HTTPError(gateway.API_BASE_URL + "/cars", 403, "Forbidden", {}, io.BytesIO(FAKE_TOKEN.encode()))
        with patch.object(transport._opener, "open", side_effect=fake):
            result = transport(gateway.Request(gateway.API_BASE_URL + "/cars"), timeout=1, max_bytes=10)
        self.assertEqual(result.status, 403)
        self.assertEqual(result.body, b"")
        handler = gateway._NoAutomaticRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://other.example"))

    def test_builtin_transport_bounds_declared_and_streamed_body_sizes(self):
        class Stream(io.BytesIO):
            code = 200
            headers = {}
            def geturl(self):
                return gateway.API_BASE_URL + "/cars"
        transport = gateway._UrllibTransport()
        for declared in (None, "1000"):
            stream = Stream(b"x" * 21)
            stream.headers = {} if declared is None else {"Content-Length": declared}
            with patch.object(transport._opener, "open", return_value=stream):
                with self.assertRaises(Garage61Error) as raised:
                    transport(gateway.Request(gateway.API_BASE_URL + "/cars"), timeout=1, max_bytes=20)
            self.assertEqual(raised.exception.code, "response_too_large")
            self.assertTrue(stream.closed)

    def test_builtin_transport_deadline_and_remaining_socket_timeout(self):
        class Stream(io.BytesIO):
            code = 200
            headers = {}
            def geturl(self):
                return gateway.API_BASE_URL + "/cars"
        stream = Stream(b"first-chunk")
        socket = Mock()
        stream.fp = SimpleNamespace(raw=SimpleNamespace(_sock=socket))
        transport = gateway._UrllibTransport()
        with patch.object(transport._opener, "open", return_value=stream), \
             patch.object(gateway.time, "monotonic", side_effect=[0, .25, 1.1]):
            with self.assertRaises(Garage61Error) as raised:
                transport(gateway.Request(gateway.API_BASE_URL + "/cars"), timeout=1, max_bytes=100)
        self.assertEqual(raised.exception.code, "timeout")
        socket.settimeout.assert_called_once_with(.75)
        self.assertTrue(stream.closed)


if __name__ == "__main__":
    unittest.main()
