#!/usr/bin/env python3
"""Single-client Snapcast stream validation. Run --self-test before live use."""
import argparse
import contextlib
import getpass
import hashlib
import hmac
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import stat
import struct
import tempfile
from threading import Thread
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


def pcm_chunk(rate, bits, duration_ms=20):
    if bits not in (16, 24, 32) or rate not in (44100, 48000, 88200, 96000, 176400, 192000) or rate * duration_ms % 1000:
        raise ValueError("Unsupported source format")
    frames = rate * duration_ms // 1000
    full_scale = (1 << (bits - 1)) - 1
    pack = "<h" if bits == 16 else "<i"
    return b"".join(struct.pack(pack, round(full_scale * 0.001 * math.sin(2 * math.pi * 1000 * i / rate)))
                    + struct.pack(pack, 0) for i in range(frames))


def paced_send(connection, chunk, cycles, clock=time.monotonic, sleep=time.sleep, guard=None):
    start = clock()
    for index in range(cycles):
        sleep(max(0, start + index * 0.02 - clock()))
        if guard and index % 50 == 0:
            guard()
        connection.sendall(chunk)


def source_uri(args, name):
    return (f"tcp://0.0.0.0:{args.source_port}?name={name}"
            f"&sampleformat={args.rate}:{args.bits}:2&codec={args.codec}&chunk_ms=20")


def airplay_stream(status, stream_id):
    stream = next((s for s in status["streams"] if s["id"] == stream_id), None)
    if stream is None:
        raise RuntimeError("Selected AirPlay stream is absent")
    uri = stream.get("uri", {})
    if isinstance(uri, dict):
        raw = uri.get("raw", "")
        query = uri.get("query", {})
        scheme = uri.get("scheme") or urlparse(raw).scheme
    else:
        raw = uri
        query = {}
        scheme = urlparse(raw).scheme
    if scheme != "airplay":
        raise RuntimeError("Selected stream is not AirPlay")
    if isinstance(query, str):
        query = parse_qs(query)
    if not query:
        query = parse_qs(urlparse(raw).query)
    def field(name):
        value = query.get(name)
        return value[0] if isinstance(value, list) else value
    sampleformat = field("sampleformat")
    if sampleformat not in ("44100:16:2", "48000:24:2") or field("codec") != "flac":
        raise RuntimeError("AirPlay transport must use a verified stereo FLAC format")
    rate, bits = map(int, sampleformat.split(":")[:2])
    state = stream.get("status")
    return state if state in ("playing", "idle") else "unknown", rate, bits


def transition_format(index):
    rates = (44100, 48000, 88200, 96000, 176400, 192000)
    bits = (16, 24, 32)
    pair = (index // 2) % (len(rates) * len(bits))
    return rates[pair // len(bits)], bits[pair % len(bits)], "pcm" if index % 2 == 0 else "flac"


class Diagnostics:
    network_lines = {f"net {kind}={state}" for kind, states in {
        "boot": ("wifi", "ethernet"),
        "wifi": ("waiting-ip", "ip-ready", "ip-lost"),
        "eth": ("waiting-ip", "link-up", "link-down", "ip-ready", "ip-lost"),
    }.items() for state in states}
    reconnect_lines = {f"socket reconnect={reason}" for reason in (
        "wifi-change", "eth-change", "peer-stale", "player-stall",
        "decoder-stop", "peer-close", "parse-error")}
    fields = ("codec", "rx_bytes", "chunks", "received_frames", "decoded_frames",
              "written_frames", "last_msg_ms", "last_tcp_ms", "last_audio_ms",
              "decoder_progress", "player_progress", "queue_occupancy",
              "queue_ms", "queue_hwm_ms", "buffer_ms", "time_error_us", "last_time_error_us",
              "correction", "underruns",
              "resyncs", "resync_dropped_frames", "reconnects", "heap", "largest", "heap_free",
              "heap_largest", "errors", "decode_errors", "queue_drops",
              "dma_underruns", "dma_zero_scheduled", "transmitted_frames",
              "queue_pauses", "task_count", "tasks", "flac_timestamp_warnings",
              "sync_write_failures", "event_overflow")

    def __init__(self, serial_port, clock=time.monotonic):
        self.serial_port = serial_port
        self.clock = clock
        self.pending = b""
        self.last = {}
        self.player = None  # One complete player UART record, with a shared timestamp.
        self.reboots = 0
        self.reboot_markers = 0
        self.overrun = False
        self.stale_pending_progress = False
        self.events = {"connect_failed": 0, "connected": 0, "peer_stale": 0}
        self.network_events = {line: 0 for line in self.network_lines}
        self.reconnect_reasons = {line: 0 for line in self.reconnect_lines}
        self.connect_failures_at = []
        self.connected_at = []
        self.no_data_observations = 0
        self.typed_events = []

    def poll(self):
        available = self.serial_port.in_waiting
        if available > 4096:
            self.overrun = True
            available = 4096
        if not available:
            return
        combined = self.pending + self.serial_port.read(available)
        if len(combined) > 4096:
            self.overrun = True
        self.pending = combined[-4096:]
        *lines, self.pending = self.pending.split(b"\n")
        for index, line in enumerate(lines):
            text = line.decode(errors="replace")  # pending bounds each line to 4096 bytes.
            if text in self.network_events:
                self.network_events[text] += 1
                if text.startswith("net boot="):
                    self.reboots += 1
            if text in self.reconnect_reasons:
                self.reconnect_reasons[text] += 1
            if re.search(r"\brst:0x[0-9a-fA-F]+\b|ESP-ROM:|Rebooting system", text):
                self.reboots += 1
                self.reboot_markers += 1
            if "Connect attempt failed (" in text:
                self.events["connect_failed"] += 1
                self.connect_failures_at.append(self.clock())
            if "Connection established" in text:
                self.events["connected"] += 1
                self.connected_at.append(self.clock())
            if "Snapserver peer stale for " in text:
                self.events["peer_stale"] += 1
            if text in self.network_events or text in self.reconnect_reasons:
                self.typed_events.append((self.clock(), text))
            if index == 0 and self.stale_pending_progress:
                self.stale_pending_progress = False
                continue
            format_match = re.search(r"\bfmt=(\d{4,6}:(?:16|24|32):[12])\b", text)
            if format_match:
                self.last["fmt"] = (self.clock(), format_match.group(1))
                codec_match = re.search(r"\bcodec=(\d+)\b", text)
                if codec_match and ("written_frames=" in text or "player_progress=" in text):
                    self.last["player_format"] = (self.clock(), int(codec_match.group(1)), format_match.group(1))
            reason = re.search(r"\blast_resync_reason=([a-z-]+)\b", text)
            if reason:
                self.last["last_resync_reason"] = (self.clock(), reason.group(1))
            for field in self.fields:
                match = re.search(rf"\b{field}=(-?\d+)\b", text)
                if match:
                    self.last[field] = (self.clock(), match.group(1))
            codec = re.search(r"\bcodec=(\d+)\b", text)
            decoder = re.search(r"\bdecoder_progress=(\d+)\b", text)
            written = re.search(r"\bwritten_frames=(\d+)\b", text)
            transmitted = re.search(r"\btransmitted_frames=(\d+)\b", text)
            generation = re.search(r"\bgeneration=(\d+)\b", text)
            if all((format_match, codec, decoder, written, transmitted)):
                self.player = (self.clock(), format_match.group(1), int(codec.group(1)),
                               (int(decoder.group(1)), int(written.group(1)), int(transmitted.group(1))),
                               int(generation.group(1)) if generation else None)
            ages = re.search(r"\blast_msg_ms=(\d+)\b.*\blast_tcp_ms=(\d+)\b", text)
            if ages and int(ages.group(1)) > 120000 and int(ages.group(2)) > 120000:
                self.no_data_observations += 1

    def summary(self):
        now = self.clock()
        return " ".join(f"{field}={self.last[field][1]}@{now - self.last[field][0]:.0f}s"
                        for field in ("fmt", *self.fields, "last_resync_reason") if field in self.last) or "progress=unavailable"

    def progress(self, names):
        return next(((name, *self.last[name]) for name in names if name in self.last), None)


class HttpsDiagnostics(Diagnostics):
    """Pinned, authenticated HTTPS source for the existing Diagnostics contract."""
    health_fields = {"rxBytes": "rx_bytes", "chunks": "chunks",
                     "flacTimestampWarnings": "flac_timestamp_warnings",
                     "lastMessageMs": "last_msg_ms", "lastTcpMs": "last_tcp_ms",
                     "lastAudioMs": "last_audio_ms", "reconnects": "reconnects",
                     "heap": "heap_free", "largest": "heap_largest"}
    player_fields = {"bufferMs": "buffer_ms", "decodedFrames": "decoded_frames",
                     "writtenFrames": "written_frames", "transmittedFrames": "transmitted_frames",
                     "queueDrops": "queue_drops", "resyncDroppedFrames": "resync_dropped_frames",
                     "resyncs": "resyncs", "queueMs": "queue_ms",
                     "queueHighMs": "queue_hwm_ms", "timeErrorUs": "time_error_us",
                     "correction": "correction", "queuePauses": "queue_pauses",
                     "dmaZeroScheduled": "dma_zero_scheduled", "dmaUnderruns": "dma_underruns",
                     "taskCount": "task_count", "heap": "heap", "largest": "largest"}
    event_lines = {
        "boot-wifi": "net boot=wifi", "boot-ethernet": "net boot=ethernet",
        **{f"wifi-{state}": f"net wifi={state}" for state in ("waiting-ip", "ip-ready", "ip-lost")},
        **{f"eth-{state}": f"net eth={state}" for state in
           ("waiting-ip", "link-up", "link-down", "ip-ready", "ip-lost")},
        **{f"reconnect-{reason}": f"socket reconnect={reason}" for reason in
           ("wifi-change", "eth-change", "peer-stale", "player-stall",
            "decoder-stop", "peer-close", "parse-error")}}

    def __init__(self, url, fingerprint, password, clock=time.monotonic):
        super().__init__(None, clock)
        parsed = urlparse(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or
                parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("--device-url must be an HTTPS origin without credentials or path")
        self.host, self.port = parsed.hostname, parsed.port or 443
        authority = f"[{self.host}]" if ":" in self.host else self.host
        self.origin = f"https://{authority}{f':{self.port}' if self.port != 443 else ''}"
        self.fingerprint = fingerprint.lower().replace(":", "")
        if not re.fullmatch(r"[0-9a-f]{64}", self.fingerprint):
            raise ValueError("--fingerprint must be a SHA-256 certificate fingerprint")
        self.password = password
        self.cookie = None
        self.boot_id = self.sequence = self.sample_uptime = None
        self.sample_at = None
        self.health_sample = self.player_sample = None
        self.allow_unavailable = False

    def request(self, method, path, body=None, headers=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = HTTPSConnection(self.host, self.port,
                                     timeout=30 if path == "/api/login" else 5,
                                     context=context)
        try:
            connection.connect()
            actual = hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest()
            if not hmac.compare_digest(actual, self.fingerprint):
                raise RuntimeError("Device certificate fingerprint mismatch")
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            data = response.read(65537)
            if len(data) > 65536:
                raise RuntimeError("Device response exceeds diagnostic bound")
            return response.status, response.getheader("Set-Cookie"), data
        finally:
            connection.close()

    def login(self):
        status, _, page = self.request("GET", "/")
        if status != 200:
            raise RuntimeError(f"Device bootstrap unavailable ({status})")
        match = re.search(rb'const bootstrap = "([0-9a-f]{64})"', page)
        if not match:
            raise RuntimeError("Device bootstrap token unavailable")
        status, cookie, _ = self.request("POST", "/api/login", self.password,
                                          {"Origin": self.origin, "X-CSRF-Token": match.group(1).decode(),
                                           "Content-Type": "text/plain;charset=UTF-8"})
        if status != 200 or not cookie or not re.match(r"^sid=[0-9a-f]{64}(?:;|$)", cookie):
            raise RuntimeError(f"Device login failed ({status})")
        self.cookie = cookie.split(";", 1)[0]

    def poll(self):
        try:
            if self.cookie is None:
                self.login()
            status, _, body = self.request("GET", "/api/diagnostics", headers={"Cookie": self.cookie})
            if status == 401:
                self.login()
                status, _, body = self.request("GET", "/api/diagnostics", headers={"Cookie": self.cookie})
        except OSError as exc:
            if self.allow_unavailable:
                return
            raise RuntimeError(f"Device diagnostics unreachable: {type(exc).__name__}") from exc
        if status != 200:
            raise RuntimeError(f"Device diagnostics unavailable ({status})")
        try:
            sample = json.loads(body)
            self.accept_sample(sample)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("Invalid device diagnostics response") from exc

    def accept_sample(self, sample):
        now = self.clock()
        boot, uptime, sequence = (int(sample[key]) for key in ("bootId", "uptimeMs", "sequence"))
        events = sample["events"]
        if uptime < 0 or sequence < 0 or not isinstance(events, list):
            raise ValueError("Invalid diagnostic metadata")
        if self.boot_id is not None and boot != self.boot_id:
            if int(sample["overflow"]) > 0:
                raise RuntimeError("Device diagnostic event history gap after reboot")
            self.reboots += 1
            self.reboot_markers += 1
            self.last.clear()
            self.player = None
            self.sequence = self.health_sample = self.player_sample = None
            self.sample_uptime = self.sample_at = None
        elif self.sample_uptime is not None:
            if uptime < self.sample_uptime or (uptime == self.sample_uptime and now - self.sample_at > 3):
                raise RuntimeError("Stale or regressed device diagnostics")
        self.boot_id, self.sample_uptime, self.sample_at = boot, uptime, now
        self.last["sync_write_failures"] = (now, int(sample["syncWriteFailures"]))
        self.last["event_overflow"] = (now, int(sample["overflow"]))
        first = int(events[0]["sequence"]) if events else sequence + 1
        if (self.sequence is not None and (sequence < self.sequence or first > self.sequence + 1)):
            raise RuntimeError("Device diagnostic event history gap")
        prior = self.sequence if self.sequence is not None else first - 1
        for event in events:
            number = int(event["sequence"])
            if number <= prior:
                continue
            if number != prior + 1:
                raise RuntimeError("Device diagnostic event history gap")
            name = event["name"]
            # Match UART observation time: fault checks bracket the operator's action.
            when = now
            line = self.event_lines.get(name)
            if line in self.network_events:
                self.network_events[line] += 1
                if name.startswith("boot-") and self.sequence is None:
                    self.reboots += 1
            if line in self.reconnect_reasons:
                self.reconnect_reasons[line] += 1
            if line:
                self.typed_events.append((when, line))
            if name == "connected":
                self.events["connected"] += 1
                self.connected_at.append(when)
            elif name == "connect-failed":
                self.events["connect_failed"] += 1
                self.connect_failures_at.append(when)
            elif name == "peer-stale":
                self.events["peer_stale"] += 1
            prior = number
        if events and int(events[-1]["sequence"]) != sequence:
            raise ValueError("Incomplete event sequence")
        self.sequence = sequence
        for section, age_key, marker_name, fields in (
                (sample["health"], "healthAgeMs", "health_sample", self.health_fields),
                (sample["player"], "playerAgeMs", "player_sample", self.player_fields)):
            age = int(sample[age_key])
            if age < 0:
                continue
            if age > (90000 if age_key == "healthAgeMs" else 35000):
                raise RuntimeError(f"Stale device {age_key} sample")
            marker = uptime - age
            if marker == getattr(self, marker_name):
                continue
            if marker < 0:
                raise ValueError("Invalid sample age")
            setattr(self, marker_name, marker)
            when = now - age / 1000
            for source, target in fields.items():
                self.last[target] = (when, int(section[source]))
            if age_key == "healthAgeMs":
                if int(section["lastMessageMs"]) > 120000 and int(section["lastTcpMs"]) > 120000:
                    self.no_data_observations += 1
            else:
                fmt = f'{int(section["rate"])}:{int(section["bits"])}:{int(section["channels"])}'
                codec = int(section["codec"])
                self.last.update({"fmt": (when, fmt), "codec": (when, codec),
                                  "player_format": (when, codec, fmt),
                                  "decoder_progress": (when, int(section["decodedFrames"])),
                                  "player_progress": (when, int(section["writtenFrames"])),
                                  "last_time_error_us": (when, int(section["timeErrorUs"])),
                                  "underruns": (when, int(section["dmaUnderruns"]))})
                self.player = (when, fmt, codec,
                               (int(section["decodedFrames"]), int(section["writtenFrames"]),
                                int(section["transmittedFrames"])), int(section["generation"]))


def network_recovery_cycle(session, args, sleep, operator, clock=time.monotonic,
                           diagnostics=None, report=print):
    """Observe an externally applied fault on an already playing test client."""
    if session.journal.exists():
        raise RuntimeError(f"Recover the previous session first: {session.journal}")
    if diagnostics is None:
        raise RuntimeError("Network recovery requires board serial diagnostics")
    initial = session.client_group(session.status())
    if initial is None or [c["id"] for c in initial["clients"]] != [args.client_id]:
        raise RuntimeError("Selected client must be in a single-client group")
    group_id, stream_id = initial["id"], initial["stream_id"]
    diagnostics.poll()
    if diagnostics.overrun:
        raise RuntimeError("Serial backlog exceeds diagnostic bound")
    preflight_reboots = diagnostics.reboots
    preflight = {"decoder": diagnostics.progress(("decoded_frames", "decoder_progress")),
                 "playback": diagnostics.progress(("written_frames", "player_progress")),
                 "transmitted": diagnostics.progress(("transmitted_frames",))}
    if any(value is None for value in preflight.values()):
        raise RuntimeError("Missing board progress diagnostics before fault")
    for _ in range(3):
        sleep(1)
        diagnostics.poll()
        if diagnostics.overrun or diagnostics.reboots != preflight_reboots:
            raise RuntimeError("Serial overrun or board reboot before network fault")
        if all((current := diagnostics.last.get(value[0])) and int(current[1]) > int(value[2])
               for value in preflight.values()):
            break
    else:
        raise RuntimeError("Selected client was not playing before network fault")
    reboots = diagnostics.reboots
    before = dict(diagnostics.events)
    failure_start = len(diagnostics.connect_failures_at)
    connection_start = len(diagnostics.connected_at)
    no_data_before = diagnostics.no_data_observations
    silent_rx = diagnostics.last.get("rx_bytes")
    if args.fault == "silent-peer" and silent_rx is None:
        raise RuntimeError("Missing received-byte diagnostics before silent peer")
    try:
        operator("start", args.fault)
        started = clock()
        report(f"fault={args.fault} phase=fault_started group={group_id} stream={stream_id}")
        next_report = started
        while (clock() - started < args.duration or
               (args.fault == "server-outage" and
                diagnostics.events["connect_failed"] - before["connect_failed"] < 10) or
               (args.fault == "silent-peer" and
                (len(diagnostics.connected_at) == connection_start or
                 clock() - diagnostics.connected_at[connection_start] < args.duration))):
            if clock() - started >= args.duration + 300:
                raise RuntimeError("Fault observation exceeded duration plus 300s without required evidence")
            sleep(1)
            diagnostics.poll()
            if diagnostics.overrun or diagnostics.reboots != reboots:
                raise RuntimeError("Serial overrun or board reboot during network fault")
            if args.fault == "server-outage" and diagnostics.events["connected"] > before["connected"]:
                raise RuntimeError("Board connected during claimed server outage")
            if args.fault == "silent-peer":
                rx = diagnostics.last.get("rx_bytes")
                if rx and int(rx[1]) != int(silent_rx[1]):
                    raise RuntimeError("Board received bytes during claimed silent-peer fault")
            if clock() >= next_report:
                report(f"fault={args.fault} elapsed_s={clock() - started:.0f} "
                       f"connect_failures={diagnostics.events['connect_failed'] - before['connect_failed']} "
                       f"peer_stale={diagnostics.events['peer_stale'] - before['peer_stale']} "
                       f"{diagnostics.summary()}")
                next_report = clock() + 10
        if args.fault == "silent-peer":
            if diagnostics.events["connected"] <= before["connected"]:
                raise RuntimeError("No established connection to the silent test peer observed")
            if diagnostics.events["peer_stale"] <= before["peer_stale"]:
                raise RuntimeError("No stale-peer reconnect observed")
            if diagnostics.no_data_observations <= no_data_before:
                raise RuntimeError("Silent peer did not cross the 120s no-data grace window")
        else:
            attempts = diagnostics.connect_failures_at[failure_start:]
            if max(b - a for a, b in zip([started, *attempts], [*attempts, clock()])) > 90:
                raise RuntimeError("Server reconnect backoff exceeded 90s during outage")
    finally:
        operator("restore", args.fault)
    diagnostics.poll()
    restored = clock()
    baselines = {"decoder": diagnostics.progress(("decoded_frames", "decoder_progress")),
                 "playback": diagnostics.progress(("written_frames", "player_progress")),
                 "transmitted": diagnostics.progress(("transmitted_frames",))}
    advanced = set()
    while clock() - restored < 10:
        sleep(1)
        diagnostics.poll()
        if diagnostics.overrun or diagnostics.reboots != reboots:
            raise RuntimeError("Serial overrun or board reboot during network recovery")
        for family, baseline in baselines.items():
            if baseline is None:
                continue
            key, _, first = baseline
            current = diagnostics.last.get(key)
            if current and int(current[1]) < int(first):
                raise RuntimeError(f"{family} progress counter reset during network recovery")
            if current and current[0] >= restored and int(current[1]) > int(first):
                advanced.add(family)
        if len(advanced) == len(baselines):
            break
    if any(value is None for value in baselines.values()):
        raise RuntimeError("Missing board decoder, playback or transmitted progress diagnostics")
    if len(advanced) != len(baselines):
        missing = [family for family in baselines if family not in advanced]
        raise RuntimeError(f"Board {', '.join(missing)} did not progress within 10s of network restoration")
    current = session.client_group(session.status())
    if (current is None or current["id"] != group_id or current["stream_id"] != stream_id or
            [c["id"] for c in current["clients"]] != [args.client_id]):
        raise RuntimeError("Selected client group changed during network recovery")
    report(f"fault={args.fault} phase=recovered playback_resume_s={clock() - restored:.1f} "
           f"connect_failures={diagnostics.events['connect_failed'] - before['connect_failed']} "
           f"peer_stale={diagnostics.events['peer_stale'] - before['peer_stale']}")


def typed_network_recovery_cycle(session, args, sleep, operator, clock=time.monotonic,
                                 diagnostics=None, report=print):
    """Observe operator-applied link, DHCP, boot and server restart faults."""
    if session.journal.exists():
        raise RuntimeError(f"Recover the previous session first: {session.journal}")
    if diagnostics is None:
        raise RuntimeError("Network recovery requires board serial diagnostics")
    group = session.client_group(session.status())
    if group is None or [client["id"] for client in group["clients"]] != [args.client_id]:
        raise RuntimeError("Selected client must be in a single-client group")
    group_id, stream_id = group["id"], group["stream_id"]
    boot = args.fault == "ethernet-no-cable-boot"
    dhcp = args.fault in ("wifi-dhcp", "ethernet-dhcp")
    diagnostics.poll()
    if diagnostics.overrun:
        raise RuntimeError("Serial backlog exceeds diagnostic bound")
    reboots = diagnostics.reboots
    markers = diagnostics.reboot_markers
    if not boot:
        initial = diagnostics.player
        initial_queue = diagnostics.last.get("queue_ms")
        if initial is None or initial_queue is None:
            raise RuntimeError("Missing fresh board player and queue diagnostics before fault")
        sleep(1)
        diagnostics.poll()
        if diagnostics.overrun or diagnostics.reboots != reboots:
            raise RuntimeError("Serial overrun or board reboot before network fault")
        current = diagnostics.player
        if (current is None or current[0] <= initial[0] or
                diagnostics.last["queue_ms"][0] <= initial_queue[0] or
                any(a <= b for a, b in zip(current[3], initial[3]))):
            raise RuntimeError("Selected client was not playing before network fault")
        queue_floor = max(1, int(diagnostics.last["queue_ms"][1]) // 2)  # Allow normal occupancy variation.
    else:
        queue_floor = args.recovery_queue_ms

    loss_events = {
        "wifi-disconnect": (("net wifi=ip-lost",), ("socket reconnect=wifi-change",)),
        "ethernet-no-cable-boot": (("net boot=ethernet",), ("net eth=link-down",),
                                   ("net eth=waiting-ip",)),
        "ethernet-cable": (("net eth=link-down",), ("socket reconnect=eth-change",)),
        "snapserver-restart": (("socket reconnect=peer-close", "socket reconnect=peer-stale"),),
    }
    ready_events = {
        "wifi-disconnect": ("net wifi=ip-ready",),
        "ethernet-no-cable-boot": ("net eth=link-up", "net eth=ip-ready"),
        "ethernet-cable": ("net eth=link-up", "net eth=ip-ready"),
        "snapserver-restart": (),
    }

    def require_events(groups, after):
        missing = [" or ".join(options) for options in groups
                   if not any(when >= after and value in options
                              for when, value in diagnostics.typed_events)]
        if missing:
            raise RuntimeError("Missing typed network event: " + ", ".join(missing))

    def poll():
        diagnostics.poll()
        boot_count = sum(when >= started and value == "net boot=ethernet"
                         for when, value in diagnostics.typed_events) if boot else 0
        if (diagnostics.overrun or boot_count > 1 or
                diagnostics.reboots > reboots + (3 if boot else 0) or
                diagnostics.reboot_markers > markers + (2 if boot else 0)):
            raise RuntimeError("Serial overrun or unexpected board reboot during network fault")

    dhcp_started = False
    try:
        if dhcp:
            # Renewal/address change is one operator action; IP need not drop.
            connection_start = len(diagnostics.connected_at)
            dhcp_started = True
            operator("start", args.fault)
            started = restored = clock()
            poll()  # Drain records produced during the operator action.
            baseline = diagnostics.player
        else:
            try:
                operator("start", args.fault)
                started = clock()
                deadline = started + args.duration
                while clock() < deadline:
                    sleep(min(1, deadline - clock()))
                    poll()
                if not getattr(diagnostics, "allow_unavailable", False):
                    require_events(loss_events[args.fault], started)
                    if boot and diagnostics.reboots < reboots + 1:
                        raise RuntimeError("Missing board reboot during no-cable boot")
                report(f"fault={args.fault} phase=observed duration_s={clock() - started:.0f} {diagnostics.summary()}")
            finally:
                operator("restore", args.fault)
            connection_start = len(diagnostics.connected_at)
            restored = clock()
            poll()
            if isinstance(diagnostics, HttpsDiagnostics):
                require_events(loss_events[args.fault], started)
                if boot and diagnostics.reboots < reboots + 1:
                    raise RuntimeError("Missing board reboot during no-cable boot")
            baseline = None if boot else diagnostics.player

        recovery_sample_after = clock()

        dhcp_events = (("net wifi=ip-ready",), ("socket reconnect=wifi-change",)) if args.fault == "wifi-dhcp" else (
            ("net eth=ip-ready",), ("socket reconnect=eth-change",))
        connected = moved = buffered = False
        while clock() - restored < 10:
            sleep(1)
            poll()
            if dhcp:
                ready = all(any(when >= started and value in options
                                for when, value in diagnostics.typed_events)
                            for options in dhcp_events)
                if not ready and clock() - started >= args.duration:
                    require_events(dhcp_events, started)
            else:
                ready = all(any(when >= restored and value == expected
                                for when, value in diagnostics.typed_events)
                            for expected in ready_events[args.fault])
            connected = any(when >= restored for when in diagnostics.connected_at[connection_start:])
            sample = diagnostics.player
            queue = diagnostics.last.get("queue_ms")
            if baseline is None and sample is not None and sample[0] > recovery_sample_after:
                baseline = sample
            moved = (sample is not None and baseline is not None and sample[0] > recovery_sample_after and
                     sample[0] > baseline[0] and
                     all(a > b for a, b in zip(sample[3], baseline[3])))
            buffered = queue is not None and queue[0] > recovery_sample_after and int(queue[1]) >= queue_floor
            if ready and connected and moved and buffered:
                break
        else:
            require_events(dhcp_events if dhcp else tuple((event,) for event in ready_events[args.fault]),
                           started if dhcp else restored)
            if not connected:
                raise RuntimeError("Missing fresh Snapserver connection after restoration")
            if not moved:
                raise RuntimeError("Board decoder, written and transmitted frames did not progress within 10s")
            raise RuntimeError("Board queue did not recover within 10s")
        current = session.client_group(session.status())
        if (current is None or current["id"] != group_id or current["stream_id"] != stream_id or
                [client["id"] for client in current["clients"]] != [args.client_id]):
            raise RuntimeError("Selected client group changed during network recovery")
        report(f"fault={args.fault} phase=recovered playback_resume_s={clock() - restored:.1f} "
               f"queue_ms={queue[1]} queue_target_ms={queue_floor} {diagnostics.summary()}")
    except BaseException:
        if dhcp and dhcp_started:
            operator("restore", args.fault)
        raise


def recovery_cycle(session, args, connect, sleep, clock=time.monotonic,
                   diagnostics=None, report=print):
    if session.journal.exists():
        raise RuntimeError(f"Recover the previous session first: {session.journal}")
    if diagnostics is None:
        raise RuntimeError("Recovery requires board serial progress diagnostics")
    diagnostics.poll()
    if diagnostics.overrun:
        raise RuntimeError("Serial backlog exceeds diagnostic bound")
    reboot_baseline = diagnostics.reboots
    source = SimpleNamespace(source_port=args.source_port, rate=44100, bits=16, codec="pcm")
    name = f"validation-{uuid4().hex[:12]}"
    started = clock()
    next_report = [started]
    last_report_phase = [None]
    sent_frames = [0]
    phase = [""]
    window = [None]
    assignment_at = [None]
    prior_generation = [None]
    metrics = {"decoder": ("decoded_frames", "decoder_progress"),
               "playback": ("written_frames", "player_progress")}

    def guard():
        group = session.client_group(session.status())
        if (group is None or group["id"] != json.loads(session.journal.read_text())["group_id"]
                or [c["id"] for c in group["clients"]] != [args.client_id]
                or group["stream_id"] != name):
            raise RuntimeError("Selected client group changed during recovery")
        diagnostics.poll()
        if diagnostics.overrun:
            raise RuntimeError("Serial backlog exceeds diagnostic bound")
        if diagnostics.reboots != reboot_baseline:
            raise RuntimeError("Board reboot detected during source recovery")
        now = clock()
        if window[0]:
            check = window[0]
            for family, names in metrics.items():
                baseline = check["baseline"][family]
                if baseline is None:
                    check["baseline"][family] = diagnostics.progress(names)
                    continue
                key, _, first = baseline
                current = diagnostics.last.get(key)
                if current is None:
                    continue
                observed_at, value = current
                if int(value) < int(first):
                    raise RuntimeError(f"{family} progress counter reset during recovery")
                if observed_at >= check["start"] and int(value) > int(first):
                    check["advanced"].add(family)
            if len(check["advanced"]) == 2 and now <= check["deadline"]:
                report(f"phase={phase[0]} playback_resume_s={now - check['start']:.1f}")
                window[0] = None
            elif now >= check["deadline"]:
                missing = [family for family in metrics if check["baseline"][family] is None]
                if missing:
                    raise RuntimeError(f"Missing board progress diagnostics: {', '.join(missing)}")
                raise RuntimeError(f"Board playback did not progress within 10s of {phase[0]}")
        if now >= next_report[0] or phase[0] != last_report_phase[0]:
            report(f"t={now - started:.0f}s phase={phase[0]} source_frames={sent_frames[0]} "
                   f"{diagnostics.summary() if diagnostics else 'progress=unavailable'}")
            next_report[0] = now + 10
            last_report_phase[0] = phase[0]

    def wait(seconds):
        deadline = clock() + seconds
        while clock() < deadline:
            sleep(min(1, deadline - clock()))
            guard()

    def idle_bound(seconds):
        started = clock()
        # The effective Snapserver buffer is global, and cannot be set in the
        # runner's source URI. Use the board's fresh effective value instead.
        observations = [diagnostics.last.get(key) for key in
                        ("buffer_ms", "queue_ms", "queue_hwm_ms")]
        if not all(observations) or any(started - item[0] > 2 for item in observations):
            raise RuntimeError("Missing fresh buffer and queue diagnostics before source idle")
        player = diagnostics.player
        if (player is None or player[0] <= assignment_at[0] or
                player[1:3] != ("44100:16:2", 1) or player[3][0] <= 0 or
                player[4] is None or player[4] == prior_generation[0] or
                any(item[0] < player[0] for item in observations)):
            raise RuntimeError("Missing new-generation PCM player diagnostics before source idle")
        buffer_ms, queue_ms, queue_hwm_ms = (int(item[1]) for item in observations)
        if buffer_ms <= 0 or min(queue_ms, queue_hwm_ms) < 0:
            raise RuntimeError("Invalid buffer and queue diagnostics before source idle")
        # Four seconds covers 1 Hz polling and delayed transport/DMA tail;
        # ten seconds remains the floor for ordinary server buffers.
        lock_seconds = max(10, math.ceil((buffer_ms + max(queue_ms, queue_hwm_ms)) / 1000) + 4)
        if lock_seconds > 30:
            raise RuntimeError(f"Unsupported source idle test setup: drain bound {lock_seconds}s exceeds 30s cap")
        if seconds < lock_seconds + 2:
            raise RuntimeError(f"Source idle is too short for {lock_seconds}s drain and post-lock evidence")
        report(f"idle_lock_deadline_s={lock_seconds} buffer_ms={buffer_ms} "
               f"queue_hwm_ms={queue_hwm_ms}")
        return lock_seconds

    def idle(seconds, lock_seconds):
        started = clock()
        deadline = started + seconds
        previous_time = started
        drain_candidate = None
        drained_decoder = None
        plateau_value = None
        plateau_samples = 0
        locked = False
        while clock() < deadline:
            sleep(min(1, deadline - clock()))
            guard()
            records = [diagnostics.last.get(key) for key in
                       ("queue_ms", "decoder_progress", "transmitted_frames")]
            if all(records):
                times = [record[0] for record in records]
                when = min(times)
                if when > previous_time and max(times) - when <= 1:
                    previous_time = when
                    queue, decoder, transmitted = (int(record[1]) for record in records)
                    if locked:
                        if queue != 0 or decoder != drained_decoder:
                            raise RuntimeError("Source resumed or late PCM arrived after source-idle output lock")
                        if transmitted != plateau_value:
                            raise RuntimeError("Board transmitted frames advanced during source idle")
                    elif queue != 0 or (drained_decoder is not None and decoder != drained_decoder):
                        drain_candidate = None
                        drained_decoder = None
                        plateau_samples = 0
                    elif drained_decoder is None:
                        if drain_candidate == decoder:
                            drained_decoder = decoder
                            plateau_value = transmitted
                        else:
                            drain_candidate = decoder
                    elif transmitted != plateau_value:
                        drain_candidate = decoder  # Delayed audio can still drain before lock.
                        drained_decoder = None
                        plateau_samples = 0
                    else:
                        plateau_samples += 1
                        if plateau_samples >= 2 and clock() - started >= lock_seconds:
                            locked = True
            if clock() - previous_time > 3:
                raise RuntimeError("Missing fresh output diagnostics during source idle")
            if clock() - started >= lock_seconds and not locked:
                raise RuntimeError(f"Missing initial output lock within {lock_seconds}s of source idle")
        if not locked:
            raise RuntimeError("Missing initial output lock during source idle")

    class CountedSource:
        def __init__(self, connection):
            self.connection = connection
        def sendall(self, data):
            self.connection.sendall(data)
            sent_frames[0] += len(data) // 4

    def stream(connection):
        diagnostics.poll()
        if diagnostics.overrun:
            raise RuntimeError("Serial backlog exceeds diagnostic bound")
        # Keep a split reboot marker; only its progress values are stale.
        diagnostics.stale_pending_progress = bool(diagnostics.pending)
        window[0] = {"start": clock(), "deadline": clock() + 10,
                     "baseline": {family: diagnostics.progress(names)
                                  for family, names in metrics.items()},
                     "advanced": set()}
        paced_send(CountedSource(connection), chunk, args.duration * 50,
                   clock=clock, sleep=sleep, guard=guard)
        while window[0]:
            sleep(min(1, max(0, window[0]["deadline"] - clock())))
            guard()

    try:
        # Drain any buffered UART data, then observe a new player record before
        # assigning the temporary stream. Format alone cannot identify a handoff.
        before = clock()
        while True:
            sleep(min(1, max(0, before + 3 - clock())))
            diagnostics.poll()
            if diagnostics.overrun or diagnostics.reboots != reboot_baseline:
                raise RuntimeError("Serial overrun or board reboot before recovery assignment")
            player = diagnostics.player
            if player and player[0] > before and player[4] is not None:
                prior_generation[0] = player[4]
                break
            if clock() >= before + 3:
                raise RuntimeError("Missing fresh player generation before recovery assignment")
        report("scope=source_idle,source_disconnect; network/server/silent_peer=untested")
        assignment_at[0] = clock()
        session.start(source_uri(source, name))
        chunk = pcm_chunk(44100, 16)
        phase[0] = "continuous"
        with connect() as connection:
            guard()
            stream(connection)
            lock_seconds = idle_bound(args.idle_seconds)
            phase[0] = "source_idle"
            guard()
            idle(args.idle_seconds, lock_seconds)  # Open source socket, no PCM bytes.
            phase[0] = "idle_resume"
            guard()
            stream(connection)
        phase[0] = "source_disconnected"
        guard()
        wait(args.starvation_seconds)
        phase[0] = "disconnect_resume"
        with connect() as connection:
            guard()
            stream(connection)
        guard()
        report(f"source_frames_total={sent_frames[0]}")
    finally:
        if session.journal.exists() and json.loads(session.journal.read_text()).get("temp_stream") == name:
            result = session.cleanup()
            report(result)
            if session.journal.exists():
                raise RuntimeError(result)


def record_transition_trend(trends, metrics):
    for key, value in metrics.items():
        trends[key].append(value)
    counts = trends["task_count"]
    if len(counts) >= 4 and all(value > counts[0] for value in counts[-3:]):
        raise RuntimeError("Board task count grew for three consecutive transition cycles")
    # ponytail: compare the same format 36 cycles apart after warmup; tune 4 KiB from board noise if needed.
    for key in ("heap", "largest"):
        values = trends[key]
        if (len(values) >= 73 and values[-1] <= values[-37] - 4096
                and values[-37] <= values[-73] - 4096):
            raise RuntimeError(f"Board {key} declined by at least 4096 bytes in two same-format periods")
    return " ".join(f"{key}={value} first={trends[key][0]} "
                    f"min={min(trends[key])} max={max(trends[key])}"
                    for key, value in metrics.items())


def formats_cycle(session, args, connect, sleep, clock=time.monotonic, diagnostics=None):
    if session.journal.exists():
        raise RuntimeError(f"Recover the previous session first: {session.journal}")
    if diagnostics is None:
        raise RuntimeError("Formats requires board serial diagnostics")
    diagnostics.poll()
    if diagnostics.overrun:
        raise RuntimeError("Serial backlog exceeds diagnostic bound")
    reboots = diagnostics.reboots
    name = f"validation-{uuid4().hex[:12]}"
    progress = {"decoder": ("decoded_frames", "decoder_progress"),
                "playback": ("written_frames", "player_progress"),
                "output": ("transmitted_frames",)}
    keys = ("transmitted_frames",)

    def poll():
        diagnostics.poll()
        if diagnostics.overrun:
            raise RuntimeError("Serial overrun during formats")
        if diagnostics.reboots != reboots:
            raise RuntimeError("Board reboot during formats")

    def guard_group():
        group = session.client_group(session.status())
        saved = json.loads(session.journal.read_text())
        if (group is None or group["id"] != saved["group_id"] or
                [client["id"] for client in group["clients"]] != [args.client_id] or
                group["stream_id"] != name):
            raise RuntimeError("Selected client group changed during formats")

    def check_warning(baseline):
        if int(diagnostics.last["flac_timestamp_warnings"][1]) != baseline:
            raise RuntimeError("FLAC timestamp warning counter changed during formats")

    preflight = clock()
    deadline = preflight + 35
    while True:
        poll()
        warning = diagnostics.last.get("flac_timestamp_warnings")
        if warning and warning[0] >= preflight:
            break
        if clock() >= deadline:
            raise RuntimeError("Missing fresh flac_timestamp_warnings before formats")
        sleep(min(1, deadline - clock()))
    warning_baseline = int(warning[1])

    try:
        session.start(source_uri(args, name))
        setup_time = clock()
        deadline = setup_time + 35
        while True:
            poll()
            check_warning(warning_baseline)
            if (all(key in diagnostics.last for key in keys) and
                    all(any(key in diagnostics.last for key in names)
                        for names in progress.values())):
                break
            if clock() >= deadline:
                missing = [key for key in keys if key not in diagnostics.last]
                missing += [family for family, names in progress.items()
                            if not any(key in diagnostics.last for key in names)]
                raise RuntimeError(f"Missing board diagnostics during formats: {', '.join(missing)}")
            sleep(min(1, deadline - clock()))
        baseline = {key: (value[0], int(value[1])) for key, value in diagnostics.last.items()
                    if key in keys or any(key in names for names in progress.values())}
        started = clock()
        expected_codec = 2 if args.codec == "flac" else 1
        expected_fmt = f"{args.rate}:{args.bits}:2"
        last_move = {family: started for family in progress}
        moved = set()
        matched_format = [False]

        def guard(check_stall=True):
            guard_group()
            poll()
            check_warning(warning_baseline)
            now = clock()
            player_format = diagnostics.last.get("player_format")
            if player_format and player_format[0] > started:
                if player_format[1:] == (expected_codec, expected_fmt):
                    matched_format[0] = True
                elif now - started >= 10:
                    field = "codec" if player_format[1] != expected_codec else "format"
                    raise RuntimeError(f"Board {field} did not match requested formats source")
            elif now - started >= 10:
                raise RuntimeError("Missing fresh board format during formats")
            for family, names in progress.items():
                key = next(name for name in names if name in baseline)
                current = diagnostics.last[key]
                value = int(current[1])
                if value < baseline[key][1]:
                    raise RuntimeError(f"{family} progress counter reset during formats")
                if value > baseline[key][1] and current[0] > baseline[key][0]:
                    moved.add(family)
                    last_move[family] = current[0]
                    baseline[key] = (current[0], value)
                if check_stall and now - last_move[family] >= 10:
                    raise RuntimeError(f"Board {family} progress stalled during formats")

        with connect() as connection:
            paced_send(connection, pcm_chunk(args.rate, args.bits), args.duration * 50,
                       clock=clock, sleep=sleep, guard=guard)
            guard()
            finished = clock()
            deadline = clock() + 35
            while (len(moved) != len(progress) or not matched_format[0] or
                   diagnostics.last["flac_timestamp_warnings"][0] <= finished):
                if clock() >= deadline:
                    missing = [family for family in progress if family not in moved]
                    if not matched_format[0]:
                        missing.append("player_format")
                    if diagnostics.last["flac_timestamp_warnings"][0] <= finished:
                        missing.append("flac_timestamp_warnings")
                    raise RuntimeError(f"Missing fresh board diagnostics during formats: {', '.join(missing)}")
                sleep(min(1, deadline - clock()))
                guard(check_stall=False)
    finally:
        if session.journal.exists() and json.loads(session.journal.read_text()).get("temp_stream") == name:
            result = session.cleanup()
            if session.journal.exists():
                raise RuntimeError(result)


def transition_cycle(session, args, index, connect, sleep, diagnostics=None,
                     clock=time.monotonic):
    if session.journal.exists():
        raise RuntimeError(f"Recover the previous session first: {session.journal}")
    if diagnostics is None:
        raise RuntimeError("Transitions require board serial diagnostics")
    diagnostics.poll()
    if diagnostics.overrun:
        raise RuntimeError("Serial backlog exceeds diagnostic bound")
    reboots = diagnostics.reboots
    started = clock()
    progress = {"decoder": ("decoded_frames", "decoder_progress"),
                "playback": ("written_frames", "player_progress"),
                "output": ("transmitted_frames",)}
    rate, bits, codec = transition_format(index)
    expected_format = f"{rate}:{bits}:2"
    expected_codec = 1 if codec == "pcm" else 2
    source = SimpleNamespace(source_port=args.source_port, rate=rate, bits=bits, codec=codec)
    name = f"validation-{uuid4().hex[:12]}"
    try:
        session.start(source_uri(source, name))

        def guard():
            group = session.client_group(session.status())
            if group is None or [c["id"] for c in group["clients"]] != [args.client_id] or group["stream_id"] != name:
                raise RuntimeError("Selected client group changed during transition")
            diagnostics.poll()
            if diagnostics.overrun:
                raise RuntimeError("Serial backlog exceeds diagnostic bound")
            if diagnostics.reboots != reboots:
                raise RuntimeError("Board reboot detected during transition")

        def play(connection, chunk):
            guard()
            # A partial reboot marker must not lend the new stream stale counters.
            diagnostics.stale_pending_progress = bool(diagnostics.pending)
            baseline_deadline = clock() + 10
            while True:
                baseline = {family: diagnostics.progress(names) for family, names in progress.items()}
                missing = [family for family, value in baseline.items() if value is None]
                if not missing:
                    break
                if clock() >= baseline_deadline:
                    raise RuntimeError(f"Missing board progress diagnostics: {', '.join(missing)}")
                sleep(min(1, baseline_deadline - clock()))
                guard()
            started = clock()
            paced_send(connection, chunk, 50, clock=clock, sleep=sleep, guard=guard)
            deadline = started + 10
            while True:
                guard()
                sample = diagnostics.player
                if sample and sample[0] > started and sample[1:3] == (expected_format, expected_codec):
                    stalled = []
                    for position, (family, (_, _, first)) in enumerate(baseline.items()):
                        value = sample[3][position]
                        if value < int(first):
                            raise RuntimeError(f"{family} progress counter reset during transition")
                        if value <= int(first):
                            stalled.append(family)
                    if not stalled:
                        return
                else:
                    stalled = list(progress)
                if clock() >= deadline:
                    if not sample or sample[0] <= started or sample[1:3] != (expected_format, expected_codec):
                        raise RuntimeError("Missing fresh board format/codec telemetry during transition")
                    raise RuntimeError(f"Board {', '.join(stalled)} did not progress within 10s of transition")
                sleep(min(1, deadline - clock()))

        def idle():
            idle_started = clock()
            first = None
            # Player UART records are nominally 1 Hz; allow two extra seconds
            # for scheduling slip after the initial one-second drain.
            deadline = idle_started + 4
            while clock() <= deadline:
                guard()
                sample = diagnostics.player
                if (sample and sample[0] >= idle_started + 1
                        and sample[1:3] == (expected_format, expected_codec)):
                    if first is None:
                        first = sample
                    elif sample[0] > first[0]:
                        if sample[3][2] != first[3][2]:
                            raise RuntimeError("Board transmitted frames advanced during source idle")
                        return
                if clock() >= deadline:
                    break
                sleep(min(.25, deadline - clock()))
            raise RuntimeError("Missing fresh output diagnostics during source idle")

        guard()
        with connect() as connection:
            chunk = pcm_chunk(rate, bits)
            play(connection, chunk)
            idle()  # Firmware transmit counter evidence only; pin/analog silence unmeasured.
            guard()
            session.set_mute(True)
            play(connection, chunk)
            session.set_mute(False)
            play(connection, chunk)
        guard()
        metrics = {}
        for key in ("task_count", "heap", "largest"):
            current = diagnostics.last.get(key)
            if current is None or current[0] < started:
                raise RuntimeError(f"Missing board transition diagnostic: {key}")
            metrics[key] = int(current[1])
        return metrics
    finally:
        if session.journal.exists() and json.loads(session.journal.read_text()).get("temp_stream") == name:
            result = session.cleanup()
            if session.journal.exists():
                raise RuntimeError(result)


def soak_cycle(session, args, connect, sleep, clock=time.monotonic,
               diagnostics=None, report=print):
    if session.journal.exists():
        raise RuntimeError(f"Recover the previous session first: {session.journal}")
    if diagnostics is None:
        raise RuntimeError("Soak requires board serial diagnostics")
    diagnostics.poll()
    if diagnostics.overrun:
        raise RuntimeError("Serial backlog exceeds diagnostic bound")
    reboots = diagnostics.reboots
    name = f"validation-{uuid4().hex[:12]}"
    chunk = pcm_chunk(args.rate, args.bits)
    progress = {"decoder": ("decoded_frames", "decoder_progress"),
                "playback": ("written_frames", "player_progress"),
                "output": ("transmitted_frames",)}
    required = ("dma_underruns", "dma_zero_scheduled", "queue_drops", "resyncs", "task_count")
    counters = (*sum(progress.values(), ()), "rx_bytes", "chunks",
                "errors", "decode_errors", "underruns", "reconnects", "queue_pauses",
                "sync_write_failures", *required)
    failures = {"errors", "decode_errors", "queue_drops", "underruns", "resyncs",
                "reconnects", "queue_pauses", "sync_write_failures", *required}
    seen = {key: (int(value[1]), value[0]) for key, value in diagnostics.last.items() if key in counters}
    totals = {key: 0 for key in seen}
    advanced = {family: clock() for family in progress}
    moved = set()
    baselines = {}
    failure_baseline = [None]
    steady_started = [None]
    task_stats = []  # start, min, max, latest after playback warmup
    low = {}
    started = clock()
    next_report = [started]
    sent = [0]

    def guard():
        group = session.client_group(session.status())
        if (group is None or group["id"] != json.loads(session.journal.read_text())["group_id"]
                or [c["id"] for c in group["clients"]] != [args.client_id]
                or group["stream_id"] != name):
            raise RuntimeError("Selected client group changed during soak")
        diagnostics.poll()
        if diagnostics.overrun or diagnostics.reboots != reboots:
            raise RuntimeError("Serial overrun or board reboot during soak")
        now = clock()
        for key in counters:
            current = diagnostics.last.get(key)
            if current is None:
                continue
            when, raw = current
            value = int(raw)
            previous = seen.get(key)
            if previous and when <= previous[1]:
                continue
            if key == "task_count":
                seen[key] = (value, when)
                if task_stats:
                    task_stats[1] = min(task_stats[1], value)
                    task_stats[2] = max(task_stats[2], value)
                    task_stats[3] = value
                continue
            delta = 0 if previous is None else value - previous[0]
            if delta < 0:
                window = args.rate * 8 * 90 if key == "rx_bytes" else args.rate * 90
                if previous[0] >= 2**32 - window and value <= window:
                    delta += 2**32
                elif failure_baseline[0] is not None:
                    raise RuntimeError(f"{key} counter regressed during soak")
                else:
                    delta = 0  # Counters may reset while assigning the temporary source.
            totals[key] = totals.get(key, 0) + delta
            for family, names in progress.items():
                if key in names:
                    baselines.setdefault(family, (key, totals[key], sent[0]))
                    if delta > 0 or (previous is None and value > 0 and sent[0] > 0):
                        advanced[family] = now
                        moved.add(family)
            seen[key] = (value, when)
        for key in ("heap", "largest", "heap_free", "heap_largest"):
            if key in diagnostics.last:
                low[key] = min(low.get(key, int(diagnostics.last[key][1])), int(diagnostics.last[key][1]))
        missing = [family for family, names in progress.items() if not any(key in seen for key in names)]
        missing += [key for key in required if key not in seen or seen[key][1] < started
                    or (failure_baseline[0] is not None and now - seen[key][1] > 90)]
        if missing and now - started > 90:
            raise RuntimeError(f"Missing board diagnostics during soak: {', '.join(missing)}")
        if failure_baseline[0] is None and not missing and len(moved) == len(progress):
            failure_baseline[0] = {key: totals.get(key, 0) for key in failures if key in seen}
            steady_started[0] = now
            task_stats[:] = [seen["task_count"][0]] * 4
            report(f"phase=steady t={now - started:.0f}s failure_counters_baselined")
        if failure_baseline[0] is not None:
            for key in failures:
                if key in seen:
                    failure_baseline[0].setdefault(key, totals[key])
            changed = [key for key, first in failure_baseline[0].items() if totals[key] > first]
            if changed:
                raise RuntimeError(f"{', '.join(sorted(changed))} increased during steady soak")
        stalled = [key for key, when in advanced.items() if key not in missing and now - when > 90]
        if stalled:
            raise RuntimeError(f"Board progress stalled for 90s during soak: {', '.join(stalled)}")
        if now >= next_report[0]:
            report(f"t={now - started:.0f}s source_frames={sent[0]} {diagnostics.summary()} "
                   + " ".join([*(f"min_{key}={value}" for key, value in low.items()),
                               *(f"task_{key}={value}" for key, value in zip(("start", "min", "max", "latest"), task_stats))]))
            next_report[0] = now + 60

    class CountedSource:
        def __init__(self, connection):
            self.connection = connection
        def sendall(self, data):
            self.connection.sendall(data)
            sent[0] += len(data) // (4 if args.bits == 16 else 8)

    try:
        session.start(source_uri(args, name))
        report("soak_unverified=complete_path_frame_loss,analog_drift")
        if isinstance(diagnostics, HttpsDiagnostics):
            report("remote_soak_unverified=errors,decode_errors; HTTPS endpoint omits these UART counters")
        with connect() as connection:
            guard()
            paced_send(CountedSource(connection), chunk, args.duration * 50,
                       clock=clock, sleep=sleep, guard=guard)
            guard()
        floor = steady_started[0] if steady_started[0] is not None else started
        missing = [family for family, names in progress.items() if not any(key in seen for key in names)]
        missing += [key for key in required if key not in seen or seen[key][1] <= floor
                    or clock() - seen[key][1] > 90]
        if missing:
            raise RuntimeError(f"Missing board diagnostics during soak: {', '.join(missing)}")
        if failure_baseline[0] is None:
            raise RuntimeError("Board decoder, playback and output progress not established during soak")
        frame_deltas = []
        for family, (key, first, source_first) in baselines.items():
            frame_deltas.append(f"{family}_frames_delta={totals[key] - first} "
                                f"{family}_source_frames_delta={sent[0] - source_first}")
        report(f"soak=stream_complete duration_s={clock() - started:.0f} source_frames={sent[0]} "
               f"{diagnostics.summary()} "
               + " ".join([*(f"min_{key}={value}" for key, value in low.items()),
                           *(f"task_{key}={value}" for key, value in zip(("start", "min", "max", "latest"), task_stats)),
                           *frame_deltas]))
    finally:
        if session.journal.exists() and json.loads(session.journal.read_text()).get("temp_stream") == name:
            result = session.cleanup()
            report(result)
            if session.journal.exists():
                raise RuntimeError(result)


def airplay_compare_cycle(session, args, connect, sleep, operator, clock=time.monotonic,
                          diagnostics=None, report=print):
    if session.journal.exists():
        raise RuntimeError(f"Recover the previous session first: {session.journal}")
    if diagnostics is None:
        raise RuntimeError("AirPlay comparison requires board serial diagnostics")
    group = session.client_group(session.status())
    if (group is None or [c["id"] for c in group["clients"]] != [args.client_id]
            or group["stream_id"] != args.airplay_stream_id):
        raise RuntimeError("Selected client must be alone on the selected AirPlay stream")
    group_id = group["id"]
    state, rate, bits = airplay_stream(session.status(), args.airplay_stream_id)
    sampleformat = f"{rate}:{bits}:2"
    report(f"phase=airplay server_format={sampleformat} server_codec=flac state={state}")
    report("upstream_timing=unavailable sender_codec=unknown causal_diagnosis=unresolved")
    operator()
    if airplay_stream(session.status(), args.airplay_stream_id) != ("playing", rate, bits):
        raise RuntimeError("AirPlay stream is not playing at the selected format after operator start")
    diagnostics.poll()
    if diagnostics.overrun:
        raise RuntimeError("Serial backlog exceeds diagnostic bound")
    reboots = diagnostics.reboots
    player_fields = ("decoder_progress", "written_frames", "transmitted_frames", "resyncs",
                     "queue_ms", "queue_hwm_ms", "last_time_error_us", "correction")
    health_fields = ("rx_bytes", "chunks")
    required = player_fields + health_fields

    def phase(phase_name, stream_id, feed=False, resync_baseline=None):
        deadline = clock() + 35
        while True:
            status = session.status()
            current = session.client_group(status)
            if (current is None or current["id"] != group_id or
                    [c["id"] for c in current["clients"]] != [args.client_id] or
                    current["stream_id"] != stream_id):
                raise RuntimeError("Selected client group changed before comparison phase")
            state, observed_rate, observed_bits = airplay_stream(status, args.airplay_stream_id)
            if (observed_rate, observed_bits) != (rate, bits):
                raise RuntimeError("AirPlay stream format changed before comparison phase")
            if phase_name == "airplay" and state != "playing":
                raise RuntimeError("AirPlay stream stopped before observation")
            diagnostics.poll()
            if diagnostics.overrun or diagnostics.reboots != reboots:
                raise RuntimeError("Serial overrun or board reboot before comparison phase")
            now = clock()
            missing = [key for key in player_fields if key not in diagnostics.last or
                       now - diagnostics.last[key][0] > 3]
            missing += [key for key in health_fields if key not in diagnostics.last or
                        now - diagnostics.last[key][0] > 35]
            if not missing:
                break
            if feed or now >= deadline:
                raise RuntimeError(f"Missing fresh board comparison baseline: {', '.join(missing)}")
            sleep(1)
        baseline = {key: int(diagnostics.last[key][1]) for key in required}
        if resync_baseline is not None:
            baseline["resyncs"] = resync_baseline
        moved, health_moved = set(), set()
        sent_at = [None]
        progress_baseline = [None if feed else diagnostics.player[3] if diagnostics.player else None]
        started = clock()
        last_move = {key: started for key in required[:3]}

        def guard():
            status = session.status()
            current = session.client_group(status)
            if (current is None or current["id"] != group_id or
                    [c["id"] for c in current["clients"]] != [args.client_id] or
                    current["stream_id"] != stream_id):
                raise RuntimeError("Selected client group changed during AirPlay comparison")
            state, observed_rate, observed_bits = airplay_stream(status, args.airplay_stream_id)
            if (observed_rate, observed_bits) != (rate, bits):
                raise RuntimeError("AirPlay stream format changed during comparison")
            diagnostics.poll()
            if diagnostics.overrun or diagnostics.reboots != reboots:
                raise RuntimeError("Serial overrun or board reboot during AirPlay comparison")
            now = clock()
            missing = [key for key in required if key not in diagnostics.last]
            if missing:
                raise RuntimeError(f"Missing board comparison diagnostics: {', '.join(missing)}")
            stale = [key for key in player_fields if now - diagnostics.last[key][0] > 3]
            stale += [key for key in health_fields if now - diagnostics.last[key][0] > 35]
            if stale:
                raise RuntimeError(f"Stale board comparison diagnostics: {', '.join(stale)}")
            resyncs = int(diagnostics.last["resyncs"][1])
            if resyncs != baseline["resyncs"]:
                raise RuntimeError(f"Hard resync counter changed during {phase_name}")
            for key in health_fields:
                value = int(diagnostics.last[key][1])
                if value < baseline[key]:
                    raise RuntimeError(f"{key} counter reset during {phase_name}")
                health_start = sent_at[0] if feed else started
                if health_start is not None and diagnostics.last[key][0] > health_start and value > baseline[key]:
                    health_moved.add(key)
            player = diagnostics.player
            threshold = sent_at[0] if feed else started
            if threshold is not None and player and player[0] > threshold and player[1:3] == (sampleformat, 2):
                if progress_baseline[0] is None:
                    progress_baseline[0] = player[3]
                    for key in last_move:
                        last_move[key] = now
                else:
                    for index, key in enumerate(required[:3]):
                        value = player[3][index]
                        if value < progress_baseline[0][index]:
                            raise RuntimeError(f"{key} counter reset during {phase_name}")
                        if value > progress_baseline[0][index]:
                            moved.add(key)
                            last_move[key] = now
                    progress_baseline[0] = player[3]
            elif threshold is not None and now - threshold >= 10:
                raise RuntimeError(f"Missing matching board format/progress during {phase_name}")
            if threshold is not None and any(now - last_move[key] >= 10 for key in required[:3]):
                raise RuntimeError(f"Board progress stalled during {phase_name}")
            if phase_name == "airplay" and state != "playing":
                raise RuntimeError("AirPlay stream stopped playing during observation")
            health_age = max(now - diagnostics.last[key][0] for key in health_fields)
            report(f"phase={phase_name} observer_mono_s={now:.3f} t={now - started:.1f}s "
                   f"state={state} health_age_s={health_age:.1f} "
                   + " ".join(f"{key}={diagnostics.last[key][1]}" for key in required))

        if feed:
            class CountedSource:
                def __init__(self, connection):
                    self.connection = connection
                def sendall(self, data):
                    self.connection.sendall(data)
                    if sent_at[0] is None:
                        sent_at[0] = clock()
            with connect() as connection:
                paced_send(CountedSource(connection), pcm_chunk(rate, bits), args.duration * 50,
                           clock=clock, sleep=sleep, guard=guard)
                sleep(max(0, started + args.duration - clock()))
                guard()
        else:
            while clock() - started < args.duration:
                sleep(min(1, started + args.duration - clock()))
                guard()
        if len(moved) != 3 or len(health_moved) != 2:
            raise RuntimeError(f"Board progress or fresh health did not advance during {phase_name}")
        report(f"phase={phase_name} observed_s={clock() - started:.1f} "
               + (f"source_frames={args.duration * rate} " if feed else "")
               + "upstream_timing=unavailable causal_diagnosis=unresolved")

    phase("airplay", args.airplay_stream_id)
    name = f"validation-{uuid4().hex[:12]}"
    source = SimpleNamespace(source_port=args.source_port, rate=rate, bits=bits, codec="flac")
    try:
        current = session.client_group(session.status())
        if (current is None or current["id"] != group_id or
                [c["id"] for c in current["clients"]] != [args.client_id] or
                current["stream_id"] != args.airplay_stream_id):
            raise RuntimeError("Selected client group changed before synthetic assignment")
        if airplay_stream(session.status(), args.airplay_stream_id) != ("playing", rate, bits):
            raise RuntimeError("AirPlay stream changed before synthetic assignment")
        diagnostics.poll()
        resync_baseline = int(diagnostics.last["resyncs"][1])
        session.start(source_uri(source, name))
        report(f"phase=synthetic server_format={sampleformat} server_codec=flac state=assigned")
        phase("synthetic", name, feed=True, resync_baseline=resync_baseline)
    finally:
        if session.journal.exists() and json.loads(session.journal.read_text()).get("temp_stream") == name:
            result = session.cleanup()
            report(result)
            if session.journal.exists():
                raise RuntimeError(result)


def parse_options(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--scenario", choices=("formats", "transitions", "recovery", "soak", "airplay-compare"))
    parser.add_argument("--fault", choices=("server-outage", "silent-peer", "wifi-disconnect",
                                            "wifi-dhcp", "ethernet-no-cable-boot", "ethernet-cable",
                                            "ethernet-dhcp", "snapserver-restart"),
                        help="Operator-controlled network fault; requires an already playing test client")
    parser.add_argument("--server")
    parser.add_argument("--client-id")
    parser.add_argument("--airplay-stream-id")
    parser.add_argument("--serial-port")
    parser.add_argument("--device-url", help="HTTPS origin of installed board")
    parser.add_argument("--fingerprint", help="USB-verified SHA-256 DER certificate fingerprint")
    parser.add_argument("--password-file", help="Owner-only file containing management password; otherwise prompt")
    parser.add_argument("--duration", type=int, help="Seconds per playback phase, or network fault observation window")
    parser.add_argument("--recovery-queue-ms", type=int,
                        help="Minimum recovered queue for no-cable boot; use normal playing buffer evidence")
    parser.add_argument("--cycles", type=int)
    parser.add_argument("--rate", type=int, choices=(44100, 48000, 88200, 96000, 176400, 192000))
    parser.add_argument("--bits", type=int, choices=(16, 24, 32))
    parser.add_argument("--codec", choices=("flac", "pcm"))
    parser.add_argument("--source-port", type=int, default=49534)
    parser.add_argument("--idle-seconds", type=int, default=300,
                        help="Open source pause in recovery (default: 300 seconds; minimum: 12)")
    parser.add_argument("--starvation-seconds", type=int, default=3,
                        help="Disconnected source pause in recovery (default: 3 seconds)")
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return args
    if not all((args.server, args.client_id)):
        parser.error("Live runs require --server and --client-id")
    if not args.recover and bool(args.serial_port) == bool(args.device_url):
        parser.error("Live runs require exactly one of --serial-port or --device-url")
    if args.device_url:
        try:
            HttpsDiagnostics(args.device_url, args.fingerprint or "", b"")
        except ValueError as exc:
            parser.error(str(exc))
    elif args.fingerprint or args.password_file:
        parser.error("--fingerprint and --password-file require --device-url")
    if not args.recover:
        if args.scenario == "formats":
            if None in (args.rate, args.bits, args.codec, args.duration) or args.duration <= 0:
                parser.error("Formats runs require --rate, --bits, --codec and positive --duration")
        elif args.scenario == "transitions":
            if args.cycles is None or args.cycles <= 0 or any(value is not None for value in (args.rate, args.bits, args.codec, args.duration)):
                parser.error("Transitions runs require positive --cycles and no format/duration overrides")
        elif args.scenario == "soak":
            if (None in (args.rate, args.bits, args.codec, args.duration) or not 0 < args.duration <= 28800 or
                    args.cycles is not None or args.fault):
                parser.error("Soak runs require --rate, --bits, --codec and --duration 1..28800")
        elif args.scenario == "airplay-compare":
            if (not args.airplay_stream_id or args.duration is None or not 60 <= args.duration <= 28800
                    or any(value is not None for value in (args.cycles, args.rate, args.bits, args.codec, args.fault))):
                parser.error("AirPlay comparison requires --airplay-stream-id and --duration 60..28800; format follows the stream")
        elif args.scenario == "recovery":
            if args.fault:
                bounds = ((300, 600) if args.fault in ("server-outage", "silent-peer") else
                          (1, 10) if args.fault in ("wifi-dhcp", "ethernet-dhcp") else (1, 600))
                if (args.duration is None or not bounds[0] <= args.duration <= bounds[1] or
                        any(value is not None for value in (args.cycles, args.rate, args.bits, args.codec))):
                    parser.error(f"Network fault runs require --duration {bounds[0]}..{bounds[1]} and no source overrides")
                if (args.fault == "ethernet-no-cable-boot" and
                        (args.recovery_queue_ms is None or args.recovery_queue_ms < 20)):
                    parser.error("No-cable boot requires --recovery-queue-ms >= 20 from normal playing buffer evidence")
                if args.fault != "ethernet-no-cable-boot" and args.recovery_queue_ms is not None:
                    parser.error("--recovery-queue-ms is only for no-cable boot")
            elif (args.duration is None or args.duration <= 0 or
                  args.idle_seconds < 12 or args.starvation_seconds < 1 or
                  any(value is not None for value in (args.cycles, args.rate, args.bits, args.codec))):
                parser.error("Recovery runs require positive --duration and --idle-seconds >= 12; format is fixed at 44100:16:2 PCM")
        else:
            parser.error("Choose --scenario formats, transitions, recovery or soak")
        if args.fault and args.scenario != "recovery":
            parser.error("--fault requires --scenario recovery")
        if args.recovery_queue_ms is not None and args.fault != "ethernet-no-cable-boot":
            parser.error("--recovery-queue-ms requires ethernet-no-cable-boot")
    return args


class Rpc:
    def __init__(self, url):
        self.url = url

    def call(self, method, **params):
        body = json.dumps({"id": 1, "jsonrpc": "2.0", "method": method, "params": params}).encode()
        request = Request(self.url, body, {"Content-Type": "application/json"})
        with urlopen(request, timeout=5) as response:
            result = json.load(response)
        if "error" in result:
            raise RuntimeError(f"{method}: {result['error']}")
        return result["result"]


class StreamSession:
    def __init__(self, url, client_id, journal):
        self.rpc = Rpc(url)
        self.client_id = client_id
        self.journal = Path(journal)

    def status(self):
        return self.rpc.call("Server.GetStatus")["server"]

    def client_group(self, status):
        return next((g for g in status["groups"] if any(c["id"] == self.client_id for c in g["clients"])), None)

    def save(self, data):
        self.journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.journal.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as output:
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, self.journal)

    def start(self, uri):
        if self.journal.exists():
            raise RuntimeError(f"Recover the previous session first: {self.journal}")
        status = self.status()
        group = self.client_group(status)
        if group is None or [c["id"] for c in group["clients"]] != [self.client_id]:
            raise RuntimeError("Selected client must be in a single-client group")
        name = parse_qs(urlparse(uri).query).get("name", [None])[0]
        if not name or any(s["id"] == name for s in status["streams"]):
            raise ValueError("Temporary stream name must be unique")
        client = group["clients"][0]
        data = {"group_id": group["id"], "stream_id": group["stream_id"],
                "muted": group["muted"], "volume": client["config"]["volume"],
                "temp_stream": name}
        self.save(data)
        result = self.rpc.call("Stream.AddStream", streamUri=uri)
        stream_ids = [result[key] for key in ("id", "stream_id") if key in result]
        if not stream_ids or any(stream_id != name for stream_id in stream_ids):
            raise RuntimeError("Unexpected temporary stream ID")
        current = self.client_group(self.status())
        if (current is None or current["id"] != group["id"] or
                [c["id"] for c in current["clients"]] != [self.client_id] or
                current["stream_id"] != data["stream_id"]):
            raise RuntimeError("Selected client group changed before stream assignment")
        self.rpc.call("Group.SetStream", id=group["id"], stream_id=name)

    def set_mute(self, muted):
        data = json.loads(self.journal.read_text())
        group = self.client_group(self.status())
        if group is None or group["id"] != data["group_id"] or [c["id"] for c in group["clients"]] != [self.client_id] or group["stream_id"] != data["temp_stream"]:
            raise RuntimeError("Selected client group changed before mute")
        if group["muted"] != data.get("test_muted", data["muted"]):
            raise RuntimeError("Selected client mute changed concurrently")
        data["test_muted"] = muted
        self.save(data)
        self.rpc.call("Group.SetMute", id=group["id"], mute=muted)

    def cleanup(self):
        if not self.journal.exists():
            return "No recovery needed"
        data = json.loads(self.journal.read_text())
        status = self.status()
        group = self.client_group(status)
        if group is None:
            return "Selected client is absent; recovery journal retained"
        if len(group["clients"]) != 1:
            if group["id"] != data["group_id"]:
                return "Changed group cannot be isolated safely; recovery journal retained"
            others = [c["id"] for c in group["clients"] if c["id"] != self.client_id]
            # Keep every other client in its group; move only the selected client out.
            current = self.client_group(self.status())
            if current is None or current["id"] != group["id"] or [c["id"] for c in current["clients"] if c["id"] != self.client_id] != others:
                return "Group changed during cleanup; recovery journal retained"
            self.rpc.call("Group.SetClients", id=group["id"], clients=others)
            group = self.client_group(self.status())
        if group is None or [c["id"] for c in group["clients"]] != [self.client_id]:
            return "Selected client could not be isolated; recovery journal retained"
        if group["stream_id"] == data["temp_stream"] and group["muted"] == data.get("test_muted", data["muted"]) and group["muted"] != data["muted"]:
            current = self.client_group(self.status())
            if current is None or current["id"] != group["id"] or [c["id"] for c in current["clients"]] != [self.client_id] or current["muted"] != group["muted"]:
                return "Group changed before mute restore; recovery journal retained"
            self.rpc.call("Group.SetMute", id=group["id"], mute=data["muted"])
        restored = group["stream_id"] == data["temp_stream"]
        if restored:
            current = self.client_group(self.status())
            if current is None or current["id"] != group["id"] or [c["id"] for c in current["clients"]] != [self.client_id]:
                return "Group changed before stream restore; recovery journal retained"
            self.rpc.call("Group.SetStream", id=group["id"], stream_id=data["stream_id"])
        status = self.status()
        if any(g["stream_id"] == data["temp_stream"] for g in status["groups"]):
            return "Selected client stream restored; temporary stream still used by another group" if restored else "Concurrent stream change preserved; temporary stream still used by another group"
        if any(s["id"] == data["temp_stream"] for s in status["streams"]):
            self.rpc.call("Stream.RemoveStream", id=data["temp_stream"])
        self.journal.unlink()
        try:
            self.journal.parent.rmdir()
        except OSError:
            pass
        return "Selected client stream restored; temporary stream removed" if restored else "Concurrent stream change preserved; temporary stream removed"


def self_test():
    https_diagnostics_self_test()
    compare_args = parse_options(["--scenario", "airplay-compare", "--server", "localhost",
                                  "--client-id", "client", "--serial-port", "/dev/test",
                                  "--duration", "60", "--airplay-stream-id", "AirPlay"])
    assert compare_args.duration == 60 and compare_args.airplay_stream_id == "AirPlay"
    selected = parse_options(["--scenario", "formats", "--server", "localhost", "--client-id", "client",
                              "--serial-port", "/dev/test", "--rate", "96000", "--bits", "24",
                              "--codec", "flac", "--duration", "60"])
    assert selected.rate == 96000 and selected.bits == 24 and selected.codec == "flac"
    assert "sampleformat=96000:24:2&codec=flac&chunk_ms=20" in source_uri(selected, "validation")
    for invalid in (("--rate", "48001"), ("--bits", "20"), ("--codec", "opus"),
                    ("--duration", "0")):
        args = ["--scenario", "formats", "--server", "localhost", "--client-id", "client",
                "--serial-port", "/dev/test", "--rate", "96000", "--bits", "24",
                "--codec", "flac", "--duration", "60"]
        args[args.index(invalid[0]) + 1] = invalid[1]
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parse_options(args)
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"accepted invalid format option: {invalid}")
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            parse_options(["--scenario", "formats", "--server", "localhost", "--client-id", "client",
                           "--serial-port", "/dev/test", "--duration", "60"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("accepted implicit source format")
    assert len(pcm_chunk(96000, 24, 20)) == 15360
    assert 96000 * 20 // 1000 == 1920
    assert pcm_chunk(96000, 24, 20)[4:8] == b"\0\0\0\0"  # right channel is silent
    ticks, sent = [0.0], []
    class Sink:
        def sendall(self, value):
            sent.append(value)
    def sleep_for(seconds):
        ticks[0] += seconds
    chunk = pcm_chunk(selected.rate, selected.bits)
    paced_send(Sink(), chunk, 3, clock=lambda: ticks[0], sleep=sleep_for)
    assert sent == [chunk] * 3 and sum(map(len, sent)) == 3 * 15360
    assert abs(ticks[0] - 0.04) < 1e-9
    transitions = [transition_format(i) for i in range(36)]
    assert len(set(transitions)) == 36
    assert {value[:2] for value in transitions} == {(rate, bits) for rate in (44100, 48000, 88200, 96000, 176400, 192000) for bits in (16, 24, 32)}
    assert all(value[2] == ("pcm" if i % 2 == 0 else "flac") for i, value in enumerate(transitions))
    transition_args = parse_options(["--scenario", "transitions", "--server", "localhost", "--client-id", "client",
                                     "--serial-port", "/dev/test", "--cycles", "100"])
    assert transition_args.cycles == 100
    for extra in (["--cycles", "0"], ["--cycles", "-1"], ["--cycles", "100", "--rate", "48000"]):
        argv = ["--scenario", "transitions", "--server", "localhost", "--client-id", "client",
                "--serial-port", "/dev/test", *extra]
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parse_options(argv)
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"accepted invalid transition options: {extra}")
    recovery_args = parse_options(["--scenario", "recovery", "--server", "localhost",
                                   "--client-id", "client", "--serial-port", "/dev/test",
                                   "--duration", "1", "--idle-seconds", "12",
                                   "--starvation-seconds", "1"])
    soak_args = parse_options(["--scenario", "soak", "--server", "localhost",
                               "--client-id", "client", "--serial-port", "/dev/test",
                               "--rate", "44100", "--bits", "16", "--codec", "pcm",
                               "--duration", "3"])
    for extra in ([], ["--duration", "0"], ["--duration", "28801"],
                  ["--cycles", "1", "--duration", "3"]):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parse_options(["--scenario", "soak", "--server", "localhost",
                               "--client-id", "client", "--serial-port", "/dev/test",
                               "--rate", "44100", "--bits", "16", "--codec", "pcm", *extra])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"accepted invalid soak options: {extra}")
    fault_args = parse_options(["--scenario", "recovery", "--fault", "server-outage",
                                "--server", "localhost", "--client-id", "client",
                                "--serial-port", "/dev/test", "--duration", "300"])
    assert fault_args.fault == "server-outage" and fault_args.duration == 300
    for fault in ("wifi-disconnect", "wifi-dhcp", "ethernet-no-cable-boot",
                  "ethernet-cable", "ethernet-dhcp", "snapserver-restart"):
        assert parse_options(["--scenario", "recovery", "--fault", fault,
                              "--server", "localhost", "--client-id", "client",
                              "--serial-port", "/dev/test", "--duration", "2",
                              *(["--recovery-queue-ms", "50"] if fault == "ethernet-no-cable-boot" else [])]).fault == fault
    for queue_args in ([], ["--recovery-queue-ms", "1"]):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parse_options(["--scenario", "recovery", "--fault", "ethernet-no-cable-boot",
                               "--server", "localhost", "--client-id", "client",
                               "--serial-port", "/dev/test", "--duration", "2", *queue_args])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("accepted no-cable boot without a normal queue target")
    for extra in (["--duration", "0"], ["--duration", "1", "--rate", "48000"],
                  *(["--duration", "1", "--idle-seconds", str(n)] for n in (0, 1, 11))):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parse_options(["--scenario", "recovery", "--server", "localhost",
                               "--client-id", "client", "--serial-port", "/dev/test", *extra])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"accepted invalid recovery options: {extra}")
    for extra in (["--fault", "silent-peer", "--duration", "1"],
                  ["--fault", "server-outage", "--duration", "299"],
                  ["--fault", "server-outage", "--duration", "601"],
                  ["--fault", "server-outage"],
                  ["--fault", "server-outage", "--duration", "300", "--rate", "48000"]):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parse_options(["--scenario", "recovery", "--server", "localhost",
                               "--client-id", "client", "--serial-port", "/dev/test", *extra])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"accepted invalid fault options: {extra}")

    class Fake(BaseHTTPRequestHandler):
        uris = []
        mute_calls = []
        set_stream_calls = []
        add_response_key = "id"
        add_response_conflict = False
        change_stream_on_add = None
        format_serial = None
        state = {
            "groups": [{"id": "test", "stream_id": "AirPlay", "muted": False,
                        "clients": [{"id": "client", "config": {"volume": {"percent": 100, "muted": False}}}]}],
            "streams": [{"id": "AirPlay", "status": "playing",
                         "uri": {"raw": "airplay:///shairport?sampleformat=48000:24:2&codec=flac"}}],
        }

        def log_message(self, *_args):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method, params = req["method"], req.get("params", {})
            state = self.state
            if method == "Server.GetStatus":
                result = {"server": state}
            elif method == "Stream.AddStream":
                self.uris.append(params["streamUri"])
                name = params["streamUri"].split("name=", 1)[1].split("&", 1)[0]
                state["streams"].append({"id": name})
                if self.change_stream_on_add:
                    state["groups"][0]["stream_id"] = self.change_stream_on_add
                result = {self.add_response_key: name}
                if self.add_response_conflict:
                    result["stream_id"] = "other"
            elif method == "Stream.RemoveStream":
                state["streams"] = [s for s in state["streams"] if s["id"] != params["id"]]
                result = {"stream_id": params["id"]}
            elif method == "Group.SetStream":
                self.set_stream_calls.append(params)
                group = next(g for g in state["groups"] if g["id"] == params["id"])
                group["stream_id"] = params["stream_id"]
                if self.format_serial and self.format_serial.failure == "startup_warning" and params["stream_id"].startswith("validation-"):
                    self.format_serial.data += b"flac_timestamp_warnings=4\n"
                result = {"stream_id": params["stream_id"]}
            elif method == "Group.SetMute":
                assert set(params) == {"id", "mute"} and type(params["mute"]) is bool
                group = next(g for g in state["groups"] if g["id"] == params["id"])
                group["muted"] = params["mute"]
                self.mute_calls.append(params["mute"])
                result = {"muted": params["mute"]}
            elif method == "Group.SetClients":
                group = next(g for g in state["groups"] if g["id"] == params["id"])
                moving = [c for c in group["clients"] if c["id"] not in params["clients"]]
                group["clients"] = [c for c in group["clients"] if c["id"] in params["clients"]]
                state["groups"].append({"id": "isolated", "stream_id": group["stream_id"],
                                        "muted": group["muted"], "clients": moving})
                result = {"server": state}
            else:
                raise AssertionError(method)
            body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/jsonrpc"
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "recovery.json"
            session = StreamSession(url, "client", journal)
            try:
                session.start(source_uri(selected, "validation"))
                raise ValueError("forced after assignment")
            except ValueError:
                session.cleanup()
            assert Fake.state["groups"][0]["stream_id"] == "AirPlay"
            assert Fake.uris[-1] == source_uri(selected, "validation")
            assert len(Fake.state["streams"]) == 1 and not journal.exists()

            Fake.add_response_key = "stream_id"
            session.start(source_uri(selected, "validation"))
            assert Fake.state["groups"][0]["stream_id"] == "validation"
            session.cleanup()
            Fake.add_response_key = "unexpected"
            try:
                session.start(source_uri(selected, "validation"))
            except RuntimeError as exc:
                assert "Unexpected temporary stream ID" in str(exc)
            else:
                raise AssertionError("accepted malformed AddStream response")
            assert Fake.state["groups"][0]["stream_id"] == "AirPlay"
            session.cleanup()
            Fake.add_response_key = "id"

            Fake.add_response_conflict = True
            prior_assignments = len(Fake.set_stream_calls)
            try:
                session.start(source_uri(selected, "validation"))
            except RuntimeError as exc:
                assert "Unexpected temporary stream ID" in str(exc)
            else:
                raise AssertionError("accepted conflicting AddStream IDs")
            assert len(Fake.set_stream_calls) == prior_assignments
            assert journal.exists()
            assert session.cleanup() == "Concurrent stream change preserved; temporary stream removed"
            assert Fake.state["groups"][0]["stream_id"] == "AirPlay"
            Fake.add_response_conflict = False

            Fake.state["streams"].append({"id": "operator"})
            Fake.change_stream_on_add = "operator"
            prior_assignments = len(Fake.set_stream_calls)
            try:
                session.start(source_uri(selected, "validation"))
            except RuntimeError as exc:
                assert "changed before stream assignment" in str(exc)
            else:
                raise AssertionError("overwrote an operator stream change")
            Fake.change_stream_on_add = None
            assert len(Fake.set_stream_calls) == prior_assignments
            assert Fake.state["groups"][0]["stream_id"] == "operator"
            assert journal.exists() and len(Fake.state["streams"]) == 3
            assert session.cleanup() == "Concurrent stream change preserved; temporary stream removed"
            assert Fake.state["groups"][0]["stream_id"] == "operator"
            assert len(Fake.set_stream_calls) == prior_assignments
            assert not journal.exists() and len(Fake.state["streams"]) == 2
            Fake.state["groups"][0]["stream_id"] = "AirPlay"
            Fake.state["streams"].pop()

            session.start(source_uri(selected, "validation"))
            Fake.state["groups"][0]["clients"].append({"id": "other", "config": {"volume": {"percent": 80, "muted": False}}})
            Fake.state["groups"][0]["clients"][0]["config"]["volume"]["percent"] = 37
            session.cleanup()
            assert Fake.state["groups"][0]["clients"][0]["id"] == "other"
            assert Fake.state["groups"][0]["clients"][0]["config"]["volume"]["percent"] == 80
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay"
            assert Fake.state["groups"][1]["clients"][0]["config"]["volume"]["percent"] == 37
            assert journal.exists()  # Another client still uses the temporary source.

            Fake.state["groups"][0]["stream_id"] = "AirPlay"
            StreamSession(url, "client", journal).cleanup()
            assert not journal.exists() and len(Fake.state["streams"]) == 1

            class FakeConnection:
                def __enter__(self):
                    return self
                def __exit__(self, *_args):
                    pass
                def sendall(self, data):
                    assert data

            class FakeProgressSerial:
                def __init__(self, initial=True, buffer_ms=900, queue_hwm_ms=1600,
                             generation=8, rate=44100, bits=16):
                    self.rate, self.bits = rate, bits
                    self.buffer_ms = buffer_ms
                    self.queue_hwm_ms = queue_hwm_ms
                    self.generation = generation
                    self.initial = initial
                    self.polls = 0
                    self.data = bytearray(("decoded_frames=0 written_frames=0 transmitted_frames=0 "
                                           "dma_underruns=0 dma_zero_scheduled=0 "
                                           "queue_drops=0 resyncs=0 task_count=12 "
                                           f"queue_ms=1600 queue_hwm_ms={queue_hwm_ms} "
                                           f"buffer_ms={buffer_ms}\n").encode() if initial else b"")
                    self.frames = 0
                    self.sends = 0
                @property
                def in_waiting(self):
                    self.polls += 1
                    if self.initial and self.polls == 2 and self.sends == 0:
                        self.data.extend(
                            b"progress generation=7 codec=1 fmt=44100:16:2 "
                            b"decoder_progress=0 written_frames=0 transmitted_frames=0\n")
                    return len(self.data)
                def read(self, count):
                    result = bytes(self.data[:count])
                    del self.data[:count]
                    return result
                def sent(self, data):
                    frame_bytes = 4 if self.bits == 16 else 8
                    if (self.rate, self.bits) == (48000, 24):
                        assert len(data) == self.rate // 50 * frame_bytes
                    self.frames += len(data) // frame_bytes
                    self.sends += 1
                    if self.sends % 50 == 0:
                        self.data.extend(f"progress generation={self.generation} codec=1 fmt={self.rate}:{self.bits}:2 "
                                         f"decoder_progress={self.frames} decoded_frames={self.frames} "
                                         f"written_frames={self.frames} "
                                         f"transmitted_frames={self.frames} dma_underruns=0 dma_zero_scheduled=0 "
                                         "queue_drops=0 resyncs=0 "
                                         f"task_count=12 queue_ms=1600 queue_hwm_ms={self.queue_hwm_ms} "
                                         f"buffer_ms={self.buffer_ms}\n".encode())

            class ProgressConnection(FakeConnection):
                def __init__(self, serial_port):
                    self.serial_port = serial_port
                def sendall(self, data):
                    super().sendall(data)
                    self.serial_port.sent(data)
            ticks = [0.0]
            compare_serial = FakeProgressSerial(initial=False, rate=48000, bits=24)
            compare_resync = [0]
            compare_health = [True]
            compare_serial.data.extend(
                b"progress codec=2 fmt=48000:24:2 rx_bytes=0 chunks=0 "
                b"decoder_progress=0 written_frames=0 transmitted_frames=0 "
                b"resyncs=0 queue_ms=40 queue_hwm_ms=60 last_time_error_us=0 correction=0\n")
            compare_reports = []
            def compare_sleep(seconds):
                before = int(ticks[0])
                ticks[0] += seconds
                # A newly assigned synthetic stream emits nothing until source bytes arrive.
                if (int(ticks[0]) > before and
                        (Fake.state["groups"][1]["stream_id"] == "AirPlay" or compare_serial.sends)):
                    compare_serial.frames += 48000
                    value = compare_serial.frames
                    compare_serial.data.extend(
                        "progress codec=2 fmt=48000:24:2 "
                        f"decoder_progress={value} written_frames={value} transmitted_frames={value} "
                        f"resyncs={compare_resync[0]} queue_ms=40 queue_hwm_ms=60 "
                        "last_time_error_us=0 correction=0\n".encode())
                    if compare_health[0] and int(ticks[0]) % 30 == 0:
                        compare_serial.data.extend(
                            f"rx_bytes={value * 8} chunks={value // 960}\n".encode())
            airplay_compare_cycle(session, compare_args,
                                  lambda: ProgressConnection(compare_serial), compare_sleep,
                                  lambda: None, clock=lambda: ticks[0],
                                  diagnostics=Diagnostics(compare_serial, clock=lambda: ticks[0]),
                                  report=compare_reports.append)
            assert any("phase=airplay observed_s=60.0" in line for line in compare_reports)
            assert any("phase=synthetic observed_s=60.0" in line for line in compare_reports)
            assert any("phase=synthetic " in line and "health_age_s=29.0" in line
                       for line in compare_reports)
            assert len(Fake.state["streams"]) == 1 and not journal.exists()
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay"
            assert "sampleformat=48000:24:2&codec=flac" in Fake.uris[-1]
            assert any("phase=synthetic observed_s=60.0 source_frames=2880000" in line
                       for line in compare_reports)
            assert all("shairport" not in line and "password" not in line for line in compare_reports)
            ticks = [0.0]
            compare_serial = FakeProgressSerial(initial=False, rate=48000, bits=24)
            compare_serial.data.extend(
                b"progress codec=2 fmt=48000:24:2 decoder_progress=0 written_frames=0 "
                b"transmitted_frames=0 resyncs=0 queue_ms=40 queue_hwm_ms=60 "
                b"last_time_error_us=0 correction=0\n")
            delayed_reports = []
            airplay_compare_cycle(session, compare_args,
                                  lambda: ProgressConnection(compare_serial), compare_sleep,
                                  lambda: None, clock=lambda: ticks[0],
                                  diagnostics=Diagnostics(compare_serial, clock=lambda: ticks[0]),
                                  report=delayed_reports.append)
            assert ticks[0] >= 150
            assert any("phase=airplay observed_s=60.0" in line for line in delayed_reports)
            assert len(Fake.state["streams"]) == 1 and not journal.exists()
            ticks = [0.0]
            compare_serial = FakeProgressSerial(initial=False, rate=48000, bits=24)
            compare_serial.data.extend(
                b"progress codec=2 fmt=48000:24:2 rx_bytes=0 chunks=0 "
                b"decoder_progress=0 written_frames=0 transmitted_frames=0 "
                b"resyncs=0 queue_ms=40 queue_hwm_ms=60 last_time_error_us=0 correction=0\n")
            old_group_id = Fake.state["groups"][1]["id"]
            def changed_group_report(line):
                if line.startswith("phase=airplay observed_s="):
                    Fake.state["groups"][1]["id"] = "changed"
            try:
                airplay_compare_cycle(session, compare_args,
                                      lambda: ProgressConnection(compare_serial), compare_sleep,
                                      lambda: None, clock=lambda: ticks[0],
                                      diagnostics=Diagnostics(compare_serial, clock=lambda: ticks[0]),
                                      report=changed_group_report)
            except RuntimeError as exc:
                assert "changed before synthetic assignment" in str(exc)
            else:
                raise AssertionError("assigned synthetic stream after concurrent group change")
            Fake.state["groups"][1]["id"] = old_group_id
            assert len(Fake.state["streams"]) == 1 and not journal.exists()
            original_format = Fake.state["streams"][0]["uri"]["raw"]
            def changed_format_report(line):
                if line.startswith("phase=airplay observed_s="):
                    Fake.state["streams"][0]["uri"]["raw"] = "airplay:///shairport?sampleformat=44100:16:2&codec=flac"
            try:
                airplay_compare_cycle(session, compare_args,
                                      lambda: ProgressConnection(compare_serial), compare_sleep,
                                      lambda: None, clock=lambda: ticks[0],
                                      diagnostics=Diagnostics(compare_serial, clock=lambda: ticks[0]),
                                      report=changed_format_report)
            except RuntimeError as exc:
                assert "format changed" in str(exc) or "stream changed" in str(exc)
            else:
                raise AssertionError("assigned synthetic stream after AirPlay format change")
            Fake.state["streams"][0]["uri"]["raw"] = original_format
            assert len(Fake.state["streams"]) == 1 and not journal.exists()
            ticks = [0.0]
            compare_serial = FakeProgressSerial(initial=False, rate=48000, bits=24)
            compare_serial.data.extend(
                b"progress codec=2 fmt=48000:24:2 rx_bytes=0 chunks=0 "
                b"decoder_progress=0 written_frames=0 transmitted_frames=0 "
                b"resyncs=5 queue_ms=40 queue_hwm_ms=60 last_time_error_us=0 correction=0\n")
            compare_resync[0] = 5
            def reset_report(line):
                if line.startswith("phase=synthetic server_format="):
                    compare_resync[0] = 0
                    compare_serial.data.extend(b"resyncs=0\n")
            try:
                airplay_compare_cycle(session, compare_args,
                                      lambda: ProgressConnection(compare_serial), compare_sleep,
                                      lambda: None, clock=lambda: ticks[0],
                                      diagnostics=Diagnostics(compare_serial, clock=lambda: ticks[0]),
                                      report=reset_report)
            except RuntimeError as exc:
                assert "Hard resync counter changed" in str(exc)
            else:
                raise AssertionError("accepted resync counter reset on assignment")
            assert len(Fake.state["streams"]) == 1 and not journal.exists()
            compare_resync[0] = 0
            ticks = [0.0]
            compare_serial = FakeProgressSerial(initial=False, rate=48000, bits=24)
            compare_serial.data.extend(
                b"progress codec=2 fmt=48000:24:2 rx_bytes=0 chunks=0 "
                b"decoder_progress=0 written_frames=0 transmitted_frames=0 "
                b"resyncs=0 queue_ms=40 queue_hwm_ms=60 last_time_error_us=0 correction=0\n")
            def missing_health_report(line):
                if line.startswith("phase=synthetic server_format="):
                    compare_health[0] = False
            try:
                airplay_compare_cycle(session, compare_args,
                                      lambda: ProgressConnection(compare_serial), compare_sleep,
                                      lambda: None, clock=lambda: ticks[0],
                                      diagnostics=Diagnostics(compare_serial, clock=lambda: ticks[0]),
                                      report=missing_health_report)
            except RuntimeError as exc:
                assert "Stale board comparison diagnostics" in str(exc)
            else:
                raise AssertionError("accepted synthetic phase without fresh health")
            compare_health[0] = True
            assert len(Fake.state["streams"]) == 1 and not journal.exists()
            ticks = [0.0]
            compare_serial = FakeProgressSerial(initial=False, rate=48000, bits=24)
            compare_serial.data.extend(
                b"progress codec=2 fmt=48000:24:2 rx_bytes=0 chunks=0 "
                b"decoder_progress=0 written_frames=0 transmitted_frames=0 "
                b"resyncs=0 queue_ms=40 queue_hwm_ms=60 last_time_error_us=0 correction=0\n")
            def resync_sleep(seconds):
                compare_sleep(seconds)
                if Fake.state["groups"][1]["stream_id"] != "AirPlay":
                    compare_serial.data.extend(b"resyncs=1\n")
            try:
                airplay_compare_cycle(session, compare_args,
                                      lambda: ProgressConnection(compare_serial), resync_sleep,
                                      lambda: None, clock=lambda: ticks[0],
                                      diagnostics=Diagnostics(compare_serial, clock=lambda: ticks[0]),
                                      report=lambda _line: None)
            except RuntimeError as exc:
                assert "Hard resync counter changed" in str(exc)
            else:
                raise AssertionError("accepted a synthetic phase hard resync")
            assert len(Fake.state["streams"]) == 1 and not journal.exists()
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay"
            original_format = Fake.state["streams"][0]["uri"]["raw"]
            Fake.state["streams"][0]["uri"]["raw"] = "airplay:///shairport?sampleformat=44100:16:2&codec=flac"
            assert airplay_stream(session.status(), "AirPlay") == ("playing", 44100, 16)
            Fake.state["streams"][0]["uri"]["raw"] = "airplay:///shairport?sampleformat=96000:24:2&codec=flac"
            try:
                airplay_stream(session.status(), "AirPlay")
            except RuntimeError as exc:
                assert "AirPlay transport" in str(exc)
            else:
                raise AssertionError("accepted unverified AirPlay format")
            Fake.state["streams"][0]["uri"]["raw"] = "airplay:///shairport?sampleformat=48000:20:2&codec=flac"
            try:
                airplay_compare_cycle(session, compare_args, FakeConnection, compare_sleep,
                                      lambda: None, diagnostics=Diagnostics(compare_serial),
                                      report=lambda _line: None)
            except RuntimeError as exc:
                assert "AirPlay transport" in str(exc)
            else:
                raise AssertionError("accepted mismatched AirPlay transport")
            Fake.state["streams"][0]["uri"]["raw"] = original_format
            ticks = [0.0]
            reports = []
            progress_serial = FakeProgressSerial()
            def advance_soak(seconds):
                ticks[0] += seconds
            soak_cycle(session, soak_args, lambda: ProgressConnection(progress_serial),
                       advance_soak, clock=lambda: ticks[0],
                       diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                       report=reports.append)
            assert any("soak=stream_complete" in line and "source_frames=132300" in line for line in reports)
            assert reports[-1] == "Selected client stream restored; temporary stream removed"
            assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"

            for omitted in ("queue_drops", "resyncs", "task_count"):
                ticks = [0.0]
                progress_serial = FakeProgressSerial(initial=False)
                class MissingCounter(ProgressConnection):
                    def sendall(self, data):
                        FakeConnection.sendall(self, data)
                        progress_serial.frames += len(data) // 4
                        progress_serial.sends += 1
                        if progress_serial.sends % 50 == 0:
                            fields = {"decoded_frames": progress_serial.frames,
                                      "written_frames": progress_serial.frames,
                                      "transmitted_frames": progress_serial.frames,
                                      "dma_underruns": 0, "dma_zero_scheduled": 0,
                                      "queue_drops": 0, "resyncs": 0, "task_count": 12}
                            progress_serial.data.extend((" ".join(
                                f"{key}={value}" for key, value in fields.items() if key != omitted) + "\n").encode())
                try:
                    soak_cycle(session, soak_args, lambda: MissingCounter(progress_serial),
                               lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=lambda _line: None)
                except RuntimeError as exc:
                    assert f"Missing board diagnostics during soak: {omitted}" in str(exc), str(exc)
                else:
                    raise AssertionError(f"accepted soak without {omitted}")

            ticks = [0.0]
            progress_serial = FakeProgressSerial(initial=False)
            progress_serial.data.extend(b"decoder_progress=0 written_frames=0 "
                                        b"dma_underruns=0 dma_zero_scheduled=0\n")
            try:
                soak_cycle(session, soak_args, FakeConnection,
                           lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                           clock=lambda: ticks[0],
                           diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                           report=lambda _line: None)
            except RuntimeError as exc:
                assert "output" in str(exc)
            else:
                raise AssertionError("accepted short soak without output diagnostics")
            assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"

            for increment in (None, "dma_underruns", "queue_drops", "resyncs"):
                ticks = [0.0]
                soak_reports = []
                progress_serial = FakeProgressSerial(initial=False)
                progress_serial.data.extend(b"decoder_progress=0 written_frames=0 transmitted_frames=0 "
                                            b"dma_underruns=2 dma_zero_scheduled=5 reconnects=3 queue_pauses=1 "
                                            b"queue_drops=4 resyncs=2 resync_dropped_frames=7 task_count=12\n")
                class ExistingCounters(ProgressConnection):
                    def sendall(self, data):
                        super().sendall(data)
                        if progress_serial.sends in (50, 100, 150):
                            progress_serial.data.extend(
                                f"transmitted_frames={progress_serial.frames} "
                                f"dma_underruns={3 if increment == 'dma_underruns' and progress_serial.sends >= 100 else 2} "
                                f"queue_drops={5 if increment == 'queue_drops' and progress_serial.sends >= 100 else 4} "
                                f"resyncs={3 if increment == 'resyncs' and progress_serial.sends >= 100 else 2} "
                                f"task_count={12 + progress_serial.sends // 50} "
                                "resync_dropped_frames=9 dma_zero_scheduled=5 reconnects=3 queue_pauses=1\n".encode())
                try:
                    soak_cycle(session, soak_args, lambda: ExistingCounters(progress_serial),
                               lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=soak_reports.append)
                except RuntimeError as exc:
                    assert increment and f"{increment} increased" in str(exc), (str(exc), soak_reports)
                else:
                    assert increment is None, soak_reports
                    assert any("task_min=13 task_max=15 task_latest=15" in line for line in soak_reports)
                    assert any("resync_dropped_frames=9" in line for line in soak_reports)
                assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"

            ticks = [0.0]
            progress_serial = FakeProgressSerial(initial=False)
            progress_serial.data.extend(b"decoder_progress=4294967290 written_frames=4294967290 "
                                        b"transmitted_frames=4294967290 dma_underruns=0 dma_zero_scheduled=0 "
                                        b"queue_drops=0 resyncs=0 task_count=12\n")
            class WrappedProgress(ProgressConnection):
                def sendall(self, data):
                    super().sendall(data)
                    if progress_serial.sends % 50 == 0:
                        progress_serial.data.extend(
                            f"decoder_progress={progress_serial.frames} written_frames={progress_serial.frames} "
                            f"transmitted_frames={progress_serial.frames}\n".encode())
            wrap_reports = []
            soak_cycle(session, soak_args, lambda: WrappedProgress(progress_serial),
                       lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                       clock=lambda: ticks[0],
                       diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                       report=wrap_reports.append)
            assert any("output_frames_delta=88200" in line for line in wrap_reports)
            assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"

            for serial_line, expected in (
                (b"decoder_progress=0 dma_underruns=0 dma_zero_scheduled=0 queue_drops=0 resyncs=0 task_count=12\n", "playback"),
                (b"decoder_progress=0 written_frames=0 transmitted_frames=0 dma_underruns=0 dma_zero_scheduled=0 queue_drops=0 resyncs=0 task_count=12\n", "stalled"),
                (b"decoder_progress=0 written_frames=0 transmitted_frames=0 dma_underruns=1 dma_zero_scheduled=0 queue_drops=0 resyncs=0 task_count=12\n", "stalled")):
                ticks = [0.0]
                progress_serial = FakeProgressSerial(initial=False)
                progress_serial.data.extend(serial_line)
                def slow_sleep(_seconds):
                    ticks[0] += 2
                try:
                    soak_cycle(session, soak_args, FakeConnection, slow_sleep,
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=lambda _line: None)
                except RuntimeError as exc:
                    assert expected in str(exc), str(exc)
                else:
                    raise AssertionError(f"accepted soak diagnostics: {serial_line!r}")
                assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"

            ticks = [0.0]
            progress_serial = FakeProgressSerial()
            progress_serial.data.extend(b"errors=0\n")
            class ErrorConnection(ProgressConnection):
                def sendall(self, data):
                    super().sendall(data)
                    if progress_serial.sends == 100:
                        progress_serial.data.extend(b"errors=1\n")
            try:
                soak_cycle(session, soak_args, lambda: ErrorConnection(progress_serial),
                           lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                           clock=lambda: ticks[0],
                           diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                           report=lambda _line: None)
            except RuntimeError as exc:
                assert "errors increased" in str(exc)
            else:
                raise AssertionError("accepted errors during soak")
            assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"

            for fault, expected in ((None, None), ("idle_delayed", None),
                                    ("missing", "Missing board progress"),
                                    ("stalled", "did not progress within 10s"),
                                    ("post_idle_stall", "did not progress within 10s"),
                                    ("decoder_only", "did not progress within 10s"),
                                    ("playback_only", "did not progress within 10s"),
                                    ("written_only", "did not progress within 10s"),
                                    ("heap_missing", "Missing board transition diagnostic"),
                                    ("wrong_format", "format/codec"),
                                    ("wrong_codec", "format/codec"),
                                    ("stale_format", "format/codec"),
                                    ("idle_output", "transmitted frames advanced during source idle"),
                                    ("reboot", "Board reboot"),
                                    ("split_reboot", "Board reboot"),
                                    ("overrun", "Serial backlog")):
                ticks = [0.0]
                serial_port = FakeProgressSerial(initial=False)
                serial_port.next_sample = 1
                serial_port.output = 0
                if fault != "missing":
                    serial_port.data.extend(b"progress codec=1 fmt=44100:16:2 decoder_progress=0 "
                                            b"written_frames=0 transmitted_frames=0 "
                                            b"task_count=12 heap=40000 "
                                            + (b"" if fault == "heap_missing" else b"largest=20000 ")
                                            + b"\n")
                diagnostics = Diagnostics(serial_port, clock=lambda: ticks[0])

                def transition_sample():
                    if fault == "stale_format":
                        format_fields = ""
                    else:
                        format_fields = ("codec=2 fmt=48000:16:2 " if fault == "wrong_format" else
                                         "codec=2 fmt=44100:16:2 " if fault == "wrong_codec" else
                                         f"codec={2 if fault in (None, 'idle_delayed') else 1} fmt=44100:16:2 ")
                    frames = 0 if fault == "stalled" else min(serial_port.sends, 50) * 882 if fault == "post_idle_stall" else serial_port.sends * 882
                    fields = [f"progress {format_fields}",
                              f"decoder_progress={0 if fault == 'playback_only' else frames}",
                              f"written_frames={0 if fault == 'decoder_only' else frames}",
                              f"transmitted_frames={0 if fault in ('decoder_only', 'written_only', 'stalled') else serial_port.output if fault == 'idle_output' else frames}"]
                    fields += ["task_count=12", "heap=40000"]
                    if fault != "heap_missing":
                        fields.append("largest=20000")
                    serial_port.data.extend((" ".join(fields) + "\n").encode())

                def advance_transition(seconds):
                    ticks[0] += seconds
                    while serial_port.next_sample <= ticks[0]:
                        if serial_port.sends and fault != "missing":
                            if fault == "idle_output" and serial_port.next_sample >= 3 and serial_port.sends == 50:
                                serial_port.output += 1
                            transition_sample()
                        serial_port.next_sample += 1.2 if fault == "idle_delayed" else 1

                class TransitionConnection(FakeConnection):
                    def sendall(self, data):
                        super().sendall(data)
                        serial_port.sends += 1
                        if serial_port.sends == 1:
                            if fault == "reboot":
                                serial_port.data.extend(b"rst:0x1\n")
                            elif fault == "split_reboot":
                                serial_port.data.extend(b"rst:0")
                            elif fault == "overrun":
                                serial_port.data.extend(b"x" * 4097)
                        serial_port.output = serial_port.sends * 882
                        if fault == "idle_delayed" and serial_port.sends == 50:
                            serial_port.next_sample = 2.9
                        if serial_port.sends % 50 == 0 and fault != "missing":
                            if fault == "split_reboot":
                                serial_port.data.extend(b"x1\n")
                            transition_sample()

                try:
                    result = transition_cycle(session, transition_args, 1 if fault in (None, "idle_delayed") else 0, TransitionConnection,
                                              advance_transition,
                                              clock=lambda: ticks[0], diagnostics=diagnostics)
                except RuntimeError as exc:
                    assert expected and expected in str(exc), (fault, str(exc))
                else:
                    assert fault in (None, "idle_delayed"), f"accepted {fault} transition diagnostics"
                    assert result == {"task_count": 12, "heap": 40000, "largest": 20000}
                    assert Fake.mute_calls[-2:] == [True, False]
                    assert "codec=flac" in Fake.uris[-1]
                assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"

            trend = {key: [] for key in ("task_count", "heap", "largest")}
            for count in (12, 13, 13):
                record_transition_trend(trend, {"task_count": count, "heap": 40000, "largest": 20000})
            try:
                record_transition_trend(trend, {"task_count": 13, "heap": 40000, "largest": 20000})
            except RuntimeError as exc:
                assert "task count grew" in str(exc)
            else:
                raise AssertionError("accepted sustained transition task growth")

            for readings, should_fail in (((40000, 39900, 40100, 39800, 40050, 39700), False),
                                          ((40000,) * 36 + (34000,) * 64, False),
                                          ((40000,) * 72 + (34000,) * 28, False),
                                          ((40000,) * 36 + (34000,) * 36 + (28000,) * 28, True)):
                trend = {key: [] for key in ("task_count", "heap", "largest")}
                try:
                    for free in readings:
                        record_transition_trend(trend, {"task_count": 12, "heap": free,
                                                        "largest": free // 2})
                except RuntimeError as exc:
                    assert should_fail and "heap" in str(exc)
                else:
                    assert not should_fail, "accepted sustained transition heap decline"
            trend = {key: [] for key in ("task_count", "heap", "largest")}
            try:
                for largest in (20000,) * 36 + (14000,) * 36 + (8000,) * 28:
                    record_transition_trend(trend, {"task_count": 12, "heap": 40000,
                                                    "largest": largest})
            except RuntimeError as exc:
                assert "largest" in str(exc)
            else:
                raise AssertionError("accepted sustained largest-block decline")

            ticks = [0.0]
            reports = []
            sources = []
            progress_serial = FakeProgressSerial()
            idle_samples = [0]
            def connect_recovery():
                source = ProgressConnection(progress_serial)
                sources.append(source)
                return source
            def advance(seconds):
                ticks[0] += seconds
                if progress_serial.sends == 50 and any("phase=source_idle" in line for line in reports):
                    idle_samples[0] += 1
                    progress_serial.data.extend(
                        f"decoder_progress={progress_serial.frames} "
                        f"transmitted_frames={progress_serial.frames + min(idle_samples[0], 2)} "
                        f"queue_ms={1600 if idle_samples[0] <= 2 else 0}\n".encode())
            recovery_cycle(session, recovery_args, connect_recovery, advance,
                           clock=lambda: ticks[0],
                           diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                           report=reports.append)
            assert len(sources) == 2
            assert list(dict.fromkeys(line.split(" phase=")[1].split()[0]
                                      for line in reports if " phase=" in line)) == [
                "continuous", "source_idle", "idle_resume",
                "source_disconnected", "disconnect_resume"]
            assert any("source_frames_total=132300" in line for line in reports)
            assert sum("playback_resume_s=" in line for line in reports) == 3
            assert "sampleformat=44100:16:2&codec=pcm" in Fake.uris[-1]
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay"
            assert len(Fake.state["streams"]) == 1 and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial()
            idle_samples = [0]
            stale_reports = []
            def advance_stale_idle(seconds):
                ticks[0] += seconds
                if progress_serial.sends == 50 and any("phase=source_idle" in line for line in stale_reports):
                    idle_samples[0] += 1
                    progress_serial.data.extend(
                        f"decoder_progress={progress_serial.frames} "
                        f"transmitted_frames={progress_serial.frames + idle_samples[0]} "
                        f"queue_ms={1600 if idle_samples[0] <= 2 else 0}\n".encode())
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial), advance_stale_idle,
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=stale_reports.append)
            except RuntimeError as exc:
                assert "output lock" in str(exc)
            else:
                raise AssertionError("accepted stale playback during source idle")
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial()
            late_reports = []
            late_samples = [0]
            recovery_args.idle_seconds = 12
            def advance_late_tail(seconds):
                ticks[0] += seconds
                if progress_serial.sends == 50 and any("phase=source_idle" in line for line in late_reports):
                    late_samples[0] += 1
                    number = late_samples[0]
                    queue = 1600 if number <= 2 or number == 5 else 0
                    decoder = progress_serial.frames + (1 if number >= 5 else 0)
                    transmitted = progress_serial.frames + min(number, 2) + (1 if number >= 5 else 0)
                    progress_serial.data.extend(
                        f"decoder_progress={decoder} transmitted_frames={transmitted} "
                        f"queue_ms={queue}\n".encode())
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial), advance_late_tail,
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=late_reports.append)
            finally:
                recovery_args.idle_seconds = 12
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial(buffer_ms=8000, queue_hwm_ms=4000)
            large_buffer_reports = []
            large_buffer_samples = [0]
            def advance_large_buffer(seconds):
                ticks[0] += seconds
                if progress_serial.sends == 50 and any("phase=source_idle" in line for line in large_buffer_reports):
                    large_buffer_samples[0] += 1
                    number = large_buffer_samples[0]
                    # A delayed server tail at 12s remains within the measured
                    # 8s server buffer plus 4s observed queue and 4s margin.
                    delayed = number >= 12
                    progress_serial.data.extend(
                        f"decoder_progress={progress_serial.frames + delayed} "
                        f"transmitted_frames={progress_serial.frames + delayed} "
                        f"queue_ms={1600 if number < 3 or number == 12 else 0}\n".encode())
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial), advance_large_buffer,
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=large_buffer_reports.append)
            except RuntimeError as exc:
                assert "too short for 16s drain" in str(exc), str(exc)
            else:
                raise AssertionError("accepted idle shorter than effective server buffer and queue bound")
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial(buffer_ms=8000, queue_hwm_ms=4000)
            large_buffer_reports.clear()
            large_buffer_samples[0] = 0
            recovery_args.idle_seconds = 18
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial), advance_large_buffer,
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=large_buffer_reports.append)
            finally:
                recovery_args.idle_seconds = 12
            assert any("idle_lock_deadline_s=16 buffer_ms=8000" in line
                       for line in large_buffer_reports)
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial(buffer_ms=28000, queue_hwm_ms=4000)
            recovery_args.idle_seconds = 40
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial),
                               lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=lambda _line: None)
            except RuntimeError as exc:
                assert "drain bound 36s exceeds 30s cap" in str(exc), str(exc)
            else:
                raise AssertionError("accepted a source buffer beyond the drain cap")
            finally:
                recovery_args.idle_seconds = 12
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial(generation=7)
            progress_serial.data.extend(
                b"progress generation=7 codec=1 fmt=44100:16:2 decoder_progress=1 "
                b"written_frames=1 transmitted_frames=1 queue_ms=1600 "
                b"queue_hwm_ms=1600 buffer_ms=900\n")
            class PriorStreamProgress(ProgressConnection):
                def sendall(self, data):
                    FakeConnection.sendall(self, data)
                    progress_serial.frames += len(data) // 4
                    progress_serial.sends += 1
                    if progress_serial.sends % 50 == 0:
                        progress_serial.data.extend(
                            f"progress generation=7 codec=1 fmt=44100:16:2 "
                            f"decoder_progress={progress_serial.frames} "
                            f"decoded_frames={progress_serial.frames} "
                            f"written_frames={progress_serial.frames} "
                            f"transmitted_frames={progress_serial.frames} "
                            "queue_ms=1600 queue_hwm_ms=1600 buffer_ms=900\n".encode())
            try:
                recovery_cycle(session, recovery_args,
                               lambda: PriorStreamProgress(progress_serial),
                               lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=lambda _line: None)
            except RuntimeError as exc:
                assert "new-generation PCM player diagnostics" in str(exc), str(exc)
            else:
                raise AssertionError("accepted same-format prior generation for idle buffer bound")
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial(initial=False)
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial),
                               lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=lambda _line: None)
            except RuntimeError as exc:
                assert "fresh player generation before recovery assignment" in str(exc), str(exc)
            else:
                raise AssertionError("accepted recovery without pre-assignment generation")
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial()
            replay_reports = []
            replay_samples = [0]
            recovery_args.idle_seconds = 12
            def advance_after_lock(seconds):
                ticks[0] += seconds
                if progress_serial.sends == 50 and any("phase=source_idle" in line for line in replay_reports):
                    replay_samples[0] += 1
                    number = replay_samples[0]
                    progress_serial.data.extend(
                        f"decoder_progress={progress_serial.frames} "
                        f"transmitted_frames={progress_serial.frames + min(number, 2) + (number >= 11)} "
                        f"queue_ms={1600 if number <= 2 else 0}\n".encode())
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial), advance_after_lock,
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=replay_reports.append)
            except RuntimeError as exc:
                assert "transmitted frames advanced during source idle" in str(exc)
            else:
                raise AssertionError("accepted replay after source-idle output lock")
            finally:
                recovery_args.idle_seconds = 12
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial()
            no_drain_reports = []
            def advance_no_drain(seconds):
                ticks[0] += seconds
                if progress_serial.sends == 50 and any("phase=source_idle" in line for line in no_drain_reports):
                    progress_serial.data.extend(
                        f"decoder_progress={progress_serial.frames} "
                        f"transmitted_frames={progress_serial.frames} queue_ms=1600\n".encode())
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial), advance_no_drain,
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=no_drain_reports.append)
            except RuntimeError as exc:
                assert "output lock" in str(exc).lower()
            else:
                raise AssertionError("accepted a pre-drain output plateau")
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial()
            recovery_args.idle_seconds = 3
            try:
                recovery_cycle(session, recovery_args,
                               lambda: ProgressConnection(progress_serial),
                               lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=lambda _line: None)
            except RuntimeError as exc:
                assert "too short for 10s drain and post-lock evidence" in str(exc)
            else:
                raise AssertionError("accepted source idle shorter than queued drain evidence")
            finally:
                recovery_args.idle_seconds = 12
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay" and not journal.exists()

            class FaultSerial:
                def __init__(self):
                    self.data = bytearray(b"decoded_frames=100 written_frames=100 transmitted_frames=100 rx_bytes=100\n")
                @property
                def in_waiting(self):
                    return len(self.data)
                def read(self, count):
                    result = bytes(self.data[:count])
                    del self.data[:count]
                    return result

            for fault, stalled_output in (("server-outage", False), ("silent-peer", False),
                                          ("server-outage", True)):
                ticks = [0.0]
                serial_port = FaultSerial()
                reports, stages = [], []
                fault_args.fault = fault
                diagnostics = Diagnostics(serial_port, clock=lambda: ticks[0])
                def operator(stage, _fault):
                    stages.append(stage)
                    if stage == "restore":
                        serial_port.data.extend(b"Connection established\n")
                def advance(seconds):
                    ticks[0] += seconds
                    elapsed = int(ticks[0])
                    if not stages:
                        serial_port.data.extend(b"decoded_frames=110 written_frames=110 transmitted_frames=110\n")
                    if stages and stages[-1] == "start" and elapsed <= 301 and (elapsed - 1) % 30 == 0:
                        if fault == "server-outage":
                            serial_port.data.extend(b"Connect attempt failed (10 consecutive), retrying in 30000 ms\n")
                        else:
                            if elapsed == 31:
                                serial_port.data.extend(b"Connection established\n")
                            serial_port.data.extend(
                                f"rx_bytes=100 last_msg_ms={(elapsed - 1) * 1000} last_tcp_ms={(elapsed - 1) * 1000}\n".encode())
                            if elapsed == 151:
                                serial_port.data.extend(b"Snapserver peer stale for 150000 ms; reconnecting\n")
                    if stages and stages[-1] == "restore" and elapsed > 301:
                        transmitted = 110 if stalled_output else 200
                        serial_port.data.extend(
                            f"decoded_frames=200 written_frames=200 transmitted_frames={transmitted}\n".encode())
                if stalled_output:
                    try:
                        network_recovery_cycle(session, fault_args, advance, operator,
                                               clock=lambda: ticks[0], diagnostics=diagnostics,
                                               report=reports.append)
                    except RuntimeError as exc:
                        assert "transmitted" in str(exc)
                    else:
                        raise AssertionError("accepted decoder/write progress without I2S transmission")
                else:
                    network_recovery_cycle(session, fault_args, advance, operator,
                                           clock=lambda: ticks[0], diagnostics=diagnostics,
                                           report=reports.append)
                assert stages == ["start", "restore"]
                assert ticks[0] >= (332 if fault == "silent-peer" else 302)
                assert any("phase=recovered" in line for line in reports) == (not stalled_output)
                assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"

            typed_faults = {
                "wifi-disconnect": (b"net wifi=ip-lost\nsocket reconnect=wifi-change\n", b"net wifi=ip-ready\n"),
                "wifi-dhcp": (b"net wifi=ip-ready\nsocket reconnect=wifi-change\n", b""),
                "ethernet-no-cable-boot": (b"ESP-ROM:esp32s3\nrst:0x1\nnet boot=ethernet\nnet eth=link-down\nnet eth=waiting-ip\n",
                                           b"net eth=link-up\nnet eth=ip-ready\n"),
                "ethernet-cable": (b"net eth=link-down\nsocket reconnect=eth-change\n",
                                   b"net eth=link-up\nnet eth=ip-ready\n"),
                "ethernet-dhcp": (b"net eth=ip-ready\nsocket reconnect=eth-change\n", b""),
                "snapserver-restart": (b"socket reconnect=peer-close\n", b""),
            }
            for fault, (lost, ready) in typed_faults.items():
                for failure in (None, "missing-event", "reboot", "overrun", "no-queue",
                                *(["boot-zero"] if fault == "ethernet-no-cable-boot" else [])):
                    ticks = [0.0]
                    serial_port = FaultSerial()
                    first = b"1000000" if fault == "ethernet-no-cable-boot" else b"100"
                    serial_port.data = bytearray(b"progress codec=1 fmt=44100:16:2 decoder_progress=" + first +
                                                 b" written_frames=" + first + b" transmitted_frames=" + first +
                                                 b" queue_ms=50\n")
                    diagnostics = Diagnostics(serial_port, clock=lambda: ticks[0])
                    stages = []
                    fault_args.fault = fault
                    fault_args.duration = 2
                    fault_args.recovery_queue_ms = 50 if fault == "ethernet-no-cable-boot" else None
                    def typed_operator(stage, _fault):
                        stages.append(stage)
                        if stage == "start":
                            serial_port.data.extend(b"" if failure == "missing-event" else lost)
                            if fault in ("wifi-dhcp", "ethernet-dhcp"):
                                serial_port.data.extend(b"Connection established\n")
                        else:
                            serial_port.data.extend(ready + b"Connection established\n")
                    def typed_advance(seconds):
                        ticks[0] += seconds
                        if not stages:
                            serial_port.data.extend(b"progress codec=1 fmt=44100:16:2 "
                                                    b"decoder_progress=110 written_frames=110 "
                                                    b"transmitted_frames=110 queue_ms=50\n")
                        elif stages[-1] == "restore" or fault in ("wifi-dhcp", "ethernet-dhcp"):
                            if failure == "reboot":
                                serial_port.data.extend(b"rst:0x1\n")
                            if failure == "overrun":
                                serial_port.data.extend(b"x" * 5000)
                            frame = b"0" if failure == "boot-zero" else str(200 + int(ticks[0])).encode()
                            serial_port.data.extend(b"progress codec=1 fmt=44100:16:2 "
                                                    + b"decoder_progress=" + frame + b" written_frames=" + frame +
                                                    b" transmitted_frames=" + frame + b" "
                                                    + b"queue_ms=" + (b"0" if failure == "no-queue" else b"50") + b"\n")
                    try:
                        typed_network_recovery_cycle(session, fault_args, typed_advance, typed_operator,
                                                     clock=lambda: ticks[0], diagnostics=diagnostics,
                                                     report=lambda _line: None)
                    except RuntimeError as exc:
                        assert failure and ("typed network event" if failure == "missing-event" else
                                            "reboot" if failure == "reboot" else
                                            "overrun" if failure == "overrun" else
                                            "progress" if failure == "boot-zero" else "queue") in str(exc).lower(), (fault, failure, exc)
                    else:
                        assert failure is None, (fault, failure)
                    assert stages == (["start"] if fault in ("wifi-dhcp", "ethernet-dhcp") and failure is None
                                      else ["start", "restore"])
                    assert not journal.exists() and Fake.state["groups"][1]["stream_id"] == "AirPlay"
            fault_args.duration = 300

            for failure in ("stale-buffer", "interrupt"):
                ticks = [0.0]
                serial_port = FaultSerial()
                serial_port.data = bytearray(b"progress codec=1 fmt=44100:16:2 decoder_progress=100 "
                                             b"written_frames=100 transmitted_frames=100 queue_ms=50\n")
                stages = []
                fault_args.fault = "wifi-dhcp"
                fault_args.duration = 2
                fault_args.recovery_queue_ms = None
                def dhcp_operator(stage, _fault):
                    stages.append(stage)
                    if stage == "start":
                        serial_port.data.extend(b"net wifi=ip-ready\nsocket reconnect=wifi-change\n"
                                                b"Connection established\nprogress codec=1 fmt=44100:16:2 "
                                                b"decoder_progress=999 written_frames=999 "
                                                b"transmitted_frames=999 queue_ms=50\n")
                def dhcp_advance(seconds):
                    if stages and failure == "interrupt":
                        raise KeyboardInterrupt
                    ticks[0] += seconds
                    if not stages:
                        serial_port.data.extend(b"progress codec=1 fmt=44100:16:2 decoder_progress=110 "
                                                b"written_frames=110 transmitted_frames=110 queue_ms=50\n")
                try:
                    typed_network_recovery_cycle(session, fault_args, dhcp_advance, dhcp_operator,
                                                 clock=lambda: ticks[0],
                                                 diagnostics=Diagnostics(serial_port, clock=lambda: ticks[0]),
                                                 report=lambda _line: None)
                except BaseException as exc:
                    assert (isinstance(exc, KeyboardInterrupt) if failure == "interrupt" else
                            isinstance(exc, RuntimeError) and "progress" in str(exc)), (failure, exc)
                else:
                    raise AssertionError(f"accepted {failure} DHCP recovery")
                assert stages == ["start", "restore"]
            fault_args.duration = 300

            ticks = [0.0]
            serial_port = FaultSerial()
            stages = []
            fault_args.fault = "server-outage"
            diagnostics = Diagnostics(serial_port, clock=lambda: ticks[0])
            def no_attempts(seconds):
                ticks[0] += 30 if stages else seconds
                if not stages:
                    serial_port.data.extend(b"decoded_frames=110 written_frames=110 transmitted_frames=110\n")
            try:
                network_recovery_cycle(session, fault_args, no_attempts,
                                       lambda stage, _fault: stages.append(stage),
                                       clock=lambda: ticks[0], diagnostics=diagnostics,
                                       report=lambda _line: None)
            except RuntimeError as exc:
                assert "without required evidence" in str(exc)
            else:
                raise AssertionError("accepted outage without ten failed attempts")
            assert stages == ["start", "restore"] and not journal.exists()

            for interrupt in (KeyboardInterrupt, EOFError):
                ticks = [0.0]
                serial_port = FaultSerial()
                stages = []
                diagnostics = Diagnostics(serial_port, clock=lambda: ticks[0])
                def advance_start(seconds):
                    ticks[0] += seconds
                    serial_port.data.extend(b"decoded_frames=110 written_frames=110 transmitted_frames=110\n")
                def interrupted_operator(stage, _fault):
                    stages.append(stage)
                    if stage == "start":
                        raise interrupt
                try:
                    network_recovery_cycle(session, fault_args, advance_start,
                                           interrupted_operator, clock=lambda: ticks[0],
                                           diagnostics=diagnostics, report=lambda _line: None)
                except interrupt:
                    pass
                else:
                    raise AssertionError("accepted interrupted fault setup")
                assert stages == ["start", "restore"] and not journal.exists()

            ticks = [0.0]
            serial_port = FaultSerial()
            stages = []
            fault_args.fault = "silent-peer"
            diagnostics = Diagnostics(serial_port, clock=lambda: ticks[0])
            def early_bytes_operator(stage, _fault):
                stages.append(stage)
                if stage == "start":
                    serial_port.data.extend(b"Connection established\nrx_bytes=101 last_msg_ms=1000 last_tcp_ms=1000\n")
            try:
                network_recovery_cycle(session, fault_args, advance_start,
                                       early_bytes_operator, clock=lambda: ticks[0],
                                       diagnostics=diagnostics, report=lambda _line: None)
            except RuntimeError as exc:
                assert "received bytes" in str(exc)
            else:
                raise AssertionError("accepted early bytes from silent peer")
            assert stages == ["start", "restore"] and not journal.exists()

            session.start(source_uri(selected, "validation"))
            session.set_mute(True)
            assert Fake.state["groups"][1]["muted"] is True and journal.exists()
            session.cleanup()
            assert Fake.state["groups"][1]["muted"] is False and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial()
            class InterruptedConnection(ProgressConnection):
                def sendall(self, data):
                    super().sendall(data)
                    if progress_serial.sends == 1:
                        raise KeyboardInterrupt
            try:
                transition_cycle(session, transition_args, 2,
                                 lambda: InterruptedConnection(progress_serial),
                                 lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                                 diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                                 clock=lambda: ticks[0])
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("transition did not interrupt")
            assert Fake.state["groups"][1]["muted"] is False and not journal.exists()

            ticks = [0.0]
            progress_serial = FakeProgressSerial()
            class InterruptedProgressConnection(ProgressConnection):
                def sendall(self, data):
                    super().sendall(data)
                    if progress_serial.sends == 51:
                        raise KeyboardInterrupt
            try:
                def advance_interrupted_recovery(seconds):
                    ticks[0] += seconds
                    if progress_serial.sends == 50:
                        progress_serial.data.extend(
                            f"decoder_progress={progress_serial.frames} "
                            f"transmitted_frames={progress_serial.frames} queue_ms=0\n".encode())
                recovery_cycle(session, recovery_args,
                               lambda: InterruptedProgressConnection(progress_serial),
                               advance_interrupted_recovery,
                               clock=lambda: ticks[0],
                               diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                               report=lambda _line: None)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("recovery did not interrupt")
            assert Fake.state["groups"][1]["stream_id"] == "AirPlay"
            assert len(Fake.state["streams"]) == 1 and not journal.exists()

            for failure, expected in (("missing", "Missing fresh player generation"),
                                      ("stalled", "did not progress within 10s"),
                                      ("decoder_only", "did not progress within 10s"),
                                      ("reboot", "Board reboot detected"),
                                      ("split_reboot", "Board reboot detected")):
                ticks = [0.0]
                progress_serial = FakeProgressSerial(initial=failure != "missing")
                class FailingConnection(ProgressConnection):
                    def sendall(self, data):
                        FakeConnection.sendall(self, data)
                        if failure == "reboot" and not progress_serial.sends:
                            progress_serial.data.extend(b"rst:0x1\n")
                        if failure == "split_reboot":
                            if not progress_serial.sends:
                                progress_serial.data.extend(b"x1\n")
                            progress_serial.sent(data)  # Counters resume after reboot.
                            return
                        progress_serial.sends += 1
                        if failure == "decoder_only" and progress_serial.sends == 50:
                            progress_serial.data.extend(b"decoded_frames=44100 written_frames=0\n")
                try:
                    def failing_connect():
                        if failure == "split_reboot":
                            progress_serial.data.extend(b"rst:0")
                        return FailingConnection(progress_serial)
                    recovery_cycle(session, recovery_args,
                                   failing_connect,
                                   lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                                   clock=lambda: ticks[0],
                                   diagnostics=Diagnostics(progress_serial, clock=lambda: ticks[0]),
                                   report=lambda _line: None)
                except RuntimeError as exc:
                    assert expected in str(exc), (failure, str(exc))
                else:
                    raise AssertionError(f"accepted {failure} board progress")
                assert Fake.state["groups"][1]["stream_id"] == "AirPlay"
                assert len(Fake.state["streams"]) == 1 and not journal.exists()

            session.start(source_uri(selected, "validation"))
            session.set_mute(True)
            Fake.state["groups"][1]["muted"] = False  # Concurrent user change wins.
            session.cleanup()
            assert Fake.state["groups"][1]["muted"] is False and not journal.exists()

            session.start(source_uri(selected, "validation"))
            prior_journal = journal.read_bytes()
            prior_stream = Fake.state["groups"][1]["stream_id"]
            def unexpected_fault(_stage, _fault):
                raise AssertionError("unexpected network fault")
            try:
                network_recovery_cycle(session, fault_args, lambda _seconds: None,
                                       unexpected_fault,
                                       diagnostics=Diagnostics(FaultSerial()))
            except RuntimeError as exc:
                assert "Recover the previous session first" in str(exc)
            else:
                raise AssertionError("accepted a network fault with an existing journal")
            try:
                transition_cycle(session, transition_args, 3, FakeConnection, lambda _seconds: None)
            except RuntimeError as exc:
                assert "Recover the previous session first" in str(exc)
            else:
                raise AssertionError("accepted an existing recovery journal")
            assert journal.read_bytes() == prior_journal
            assert Fake.state["groups"][1]["stream_id"] == prior_stream
            session.cleanup()

            class FakeSerial:
                data = (b"password=secret fmt=44100:16:2 codec=2 rx_bytes=123 chunks=4 "
                        b"decoder_progress=12 player_progress=9 heap_free=400 "
                        b"heap_largest=200 queue_occupancy=2\n")
                @property
                def in_waiting(self):
                    return len(self.data)
                def read(self, count):
                    result, self.data = self.data[:count], self.data[count:]
                    return result
            diagnostics = Diagnostics(FakeSerial())
            diagnostics.poll()
            assert all(field in diagnostics.last for field in
                       ("decoder_progress", "player_progress", "heap_free",
                        "heap_largest", "queue_occupancy"))
            assert "unavailable" not in diagnostics.summary()
            assert "decoder_progress=12" in diagnostics.summary()
            assert "player_progress=9" in diagnostics.summary()
            assert "fmt=44100:16:2" in diagnostics.summary()
            assert "secret" not in diagnostics.summary()
            long_progress = FakeSerial()
            long_progress.data = (
                b"I (12345678) PLAYER: progress codec=2 fmt=192000:32:2 "
                b"decoder_progress=5529600000 written_frames=5529599000 transmitted_frames=5529598000 "
                b"queue_ms=120 queue_high_ms=340 last_time_error_us=-12345 correction=0 "
                b"last_resync_reason=none queue_pauses=0 dma_zero_scheduled=7 "
                b"dma_underruns=2 heap=123456 largest=65432\n")
            assert len(long_progress.data) > 240
            diagnostics = Diagnostics(long_progress)
            diagnostics.poll()
            assert diagnostics.last["dma_zero_scheduled"][1] == "7"
            assert diagnostics.last["dma_underruns"][1] == "2"
            sample = FakeSerial()
            sample.data = (b"progress codec=2 fmt=44100:16:2 rx_bytes=123 chunks=4 reconnects=0 heap=400 largest=200\n"
                           b"last_msg_ms=10 last_tcp_ms=12 last_audio_ms=14\n"
                           b"progress codec=2 fmt=44100:16:2 decoder_progress=12 written_frames=9 transmitted_frames=8\n"
                           b"queue_ms=50 queue_hwm_ms=80\n"
                           b"last_time_error_us=-75 correction=2 last_resync_reason=none "
                           b"queue_pauses=0 dma_zero_scheduled=0 dma_underruns=0 heap=400 largest=200\n"
                           b"queue_drops=4 resync_dropped_frames=7 resyncs=2 task_count=12\n")
            diagnostics = Diagnostics(sample)
            diagnostics.poll()
            assert diagnostics.last["last_time_error_us"][1] == "-75"
            assert diagnostics.last["correction"][1] == "2"
            assert diagnostics.last["queue_hwm_ms"][1] == "80"
            assert diagnostics.progress(("transmitted_frames",))[2] == "8"
            assert {field: diagnostics.last[field][1] for field in
                    ("queue_drops", "resync_dropped_frames", "resyncs", "task_count")} == {
                        "queue_drops": "4", "resync_dropped_frames": "7", "resyncs": "2", "task_count": "12"}
            split = FakeSerial()
            split.data = b"rst:0" + b"x" * 2995
            diagnostics = Diagnostics(split)
            diagnostics.poll()
            assert not diagnostics.overrun
            split.data = b"x1" + b"y" * 1998
            diagnostics.poll()
            assert diagnostics.overrun  # A split line cannot silently drop a reboot marker.

            class FormatSerial(FakeSerial):
                def __init__(self, failure=None):
                    self.data = (b"decoded_frames=100 written_frames=90 transmitted_frames=80 "
                                 b"flac_timestamp_warnings=3 codec=2 fmt=96000:24:2\n"
                                 if failure != "no_warnings" else
                                 b"decoded_frames=100 written_frames=90 transmitted_frames=80\n")
                    self.sends = 0
                    self.failure = failure
                def sent(self, _data):
                    self.sends += 1
                    if self.sends % 50 == 0:
                        frame = self.sends * 882
                        values = {"decoded_frames": frame + 100,
                                  "written_frames": frame + 90,
                                  "transmitted_frames": frame + 80,
                                  "flac_timestamp_warnings": 4 if self.failure == "startup_warning" else 3}
                        if self.failure != "stale_format":
                            values["codec"] = 1 if self.failure == "wrong_codec" else 2
                            values["fmt"] = "44100:16:2" if self.failure == "wrong_fmt" else "96000:24:2"
                        if self.failure == "stall":
                            values["written_frames"] = 90
                        if self.failure == "warning":
                            values["flac_timestamp_warnings"] = 4
                        if self.failure == "missing":
                            del values["transmitted_frames"]
                        self.data += (" ".join(f"{key}={value}" for key, value in values.items()) + "\n").encode()
                        if self.failure == "reboot":
                            self.data += b"ESP-ROM: reboot\n"
                        if self.failure == "overrun":
                            self.data += b"x" * 5000
                def tick(self, now):
                    if now >= 60 and self.failure != "stale_warning":
                        self.data += (b"flac_timestamp_warnings=4\n" if self.failure in ("late_warning", "startup_warning")
                                      else b"flac_timestamp_warnings=3\n")

            class FormatConnection(FakeConnection):
                def __init__(self, serial_port):
                    self.serial_port = serial_port
                def sendall(self, data):
                    super().sendall(data)
                    self.serial_port.sent(data)

            for failure, expected in ((None, None), ("stall", "playback"),
                                      ("warning", "timestamp"), ("late_warning", "timestamp"),
                                      ("startup_warning", "timestamp"),
                                      ("wrong_codec", "codec"), ("wrong_fmt", "format"),
                                      ("stale_format", "format"),
                                      ("missing", "output"),
                                      ("no_warnings", "flac_timestamp_warnings"),
                                      ("stale_warning", "flac_timestamp_warnings"),
                                      ("reboot", "reboot"), ("overrun", "overrun")):
                serial_port = FormatSerial(failure)
                Fake.format_serial = serial_port
                ticks = [0.0]
                diagnostics = Diagnostics(serial_port, clock=lambda: ticks[0])
                def advance(seconds):
                    ticks[0] += seconds
                    serial_port.tick(ticks[0])
                try:
                    formats_cycle(session, selected, lambda: FormatConnection(serial_port),
                                  advance, clock=lambda: ticks[0], diagnostics=diagnostics)
                except RuntimeError as exc:
                    assert expected and expected in str(exc).lower(), (failure, exc)
                else:
                    assert expected is None, f"accepted formats failure: {failure}"
                assert not journal.exists()
                assert Fake.state["groups"][1]["stream_id"] == "AirPlay"
            Fake.format_serial = None
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    print("Stream encoding, cleanup, concurrent changes and journal recovery pass")


def https_diagnostics_self_test():
    """Exercise actual pinned TLS, session renewal and JSON mapping locally."""
    import subprocess
    import ssl
    parsed = parse_options(["--scenario", "formats", "--server", "localhost", "--client-id", "client",
                            "--device-url", "https://127.0.0.1", "--fingerprint", "a" * 64,
                            "--rate", "44100", "--bits", "16", "--codec", "pcm", "--duration", "5"])
    assert parsed.serial_port is None and parsed.device_url == "https://127.0.0.1"
    for invalid in (("--device-url", "http://127.0.0.1"), ("--fingerprint", "bad")):
        argv = ["--scenario", "formats", "--server", "localhost", "--client-id", "client",
                "--device-url", "https://127.0.0.1", "--fingerprint", "a" * 64,
                "--rate", "44100", "--bits", "16", "--codec", "pcm", "--duration", "5"]
        argv[argv.index(invalid[0]) + 1] = invalid[1]
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parse_options(argv)
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("Accepted invalid remote diagnostics options")
    with tempfile.TemporaryDirectory() as directory:
        secret = Path(directory) / "password"
        secret.write_bytes(b"test-password-123\n")
        secret.chmod(0o600)
        assert management_password(secret) == b"test-password-123"
        secret.chmod(0o644)
        try:
            management_password(secret)
        except ValueError:
            pass
        else:
            raise AssertionError("Accepted world-readable password file")
        key, cert = Path(directory) / "key.pem", Path(directory) / "cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
                        "-days", "1"], check=True, capture_output=True)
        pem = ssl.PEM_cert_to_DER_cert(cert.read_text())
        fingerprint = hashlib.sha256(pem).hexdigest()
        password = b"test-password-123"
        snapshot = {"bootId": 9, "uptimeMs": 125000, "healthAgeMs": 0,
                    "playerAgeMs": 0, "sequence": 2, "overflow": 0,
                    "syncWriteFailures": 0,
                    "health": {"codec": 1, "rate": 44100, "bits": 16, "channels": 2,
                               "rxBytes": 400, "chunks": 4, "flacTimestampWarnings": 0,
                               "lastMessageMs": 1, "lastTcpMs": 1, "lastAudioMs": 1,
                               "reconnects": 0, "heap": 90000, "largest": 70000},
                    "player": {"codec": 1, "rate": 44100, "bits": 16, "channels": 2,
                               "generation": 2, "bufferMs": 900, "decodedFrames": 100,
                               "writtenFrames": 100, "transmittedFrames": 100,
                               "queueDrops": 0, "resyncDroppedFrames": 0, "resyncs": 0,
                               "queueMs": 40, "queueHighMs": 60, "timeErrorUs": -2,
                               "correction": 0, "resyncReason": 0, "queuePauses": 0,
                               "dmaZeroScheduled": 0, "dmaUnderruns": 0,
                               "taskCount": 12, "heap": 90000, "largest": 70000},
                    "events": [{"sequence": 1, "uptimeMs": 1000, "name": "boot-wifi", "value": 0},
                               {"sequence": 2, "uptimeMs": 120000, "name": "connected", "value": 0}]}
        class Fake(BaseHTTPRequestHandler):
            cookie = "a" * 64
            logins = 0
            outage = False
            outage_requests = 0
            def log_message(self, *_args):
                pass
            def do_GET(self):
                if self.path == "/":
                    body = ('const bootstrap = "' + 'b' * 64 + '";').encode()
                elif self.path == "/api/diagnostics":
                    if self.outage:
                        Fake.outage_requests += 1
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    if self.headers.get("Cookie") != "sid=" + self.cookie:
                        self.send_error(401)
                        return
                    body = json.dumps(snapshot).encode()
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if (self.path != "/api/login" or body != password or
                        self.headers.get("X-CSRF-Token") != "b" * 64 or
                        self.headers.get("Origin") != f"https://127.0.0.1:{self.server.server_port}"):
                    self.send_error(403)
                    return
                Fake.logins += 1
                self.send_response(200)
                self.send_header("Set-Cookie", "sid=" + self.cookie + "; Secure; HttpOnly")
                self.end_headers()
                self.wfile.write(b'{"csrf":"' + b"c" * 64 + b'"}')
        class FakeServer(ThreadingHTTPServer):
            def handle_error(self, *_args):
                pass  # A rejected TLS peer closes without issuing an HTTP request.
        server = FakeServer(("127.0.0.1", 0), Fake)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"https://127.0.0.1:{server.server_port}"
            diagnostics = HttpsDiagnostics(url, fingerprint, password)
            with patch(__name__ + ".HTTPSConnection", wraps=HTTPSConnection) as connections:
                diagnostics.poll()
            assert [call.kwargs["timeout"] for call in connections.call_args_list] == [5, 30, 5]
            assert diagnostics.player[1:4] == ("44100:16:2", 1, (100, 100, 100))
            assert diagnostics.last["last_time_error_us"][1] == -2
            assert diagnostics.events["connected"] == 1
            Fake.cookie = "d" * 64  # Expired session forces a fresh login.
            snapshot["uptimeMs"] += 1000
            snapshot["healthAgeMs"] = snapshot["playerAgeMs"] = 1000
            last_player = diagnostics.player
            diagnostics.poll()
            assert Fake.logins == 2
            assert diagnostics.player == last_player  # Old board sample is not freshened by polling.
            snapshot.update(uptimeMs=162000, healthAgeMs=37000, playerAgeMs=37000)
            try:
                diagnostics.poll()
            except RuntimeError as exc:
                assert "Stale device playerAgeMs" in str(exc)
            else:
                raise AssertionError("Accepted stale player sample")
            snapshot.update(bootId=10, uptimeMs=1000, healthAgeMs=-1, playerAgeMs=-1,
                            sequence=1, events=[{"sequence": 1, "uptimeMs": 0,
                                                 "name": "boot-ethernet", "value": 0}])
            diagnostics.poll()
            assert diagnostics.reboots > 0 and diagnostics.player is None
            snapshot["sequence"] = 35
            snapshot["events"] = [{"sequence": 35, "uptimeMs": 127000,
                                   "name": "connect-failed", "value": 1}]
            try:
                diagnostics.poll()
            except RuntimeError as exc:
                assert "event history gap" in str(exc)
            else:
                raise AssertionError("Accepted missed diagnostic events")
            try:
                HttpsDiagnostics(url, "0" * 64, password).poll()
            except RuntimeError as exc:
                assert "fingerprint" in str(exc)
            else:
                raise AssertionError("Accepted wrong certificate")
            assert Fake.logins == 2  # No secret sent to an unpinned endpoint.

            # Run actual scenarios through the adapter, including a management outage.
            Fake.outage = False
            snapshot.update(bootId=9, uptimeMs=125000, healthAgeMs=0, playerAgeMs=0,
                            sequence=2, overflow=0,
                            events=[{"sequence": 1, "uptimeMs": 1000, "name": "boot-wifi", "value": 0},
                                    {"sequence": 2, "uptimeMs": 120000, "name": "connected", "value": 0}])
            ticks = [125.0]
            def advance(seconds):
                ticks[0] += seconds
                snapshot["uptimeMs"] = round(ticks[0] * 1000)
                if not Fake.outage:
                    for key in ("decodedFrames", "writtenFrames", "transmittedFrames"):
                        snapshot["player"][key] += round(44100 * seconds)
            class ScenarioSession:
                def __init__(self):
                    self.journal = Path(directory) / "scenario.json"
                    self.group = {"id": "group", "stream_id": "existing",
                                  "clients": [{"id": "client"}]}
                def status(self):
                    return None
                def client_group(self, _status):
                    return self.group
                def start(self, uri):
                    name = parse_qs(urlparse(uri).query)["name"][0]
                    self.journal.write_text(json.dumps({"group_id": "group", "temp_stream": name}))
                    self.group["stream_id"] = name
                def cleanup(self):
                    self.group["stream_id"] = "existing"
                    self.journal.unlink()
                    return "clean"
            class Source:
                def __enter__(self):
                    return self
                def __exit__(self, *_args):
                    pass
                def sendall(self, data):
                    frames = len(data) // 4
                    for key in ("decodedFrames", "writtenFrames", "transmittedFrames"):
                        snapshot["player"][key] += frames
                    snapshot["health"]["rxBytes"] += len(data)
                    snapshot["health"]["chunks"] += 1
            scenario = ScenarioSession()
            remote = HttpsDiagnostics(url, fingerprint, password, clock=lambda: ticks[0])
            reports = []
            soak_cycle(scenario, SimpleNamespace(client_id="client", source_port=49534,
                       rate=44100, bits=16, codec="pcm", duration=3),
                       Source, advance, clock=lambda: ticks[0], diagnostics=remote,
                       report=reports.append)
            assert any(line.startswith("soak=stream_complete") for line in reports)
            assert any("remote_soak_unverified=" in line for line in reports)
            assert scenario.group["stream_id"] == "existing" and not scenario.journal.exists()

            def operator(stage, _fault):
                if stage == "start":
                    Fake.outage = True
                    remote.allow_unavailable = True
                else:
                    Fake.outage = False
                    remote.allow_unavailable = False
                    snapshot["events"].extend([
                        {"sequence": 3, "uptimeMs": snapshot["uptimeMs"], "name": "wifi-ip-lost", "value": 0},
                        {"sequence": 4, "uptimeMs": snapshot["uptimeMs"], "name": "reconnect-wifi-change", "value": 0},
                        {"sequence": 5, "uptimeMs": snapshot["uptimeMs"], "name": "wifi-ip-ready", "value": 0},
                        {"sequence": 6, "uptimeMs": snapshot["uptimeMs"], "name": "connected", "value": 0}])
                    snapshot["sequence"] = 6
            fault_reports = []
            typed_network_recovery_cycle(
                scenario, SimpleNamespace(client_id="client", fault="wifi-disconnect", duration=1),
                advance, operator, clock=lambda: ticks[0], diagnostics=remote,
                report=fault_reports.append)
            assert any("phase=recovered" in line for line in fault_reports)
            assert Fake.outage_requests >= 1
            assert remote.network_events["net wifi=ip-lost"] == 1
            assert remote.reconnect_reasons["socket reconnect=wifi-change"] == 1
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        diagnostics.allow_unavailable = True
        diagnostics.poll()
        diagnostics.allow_unavailable = False
        try:
            diagnostics.poll()
        except RuntimeError as exc:
            assert "unreachable" in str(exc)
        else:
            raise AssertionError("Accepted diagnostics loss outside a network fault")


def management_password(path):
    if path is None:
        return getpass.getpass("Device management password: ").encode("utf-8")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(source.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or
                metadata.st_mode & 0o077 or metadata.st_size > 65):
            raise ValueError("Password file must be an owner-only regular file (mode 0600)")
        return source.read(65).removesuffix(b"\n")


def live_test(args):
    if not (1024 <= args.source_port <= 65535):
        raise ValueError("Unprivileged source port required")
    address = args.server if ":" in args.server else f"{args.server}:1780"
    url = f"http://{address}/jsonrpc"
    identity = hashlib.sha256(f"{address}|{args.client_id}".encode()).hexdigest()[:16]
    journal = Path.home() / ".cache/snapclient-validation" / f"{identity}.json"
    session = StreamSession(url, args.client_id, journal)
    if args.recover:
        print(session.cleanup())
        return

    def interrupted(_signal, _frame):
        raise KeyboardInterrupt

    previous = {number: signal.signal(number, interrupted) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        with contextlib.ExitStack() as stack:
            if args.device_url:
                password = management_password(args.password_file)
                if not 12 <= len(password) <= 64:
                    raise ValueError("Device management password must be 12..64 UTF-8 bytes")
                diagnostics = HttpsDiagnostics(args.device_url, args.fingerprint, password)
            else:
                import serial  # ESP-IDF's Python environment supplies this for live tests.
                serial_port = stack.enter_context(serial.Serial(args.serial_port, baudrate=115200, timeout=0.1))
                diagnostics = Diagnostics(serial_port)
            try:
                if args.scenario == "transitions":
                    trends = {key: [] for key in ("task_count", "heap", "largest")}
                    print("transition_evidence=firmware_counters_only; "
                          "heap_gate=two_4096_byte_same_format_period_drops_after_72_cycles; "
                          "smaller_leaks=unmeasured; "
                          "pin_analog_silence=unverified")
                    for index in range(args.cycles):
                        metrics = transition_cycle(session, args, index,
                                                   lambda: socket.create_connection((args.server.split(":")[0], args.source_port), timeout=5),
                                                   time.sleep, diagnostics)
                        print(f"transition {index + 1}/{args.cycles}: {transition_format(index)}; "
                              + record_transition_trend(trends, metrics)
                              + f"; {diagnostics.summary()}")
                elif args.scenario == "recovery":
                    if args.fault:
                        def operator(stage, fault):
                            if isinstance(diagnostics, HttpsDiagnostics) and stage == "start":
                                diagnostics.allow_unavailable = fault in (
                                    "wifi-disconnect", "wifi-dhcp", "ethernet-no-cable-boot",
                                    "ethernet-cable", "ethernet-dhcp")
                            if stage == "start":
                                print("Use an isolated test client and an existing playing stream, "
                                      "except for ethernet-no-cable-boot.")
                                print("server-outage: make Snapserver unreachable to this board; "
                                      "silent-peer: route this board to a TCP peer that accepts port 1704 and sends no bytes.")
                                print("wifi-disconnect: disconnect Wi-Fi; wifi-dhcp: release/change its DHCP lease. "
                                      "ethernet-no-cable-boot: boot with cable absent; ethernet-cable: remove cable; "
                                      "ethernet-dhcp: release/change its DHCP lease; "
                                      "snapserver-restart: stop the test Snapserver, then start it at restore.")
                                print("Hold server-outage and silent-peer faults for at least five minutes; "
                                      "hold link and server faults for the requested duration. "
                                      "For DHCP, press Enter when renewal/address change completes.")
                            else:
                                print("Restore the network or Snapserver and resume the existing source now.")
                            input(f"Press Enter after {stage} is complete for {fault}: ")
                            if (isinstance(diagnostics, HttpsDiagnostics) and
                                    (stage == "restore" or (stage == "start" and fault in ("wifi-dhcp", "ethernet-dhcp")))):
                                diagnostics.allow_unavailable = False
                        runner = (network_recovery_cycle if args.fault in ("server-outage", "silent-peer")
                                  else typed_network_recovery_cycle)
                        runner(session, args, time.sleep, operator, diagnostics=diagnostics)
                    else:
                        recovery_cycle(session, args,
                                       lambda: socket.create_connection((args.server.split(":")[0], args.source_port), timeout=5),
                                       time.sleep, diagnostics=diagnostics)
                elif args.scenario == "airplay-compare":
                    def operator():
                        input("Start continuous playback to the selected AirPlay stream, then press Enter: ")
                    airplay_compare_cycle(session, args,
                                          lambda: socket.create_connection((args.server.split(":")[0], args.source_port), timeout=5),
                                          time.sleep, operator, diagnostics=diagnostics)
                elif args.scenario == "soak":
                    log_path = journal.parent / f"soak-{identity}-{uuid4().hex[:8]}.log"
                    journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(descriptor, "w", buffering=1) as log:
                        def report(line):
                            print(line)
                            print(line, file=log)
                        report(f"soak_log={log_path}")
                        try:
                            soak_cycle(session, args,
                                       lambda: socket.create_connection((args.server.split(":")[0], args.source_port), timeout=5),
                                       time.sleep, diagnostics=diagnostics, report=report)
                        except BaseException as exc:
                            report(f"soak=failed reason={type(exc).__name__}: {exc}")
                            raise
                else:
                    formats_cycle(session, args,
                                  lambda: socket.create_connection((args.server.split(":")[0], args.source_port), timeout=5),
                                  time.sleep, diagnostics=diagnostics)
            finally:
                if args.scenario in ("transitions", "recovery"):
                    print(diagnostics.summary())
                    print(f"Recovery journal retained: {journal}" if journal.exists() else "No recovery needed")
                elif args.scenario == "soak":
                    print(f"Recovery journal retained: {journal}" if journal.exists() else "No recovery needed")
                else:
                    print(session.cleanup())
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    args = parse_options()
    if args.self_test:
        self_test()
    else:
        live_test(args)
