# Mac Room Audio

Use nearby laptops as synchronized speakers. One Mac schedules playback.
The other laptops open a browser tab, measure the difference between their
clock and the host clock, and schedule audio through Web Audio.

The host can generate a click track for timing experiments or capture a single
app you select. No recordings or music are bundled.

## Try it on one Mac

With Python 3.9 or newer, run the local click track.

```sh
python3 room.py --demo --http-only
```

Open the printed loopback link and click **Join speakers** at low volume.
The demo generates two clicks per second. It uses the Python standard library
and never opens the system audio tap. Press Control-C to stop.

## Start a room

The native host needs macOS 14.4 or later, Apple command-line developer tools
with a recent macOS SDK, system Python 3 and OpenSSL. The build produces an
ad-hoc signed app for Apple silicon and Intel.

```sh
./build.sh build
open "build/Mac Room Audio.app"
```

1. On a trusted local network, click **Start room** and choose **Play demo clicks**.
2. Select **Open this Mac’s speaker** and click **Join speakers** in the host tab.
3. Give the HTTPS room link to the other listeners. Verify the self-signed
   certificate’s SHA-256 fingerprint against the host window before joining.
   Keep one speaker tab open on each computer.
4. In the host tab, use **Align speakers** to measure arrival times with the
   host microphone, or use the 2 ms controls on each speaker. With three
   connected devices, assign speaker roles or play full stereo on each Mac.

To use your own audio, stop the room, start playback in a local player, then
start a new room with **Choose app**. Allow System Audio Recording if prompted.
Only share content you have permission to play for the group. All output from
the selected app can be heard by listeners. Use a separate browser for the
speaker tab. Players that route audio through another process with a different
bundle identifier may produce silence.

The native host listens on all IPv4 interfaces. Anyone who can reach it and
has the link can join. Keep the link private. Remote speakers must use HTTPS.
HTTP is limited to loopback. **Stop room** closes the current session. The next
room gets a fresh link.

## Why three seats are harder than one

A correction that lines up the speakers at one desk can make the timing worse
at another. [The optimizer](seat_timing.py) finds one set of delays that
minimizes the largest arrival-time spread across three seats. It breaks ties
by minimizing total spread, then the size of the corrections.

The [synthetic test](tests/test_seat_timing.py) uses these invented arrival
times in milliseconds, measured relative to speaker A.

| Seat | A | B | C | Spread before | Spread after |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 0 | 12 | -6 | 18 | 4 |
| 2 | 0 | 20 | -2 | 22 | 4 |
| 3 | 0 | 16 | -4 | 20 | 0 |

Moving B 16 ms earlier and C 4 ms later gives a worst spread of 4 ms.
B’s offset from A spans 8 ms across seats. Any shared correction leaves
at least one seat 4 ms away from alignment, so this solution attains the
lower bound. Actual timing depends on the room, devices and network.

## Run the offline checks

Use Python 3.10 or later with NumPy and SciPy for the optimizer tests.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

These tests exercise the sample clock, channel mixing, delay fit and rejection
of inconsistent reports. The native capture helper also accepts `--self-test`
to convert synthetic PCM blocks without opening an audio device.

## Implementation and limits

* [Capture.m](Capture.m) sends stereo PCM through a bounded queue. The
  [room server](room.py) timestamps each block and mixes the assigned roles.
  The shared buffer starts at 600 ms and can grow when packets arrive late.
  Playback controls have a corresponding delay.
* [The receiver](index.html) estimates output latency, tracks clock offset
  and schedules audio blocks. Bluetooth latency and background tab throttling
  can still affect alignment.
* [The optional measurement tool](measure_room.py) uses FFmpeg with
  AVFoundation, NumPy and SciPy to detect repeated acoustic sweeps. Launch the
  native host with `MAC_ROOM_PYTHON` set to the absolute path of the virtual
  environment's Python executable to use **Measure speaker timing**.
  For a three-seat comparison, take a separate `--json` measurement at each
  seat with the same microphone and layout, then run
  `python seat_timing.py seat1.json seat2.json seat3.json`. This command
  predicts corrections without applying them.
* Microphone samples stay in memory. Session layouts, including device addresses,
  and local TLS material live in
  `~/Library/Application Support/local.macroomaudio.demo/`. Browser trim is
  saved locally. Keep measurements and those files out of version control.
