"""OTLP/HTTP log export for honeypot alerts.

One alert is one OTLP log record, sent as OTLP/HTTP protobuf to ``<base URL>/v1/logs``.
The fields an on-call engineer filters on (token, source IP, principal,
incident) are log attributes, not text inside the body, so a backend such as
Gigapipe, Grafana Cloud or an OpenTelemetry Collector can index them.

Standard library only: the runtime image gets no OpenTelemetry SDK for one
POST.
"""
from __future__ import annotations

import base64
import struct
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, Optional

SERVICE_NAME = "beamreach-compass"
SCOPE_NAME = "compass.honeypot"

# OpenTelemetry log data model severity numbers.
SEVERITY_NUMBER = {"critical": 21, "high": 17, "medium": 13, "low": 9, "info": 9}
SEVERITY_TEXT = {"critical": "FATAL", "high": "ERROR", "medium": "WARN", "low": "INFO", "info": "INFO"}


def logs_url(base_url: str) -> str:
    """``https://host`` → ``https://host/v1/logs``; a URL that already ends in /v1/logs is kept."""
    url = base_url.strip().rstrip("/")
    return url if url.endswith("/v1/logs") else f"{url}/v1/logs"


def _unix_nano(value: Optional[str]) -> int:
    dt: Optional[datetime] = None
    if value:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            dt = None
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1_000_000_000)


def _any_value(value: Any) -> Dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}  # OTLP/JSON encodes int64 as a string
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _attributes(values: Dict[str, Any]) -> list:
    return [{"key": k, "value": _any_value(v)} for k, v in values.items() if v is not None and v != ""]


def build_log_payload(
    *,
    body: str,
    severity: str,
    attributes: Dict[str, Any],
    event_time: Optional[str] = None,
    service_version: Optional[str] = None,
) -> Dict[str, Any]:
    """An OTLP/JSON ExportLogsServiceRequest holding one log record."""
    sev = str(severity or "high").lower()
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": _attributes({"service.name": SERVICE_NAME, "service.version": service_version}),
                },
                "scopeLogs": [
                    {
                        "scope": {"name": SCOPE_NAME},
                        "logRecords": [
                            {
                                "timeUnixNano": str(_unix_nano(event_time)),
                                "observedTimeUnixNano": str(_unix_nano(None)),
                                "severityNumber": SEVERITY_NUMBER.get(sev, 17),
                                "severityText": SEVERITY_TEXT.get(sev, "ERROR"),
                                "body": {"stringValue": body},
                                "attributes": _attributes(attributes),
                            }
                        ],
                    }
                ],
            }
        ]
    }


# ── Protobuf wire encoding ─────────────────────────────────────────────────
# OTLP/HTTP servers must accept binary protobuf; JSON is optional and some
# (Gigapipe among them) take only protobuf. The messages used here are small,
# so they are encoded by hand instead of adding the protobuf runtime. Field
# numbers are from opentelemetry/proto/{collector/logs,logs,common,resource}/v1.

def _varint(n: int) -> bytes:
    n &= (1 << 64) - 1  # negative int64 → two's complement, as protobuf does
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _len(field: int, data: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(data)) + data


def _str(field: int, value: str) -> bytes:
    return _len(field, value.encode("utf-8"))


def _fixed64(field: int, value: int) -> bytes:
    return _tag(field, 1) + struct.pack("<Q", value)


def _pb_any_value(v: Dict[str, Any]) -> bytes:
    if "stringValue" in v:
        return _str(1, v["stringValue"])
    if "boolValue" in v:
        return _tag(2, 0) + _varint(1 if v["boolValue"] else 0)
    if "intValue" in v:
        return _tag(3, 0) + _varint(int(v["intValue"]))
    if "doubleValue" in v:
        return _tag(4, 1) + struct.pack("<d", float(v["doubleValue"]))
    raise ValueError(f"unsupported AnyValue {v!r}")


def _pb_key_values(field: int, attrs: list) -> bytes:
    return b"".join(_len(field, _str(1, a["key"]) + _len(2, _pb_any_value(a["value"]))) for a in attrs)


def _pb_log_record(r: Dict[str, Any]) -> bytes:
    return (
        _fixed64(1, int(r["timeUnixNano"]))
        + _tag(2, 0) + _varint(int(r["severityNumber"]))
        + _str(3, r["severityText"])
        + _len(5, _pb_any_value(r["body"]))
        + _pb_key_values(6, r["attributes"])
        + _fixed64(11, int(r["observedTimeUnixNano"]))
    )


def encode_protobuf(payload: Dict[str, Any]) -> bytes:
    """The OTLP/JSON dict from :func:`build_log_payload` as binary protobuf."""
    out = b""
    for rl in payload["resourceLogs"]:
        body = _len(1, _pb_key_values(1, rl["resource"]["attributes"]))
        for sl in rl["scopeLogs"]:
            scope = _len(1, _str(1, sl["scope"]["name"]))
            records = b"".join(_len(2, _pb_log_record(r)) for r in sl["logRecords"])
            body += _len(2, scope + records)
        out += _len(1, body)
    return out


def send_log(endpoint: Dict[str, Any], payload: Dict[str, Any], timeout: float = 10.0) -> int:
    """POST the payload to the endpoint's /v1/logs. Returns the HTTP status; raises on failure.

    Sent as binary protobuf, which every OTLP/HTTP server accepts. Auth is
    HTTP basic when the endpoint has a username (Gigapipe, Grafana Cloud),
    otherwise none (a local collector or open-source Gigapipe).
    """
    base = str(endpoint.get("otlp_url") or "")
    if not base:
        raise ValueError("otlp_url not stored for endpoint")
    headers = {"Content-Type": "application/x-protobuf"}
    if endpoint.get("username"):
        token = base64.b64encode(f"{endpoint['username']}:{endpoint.get('password') or ''}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    req = urllib.request.Request(logs_url(base), data=encode_protobuf(payload), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200))
    if status not in (200, 202, 204):
        raise RuntimeError(f"OTLP endpoint returned HTTP {status}")
    return status
