#!/usr/bin/env python3
"""Serve one private, buffered audio room over the local network."""

import argparse
import asyncio
from array import array
import base64
import contextlib
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import statistics
import struct
import subprocess
import sys
import time
from urllib.parse import urlsplit

# Apple ships this optimized PCM mixer with its system Python. The array path
# also supports recent Python versions which removed audioop.
if sys.version_info < (3, 13):
    import audioop
else:
    audioop = None


HERE = Path(__file__).resolve().parent
BASE_LEAD = 0.600
MAX_LEAD_MS = 1250
LATE_WINDOW = 10.0
LEAD_COOLDOWN = 12.0
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_CONTROL = 4096
SPEED_OF_SOUND = 343.0
MATRIX = {
    "left": (1.0, 0.0), "right": (0.0, 1.0),
    "center": (0.5, 0.5),
    "sideLeft": (0.70, -0.22), "sideRight": (-0.22, 0.70),
    # The quieter difference signal carries spacious elements of a stereo mix.
    # Slight common content keeps the rear audible on near-mono recordings.
    "rear": (0.32, -0.24),
}


def render_role(samples, role):
    if role == "stereo":
        return samples
    if role == "off":
        return bytes(len(samples))
    left, right = MATRIX[role]
    if audioop is not None:
        mono = audioop.tomono(samples, 2, left, right)
        return audioop.tostereo(mono, 2, 1, 1)
    # All supported Macs are little-endian. Each row has sum(abs(gains)) <= 1.
    pcm = array("h")
    pcm.frombytes(samples)
    mono = array("h", (math.floor(a * left + b * right) for a, b in zip(pcm[::2], pcm[1::2])))
    pcm[::2] = pcm[1::2] = mono
    return pcm.tobytes()


def layout_rows(config, addresses=None):
    if config is None:
        return {}
    rows = config.get("speakers") if isinstance(config, dict) else None
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError("Expected a list of up to 64 speakers.")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid speaker.")
        if addresses is None:
            address = str(ipaddress.ip_address(row.get("address", "")))
        else:
            client = row.get("id")
            if type(client) is not int or client not in addresses:
                raise ValueError("The speaker list changed. Review the connected Macs and try again.")
            address = addresses[client]
        role, distance, label = row.get("role"), row.get("distanceM"), row.get("label", "")
        if address in result or not isinstance(role, str) or role not in (*MATRIX, "off", "stereo"):
            raise ValueError("Each Mac needs one valid role.")
        if type(distance) not in (int, float) or not 0 <= distance <= 50:
            raise ValueError("Distances must be between 0 and 50 metres.")
        if not isinstance(label, str) or len(label) > 64 or any(ord(c) < 32 for c in label):
            raise ValueError("Use a short speaker name (64 characters or fewer).")
        fine = row.get("measuredTrimMs", 0) if addresses is None else 0
        if type(fine) not in (float, int) or not -250 <= fine <= 250:
            raise ValueError("Invalid acoustic correction.")
        result[address] = {"role": role, "distanceM": float(distance),
                           "label": label.strip(), "measuredTrimMs": fine}
        if addresses is None and "lockedTrimMs" in row:
            value = row["lockedTrimMs"]
            if type(value) not in (float, int) or not -400 <= value <= 400:
                raise ValueError("Invalid locked browser trim.")
            result[address]["lockedTrimMs"] = value
    roles = sorted(row["role"] for row in result.values() if row["role"] not in ("off", "stereo"))
    if result and roles not in (["left", "rear", "right"], ["center", "sideLeft", "sideRight"]):
        raise ValueError("Assign one of each of the three triangle roles.")
    return result


def saved_layout_path(token):
    directory = Path.home() / "Library" / "Application Support" / "local.macroomaudio.demo" / "Layouts"
    return directory / (hashlib.sha256(token.encode("utf-8")).hexdigest() + ".json")


def fade_role(old, new):
    before, after = array("h", old), array("h", new)
    frames = len(after) // 2
    for i in range(0, len(after), 2):
        weight = (i // 2 + 1) / frames
        for ch in (i, i + 1):
            after[ch] = round(before[ch] + weight * (after[ch] - before[ch]))
    return after.tobytes()

JOIN_PAGE = b"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Join a speaker room</title>
<style>body{font:17px system-ui;max-width:25rem;margin:16vh auto;padding:0 1.5rem}
input,button{font:inherit;padding:.6rem}input{max-width:90%}button{margin-top:1rem}</style>
<h1>Join a speaker room</h1><p>Enter the code at the end of the room link from your friend.</p>
<form id="join"><label>Room code<br><input id="code" required maxlength="128" pattern="[A-Za-z0-9_\\-]+"
spellcheck="false" autocapitalize="none" autocomplete="off"></label><br><button>Join room</button></form>
<script>document.querySelector('#join').onsubmit=e=>{e.preventDefault();
location.assign('/'+encodeURIComponent(document.querySelector('#code').value.trim())+'/');};</script></html>"""


def log(message):
    print(message, flush=True)


def ws_frame(opcode, payload):
    length = len(payload)
    if length < 126:
        prefix = bytes((0x80 | opcode, length))
    elif length <= 65535:
        prefix = struct.pack("!BBH", 0x80 | opcode, 126, length)
    else:
        prefix = struct.pack("!BBQ", 0x80 | opcode, 127, length)
    return prefix + payload


def control(message):
    return ws_frame(1, json.dumps(message, separators=(",", ":")).encode())


async def read_frame(reader):
    tag, size = await reader.readexactly(2)
    opcode = tag & 15
    if tag & 0xF0 != 0x80 or not size & 0x80 or opcode not in (1, 8, 9, 10):
        raise ValueError("invalid WebSocket frame")
    size &= 127
    if size == 126:
        size = struct.unpack("!H", await reader.readexactly(2))[0]
    elif size == 127:
        size = struct.unpack("!Q", await reader.readexactly(8))[0]
    if size > MAX_CONTROL or (opcode >= 8 and size > 125):
        raise ValueError("control message too large")
    mask = await reader.readexactly(4)
    data = bytearray(await reader.readexactly(size))
    for index in range(size):
        data[index] ^= mask[index % 4]
    return opcode, data


async def reply(writer, status, payload=b"", content_type="text/plain; charset=utf-8", extra=""):
    headers = (
        f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {len(payload)}\r\nCache-Control: no-store\r\n"
        "Referrer-Policy: no-referrer\r\nX-Content-Type-Options: nosniff\r\n"
        f"X-Frame-Options: DENY\r\n{extra}Connection: close\r\n\r\n"
    )
    writer.write(headers.encode("ascii") + payload)
    await writer.drain()


class SampleClock:
    """Maintain a contiguous timeline from sample counts, with gentle clock-rate correction."""

    def __init__(self):
        self.next_start = None
        self.rate = None
        self.lead = None
        self.restarted = False

    def schedule(self, now, rate, count, lead):
        duration = count / rate
        observed = now - duration + lead
        self.restarted = (self.next_start is None or self.rate != rate or self.lead != lead
                          or abs(observed - self.next_start) > 0.150)
        if self.restarted:
            self.next_start = observed
        # Callback arrival jitters. Only slew by up to 300 ppm during a continuous run.
        error = observed - self.next_start
        limit = duration * 0.0003
        start = self.next_start + max(-limit, min(limit, error * duration / 3.0))
        self.next_start = start + duration
        self.rate = rate
        self.lead = lead
        return start


class Calibration:
    def __init__(self, host_id, ids):
        self.host_id = host_id
        self.ids = [host_id] + sorted(set(ids) - {host_id})
        self.token = secrets.token_urlsafe(8)
        self.probes = {}
        self.answers = {}
        self.task = None

    def measure(self, message):
        if not isinstance(message, dict) or message.get("run") != self.token:
            return
        client, error = message.get("id"), message.get("errorMs")
        if type(client) is not int or type(error) not in (float, int) or not -2000 < error < 2000:
            return
        now = time.monotonic()
        for seq, (target, at) in self.probes.items():
            if target == client and seq not in self.answers and at - 0.15 <= now <= at + 1.05:
                self.answers[seq] = error
                break

    def offsets(self, server_delays=None):
        medians = {}
        for client in self.ids:
            samples = sorted(self.answers[seq] for seq, (target, _) in self.probes.items()
                             if target == client and seq in self.answers)
            # A third observation can be a reflection. Use the largest agreeing cluster.
            clusters = [samples[i:j+1] for i in range(len(samples)) for j in range(i+1, len(samples))
                        if samples[j] - samples[i] <= 12]
            if not clusters:
                return None
            cluster = min(clusters, key=lambda c: (-len(c), c[-1] - c[0]))
            medians[client] = statistics.median(cluster) + (server_delays or {}).get(client, 0) * 1000
        ref = medians[self.host_id]
        return {client: round(max(-300, min(300, ref - err)), 2) for client, err in medians.items()}


class Room:
    def __init__(self, args, page):
        self.args = args
        self.page = page
        self.prefix = "/" + args.token + "/"
        self.peers = {}
        self.addresses = {}
        self.trims = {}
        self.layout_file = getattr(args, "layout_file", None) or saved_layout_path(args.token)
        self.layout = {}
        self.mix_mode = "triangle"
        self.other_mix_trims = {}
        self.path_delays = {}
        self.output_delays = {}
        self.transitions = {}
        self.probe_task = None
        self.probe_run = None
        self.last_audio_end = None
        if self.layout_file.exists():
            try:
                config = json.loads(self.layout_file.read_text())
                layout = layout_rows(config)
                mode = config.get("mixMode", "triangle")
                if mode not in ("stereo", "triangle"):
                    raise ValueError("Invalid saved mix mode.")
                other = config.get("otherMixMeasuredTrimMs", {})
                if not isinstance(other, dict) or (other and (set(other) != set(layout) or
                        any(type(v) not in (int, float) or not -250 <= v <= 250 for v in other.values()))):
                    other = {}
                self.use_layout(layout, mode, other)
            except (OSError, ValueError, TypeError) as error:
                log(f"Could not restore triangle layout: {error}")
        self.base_lead = getattr(args, "buffer_ms", round(BASE_LEAD * 1000)) / 1000
        self.lead = self.base_lead
        self.playout_changed_at = time.monotonic()
        self.playout_reports = {}
        self.telemetry = {}
        self.requests = {}
        self.next_id = 1
        self.calibration = None
        self.has_peers = asyncio.Event()
        self.empty = asyncio.Event()
        self.empty.set()
        self.connections = set()
        self.status = None

    def announce(self, message):
        self.status = message
        log(message)
        self.broadcast_control({"status": message})

    def broadcast_control(self, message):
        payload = control(message)
        for queue in self.peers.values():
            self.enqueue(queue, (None, payload))

    @staticmethod
    def enqueue(queue, item):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(item)

    def role(self, address):
        if not self.layout:
            return "stereo"
        return self.layout.get(address, {}).get("role", "off")

    def output_role(self, address):
        assigned = self.role(address)
        return "stereo" if self.mix_mode == "stereo" and assigned != "off" else assigned

    def use_layout(self, layout, mode=None, other_mix_trims=None):
        previous = {ip: self.transitions.get(ip, self.output_role(ip)) for ip in self.addresses.values()}
        self.layout = layout
        if mode is not None:
            self.mix_mode = mode
        if other_mix_trims is not None:
            self.other_mix_trims = other_mix_trims
        if not layout:
            self.mix_mode = "triangle"
            self.other_mix_trims = {}
        active = {ip: row["distanceM"] for ip, row in layout.items() if row["role"] != "off"}
        maximum = max(active.values(), default=0.0)
        self.path_delays = {ip: (maximum - distance) / SPEED_OF_SOUND for ip, distance in active.items()}
        adjusted = {ip: delay + layout[ip]["measuredTrimMs"] / 1000 for ip, delay in self.path_delays.items()}
        # Advance a slow output relative to the others while retaining playout headroom.
        common = max(0, -min(adjusted.values(), default=0))
        self.output_delays = {ip: delay + common for ip, delay in adjusted.items()}
        self.transitions = {ip: role for ip, role in previous.items() if role != self.output_role(ip)}

    def packet_delay(self, client, address):
        delay = self.output_delays.get(address, 0)
        baseline = self.layout.get(address, {}).get("lockedTrimMs")
        if baseline is not None and client in self.trims:
            # The browser adds its local trim after decoding this timestamp.
            # A signed offset uses the room's existing playout headroom.
            delay += (baseline - self.trims[client]) / 1000
        return delay

    def timing_ready(self, client, address):
        return "lockedTrimMs" not in self.layout.get(address, {}) or client in self.trims

    def send_timing_lock(self):
        for client, address in self.addresses.items():
            baseline = self.layout.get(address, {}).get("lockedTrimMs")
            self.enqueue(self.peers[client], (None, control({"lockedTrimMs": baseline})))

    def layout_state(self):
        devices = []
        seen = set()
        for client, address in self.addresses.items():
            if address in seen:
                continue
            seen.add(address)
            settings = self.layout.get(address, {})
            devices.append({"id": client, "address": address, "host": ipaddress.ip_address(address).is_loopback,
                            "role": self.role(address), "outputRole": self.output_role(address),
                            "label": settings.get("label", ""),
                            "distanceM": settings.get("distanceM", 0),
                            "delayMs": round(self.path_delays.get(address, 0) * 1000, 3),
                            "measuredTrimMs": settings.get("measuredTrimMs", 0),
                            "totalServerDelayMs": round(self.packet_delay(client, address) * 1000, 3),
                            "lockedTrimMs": settings.get("lockedTrimMs"),
                            "reportedTrimMs": self.trims.get(client)})
        return {"active": bool(self.layout), "speakers": devices,
                "mixMode": self.mix_mode if self.layout else "stereo",
                "timingLocked": any("lockedTrimMs" in row for row in self.layout.values())}

    def notify_layout(self):
        payload = control({"layout": self.layout_state()})
        for client, address in self.addresses.items():
            if ipaddress.ip_address(address).is_loopback:
                self.enqueue(self.peers[client], (None, payload))

    def set_layout(self, config):
        layout = layout_rows(config, self.addresses)
        unchanged_positions = (layout.keys() == self.layout.keys() and all(
            row["distanceM"] == self.layout[ip]["distanceM"] for ip, row in layout.items()))
        same_setup = unchanged_positions and all(
            row["role"] == self.layout[ip]["role"] for ip, row in layout.items())
        if unchanged_positions:
            for ip, row in layout.items():
                row["measuredTrimMs"] = self.layout[ip]["measuredTrimMs"]
                if same_setup and "lockedTrimMs" in self.layout[ip]:
                    row["lockedTrimMs"] = self.layout[ip]["lockedTrimMs"]
        other = self.other_mix_trims if same_setup else {}
        self.store_layout(layout, other_mix_trims=other)
        self.cancel_probes()
        self.cancel_calibration("Speaker roles changed. Start alignment again from the listening position.")
        self.use_layout(layout, other_mix_trims=other)
        self.notify_layout()
        self.send_timing_lock()
        log("Triangle layout applied." if layout else "Restored stereo on all speakers.")

    def store_layout(self, layout, mode=None, other_mix_trims=None):
        records = [dict(address=ip, **settings) for ip, settings in layout.items()]
        if records:
            self.layout_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = self.layout_file.with_name(self.layout_file.name + "." + secrets.token_hex(8))
            try:
                with open(temporary, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
                    json.dump({"speakers": records, "mixMode": mode or self.mix_mode,
                               "otherMixMeasuredTrimMs": self.other_mix_trims if other_mix_trims is None
                               else other_mix_trims}, out)
                os.replace(temporary, self.layout_file)
            finally:
                temporary.unlink(missing_ok=True)
        else:
            self.layout_file.unlink(missing_ok=True)

    def publish(self, start, rate, count, samples):
        if self.calibration is not None or self.probe_task is not None:
            return
        self.last_audio_end = start + count / rate
        if not self.layout and not self.transitions:
            packet = ws_frame(2, struct.pack("<dII", start, rate, count) + samples)
            for queue in self.peers.values():
                self.enqueue(queue, (start + count / rate, packet))
            return
        mixes = {"stereo": samples}
        for client, queue in self.peers.items():
            address = self.addresses[client]
            role = self.output_role(address)
            if role not in mixes:
                mixes[role] = render_role(samples, role)
            pcm = mixes[role]
            if address in self.transitions:
                old = self.transitions[address]
                if old not in mixes:
                    mixes[old] = render_role(samples, old)
                pcm = fade_role(mixes[old], pcm)
            if not self.timing_ready(client, address):
                continue
            when = start + self.packet_delay(client, address)
            packet = ws_frame(2, struct.pack("<dII", when, rate, count) + pcm)
            self.enqueue(queue, (when + self.trims.get(client, 0) / 1000 + count / rate, packet))
        self.transitions.clear()

    def playout_status(self):
        now = time.monotonic()
        speakers = []
        for client, address in self.addresses.items():
            report = self.playout_reports.get(client, {})
            speakers.append({"id": client, "address": address, "state": report.get("state", "connected"),
                             "latePackets": report.get("late"), "rttMs": report.get("rtt"),
                             "outputMs": report.get("output"), "trimMs": self.trims.get(client),
                             "reportAgeSeconds": round(now - report["at"], 1) if report else None})
        return {"leadMs": round(self.lead * 1000), "speakers": speakers}

    def update_speaker(self, client, address, metrics):
        if not isinstance(metrics, dict):
            return
        output, trim = metrics.get("outputMs"), metrics.get("trimMs")
        if (type(output) not in (int, float) or not 0 <= output <= 10000
                or type(trim) not in (int, float) or not -1000 <= trim <= 1000):
            return
        if self.trims.get(client) != trim:
            self.trims[client] = trim
            self.notify_layout()
        # Round upward in small increments to avoid gaps from tiny measurement changes.
        calibration_trim = self.layout.get(address, {}).get("lockedTrimMs")
        effective_trim = trim if calibration_trim is None else calibration_trim
        desired = min(MAX_LEAD_MS, 25 * math.ceil((output - effective_trim + 90) / 25))
        late = metrics.get("late")
        if type(late) is not int or not 0 <= late <= 10**9:
            late = None
        state = metrics.get("state")
        if not isinstance(state, str) or not re.fullmatch(r"[A-Za-z0-9 _.-]{1,32}", state):
            state = "connected"
        now = time.monotonic()
        rtt = metrics.get("rttMs")
        if type(rtt) not in (float, int) or not 0 <= rtt <= 60000:
            rtt = None
        previous = self.playout_reports.get(client)
        playing = state in ("playing", "late") and self.probe_task is None and self.calibration is None
        settings = (trim, self.output_delays.get(address, 0))
        bursts = []
        if (playing and previous and previous["playing"] and previous["settings"] == settings
                and late is not None and previous["late"] is not None and late >= previous["late"]
                and now - previous["at"] <= LATE_WINDOW
                and previous["at"] >= self.playout_changed_at + LEAD_COOLDOWN):
            bursts = [(at, n) for at, n in previous["bursts"] if now - at < LATE_WINDOW]
            if late > previous["late"]:
                bursts.append((now, late - previous["late"]))
        self.playout_reports[client] = dict(state=state, late=late, rtt=rtt, output=output, at=now,
                                            settings=settings, playing=playing, bursts=bursts)
        current = round(self.lead * 1000)
        reason = "reported output latency"
        if sum(n for _, n in bursts) >= 3 and current + 100 > desired:
            desired = min(MAX_LEAD_MS, current + 100)
            reason = "recent late packets"
        if desired > current:
            self.lead = desired / 1000
            self.playout_changed_at = now
            self.broadcast_control({"leadMs": desired})
            log(f"Room buffer now {desired} ms for speaker {client} ({reason}).")
        previous = self.telemetry.get(client)
        if (previous is None or previous[0] != state
                or (late != previous[1] and now - previous[2] >= 15)):
            log(f"Speaker {client} at {address}: {state}, output {output:.0f} ms, trim {trim:+.0f} ms, {late} late packets.")
            self.telemetry[client] = (state, late, now)

    def cancel_calibration(self, message):
        if self.calibration is None:
            return
        self.calibration.task.cancel()
        self.calibration = None
        self.broadcast_control({"calibrated": message})

    def cancel_probes(self):
        if self.probe_task is not None:
            self.probe_task.cancel()
            self.probe_task = None
        self.probe_run = None

    def start_probes(self, rounds):
        if type(rounds) is not int or not 3 <= rounds <= 9:
            raise ValueError("Use three to nine probe rounds.")
        if self.probe_task is not None or self.calibration is not None:
            raise ValueError("An alignment is already running.")
        devices = {ip: client for client, ip in self.addresses.items()}
        active = {ip for ip in devices if self.role(ip) in MATRIX}
        if len(active) != 3 or any(list(self.addresses.values()).count(ip) != 1 for ip in active):
            raise ValueError("Join all three assigned speakers once on each Mac.")
        if any(not self.timing_ready(devices[ip], ip) for ip in active):
            raise ValueError("Wait for the three Macs to report speaker timing.")
        # Each round uses a fresh permutation and distinct tone gaps so an acoustic
        # recorder can identify speakers even if its own clock has an unknown origin.
        rng = secrets.SystemRandom()
        schedule = []
        order = sorted(active)
        rate = 48000
        now = time.monotonic()
        stream_start = now + self.lead
        # Join the existing audio timeline without a gap between the last music
        # block and the first quiet block when the source app is actively rendering.
        if self.last_audio_end is not None and abs(self.last_audio_end - stream_start) < 0.04:
            stream_start = self.last_audio_end
        frame = 2 * rate
        for _ in range(rounds):
            rng.shuffle(order)
            if schedule and order[0] == schedule[-1]["address"]:
                order[0], order[1] = order[1], order[0]
            for ip in order:
                schedule.append({"address": ip, "at": stream_start + frame / rate})
                frame += rng.randint(round(0.53 * rate), round(0.72 * rate))
        run = secrets.token_urlsafe(12)
        self.probe_run = {"run": run, "clients": {ip: devices[ip] for ip in active}, "applied": False}
        ends_at = schedule[-1]["at"] + 0.038 + 2.0
        self.probe_task = asyncio.create_task(self.emit_probes(schedule, {ip: devices[ip] for ip in active},
                                                               stream_start, ends_at, self.lead))
        return {"run": run, "probes": schedule, "rate": rate, "durationSeconds": 0.038,
                "endsAt": ends_at + max(self.packet_delay(devices[ip], ip) + self.trims.get(devices[ip], 0) / 1000 for ip in active), "issuedAt": time.monotonic()}

    async def emit_probes(self, schedule, devices, stream_start, ends_at, lead):
        rate, duration = 48000, 0.038
        block = 480
        count = round(rate * duration)
        rng = secrets.SystemRandom()
        # A -84 dBFS bed keeps all browser output paths rendering, including the
        # two that are silent during a given tone.
        bed = bytearray(block * 4)
        for i in range(block):
            noise = rng.choice((-2, -1, 1, 2))
            struct.pack_into("<hh", bed, i * 4, noise, noise)
        chirp = bytearray(count * 4)
        for i in range(count):
            t = i / rate
            phase = 2 * math.pi * (1600 * t + 0.5 * (4500 - 1600) / duration * t * t)
            value = round(16383 * math.sin(phase) * math.sin(math.pi * t / duration) ** 2)
            struct.pack_into("<hh", chirp, i * 4, value, value)
        events = [(round((entry["at"] - stream_start) * rate), entry["address"]) for entry in schedule]
        current = 0
        stop_frame = math.ceil((ends_at - stream_start) * rate)
        try:
            for frame in range(0, stop_frame, block):
                stamp = stream_start + frame / rate
                await asyncio.sleep(max(0, stamp - lead - time.monotonic()))
                if stamp < time.monotonic() + 0.02 or any(self.peers[c].full() for c in devices.values()):
                    self.probe_run = None
                    log("Acoustic measurement interrupted: a playback block missed its scheduling window.")
                    return
                active_ip = None
                if current < len(events):
                    onset, address = events[current]
                    left, right = max(frame, onset), min(frame + block, onset + count)
                    if left < right:
                        active_ip = address
                        mixed = bed.copy()
                        mixed[(left-frame)*4:(right-frame)*4] = chirp[(left-onset)*4:(right-onset)*4]
                    if frame + block >= onset + count:
                        current += 1
                for ip, client in devices.items():
                    when = stamp + self.packet_delay(client, ip)
                    pcm = mixed if ip == active_ip else bed
                    packet = ws_frame(2, struct.pack("<dII", when, rate, block) + pcm)
                    self.enqueue(self.peers[client], (when + self.trims.get(client, 0) / 1000 + block / rate, packet))
                self.last_audio_end = stamp + block / rate
            # Keep the following normal capture block adjacent to the final pad block.
            await asyncio.sleep(max(0, self.last_audio_end - lead - time.monotonic()))
        finally:
            if self.probe_task is asyncio.current_task():
                self.probe_task = None

    def tune(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object.")
        action = payload.get("action")
        if action == "probe":
            return self.start_probes(payload.get("rounds", 5))
        if action == "apply":
            run = self.probe_run
            if run is None or run["run"] != payload.get("run") or run["applied"] or self.probe_task:
                raise ValueError("This probe run is unfinished or out of date.")
            corrections = payload.get("correctionsMs")
            if not isinstance(corrections, dict) or set(corrections) != set(run["clients"]):
                raise ValueError("Supply the corrections for the three measured Macs.")
            updated = {ip: dict(row) for ip, row in self.layout.items()}
            for ip, value in corrections.items():
                if type(value) not in (int, float) or not -250 <= value <= 250:
                    raise ValueError("An acoustic correction exceeds 250 ms.")
                new_trim = updated[ip]["measuredTrimMs"] + value
                if not -250 <= new_trim <= 250:
                    raise ValueError("The combined correction exceeds 250 ms.")
                updated[ip]["measuredTrimMs"] = round(new_trim, 3)
            self.store_layout(updated)
            self.use_layout(updated)
            run["applied"] = True
            self.notify_layout()
            log("Applied measured triangle speaker timing.")
        elif action == "setMix":
            mode = payload.get("mode")
            if mode not in ("stereo", "triangle"):
                raise ValueError("Choose stereo or triangle.")
            if not self.layout:
                raise ValueError("Assign the speaker positions before switching mixes.")
            if mode != self.mix_mode:
                if self.probe_task is not None or self.calibration is not None:
                    raise ValueError("Finish alignment before switching mixes.")
                outgoing = {ip: row["measuredTrimMs"] for ip, row in self.layout.items()}
                incoming = self.other_mix_trims or outgoing
                layout = {ip: dict(row, measuredTrimMs=incoming[ip]) for ip, row in self.layout.items()}
                self.store_layout(layout, mode, outgoing)
                self.use_layout(layout, mode, outgoing)
                self.probe_run = None
                self.notify_layout()
        elif action in ("lockTiming", "unlockTiming"):
            if self.probe_task is not None or self.calibration is not None:
                raise ValueError("Finish the current alignment before changing the timing lock.")
            updated = {ip: dict(row) for ip, row in self.layout.items()}
            if action == "lockTiming":
                baseline = payload.get("baselineTrimMs")
                active = {ip for ip, row in updated.items() if row["role"] != "off"}
                if not active or not isinstance(baseline, dict) or set(baseline) != active:
                    raise ValueError("Supply the saved browser trims for all assigned speakers.")
                if any(type(v) not in (int, float) or not -400 <= v <= 400 for v in baseline.values()):
                    raise ValueError("Browser trims must be between -400 and 400 ms.")
                for ip, value in baseline.items():
                    updated[ip]["lockedTrimMs"] = value
            else:
                for row in updated.values():
                    row.pop("lockedTrimMs", None)
            self.store_layout(updated)
            self.use_layout(updated)
            self.probe_run = None
            self.send_timing_lock()
            self.notify_layout()
        elif action == "layout":
            self.set_layout(payload)
        elif action == "cancel":
            if not self.probe_run or self.probe_run["run"] != payload.get("run"):
                raise ValueError("No matching probe run.")
            self.cancel_probes()
        elif action != "status":
            raise ValueError("Unknown tuning action.")
        return {"layout": self.layout_state(), "run": self.probe_run["run"] if self.probe_run else None,
                "probing": self.probe_task is not None, "playout": self.playout_status()}

    def start_calibration(self, host_id):
        if any("lockedTrimMs" in row for row in self.layout.values()):
            self.enqueue(self.peers[host_id], (None, control({
                "calibrated": "Unlock speaker timing before running browser alignment."})))
            return
        if self.calibration is not None:
            return
        if self.probe_task is not None:
            self.enqueue(self.peers[host_id], (None, control({"calibrated": "An acoustic measurement is running."})))
            return
        self.cancel_probes()
        if len(self.peers) < 2:
            self.enqueue(self.peers[host_id], (None, control({
                "calibrated": "Connect another speaker before calibrating."})))
            return
        run = Calibration(host_id, self.peers)
        self.calibration = run
        self.broadcast_control({"calibrating": True})
        run.task = asyncio.create_task(self.run_probes(run))

    async def run_probes(self, run):
        try:
            for seq, target in enumerate(run.ids * 3):
                at = time.monotonic() + max(0.82, self.lead + 0.10)
                run.probes[seq] = target, at
                self.broadcast_control({"probe": {"id": target, "at": at, "run": run.token}})
                await asyncio.sleep(1.2)
            await asyncio.sleep(max(0, at + 1.10 - time.monotonic()))
            # Browser probes bypass server PCM routing. Add the server's normal
            # playback delay so path compensation is not applied twice.
            offsets = run.offsets({client: self.output_delays.get(self.addresses[client], 0)
                                   for client in run.ids})
            if offsets is None:
                message = "Couldn't hear two matching clicks from every speaker. Move the Macs closer and try again."
            else:
                # No client is changed until every speaker supplied consistent measurements.
                for client, adjustment in offsets.items():
                    self.enqueue(self.peers[client], (None, control({"adjustMs": adjustment})))
                message = f"Calibrated {len(offsets)} speakers at the host microphone."
            self.broadcast_control({"calibrated": message})
        finally:
            if self.calibration is run:
                self.calibration = None

    async def demo(self):
        rate, count = 48000, 480
        silence = bytes(count * 4)
        click = bytearray(len(silence))
        for i in range(count):
            sample = int(4500 * math.exp(-i / 78) * math.sin(i * 2 * math.pi * 1450 / rate))
            struct.pack_into("<hh", click, i * 4, sample, sample)
        self.announce("Playing the room click track.")
        start = time.monotonic()
        index = 0
        while True:
            deadline = start + index * count / rate
            await asyncio.sleep(max(0, deadline - time.monotonic()))
            if time.monotonic() - deadline > 0.15:
                start = time.monotonic()
                self.playout_changed_at = start
                index = 0
                deadline = start
            self.publish(deadline + self.lead, rate, count, click if index % 50 == 0 else silence)
            index += 1

    async def capture(self):
        proc = await asyncio.create_subprocess_exec(
            str(self.args.capture), "--bundle-id", self.args.bundle_id, stdout=asyncio.subprocess.PIPE)
        clock = SampleClock()
        try:
            announced = False
            heard_samples = False
            while True:
                header = await proc.stdout.readexactly(8)
                rate, count = struct.unpack("<II", header)
                if not 8000 <= rate <= 192000 or not 0 < count <= rate // 4:
                    raise ValueError("invalid capture header")
                samples = await proc.stdout.readexactly(count * 4)
                now = time.monotonic()
                start = clock.schedule(now, rate, count, self.lead)
                if clock.restarted or self.probe_task is not None or self.calibration is not None:
                    self.playout_changed_at = now
                if not announced:
                    self.announce("Streaming the selected app’s audio.")
                    announced = True
                if not heard_samples and samples.count(0) != len(samples):
                    log(f"Received non-silent stereo PCM ({rate} Hz stereo, {len(self.peers)} connected).")
                    heard_samples = True
                self.publish(start, rate, count, samples)
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.communicate(), 2)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.communicate()

    async def supervise(self):
        while True:
            await self.has_peers.wait()
            source = asyncio.create_task(self.demo() if self.args.demo else self.capture())
            empty = asyncio.create_task(self.empty.wait())
            failed = False
            try:
                await asyncio.wait((source, empty), return_when=asyncio.FIRST_COMPLETED)
                if source.done():
                    source.result()
            except (OSError, ValueError, asyncio.IncompleteReadError) as error:
                failed = True
                self.announce("Waiting for app capture. Check the host window and audio permission.")
                log(f"Capture stopped ({type(error).__name__}: {error})")
            finally:
                for task in (source, empty):
                    task.cancel()
                await asyncio.gather(source, empty, return_exceptions=True)
            if failed and self.peers:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.empty.wait(), 4)
            if not self.peers:
                self.status = None

    async def send_audio(self, writer, queue):
        while True:
            item = await queue.get()
            if item is None or writer.is_closing():
                return
            expiry, data = item
            if expiry is not None and expiry < time.monotonic():
                continue
            writer.write(data)
            await asyncio.wait_for(writer.drain(), timeout=3)

    async def receive_controls(self, reader, writer, client, address, is_host):
        while True:
            opcode, data = await read_frame(reader)
            if opcode == 8:
                writer.write(ws_frame(8, data))
                writer.close()
                return
            if opcode == 9:
                writer.write(ws_frame(10, data))
            elif opcode == 1:
                message = json.loads(data)
                if not isinstance(message, dict):
                    raise ValueError("expected JSON object")
                ping = message.get("ping")
                if type(ping) in (int, float) and math.isfinite(ping):
                    writer.write(control({"ping": ping, "server": time.monotonic()}))
                elif "speaker" in message:
                    self.update_speaker(client, address, message["speaker"])
                elif "setLayout" in message:
                    try:
                        if not is_host:
                            raise ValueError("Only the host can set speaker roles.")
                        self.set_layout(message["setLayout"])
                    except (OSError, ValueError) as error:
                        writer.write(control({"layoutError": str(error)}))
                elif message.get("calibrate") is True:
                    if is_host:
                        self.start_calibration(client)
                    else:
                        writer.write(control({"calibrated": "Start calibration on the host Mac."}))
                elif is_host and self.calibration and self.calibration.host_id == client:
                    if message.get("cancelCalibration") is True:
                        self.cancel_calibration("Calibration cancelled.")
                    else:
                        self.calibration.measure(message.get("measurement"))
            await asyncio.wait_for(writer.drain(), timeout=3)

    async def listen(self, reader, writer):
        queue = asyncio.Queue(maxsize=32)
        client = self.next_id
        self.next_id += 1
        address = writer.get_extra_info("peername")[0]
        is_host = ipaddress.ip_address(address).is_loopback
        self.enqueue(queue, (None, control({"id": client})))
        self.peers[client] = queue
        self.addresses[client] = address
        baseline = self.layout.get(address, {}).get("lockedTrimMs")
        self.enqueue(queue, (None, control({"lockedTrimMs": baseline})))
        self.cancel_probes()
        self.notify_layout()
        self.broadcast_control({"speakers": len(self.peers), "leadMs": round(self.lead * 1000)})
        self.cancel_calibration("The speaker list changed. Start calibration again with everyone connected.")
        self.empty.clear()
        self.has_peers.set()
        if self.status:
            self.enqueue(queue, (None, control({"status": self.status})))
        log(f"Speaker {client} connected from {address} ({len(self.peers)} in room).")
        tasks = (asyncio.create_task(self.send_audio(writer, queue)),
                 asyncio.create_task(self.receive_controls(reader, writer, client, address, is_host)))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.peers.pop(client, None)
            self.addresses.pop(client, None)
            self.trims.pop(client, None)
            self.cancel_probes()
            self.notify_layout()
            # Older system Python can consume cancellation in wait_for(drain()). Wake
            # both the writer and reader explicitly so closing a tab releases capture.
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)
            writer.close()
            self.telemetry.pop(client, None)
            self.playout_reports.pop(client, None)
            self.broadcast_control({"speakers": len(self.peers)})
            self.cancel_calibration("A speaker disconnected. Rejoin and start calibration again.")
            if not self.peers:
                self.lead = self.base_lead
                self.playout_changed_at = time.monotonic()
                self.has_peers.clear()
                self.empty.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            log(f"Speaker {client} disconnected from {address} ({len(self.peers)} in room).")

    def log_request(self, kind, address):
        now = time.monotonic()
        # Always record a new speaker reaching the page, even after repeat host refreshes.
        key = (kind, address) if kind.startswith("Served speaker page") else (kind, "")
        if len(self.requests) >= 128 and key not in self.requests:
            self.requests.pop(next(iter(self.requests)))
        count, last = self.requests.get(key, (0, 0))
        count += 1
        if count <= 4 or now - last >= 30:
            log(f"{kind} from {address} ({count} total).")
            last = now
        self.requests[key] = count, last

    async def handle(self, reader, writer):
        self.connections.add(asyncio.current_task())
        address = writer.get_extra_info("peername")[0]
        scheme = "https" if writer.get_extra_info("ssl_object") is not None else "http"
        try:
            # Local controls use HTTP on loopback. Remote speakers require TLS.
            if scheme == "http" and not ipaddress.ip_address(address).is_loopback:
                await reply(writer, "403 Forbidden")
                return
            first = await asyncio.wait_for(reader.readexactly(1), 5)
            if first == b"\x16":
                self.log_request("HTTPS attempted; open the room link with http://", address)
                return
            data = first + await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = data.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ")
            headers = {}
            for line in lines[1:]:
                if line:
                    key, value = line.split(":", 1)
                    headers[key.lower().strip()] = value.strip()
            if method == "POST" and target == self.prefix + "tune" and version == "HTTP/1.1":
                if not ipaddress.ip_address(address).is_loopback:
                    await reply(writer, "403 Forbidden")
                    return
                origin = headers.get("origin")
                if origin and origin.casefold() != (scheme + "://" + headers.get("host", "")).casefold():
                    await reply(writer, "403 Forbidden")
                    return
                if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                    await reply(writer, "415 Unsupported Media Type")
                    return
                size = headers.get("content-length", "")
                if not size.isdecimal() or len(size) > 5 or not 0 < int(size) <= MAX_CONTROL:
                    await reply(writer, "400 Bad Request")
                    return
                status = "200 OK"
                try:
                    body = await asyncio.wait_for(reader.readexactly(int(size)), 3)
                    result = self.tune(json.loads(body))
                except (ValueError, OSError) as error:
                    status, result = "400 Bad Request", {"error": str(error)}
                await reply(writer, status, json.dumps(result).encode(), "application/json")
            elif method != "GET" or version != "HTTP/1.1":
                await reply(writer, "405 Method Not Allowed")
            elif target == "/":
                self.log_request("Served room-code entry page", address)
                await reply(writer, "200 OK", JOIN_PAGE, "text/html; charset=utf-8")
            elif target == self.prefix[:-1]:
                self.log_request("Redirected to room page", address)
                await reply(writer, "308 Permanent Redirect", extra=f"Location: {self.prefix}\r\n")
            elif target == self.prefix:
                self.log_request(f"Served speaker page over {scheme.upper()}", address)
                await reply(writer, "200 OK", self.page, "text/html; charset=utf-8")
            elif target != self.prefix + "ws":
                self.log_request("Unknown room URL", address)
                await reply(writer, "404 Not Found")
            else:
                origin = headers.get("origin")
                if origin and (urlsplit(origin).scheme != scheme
                               or urlsplit(origin).netloc.casefold() != headers.get("host", "").casefold()):
                    await reply(writer, "403 Forbidden")
                    return
                key = headers.get("sec-websocket-key", "")
                if (headers.get("upgrade", "").lower() != "websocket"
                    or "upgrade" not in [v.strip().lower() for v in headers.get("connection", "").split(",")]
                    or headers.get("sec-websocket-version") != "13"
                    or len(base64.b64decode(key, validate=True)) != 16):
                    await reply(writer, "400 Bad Request")
                    return
                accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
                writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                              f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
                await writer.drain()
                await self.listen(reader, writer)
        except (asyncio.TimeoutError, asyncio.LimitOverrunError, asyncio.IncompleteReadError,
                OSError, ValueError, OverflowError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 1)
            self.connections.discard(asyncio.current_task())


def lan_addresses():
    found = []
    if sys.platform == "darwin":
        for device in ("en0", "en1", "en2"):
            result = subprocess.run(["/usr/sbin/ipconfig", "getifaddr", device],
                                    capture_output=True, text=True)
            if result.returncode == 0 and result.stdout.strip():
                found.append(result.stdout.strip())
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # Route lookup only. No datagram is sent.
            found.append(s.getsockname()[0])
    except OSError:
        pass
    return list(dict.fromkeys(found))


async def serve(args):
    room = Room(args, (HERE / "index.html").read_bytes())
    hosts = lan_addresses() if args.host == "0.0.0.0" else [args.host]
    fingerprint = None
    if args.http_only:
        server = await asyncio.start_server(room.handle, args.host, args.port, limit=16_384)
    else:
        from room_tls import make_context, serve_mixed
        context, fingerprint = make_context(["localhost", "127.0.0.1", *hosts])
        server = await serve_mixed(room.handle, args.host, args.port, context)
    port = server.sockets[0].getsockname()[1]
    log(f"On this Mac: http://127.0.0.1:{port}{room.prefix}")
    for host in hosts:
        if fingerprint and host != "127.0.0.1":
            log(f"Secure room link: https://{host}:{port}{room.prefix}")
    if fingerprint:
        log(f"Room certificate SHA-256: {fingerprint}")
    if not hosts:
        log("Connect this Mac to the same network as your friends and restart to get a room link.")
    log("Keep this window open. Press Control-C to close the room.")
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, shutdown.set)
    supervisor = asyncio.create_task(room.supervise())
    try:
        async with server:
            await shutdown.wait()
    finally:
        room.cancel_probes()
        supervisor.cancel()
        for task in tuple(room.connections):
            task.cancel()
        await asyncio.gather(supervisor, *tuple(room.connections), return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, default=HERE / "AudioCapture")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--bundle-id", help="capture only the app with this bundle identifier")
    source.add_argument("--demo", action="store_true", help="play a generated click twice per second")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--buffer-ms", type=int, default=round(BASE_LEAD * 1000),
                        help="initial shared playback buffer in milliseconds (default: 600)")
    parser.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1",
                        help="bind to loopback (default) or all IPv4 interfaces")
    parser.add_argument("--token", default=os.environ.pop("ROOM_SESSION_ID", None) or secrets.token_urlsafe(24))
    parser.add_argument("--layout-file", type=Path, default=None,
                        help="load and save this room's speaker roles and measured timing as JSON")
    parser.add_argument("--http-only", action="store_true", help="serve plaintext only for local testing")
    args = parser.parse_args()
    args.demo = args.bundle_id is None
    if args.http_only and args.host != "127.0.0.1":
        parser.error("--http-only is restricted to loopback")
    if not args.demo and not re.fullmatch(r"[A-Za-z0-9.-]{1,255}", args.bundle_id):
        parser.error("supply a valid source bundle identifier")
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", args.token):
        parser.error("room token must use 16–128 letters, numbers, dashes or underscores")
    if not 0 <= args.port <= 65535:
        parser.error("port must be between 0 and 65535")
    if not 100 <= args.buffer_ms <= MAX_LEAD_MS:
        parser.error(f"buffer must be between 100 and {MAX_LEAD_MS} ms")
    args.capture = args.capture.resolve()
    if not args.demo and not (args.capture.is_file() and os.access(args.capture, os.X_OK)):
        parser.error(f"capture helper missing or not executable: {args.capture}")
    try:
        asyncio.run(serve(args))
    except OSError as error:
        parser.exit(1, f"Could not start room: {error}\n")


if __name__ == "__main__":
    main()
