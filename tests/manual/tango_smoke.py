"""Manual smoke test of the Tango support against the REAL tango.me (not part of run_all: it needs the network and a streamer who is on air).

    .venv\\Scripts\\python.exe tests\\manual\\tango_smoke.py <profile link | tango:handle | stream link> [seconds=20]

It uses the production classes exactly as the application wires them: resolves the input, polls the room, opens the stream, reads
for a while through the token refresher, writes the bytes to a .ts file in the temp folder and asks ffmpeg to decode it. It prints
what the unit tests can only assume (master URL host, token age at the CDN, the cover fetch with the Tango referer, frames decoded).
Nothing is written to the project: no config.json, rooms.json or data\\.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT))

import imageio_ffmpeg  # noqa: E402

from live_recorder.core.http import USER_AGENT  # noqa: E402
from live_recorder.covers import CoverCache  # noqa: E402
from live_recorder.resolver import RoomResolver  # noqa: E402
from live_recorder.sites import SITE_TANGO, site_info  # noqa: E402
from live_recorder.streaming.tango.api import TangoApi  # noqa: E402
from live_recorder.streaming.tango.probe import TangoProbe  # noqa: E402
from live_recorder.streaming.tango.resolve import TangoResolver  # noqa: E402
from live_recorder.streaming.tango.tokens import CdnTokenService  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    text = sys.argv[1]
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 20.0
    api = TangoApi("https://gateway.tango.me", "https://www.tango.me")
    resolver = RoomResolver({SITE_TANGO: TangoResolver(api)}, clock=api.clock)
    print(f"1. resolve {text!r}")
    room = resolver.resolve_one(text, "")
    print(f"   -> id={room.room_id} site={room.site_name} name={room.name!r} handle={room.handle!r} url={room.url}")
    print(f"      folder={room.folder_name!r} (path length of a session file in the default recordings folder: "
          f"{len(str(PROJECT / 'recordings')) + 1 + 2 * len(room.folder_name) + 60} chars)")

    tokens = CdnTokenService(api)
    probe = TangoProbe(api, tokens)
    print("2. probe")
    result = probe.probe(room)
    print(f"   -> live={result.is_live} stream={'yes' if result.stream else 'no'} nick={result.nick!r} topic={result.topic!r} cover={result.cover[:90]!r}")
    if result.cover:
        try:
            thumb = CoverCache(USER_AGENT).fetch(result.cover, site_info(SITE_TANGO).referer)
            print(f"   cover fetch with the Tango referer: {'FAILED' if thumb.failed else 'ok'} ({len(thumb.content)} bytes, {thumb.content_type})")
        except Exception as exc:  # noqa: BLE001
            print(f"   cover fetch error: {type(exc).__name__}: {exc}")
    if not result.is_live or result.stream is None:
        print("   the streamer is not recording-ready now: nothing to record (try another streamer, or later)")
        tokens.close()
        return 1

    print(f"3. record {seconds:.0f} s through the token refresher")
    out = Path(tempfile.mkdtemp(prefix="tango_smoke_")) / "smoke.ts"
    started = time.monotonic()
    total = 0
    reader = result.stream.open()
    try:
        with out.open("wb") as handle:
            while time.monotonic() - started < seconds:
                chunk = reader.read(256 * 1024)
                if not chunk:
                    print("   the stream ended (empty read)")
                    break
                handle.write(chunk)
                total += len(chunk)
    except OSError as exc:
        print(f"   read error after {time.monotonic() - started:.1f} s: {exc}")
    finally:
        reader.close()
    elapsed = time.monotonic() - started
    print(f"   read {total / 1e6:.1f} MB in {elapsed:.1f} s -> {out}")
    print(f"   token fetches by the refresher: {tokens.fetches}; refresher running after close: {tokens.running}")
    time.sleep(1.0)
    print(f"   refresher running 1 s after close: {tokens.running}")
    tokens.close()

    print("4. decode with ffmpeg")
    run = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-v", "error", "-i", str(out), "-f", "null", "-", "-stats"],
                         capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    last = (run.stderr or "").strip().splitlines()[-3:]
    print(f"   exit={run.returncode}; {' | '.join(last) if last else 'no errors reported'}")
    return 0 if run.returncode == 0 and total > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
