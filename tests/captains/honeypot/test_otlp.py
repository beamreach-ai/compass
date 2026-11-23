"""OTLP log endpoint: payload shape, auth, dispatch, incident updates."""

from __future__ import annotations

import base64
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from captains.honeypot import alert_dispatcher as ad
from captains.honeypot import otlp
from tests.captains.honeypot.test_dispatcher import PK, _dispatch, _endpoint, _incident, table  # noqa: F401


def _attrs(record):
    out = {}
    for a in record["attributes"]:
        (kind, value), = a["value"].items()
        out[a["key"]] = value
    return out


def test_logs_url():
    assert otlp.logs_url("https://otel.example.com") == "https://otel.example.com/v1/logs"
    assert otlp.logs_url("https://otel.example.com/") == "https://otel.example.com/v1/logs"
    assert otlp.logs_url("http://localhost:3100/v1/logs") == "http://localhost:3100/v1/logs"


def test_payload_shape():
    p = otlp.build_log_payload(
        body="tripped", severity="critical", event_time="2026-10-06T12:00:00Z",
        attributes={"source.address": "1.2.3.4", "compass.test": False, "n": 2, "skip": None, "empty": ""},
        service_version="0.9.2",
    )
    rl = p["resourceLogs"][0]
    assert {a["key"]: a["value"] for a in rl["resource"]["attributes"]} == {
        "service.name": {"stringValue": "beamreach-compass"}, "service.version": {"stringValue": "0.9.2"},
    }
    rec = rl["scopeLogs"][0]["logRecords"][0]
    assert rec["timeUnixNano"] == str(1_791_288_000 * 1_000_000_000)
    assert rec["severityNumber"] == 21 and rec["severityText"] == "FATAL"
    assert rec["body"] == {"stringValue": "tripped"}
    assert rec["attributes"] == [
        {"key": "source.address", "value": {"stringValue": "1.2.3.4"}},
        {"key": "compass.test", "value": {"boolValue": False}},
        {"key": "n", "value": {"intValue": "2"}},
    ]


GOLDEN = {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "c"}}]},
          "scopeLogs": [{"scope": {"name": "s"}, "logRecords": [{
              "timeUnixNano": "1", "observedTimeUnixNano": "2", "severityNumber": 21, "severityText": "FATAL",
              "body": {"stringValue": "b"},
              "attributes": [{"key": "k", "value": {"intValue": "-1"}}, {"key": "t", "value": {"boolValue": True}}]}]}]}]}


def test_protobuf_matches_reference_encoding():
    # Bytes produced by opentelemetry-proto's ExportLogsServiceRequest for GOLDEN.
    assert otlp.encode_protobuf(GOLDEN).hex() == (
        "0a5b0a150a130a0c736572766963652e6e616d6512030a016312420a030a0173123b0901000000000000001015"
        "1a05464154414c2a030a016232100a016b120b18ffffffffffffffffff0132070a017412021001590200000000000000"
    )


class _Sink(BaseHTTPRequestHandler):
    received: list = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        _Sink.received.append((self.path, dict(self.headers), self.rfile.read(length)))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def sink(monkeypatch):
    """A local OTLP/HTTP server. Each request is (path, headers, payload dict); the
    dict is what was encoded, checked against the bytes on the wire."""
    _Sink.received = []
    encoded = []
    real = otlp.encode_protobuf
    monkeypatch.setattr(otlp, "encode_protobuf", lambda p: encoded.append(p) or real(p))
    server = HTTPServer(("127.0.0.1", 0), _Sink)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    received: list = []

    class View(list):
        def __getitem__(self, i):
            path, headers, raw = _Sink.received[i]
            assert raw == real(encoded[i]) and headers["Content-Type"] == "application/x-protobuf"
            return path, headers, encoded[i]

    yield f"http://127.0.0.1:{server.server_port}", View(received)
    server.shutdown()


def test_send_log_basic_auth(sink):
    url, received = sink
    otlp.send_log({"otlp_url": url, "username": "u", "password": "p"}, otlp.build_log_payload(body="x", severity="low", attributes={}))
    path, headers, body = received[0]
    assert path == "/v1/logs"
    assert headers["Authorization"] == "Basic " + base64.b64encode(b"u:p").decode()
    assert body["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["severityText"] == "INFO"


def test_send_log_without_auth(sink):
    url, received = sink
    otlp.send_log({"otlp_url": url + "/"}, otlp.build_log_payload(body="x", severity="high", attributes={}))
    assert "Authorization" not in received[0][1]


def test_dispatch_sends_attributes(table, sink):  # noqa: F811
    url, received = sink
    _endpoint(table, "o1", type="otlp", otlp_url=url)
    iid = _incident(table)
    res = _dispatch(table, ["o1"], iid)
    assert res["sent_at"] and res["results"][0]["ok"]
    rec = received[0][2]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    attrs = _attrs(rec)
    assert attrs["event.name"] == "compass.honeytoken.tripped"
    assert attrs["compass.honeytoken.name"] == "prod-db-password"
    assert attrs["compass.honeytoken.class"] == "aws_credentials"
    assert attrs["source.address"] == "10.0.0.5"
    assert attrs["compass.incident.id"] == iid
    assert attrs["compass.workload"] == "service api / container web"
    assert attrs["compass.test"] is False
    assert "aws.principal.arn" not in attrs  # None is dropped
    assert rec["severityText"] == "FATAL"
    assert "prod-db-password" in rec["body"]["stringValue"]


def test_incident_update_goes_to_otlp(table, sink):  # noqa: F811
    url, received = sink
    _endpoint(table, "o1", type="otlp", otlp_url=url)
    iid = _incident(table)
    _dispatch(table, ["o1"], iid)
    out = ad.post_incident_update({"items": "items"}, "ws-a", iid, "Key deactivated")
    assert out["results"] == [{"endpoint_id": "o1", "ok": True}]
    rec = received[1][2]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    assert _attrs(rec)["event.name"] == "compass.incident.update"
    assert _attrs(rec)["compass.incident.id"] == iid
    assert rec["body"]["stringValue"] == "Key deactivated"


def test_unreachable_endpoint_is_reported(table):  # noqa: F811
    _endpoint(table, "o1", type="otlp", otlp_url="http://127.0.0.1:9")
    res = _dispatch(table, ["o1"], _incident(table))
    assert res["sent_at"] is None and res["results"][0]["ok"] is False
