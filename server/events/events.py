"""Collect events from COSMOS 6 for the Events & Logs page.

Three sources, merged into one list with the same fields and one severity scale:

  flight  cFE EVS events sent by the flight apps     packet CFS_<LINK> / CFE_EVS_PACKET
  ground  COSMOS log messages (interfaces, logging,  CmdTlmServer "Log Messages"
          commands, errors)
  limits  Telemetry items changing limits state      Limits Monitor
          (GREEN / YELLOW / RED)

History: every source is read from a START TIME, first what COSMOS already stored,
then live. So restarting main.py loses nothing: the events are read again from COSMOS,
including those that happened while main.py was stopped. The page can change the start
time (set_start_time); by default it is DEFAULT_LOOKBACK_S before the server started.

  flight  COSMOS streaming API (StreamingChannel), from the decom logs: complete history
  ground  COSMOS streaming API (MessagesChannel), from what COSMOS keeps in Redis
  limits  COSMOS JSON API get_limits_events, from what COSMOS keeps in Redis

Python standard library only: nothing to pip install.

Password: app.py passes it with set_password() when you log in to COS3. For the
terminal test, the COSMOS_PASSWORD environment variable is used instead.

Terminal test:  python3 -m server.events.events      (prints events as they arrive)
"""

import base64
import itertools
import json
import os
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone

from server.settings import COSMOS_API_URL, COSMOS_AUTH_URL, COSMOS_URL

COSMOS_PASSWORD = os.environ.get("COSMOS_PASSWORD", "")
COSMOS_SCOPE = "DEFAULT"
LINK = os.environ.get("COSMOS_LINK", "DEBUG")   # Target suffix: DEBUG or RADIO
TIMEOUT_S = 15

DEFAULT_LOOKBACK_S = 24 * 3600   # Default start: 24 h before the server started
MAX_EVENTS = 20000               # Events kept in memory (oldest dropped first)
POLL_S = 1.0                     # How often limits are read
RETRY_S = 5.0                    # Wait before reconnecting after an error
CABLE_TIMEOUT_S = 30             # COSMOS pings every few seconds; silence this long = reconnect

# --- Sources ---------------------------------------------------------------------------

FLIGHT_TARGET = f"CFS_{LINK}"
FLIGHT_PACKET = "CFE_EVS_PACKET"     # One packet = one event
EVS_HK_PACKET = "CFE_EVS_TLMPKT"     # Event service counters
FLIGHT_STREAM_KEY = f"DECOM__TLM__{FLIGHT_TARGET}__{FLIGHT_PACKET}__CONVERTED"

# Severity scale shared by all sources, lowest to highest
SEVERITIES = ["debug", "info", "warning", "error", "critical"]

FLIGHT_SEVERITY = {          # cFE EVS event types
    "DEBUG": "debug",
    "INFORMATION": "info",
    "ERROR": "error",
    "CRITICAL": "critical",
}
FLIGHT_SEVERITY_BY_NUMBER = {1: "debug", 2: "info", 3: "error", 4: "critical"}

GROUND_SEVERITY = {          # COSMOS log levels
    "DEBUG": "debug",
    "INFO": "info",
    "WARN": "warning",
    "ERROR": "error",
    "FATAL": "critical",
}

LIMITS_SEVERITY = {          # New limits state of the item
    "GREEN": "info", "GREEN_LOW": "info", "GREEN_HIGH": "info", "BLUE": "info",
    "YELLOW": "warning", "YELLOW_LOW": "warning", "YELLOW_HIGH": "warning",
    "RED": "error", "RED_LOW": "error", "RED_HIGH": "error",
}

# --- COSMOS JSON API -------------------------------------------------------------------

_token = None
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # Never proxy COSMOS


def _post(url, body, headers=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    with _opener.open(req, timeout=TIMEOUT_S) as resp:
        return resp.read().decode()


def set_password(password):
    """Called by app.py after a successful COS3 login, so no environment variable is needed."""
    global COSMOS_PASSWORD, _token
    COSMOS_PASSWORD = password
    _token = None              # Log in again with the new password on the next request


def _login():
    """COSMOS 5/6 expect {"token": <password>}."""
    global _token
    if not COSMOS_PASSWORD:
        raise RuntimeError("Log in to COSMOS first.")
    _token = _post(COSMOS_AUTH_URL, {"token": COSMOS_PASSWORD}).strip()
    return _token


def _call(method, *params, **kwargs):
    """One JSON-RPC call. Logs in first, and once more if the token expired."""
    for attempt in range(2):
        if _token is None:
            _login()
        body = {"jsonrpc": "2.0", "method": method, "params": list(params), "id": 1,
                "keyword_params": {"scope": COSMOS_SCOPE, **kwargs}}
        try:
            reply = json.loads(_post(COSMOS_API_URL, body, {"Authorization": _token}))
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                _login()
                continue
            raise
        if "error" in reply:
            msg = reply["error"].get("message", "")
            if ("Password is invalid" in msg or "Token is required" in msg) and attempt == 0:
                _login()
                continue
            raise RuntimeError(f"COSMOS error in {method}: {msg}")
        return reply["result"]

# --- Minimal WebSocket client (RFC 6455, text messages only) ----------------------------


class _WebSocket:
    """Just enough WebSocket for the COSMOS cable: connect, send text, receive text.
    Answers pings itself; raises ConnectionError when the server closes."""

    def __init__(self, url, timeout):
        parts = urllib.parse.urlsplit(url)
        self.host = parts.hostname
        self.port = parts.port or 80
        self.path = parts.path + (f"?{parts.query}" if parts.query else "")
        self.origin = f"http://{self.host}:{self.port}"
        self.timeout = timeout
        self.sock = None
        self.buffer = b""

    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Origin: {self.origin}\r\n"
            "\r\n"
        )
        self.sock.sendall(request.encode())
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("Closed during WebSocket handshake")
            self.buffer += chunk
        header, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        status = header.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101 " not in status + " ":
            raise ConnectionError(f"WebSocket refused: {status}")

    def close(self):
        if self.sock:
            try:
                self._send_frame(0x8, b"")
            except OSError:
                pass
            self.sock.close()
            self.sock = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    def send(self, text):
        self._send_frame(0x1, text.encode())

    def _send_frame(self, opcode, payload):
        """Client frames must be masked (RFC 6455)."""
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def _read(self, n):
        while len(self.buffer) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("WebSocket closed by COSMOS")
            self.buffer += chunk
        data, self.buffer = self.buffer[:n], self.buffer[n:]
        return data

    def recv(self):
        """Next complete text message (joins fragments, answers pings)."""
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:                       # Close
                raise ConnectionError("WebSocket closed by COSMOS")
            if opcode == 0x9:                       # Ping -> pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:                       # Pong
                continue
            parts.append(payload)                   # Text (0x1) or continuation (0x0)
            if fin:
                return b"".join(parts).decode(errors="replace")


def _cable_url(token):
    """COSMOS streaming endpoint (ActionCable), authenticated by the same token."""
    ws_base = COSMOS_URL.replace("https://", "wss://").replace("http://", "ws://")
    query = urllib.parse.urlencode({"scope": COSMOS_SCOPE, "authorization": token})
    return f"{ws_base}/openc3-api/cable?{query}"


class _Restart(Exception):
    """The start time changed: reconnect from the new one."""


def _cable_session(source, identifier, after_confirm, on_data, gen):
    """Connect, subscribe to one COSMOS channel, and pass every data batch to on_data.
    Returns only by raising (connection lost, start time changed...)."""
    global _token
    token = _token or _login()
    identifier = json.dumps(identifier)
    with _WebSocket(_cable_url(token), CABLE_TIMEOUT_S) as ws:
        ws.send(json.dumps({"command": "subscribe", "identifier": identifier}))
        while True:
            if gen != _generation:
                raise _Restart()
            data = json.loads(ws.recv())
            kind = data.get("type")
            if kind in ("welcome", "ping"):
                continue
            if kind == "confirm_subscription":
                _set_status(source)
                if after_confirm:
                    after_confirm(ws, identifier, token)
                continue
            if kind == "reject_subscription":
                raise ConnectionError(f"COSMOS rejected the {source} subscription")
            if kind == "disconnect":
                if data.get("reason") == "unauthorized":
                    _token = None          # Log in again on the next attempt
                raise ConnectionError(f"COSMOS disconnected: {data.get('reason')}")
            batch = data.get("message")
            if isinstance(batch, str):
                batch = json.loads(batch)
            if isinstance(batch, dict):
                if "error" in batch:
                    raise ConnectionError(f"COSMOS stream error: {batch['error']}")
                batch = [batch]
            for entry in batch or []:
                if isinstance(entry, str):
                    entry = json.loads(entry)
                on_data(entry, gen)

# --- Event store and start time ----------------------------------------------------------

_events = deque(maxlen=MAX_EVENTS)
_next_id = itertools.count(1)
_lock = threading.Lock()
_started = False
_start_ns = time.time_ns() - DEFAULT_LOOKBACK_S * 1_000_000_000
_generation = 0          # Changes with the start time; readers from an older one stop
_status = {   # Per source: is it working, and the last error if not
    "flight": {"ok": False, "error": "Not started"},
    "ground": {"ok": False, "error": "Not started"},
    "limits": {"ok": False, "error": "Not started"},
}
# Per source: time (ns) of the last event stored and the events at exactly that time,
# so a reconnection resumes where it stopped without storing anything twice
_last = {}


def _set_status(source, error=None):
    _status[source] = {"ok": error is None, "error": error}


def _to_ns(nanoseconds=None, iso=None):
    """Event time in nanoseconds since 1970 (UTC), from whichever field COSMOS gave."""
    try:
        if nanoseconds is not None:
            return int(nanoseconds)
        if iso:
            dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
            return int(dt.timestamp() * 1_000_000_000)
    except (ValueError, TypeError, OverflowError):
        pass
    return time.time_ns()


def _fmt_time(ns):
    """UTC time in the same format as COSMOS PACKET_TIMEFORMATTED (sorts as text too)."""
    dt = datetime.fromtimestamp(ns / 1e9, tz=timezone.utc)
    return dt.strftime("%Y/%m/%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def _add(gen, source, severity, ns, origin, message, event_id=None, details=None):
    """Store one event in the common format, unless it is a duplicate or out of range."""
    with _lock:
        if gen != _generation or ns < _start_ns:
            return
        key = (origin, event_id, message)
        last_ns, keys = _last.get(source, (None, set()))
        if last_ns is not None and ns < last_ns:
            return
        if ns == last_ns:
            if key in keys:
                return
            keys.add(key)
        else:
            _last[source] = (ns, {key})
        _events.append({
            "id": next(_next_id),          # Increasing; the page asks for id > since
            "source": source,              # flight | ground | limits
            "severity": severity,          # debug | info | warning | error | critical
            "time": _fmt_time(ns),         # "YYYY/MM/DD HH:MM:SS.mmm" UTC
            "origin": origin,              # Flight app, COSMOS microservice, or TARGET PACKET ITEM
            "event_id": event_id,          # cFE event ID (flight only)
            "message": message,
            "details": details or {},      # Source-specific extra fields
        })


def _resume_ns(source):
    """Where a (re)connection starts: the start time, or the last event already stored."""
    with _lock:
        last_ns = _last.get(source, (None,))[0]
        return max(_start_ns, last_ns or 0)

# --- Flight events (cFE EVS) -------------------------------------------------------------


def _item(pkt, name):
    """Converted value if COSMOS sent one (NAME__C), otherwise the value as sent."""
    return pkt.get(f"{name}__C", pkt.get(name))


def _flight_severity(value):
    if isinstance(value, (int, float)):
        return FLIGHT_SEVERITY_BY_NUMBER.get(int(value), "info")
    return FLIGHT_SEVERITY.get(str(value).upper(), "info")


def _add_flight(pkt, gen):
    if pkt.get("__type") not in (None, "PACKET"):
        return
    event_type = _item(pkt, "PACKETID_EVENTTYPE")
    _add(
        gen,
        source="flight",
        severity=_flight_severity(event_type),
        ns=_to_ns(pkt.get("__time", pkt.get("time"))),
        origin=_item(pkt, "PACKETID_APPNAME"),
        message=_item(pkt, "MESSAGE"),
        event_id=_item(pkt, "PACKETID_EVENTID"),
        details={
            "event_type": event_type,
            "spacecraft_id": _item(pkt, "PACKETID_SPACECRAFTID"),
            "processor_id": _item(pkt, "PACKETID_PROCESSORID"),
            "target": FLIGHT_TARGET,
        },
    )


def _flight_loop():
    """StreamingChannel: every event packet since the start time (from the COSMOS logs),
    then live."""
    while True:
        gen = _generation
        try:
            start = _resume_ns("flight")

            def add_stream(ws, identifier, token):
                ws.send(json.dumps({"command": "message", "identifier": identifier, "data": json.dumps({
                    "action": "add", "scope": COSMOS_SCOPE, "token": token,
                    "packets": [FLIGHT_STREAM_KEY], "start_time": start, "end_time": None,
                })}))

            _cable_session("flight", {"channel": "StreamingChannel", "scope": COSMOS_SCOPE},
                           add_stream, _add_flight, gen)
        except _Restart:
            continue
        except Exception as err:   # COSMOS down, bad password, target not loaded...
            _set_status("flight", f"{type(err).__name__}: {err}")
            time.sleep(RETRY_S)

# --- Limits events -----------------------------------------------------------------------


def _add_limits(event, gen):
    if event.get("type") != "LIMITS_CHANGE":
        return    # Limits set changes and enable/disable are not item events
    new_state = event.get("new_limits_state")
    target, packet, item = event.get("target_name"), event.get("packet_name"), event.get("item_name")
    _add(
        gen,
        source="limits",
        severity=LIMITS_SEVERITY.get(str(new_state).upper(), "warning"),
        ns=_to_ns(event.get("time_nsec")),
        origin=f"{target} {packet} {item}",
        message=event.get("message") or f"{target} {packet} {item} changed to {new_state}",
        details={
            "target": target, "packet": packet, "item": item,
            "old_state": event.get("old_limits_state"), "new_state": new_state,
        },
    )


def _limits_loop():
    """get_limits_events from an offset. COSMOS offsets are Redis stream ids, which begin
    with a time in milliseconds, so "<start ms>-0" means "from the start time"."""
    while True:
        gen = _generation
        offset = f"{_resume_ns('limits') // 1_000_000}-0"
        try:
            while gen == _generation:
                events = _call("get_limits_events", offset, count=1000)
                _set_status("limits")
                for off, event in events or []:
                    offset = off
                    _add_limits(event, gen)
                if not events or len(events) < 1000:
                    time.sleep(POLL_S)
        except Exception as err:
            _set_status("limits", f"{type(err).__name__}: {err}")
            time.sleep(RETRY_S)

# --- Ground messages (COSMOS log messages) -----------------------------------------------


def _add_ground(msg, gen):
    level = str(msg.get("level", "INFO")).upper()
    _add(
        gen,
        source="ground",
        severity=GROUND_SEVERITY.get(level, "info"),
        ns=_to_ns(nanoseconds=msg.get("time"), iso=msg.get("@timestamp")),
        origin=msg.get("microservice_name") or msg.get("container_name") or "COSMOS",
        message=msg.get("message", ""),
        details={"level": level, "type": msg.get("type"), "user": msg.get("user")},
    )


def _ground_loop():
    """MessagesChannel from the start time: the same messages as CmdTlmServer Log Messages."""
    while True:
        gen = _generation
        try:
            identifier = {"channel": "MessagesChannel", "scope": COSMOS_SCOPE,
                          "start_time": _resume_ns("ground")}
            _cable_session("ground", identifier, None, _add_ground, gen)
        except _Restart:
            continue
        except Exception as err:   # COSMOS down, token expired, network error...
            _set_status("ground", f"{type(err).__name__}: {err}")
            time.sleep(RETRY_S)

# --- Public functions (used by the /api/events routes) -------------------------------------


def start():
    """Start the background readers once. Safe to call on every request."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    for loop in (_flight_loop, _limits_loop, _ground_loop):
        threading.Thread(target=loop, daemon=True).start()


def set_start_time(ns):
    """Read every source again from this time (nanoseconds since 1970, UTC).
    Clears the events in memory; the readers reconnect within a few seconds."""
    global _start_ns, _generation
    ns = int(ns)
    if ns > time.time_ns():
        raise ValueError("The start time can't be in the future.")
    with _lock:
        _start_ns = ns
        _generation += 1
        _events.clear()
        _last.clear()
    start()


def get_events(since=0, sources=None, min_severity=None, limit=None):
    """Events newer than id `since`, in the order they were received.

    sources       e.g. ["flight", "limits"]; None = all
    min_severity  e.g. "warning" keeps warning, error and critical; None = all
    """
    start()
    floor = SEVERITIES.index(min_severity) if min_severity in SEVERITIES else 0
    with _lock:
        rows = [e for e in _events
                if e["id"] > since
                and (not sources or e["source"] in sources)
                and SEVERITIES.index(e["severity"]) >= floor]
        last_id = _events[-1]["id"] if _events else since
        start_ns, generation = _start_ns, _generation
    return {
        "events": rows[-limit:] if limit else rows,
        "last_id": last_id,          # Send back as `since` on the next request
        "start_time": _fmt_time(start_ns),
        "start_ns": start_ns,
        "generation": generation,    # Changes when the start time changes
        "sources": dict(_status),    # Lets the page show "ground source unavailable"
        "severities": SEVERITIES,
    }


def get_evs_status():
    """Counters of the flight event service (CFE_EVS_TLMPKT), e.g. to spot lost events:
    if MESSAGESENDCOUNTER rose by 5 but only 3 flight events arrived, 2 were lost."""
    packet = _call("get_tlm_packet", FLIGHT_TARGET, EVS_HK_PACKET)
    v = {name: value for name, value, _limit in packet}
    return {
        "target": FLIGHT_TARGET,
        "packet": EVS_HK_PACKET,
        "last_update": v.get("PACKET_TIMEFORMATTED"),
        "sent": v.get("MESSAGESENDCOUNTER"),
        "truncated": v.get("MESSAGETRUNCCOUNTER"),
        "unregistered_apps": v.get("UNREGISTEREDAPPCOUNTER"),
        "log_full": v.get("LOGFULLFLAG"),
        "log_overflows": v.get("LOGOVERFLOWCOUNTER"),
        "log_enabled": v.get("LOGENABLED"),
        "command_count": v.get("COMMANDCOUNTER"),
        "command_error_count": v.get("COMMANDERRCOUNTER"),
    }


if __name__ == "__main__":
    # Terminal test: prints every new event, and the source status every 10 s
    last, tick = 0, 0
    try:
        print(json.dumps(get_evs_status(), indent=2))
    except Exception as err:
        print("EVS counters unavailable:", err)
    while True:
        data = get_events(since=last)
        for e in data["events"]:
            print(f'{e["time"]}  {e["source"]:<6} {e["severity"]:<8} {e["origin"]}: {e["message"]}')
        last = data["last_id"]
        tick += 1
        if tick % 10 == 0:
            print("sources:", data["sources"], "from", data["start_time"])
        time.sleep(1)