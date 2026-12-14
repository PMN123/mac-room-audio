#!/usr/bin/env python3
"""Measure three playback paths against one microphone. Audio is never written to disk."""
import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict, deque
from itertools import combinations, product
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

try:
    import numpy as np
    from scipy import signal
except ImportError:
    sys.exit("Acoustic measurement needs NumPy and SciPy in the Python environment running the host tool.")

RATE = 16000
SWEEP_SECONDS = 0.038
FFMPEG = shutil.which("ffmpeg") or next((p for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg") if os.access(p, os.X_OK)), "ffmpeg")


def room_request(endpoint, message):
    request = Request(endpoint, data=json.dumps(message).encode(), headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=7) as response:
            result = json.load(response)
    except HTTPError as exc:
        try:
            detail = json.load(exc).get("error")
        except (ValueError, AttributeError):
            detail = None
        raise ValueError(detail or f"Room returned HTTP {exc.code}.") from exc
    if result.get("error"):
        raise ValueError(result["error"])
    return result


class Microphone:
    def __init__(self, device, ffmpeg):
        self.device = device
        self.ffmpeg = ffmpeg
        self.chunks = []
        self.started = threading.Event()
        self.origin = None
        self.real_frames = deque(maxlen=80)

    def __enter__(self):
        self.process = subprocess.Popen(
            [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "avfoundation", "-i", ":" + self.device, "-ac", "1",
             # Continuity capture may omit 512-sample buffers while its PTS
             # keeps advancing. Pad those gaps before dropping PTS in raw PCM.
             "-af", f"aresample={RATE}:async=1:min_hard_comp=0.001:first_pts=0",
             "-flush_packets", "1", "-f", "f32le", "pipe:1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.worker = threading.Thread(target=self.read, daemon=True)
        self.worker.start()
        if not self.started.wait(12) or self.origin is None:
            self.close()
            error = self.process.stderr.read().decode(errors="replace").strip()
            raise ValueError(error or "No microphone samples arrived. Check the input and microphone permission.")
        # Continuity sometimes starts with several seconds of digital silence.
        # Begin probing only after the device has settled and recent frames
        # contain a real microphone signal. The room can keep playing meanwhile.
        earliest = time.monotonic() + 7.0
        timeout = earliest + 10.0
        while True:
            now = time.monotonic()
            recent = list(self.real_frames)
            if now >= earliest and len(recent) >= 4 and recent[-1] >= now - .6 and recent[-4] >= now - 1:
                return self
            if self.process.poll() is not None or now >= timeout:
                self.close()
                raise ValueError("No sustained microphone input. Check the microphone and retry.")
            time.sleep(.1)

    def read(self):
        while True:
            chunk = os.read(self.process.stdout.fileno(), 16384)
            if not chunk:
                break
            if self.origin is None:
                self.origin = time.monotonic() - len(chunk) / (4 * RATE)
            self.chunks.append(chunk)
            raw = np.frombuffer(chunk[:len(chunk) // 4 * 4], dtype="<f4")
            if len(raw) and np.std(raw) > 1e-5:
                self.real_frames.append(time.monotonic())
            self.started.set()
        self.started.set()

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.worker.join(timeout=3)

    def __exit__(self, *_):
        self.close()

    def samples(self):
        return np.frombuffer(b"".join(self.chunks), dtype="<f4")


def chirp(rate):
    t = np.arange(round(SWEEP_SECONDS * rate)) / rate
    phase = 2 * np.pi * (1600 * t + 0.5 * (4500 - 1600) / SWEEP_SECONDS * t ** 2)
    return np.sin(np.pi * t / SWEEP_SECONDS) ** 2 * np.exp(1j * phase)


def detect(samples):
    """Match the sweep in quadrature; preserve early arrivals in a reverberant room."""
    if len(samples) < RATE or not np.isfinite(samples).all():
        raise ValueError("Microphone supplied too little valid audio.")
    template = chirp(RATE)
    band = signal.butter(3, (1050, 5500), btype="bandpass", fs=RATE, output="sos")
    audio = signal.sosfiltfilt(band, samples)
    corr = np.abs(signal.oaconvolve(audio, template[::-1].conj(), mode="valid"))
    power = np.concatenate(([0.0], np.cumsum(audio * audio)))
    power = np.maximum(0, power[len(template):] - power[:-len(template)])
    energy = np.sum(template.real ** 2)
    amplitude = corr / energy
    confidence = corr / np.sqrt(np.maximum(power, 1e-13) * energy)
    floor = max(2e-7, 4.5 * np.median(amplitude))
    # Select peaks by both shape and actual sound level. Voice/noise can have a
    # moderately large dot product with a small part of the sweep.
    quality = amplitude * confidence ** 2
    peaks, _ = signal.find_peaks(quality, distance=max(1, int(.0015 * RATE)))
    peaks = peaks[(confidence[peaks] > .18) & (amplitude[peaks] > floor)]
    if not len(peaks):
        return []
    # Anchor local groups on the strongest actual sweep, rather than allowing
    # an unrelated noise peak at the start of a block to set its time.
    retained = []
    available = np.ones(len(peaks), dtype=bool)
    for pos in np.argsort(quality[peaks])[::-1]:
        if not available[pos]:
            continue
        peak = peaks[pos]
        direct = peaks[available & (peaks >= peak - .034 * RATE) & (peaks <= peak)
                       & (quality[peaks] >= .32 * quality[peak])
                       & (amplitude[peaks] >= .32 * amplitude[peak])]
        first = direct[0]
        retained.append((first / RATE, float(quality[peak]), float(confidence[peak])))
        available &= abs(peaks - peak) > .050 * RATE
    return sorted(retained)


def repeat_fits(pulses, expected):
    """Score repeated patterns by level, waveform match, coverage, and timing."""
    stores = [[(i, t - target, strength, coherence) for i, (t, strength, coherence) in enumerate(pulses)
               if abs(t - target) <= 1.6] for target in expected]
    needed = max(4, math.ceil(.66 * len(expected)))
    fits = {}
    for options in stores:
        for _, seed, _, _ in options:
            hits = []
            for seq, nearby in enumerate(stores):
                options_for_round = [v for v in nearby if abs(v[1] - seed) <= .013]
                if options_for_round:
                    # Near-coincident competing events are resolved by acoustic evidence.
                    match = max(options_for_round, key=lambda v: v[2] / (1 + ((v[1] - seed) / .006) ** 2))
                    hits.append((seq, *match))
            if len(hits) < needed:
                continue
            center = np.median([h[2] for h in hits])
            hits = [h for h in hits if abs(h[2] - center) <= .010]
            if len(hits) < needed or len({h[1] for h in hits}) != len(hits):
                continue
            ids = tuple(h[1] for h in hits)
            if ids in fits:
                continue
            center = float(np.median([h[2] for h in hits]))
            scatter = float(np.median([abs(h[2] - center) for h in hits]))
            level = float(np.median([h[3] for h in hits]))
            coherence = float(np.median([h[4] for h in hits]))
            score = level * (len(hits) / len(expected)) ** 2 / (1 + (scatter / .004) ** 1.5)
            fits[ids] = dict(score=score, center=center, scatter=scatter, coherence=coherence, hits=hits)
    # Seeds on adjacent peaks often yield the same arrival with a different
    # missing round. Retain the strongest representative of each lag.
    distinct = []
    for fit in sorted(fits.values(), key=lambda v: v["score"], reverse=True):
        if all(abs(fit["center"] - alt["center"]) > .012 for alt in distinct):
            distinct.append(fit)
            if len(distinct) == 14:
                break
    return distinct


def describe(fits):
    return ", ".join(f"{f['center'] * 1000:+.1f}ms ×{len(f['hits'])} "
                     f"(match {f['coherence']:.2f}, strength {f['score']:.3g})" for f in fits[:3])


def analyze(samples, origin, probes):
    pulses = detect(samples)
    by_address = defaultdict(list)
    for probe in probes:
        by_address[probe["address"]].append(probe["at"] - origin)
    candidates = {}
    for address, expected in by_address.items():
        ranked = repeat_fits(pulses, expected)
        if not ranked:
            raise ValueError(f"{address}: no consistent sweep in {len(expected)} rounds "
                             f"({len(pulses)} candidates across the room).")
        candidates[address] = ranked
    # All speakers share a microphone arrival bias. A physically implausible
    # cross-device separation points to another scheduled beat, not a valid route.
    solutions = []
    for group in product(*candidates.values()):
        delta = max(f["center"] for f in group) - min(f["center"] for f in group)
        if delta > .255:
            continue
        ids = [h[1] for f in group for h in f["hits"]]
        if len(set(ids)) != len(ids):
            continue
        # A log product keeps the most distant/quietest speaker represented.
        score = sum(math.log(f["score"] / per_device[0]["score"]) for f, per_device in zip(group, candidates.values()))
        solutions.append((score, group))
    if not solutions:
        detail = "; ".join(f"{address}: {describe(fits)}" for address, fits in candidates.items())
        raise ValueError(f"No common microphone delay fits all speakers. Candidate lags: {detail}")
    solutions.sort(key=lambda item: item[0], reverse=True)
    best_score, chosen = solutions[0]
    arrivals = np.array([f["center"] for f in chosen])
    # Equal effective relative delays are interchangeable. Only an alternative
    # with similar acoustic evidence AND different relative timing can invalidate tuning.
    for score, group in solutions[1:]:
        if score < best_score + math.log(.67):
            break
        gaps = np.array([f["center"] for f in group]) - arrivals
        if np.ptp(gaps) > .012:
            detail = "; ".join(f"{a}: {describe(candidates[a])}" for a in candidates)
            raise ValueError(f"Two plausible arrival patterns disagree ({math.exp(score-best_score):.0%} relative strength). {detail}")
    fits = {}
    for (address, expected), winner in zip(by_address.items(), chosen):
        fits[address] = [(expected[seq], offset) for seq, _, offset, _, _ in winner["hits"]]
    # Relative estimates cancel constant mic/driver latency. A common slope
    # compensates drift between the ADC sample clock and the host monotonic clock.
    slopes = [(b[1] - a[1]) / (b[0] - a[0]) for observations in fits.values()
              for a, b in combinations(observations, 2) if b[0] - a[0] >= 1.5]
    slope = float(np.median(slopes)) if slopes else 0
    if abs(slope) > .002:
        raise ValueError(f"Timing changed too quickly during measurement ({slope * 1e6:.0f} ppm).")
    epoch = np.mean([t for observations in fits.values() for t, _ in observations])
    offsets = {}
    for address, observations in fits.items():
        ms = np.array([(offset - slope * (t - epoch)) * 1000 for t, offset in observations])
        med = np.median(ms)
        mad = np.median(abs(ms - med))
        keep = ms[abs(ms - med) <= max(2.5, 3.5 * 1.4826 * mad)]
        if len(keep) < max(4, math.ceil(.66 * len(by_address[address]))):
            raise ValueError(f"{address}: too few repeated arrivals agree.")
        spread = float(np.percentile(keep, 90) - np.percentile(keep, 10))
        if spread > 9:
            raise ValueError(f"{address}: repeated arrivals span {spread:.1f} ms. Keep devices still and retry.")
        offsets[address] = (float(np.median(keep)), spread, len(keep))
    ref = "127.0.0.1" if "127.0.0.1" in offsets else next(iter(offsets))
    ref_ms, ref_spread, _ = offsets[ref]
    sensors = {}
    for address, (ms, spread, count) in offsets.items():
        delta = ms - ref_ms
        sensors[address] = dict(arrivalRelativeMs=round(delta, 2), correctionMs=round(-delta, 2),
                                repeatSpreadMs=round(spread, 2), repeats=count,
                                repeatUncertaintyMs=round(max(.5, (spread + ref_spread) / 2), 2))
    return dict(reference=ref, speakers=sensors, fittedClockDriftPpm=round(slope * 1e6, 2),
                spreadAcrossSpeakersMs=round(max(v[0] for v in offsets.values()) - min(v[0] for v in offsets.values()), 2))


def local_schedule(run, sent, received):
    probes = run.get("probes", [])
    if not probes:
        raise ValueError("Room did not schedule probes.")
    first = min(p["at"] for p in probes)
    # Python 3.9's Darwin monotonic origin is private to each process. Align
    # relative times using the local request window, never absolute timestamps.
    issued_at = run.get("issuedAt")
    if issued_at is None:
        # Previous room servers schedule the first probe 1.25 s after receipt
        # at the usual buffer. Any extra lead appears as common capture bias.
        issued_at = first - 1.25
    if not math.isfinite(issued_at) or not 0 <= first - issued_at <= 5:
        raise ValueError("Invalid clock anchor in the room response.")
    offset = (sent + received) / 2 - issued_at
    return [{**probe, "at":probe["at"] + offset} for probe in probes]


def measure(endpoint, args, mic):
    sent = time.monotonic()
    run = room_request(endpoint, {"action":"probe", "rounds":args.rounds})
    received = time.monotonic()
    probes = local_schedule(run, sent, received)
    deadline = max(p["at"] for p in probes) + 1.1
    if run.get("endsAt") is not None:
        offset = probes[0]["at"] - run["probes"][0]["at"]
        deadline = max(deadline, run["endsAt"] + offset + 0.15)
    if not time.monotonic() < deadline < time.monotonic() + 90:
        raise ValueError("Invalid room measurement schedule.")
    time.sleep(max(0, deadline - time.monotonic()))
    first = max(0, int((min(p["at"] for p in probes) - mic.origin - 1.7) * RATE))
    result = analyze(mic.samples()[first:], mic.origin + first / RATE, probes)
    result["run"] = run["run"]
    result["microphone"] = args.input
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="localhost room URL copied from the host")
    parser.add_argument("--input", default="0", help="AVFoundation microphone name or index")
    parser.add_argument("--ffmpeg", default=FFMPEG)
    parser.add_argument("--rounds", type=int, choices=range(5, 10), default=5)
    parser.add_argument("--apply", action="store_true", help="apply corrections and repeat the measurement independently")
    parser.add_argument("--json", action="store_true", help="emit detailed JSON")
    args = parser.parse_args()
    parsed = urlsplit(args.url)
    if parsed.hostname not in ("localhost", "127.0.0.1", "::1") or parsed.scheme != "http":
        parser.error("Use the host's HTTP localhost room URL.")
    endpoint = args.url.rstrip("/") + "/tune"
    # Maintain the same AVFoundation session through adjustment and verification.
    with Microphone(args.input, args.ffmpeg) as mic:
        result = run_measurements(endpoint, args, mic)
    print(json.dumps(result, indent=2) if args.json else result["summary"])


def run_measurements(endpoint, args, mic):
    result = measure(endpoint, args, mic)
    before = result["spreadAcrossSpeakersMs"]
    summary = f"Measured {before:.1f} ms between earliest and latest arrival at the microphone."
    if args.apply:
        deltas = {address:v["correctionMs"] for address,v in result["speakers"].items()}
        if max(map(abs, deltas.values())) > 250:
            raise ValueError("Measured correction exceeds 250 ms. Check this speaker’s output first.")
        if any(v["repeatUncertaintyMs"] > 3 for v in result["speakers"].values()):
            raise ValueError("Repeated timing varied by more than 3 ms. Keep the microphone still and try again.")
        result["applied"] = room_request(endpoint, {"action":"apply","run":result["run"],"correctionsMs":deltas})
        try:
            verification = measure(endpoint, args, mic)
        except (ValueError, OSError) as exc:
            # The initial calibrated configuration is already active.
            result["verificationError"] = str(exc)
            summary = f"Corrections applied. Verification was inconclusive: {exc}"
        else:
            result["verification"] = verification
            after = verification["spreadAcrossSpeakersMs"]
            summary = (f"Measured {before:.1f} ms before tuning and {after:.1f} ms after tuning "
                       f"across {len(verification['speakers'])} speakers at the microphone.")
    result["summary"] = summary
    return result


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
        sys.exit(f"Calibration stopped: {exc}")
