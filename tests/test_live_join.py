"""A recording is joined while it runs (live_join), so Stop only copies its last minutes. The files OBS wrote stay
the recording: whatever goes wrong with the copy, Stop joins them as it always has, and nothing is left behind.
A stand-in for ffmpeg asks for the files the way ffmpeg does; with FFmpeg here, the result is compared byte for byte."""
import hashlib, os, socket, subprocess, sys, tempfile, threading, time, types
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from PySide6 import QtCore
from clipxp import capture_controller, catalog, live_join, media, obs_client, preferences

app = QtCore.QCoreApplication([])
tmp = Path(tempfile.mkdtemp())
MINI = tmp / "mini.py"
MINI.write_text('''
import sys, time, urllib.request, urllib.error, http.client
def box(kind, *parts):
    data = b"".join(parts)
    return (len(data) + 8).to_bytes(4, "big") + kind + data
n = lambda v: int(v).to_bytes(4, "big")
def mp4(packets, seconds, data=b""):
    """An MP4 with a picture and a sound track, as far as live_join looks at it: packets of 3 bytes."""
    trak = lambda kind: box(b"trak", box(b"mdia", box(b"mdhd", n(0) * 3 + n(1000) + n(seconds * 1000) + n(0)), box(b"hdlr", n(0) * 2 + kind + n(0) * 4),
        box(b"minf", box(b"stbl", box(b"stts", n(0) + n(1) + n(packets) + n(seconds * 1000 // packets)), box(b"stsc", n(0) + n(1) + n(1) + n(packets) + n(1)),
                         box(b"stsz", n(0) * 2 + n(packets) + n(3) * packets), box(b"stco", n(0) + n(1) + n(20))))))
    return box(b"ftyp", b"isom") + box(b"mdat", data) + box(b"moov", trak(b"vide"), trak(b"soun"))
def number(data, name, skip):
    at = data.rindex(name) + 4 + skip
    return int.from_bytes(data[at:at + 4], "big")
if __name__ == "__main__":
    url, out, how = sys.argv[1:]
    get = lambda name, start=0: urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        urllib.request.Request(url.rsplit("/", 1)[0] + "/" + name, headers={"Range": f"bytes={start}-"})).read()
    got, packets, seconds = b"", 0, 0
    with open(out, "wb") as f:
        f.write(b"half")
    for name in [line.split()[1] for line in get("list").decode().splitlines() if line.startswith("file")]:
        if how == "dies" and got:
            sys.exit(1)
        while how == "hangs" and got:
            time.sleep(1)
        try:
            data = get(name)
        except (http.client.RemoteDisconnected, urllib.error.URLError, ConnectionError):
            break                                       # hung up: the end of the list
        assert all(get(name, at) == data[at:] for at in (100, len(data) - 100))
        got, packets, seconds = got + data, packets + number(data, b"stsz", 8), seconds + number(data, b"mdhd", 16) / 1000
    if how == "complains":
        print("[mp4 @ 0x1] a packet is lost", file=sys.stderr)
    with open(out, "wb") as f:
        f.write(mp4(packets - 50 if how == "short" else packets, seconds, got))
''', encoding="utf-8")
sys.path.insert(0, str(tmp))
import mini

real_popen, how, procs = subprocess.Popen, ["works"], []
def stand_in(cmd, **kw):
    assert cmd[cmd.index("-c") + 1] == "copy" and cmd[-1].endswith(".part"), cmd
    procs.append(real_popen([sys.executable, str(MINI), cmd[cmd.index("-i") + 1], cmd[-1], how[0]], **kw))
    return procs[-1]
fake = types.SimpleNamespace(**{n: getattr(subprocess, n) for n in ("DEVNULL", "TimeoutExpired")}, Popen=stand_in)
live_join.subprocess, real_subprocess = fake, live_join.subprocess
real_last = live_join.LiveJoin._last_packets          # (ffprobe's part: 100 packets in 60 s, from byte 20 on)
live_join.LiveJoin._last_packets = lambda self, tracks: [(20 + 3 * (int(self._outpoint * 100 / 60) - 1), int(self._outpoint * 1000))] * tracks
live_join.PACE_S, live_join.MIN_FREE_GB, live_join.STALL_S = 0.05, 0, 3

obs_client.BUFFER_DIR = tmp / "Buffer"; obs_client.BUFFER_DIR.mkdir()
preferences.STATE_PATH = tmp / "state.json"
C = capture_controller.Controller
with patch.object(C, "_remake_hdr_thumbs"):
    ctl = C(dict(preferences.DEFAULTS, clips_dir=str(tmp / "Clips"), buffer_minutes=5))
ctl.check_storage = lambda: None
done, joined, events = [], [], []
ctl._done = lambda text, path: done.append(path)
ctl.toast.connect(lambda t, k: events.append(t), QtCore.Qt.DirectConnection)
ctl.recording.connect(lambda on: events.append(on), QtCore.Qt.DirectConnection)
media.media_duration = lambda p: 60.0
real_join = media.join
def join(files, inpoint, out, outpoint=None):
    joined.append((list(files), inpoint, outpoint)); events.append("join"); out.write_bytes(b"joined")
media.join = join

segs, clock = [], [100_000.0]
def begin_file():
    p = obs_client.BUFFER_DIR / f"{len(procs)}-{len(segs)}.mp4"; p.write_bytes(b"being written")
    segs.append([p, clock[0], clock[0]])
def next_file(seconds=60):
    """OBS finishes the file it writes and begins the next."""
    clock[0] += seconds
    segs[-1][0].write_bytes(mini.mp4(100, 60, os.urandom(300))); segs[-1][2] = clock[0]
    begin_file()
class FakeObs:
    def buffer_active(self): return True
    def mic_muted(self): return False
    def split(self): next_file(0.08)
ctl.obs = FakeObs()
C._segments = classmethod(lambda cls: [tuple(s) for s in segs])
capture_controller.time = types.SimpleNamespace(**{n: getattr(time, n) for n in ("monotonic", "sleep")}, time=lambda: clock[0])

def wait(until, seconds=20):
    end = time.monotonic() + seconds
    while not until():
        assert time.monotonic() < end, (ctl._live and ctl._live._why, events)
        if ctl._live:
            with ctl._live._cond: ctl._live._cond.notify_all()       # don't wait for its next look
        time.sleep(0.02)
def record(kind="works", files=5):
    """A recording of that many finished files, with all but the last few copied as it went."""
    how[0] = kind; segs.clear(); events.clear(); joined.clear(); begin_file()
    ctl._toggle_record("Game")
    for _ in range(files):
        next_file()
    return ctl._live
def left_over():
    return [p.name for p in (tmp / "Clips").rglob("*") if live_join.PREFIX in p.name or p.suffix == ".part"]
def stop(at=None):
    clock[0] += 40; n = len(done); ctl._toggle_record("Game", at)
    assert len(done) == n + 1 and "recording" not in preferences.load_state() and ctl._live is None
    wait(lambda: not left_over() and all(p.poll() is not None for p in procs))
    return done[-1].read_bytes()

# ---- most of it is copied while it records; Stop copies the rest, in order, cut where Stop was asked
live = record()
wait(lambda: len(live._fed) == 4)          # (5 finished files, the one being written; 2 kept back)
assert not joined and ctl.all_captures() == [], "the copy in the making is no capture"
whole = [s[0].read_bytes() for s in segs[1:-1]]
got = stop(at=clock[0] + 20)
assert not joined and got.count(b"ftyp") == 7 and all(w in got for w in whole[:-1]), joined
assert live_join.mp4_tracks(done[-1]) == [(b"vide", 533, 320.0), (b"soun", 533, 320.0)], "5 files of 100 and 20 s of the last"
assert events[-2:] == ["Saving…", False], events
print("Stop copies only the last files PASS")
live = record(); wait(lambda: len(live._fed) == 4)
got = stop()
assert not joined and got.count(b"ftyp") == 7 and live_join.mp4_tracks(done[-1])[0][1] == 600
print("Stop without a cut PASS")

# ---- a short one never starts ffmpeg
n = len(procs); record(files=1); stop()
assert len(procs) == n and len(joined) == 1
print("a short recording is joined at Stop PASS")

# ---- anything that isn't as expected: the files are joined as always, all of them
def all_joined(name, why, at=None, count=None):
    live = ctl._live
    files = [s[0] for s in segs[1:]]
    got = stop(at)
    assert got == b"joined" and len(joined) == 1, (name, joined)
    assert joined[0][:2] == (files[:count], 0.0), (name, joined)
    assert not live or why in live._why, (name, live._why)
    print(f"{name}: joined in full PASS")
for kind, name, why in (("dies", "ffmpeg ended early", "ended early"), ("complains", "ffmpeg reported a problem", "a packet is lost"),
                        ("short", "packets missing", "packets of"), ("hangs", "ffmpeg hangs", "stood still")):
    live = record(kind)
    wait(lambda: live._why if kind == "dies" else len(live._fed) >= (1 if kind == "hangs" else 4))
    all_joined(name, why)
live = record(); wait(lambda: len(live._fed) == 4)
procs[-1].kill(); procs[-1].wait(); wait(lambda: live._why and not left_over()); all_joined("ffmpeg killed", "ended early")
live = record(); wait(lambda: len(live._fed) == 4)
segs[2][0].write_bytes(mini.mp4(100, 60, b"other")); all_joined("a file changed", "changed after")
live = record(); wait(lambda: len(live._fed) == 4)
del segs[2]; all_joined("a file is gone", "")
live = record(); wait(lambda: len(live._fed) == 4)
segs.insert(3, [segs[2][0].with_name("extra.mp4"), segs[2][1] + 1, segs[2][2]]); segs[3][0].write_bytes(mini.mp4(100, 60))
all_joined("a file came in between", "")
live = record(); wait(lambda: len(live._fed) == 4)
all_joined("the bar was open for minutes", "Stop cuts before", at=segs[3][1] + 20, count=3)
live = record(files=3); wait(lambda: len(live._fed) == 2)
segs[-1][1] += 30; next_file(90); next_file(); next_file(); wait(lambda: live._why); all_joined("OBS stopped in between", "interrupted")
live = record(files=0)
next_file(); segs[-2][0].write_bytes(mini.mp4(100, 60)[:-9]); next_file(); next_file(); wait(lambda: live._why); all_joined("a file was cut short", "cut short")
live_join.MIN_FREE_GB = 1e9
live = record(); wait(lambda: live._why); assert not left_over(); all_joined("little room", "little room")
live_join.MIN_FREE_GB = 0
live = record(); wait(lambda: len(live._fed) == 4)
real_replace = os.replace
def refuse(a, b):
    if str(a).endswith(".part"): raise PermissionError(13, "denied")
    real_replace(a, b)
with patch.object(live_join.os, "replace", refuse): all_joined("it can't be moved", "denied")

# ---- a recording from before a restart, or one that didn't start with a file of its own, has no copy
record(); ctl.drop_live(); all_joined("ClipXP restarted", "")
ctl.engine, ctl.obs.restart = True, lambda: True
live = record(); wait(lambda: len(live._fed) == 4); ctl.restart_obs(); all_joined("the engine restarted", "")
record(); ctl.drop_live(); preferences.update_state(lambda s: s["recording"].update(fresh=False, since=segs[1][1] + 5))
stop(); assert joined[0][1] == 5.0, joined
print("not from a new file: joined with its cut PASS")

# ---- closing the app ends ffmpeg and takes the copy along; what a crash left goes at the next start
live = record(); wait(lambda: len(live._fed) == 4 and left_over())
ctl.drop_live(); wait(lambda: not left_over() and procs[-1].poll() is not None)
assert "recording" in preferences.load_state(), "the recording goes on after a restart"
(ctl.thumbs_dir / f"{live_join.PREFIX}old.part").write_bytes(b"x")
with patch.object(C, "_remake_hdr_thumbs"):
    C(dict(preferences.DEFAULTS, clips_dir=str(tmp / "Clips"), buffer_minutes=5))
assert not left_over()
print("nothing left behind PASS")

# ---- a Stop that fails leaves the recording running, and says so; the next Stop saves it
def no_room(*_, **__): raise RuntimeError("No space left on device")
media.join, seen = no_room, []
ctl.status.connect(lambda st: seen.append(st.get("recording")), QtCore.Qt.DirectConnection)
try:
    ctl._toggle_record("Game"); raise AssertionError("should have failed")
except RuntimeError:
    pass
wait(lambda: seen); assert seen == [True] and "recording" in preferences.load_state(), seen
media.join = join; stop()
print("a failed Stop keeps the recording PASS")

# ---- only ffmpeg gets the files: no secret, no answer; and only on this PC
live = record(); wait(lambda: len(live._fed) == 4)
host, port = live._server.server_address
s = socket.create_connection((host, port)); s.sendall(b"GET /x/0.mp4 HTTP/1.0\r\n\r\n")
assert host == "127.0.0.1" and b" 404 " in s.recv(99); s.close(); stop()
print("the files are only for ffmpeg PASS")

# ---- the real ffmpeg: what comes out is what media.join makes, byte for byte
live_join.subprocess, live_join.LiveJoin._last_packets, media.join = real_subprocess, real_last, real_join
if ffmpeg := media.find_tool("ffmpeg"):
    made = tmp / "made"; made.mkdir()
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=30", "-f", "lavfi", "-i", "sine", "-f", "lavfi", "-i", "sine=600",
                    "-map", "0", "-map", "1", "-map", "2", "-t", "24", "-g", "30", "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-f", "segment",
                    "-segment_time", "4", "-reset_timestamps", "1", str(made / "%d.mp4")], check=True)
    files = [made / f"{i}.mp4" for i in range(6)]
    for cut in (None, 1.7):
        live = live_join.LiveJoin(tmp, lambda: [(p, i * 60, i * 60 + 60) for i, p in enumerate(files)])
        wait(lambda: len(live._fed) == 4)
        assert live.finish(files, cut, tmp / "live.mp4"), live._why
        media.join(files, 0, tmp / "full.mp4", outpoint=cut)
        a, b = ((tmp / n).read_bytes() for n in ("live.mp4", "full.mp4"))
        assert a == b and hashlib.sha256(a).digest() and len(a) > 100_000, (len(a), len(b))
    print("the same file as joining it all at Stop PASS")
else:
    print("no FFmpeg here: not compared with the real one")
