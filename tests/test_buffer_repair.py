# Recording the last minutes repairs itself on a new PC: OBS in Advanced output mode, an OBS that
# wasn't restarted after setup, an encoder the card can't run. Nothing is done by hand.
import sys, tempfile, json
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from clipxp import capture_controller, obs_client, preferences
from obsws_python.error import OBSSDKRequestError
from PySide6 import QtWidgets

# encoders: a card's name isn't proof it can encode, so each has a way down to the CPU
assert obs_client.fallback_encoders("nvenc_hevc") == ["nvenc", "x264"]
assert obs_client.fallback_encoders("amd_av1") == ["amd", "x264"]
assert obs_client.fallback_encoders("qsv") == ["x264"]
assert obs_client.fallback_encoders("x264") == []
assert obs_client.pick_encoder(["NVIDIA GeForce MX450"], ["nvenc_hevc"]) == "nvenc"
assert obs_client.pick_encoder(["NVIDIA GeForce MX450"], ["nvenc_hevc", "nvenc"]) == "x264"
assert obs_client.pick_encoder(["Intel(R) UHD Graphics"], ["qsv"]) == "x264"
print("fallbacks PASS")


class FakeObs(obs_client.Obs):
    """OBS as it behaves: profile changes load on the next start; an encoder that can't run on
    this PC takes the start request and then never starts the output."""
    def __init__(self, broken=(), simple=True):
        super().__init__(dict(preferences.DEFAULTS))
        self.saved = {("Output", "Mode"): "Simple" if simple else "Advanced", ("SimpleOutput", "RecRB"): "true",
                      ("SimpleOutput", "RecEncoder"): "nvenc_hevc", ("SimpleOutput", "StreamEncoder"): "nvenc_hevc"}
        self.loaded = dict(self.saved)        # what the running OBS uses
        self.broken, self.active, self.restarts = set(broken), False, 0
    def raw(self, req, d=None):
        if req == "GetProfileParameter": return {"parameterValue": self.saved.get((d["parameterCategory"], d["parameterName"]))}
        if req == "SetProfileParameter": self.saved[(d["parameterCategory"], d["parameterName"])] = d["parameterValue"]; return {}
        if req == "GetVideoSettings": return {"outputWidth": 1920, "outputHeight": 1080, "fpsNumerator": 60}
        return {}
    def buffer_active(self): return self.active
    def record_status(self): return self.active, 0
    def profile_value(self, category, name):       # the running OBS's
        return self.loaded.get((category, name))
    def call(self, name, *a):
        if name == "start_record":
            self.active = self.loaded[("SimpleOutput", "RecEncoder")] not in self.broken
            return
        if name == "get_version": return
        raise AssertionError(name)
    def restart(self):
        self.restarts += 1; self.loaded = dict(self.saved); self.active = False


app = QtWidgets.QApplication([])
obs_client.BUFFER_DIR = Path(tempfile.mkdtemp()) / "ClipXP" / "Buffer"
obs_client.Obs.start_buffer.__defaults__ = (0.0,)      # no real waiting in the test


def controller(obs):
    preferences.STATE_PATH = Path(tempfile.mkdtemp()) / "state.json"
    ctl = capture_controller.Controller(dict(preferences.DEFAULTS, clips_dir=tempfile.mkdtemp()))
    ctl.obs = obs
    def restart():          # the real one closes and starts the OBS on this PC
        obs.restart()
        try:
            return obs.start_buffer()
        except obs_client.BufferDisabled:
            return False
    ctl.restart_obs = restart
    toasts = []; ctl.toast.connect(lambda t, k: toasts.append((k, t)))
    return ctl, toasts


# 1. OBS in Advanced output mode: Simple (the RAM replay buffer off), restart, running
ctl, toasts = controller(FakeObs(simple=False))
assert ctl.heal_buffer() and ctl.obs.active and ctl.obs.restarts == 1
assert ctl.obs.saved[("Output", "Mode")] == "Simple" and ctl.obs.saved[("SimpleOutput", "RecRB")] == "false"
assert toasts == [("ok", "Turned on the OBS replay buffer")], toasts
print("Advanced mode in OBS PASS")

# 2. a card that says NVIDIA but can't encode (laptop GeForce MX): down to the CPU, and remembered
ctl, toasts = controller(FakeObs(broken={"nvenc_hevc", "nvenc"}))
assert ctl.heal_buffer() and ctl.obs.active and ctl.obs.restarts == 3, "a plain restart first, then two encoders down"
assert ctl.obs.saved[("SimpleOutput", "RecEncoder")] == "x264" and ctl.best_encoder == "x264"
assert json.loads(preferences.STATE_PATH.read_text())["failed_encoders"] == ["nvenc_hevc", "nvenc"]
assert toasts[-1] == ("ok", "Your graphics card couldn't record, so OBS now uses X264"), toasts
print("encoder fallback PASS")

# 3. both at once: switched off and an encoder that can't run
ctl, toasts = controller(FakeObs(simple=False, broken={"nvenc_hevc"}))
assert ctl.heal_buffer() and ctl.obs.saved[("SimpleOutput", "RecEncoder")] == "nvenc"
print("off + broken encoder PASS")

# 4. nothing works: one clear message, and the background check waits before trying again
ctl, toasts = controller(FakeObs(broken={"nvenc_hevc", "nvenc", "x264"}))
assert not ctl.heal_buffer()
assert toasts[-1] == ("error", "OBS can't start recording · open OBS to see why"), toasts
before = ctl.obs.restarts; ctl._watch_buffer(); assert ctl.obs.restarts == before, "waits HEAL_PAUSE"
print("gives up cleanly PASS")

# 5. already running: nothing touched
ctl, toasts = controller(FakeObs()); ctl.obs.active = True
assert ctl.heal_buffer() and ctl.obs.restarts == 0 and toasts == []
print("running PASS")

# ---- a start records first: thumbnails and lengths for the Recent row (seconds of FFmpeg) come after it
import hashlib, threading, time
from unittest.mock import patch
from PySide6 import QtCore
from clipxp import media, runtime


def wait_for(what, why):
    end = time.monotonic() + 20
    while not what():
        assert time.monotonic() < end, why
        time.sleep(0.01)


class StartObs:
    def __init__(self, order, slow=None): self.order, self.slow, self.on = order, slow, False
    def buffer_active(self): return self.on
    def start_buffer(self, *a):
        if self.slow: self.slow.wait(20)
        self.order.append("record"); self.on = True
        return True
    def __getattr__(self, name): return lambda *a, **k: None


def start(order, make_thumb, slow=None, wait=20):
    clips = Path(tempfile.mkdtemp())
    (clips / "Game").mkdir()
    for i in range(3):
        (clips / "Game" / f"Clip_{i}.mp4").write_bytes(b"x")
    with patch.object(capture_controller.Controller, "_remake_hdr_thumbs"):
        c = capture_controller.Controller(dict(preferences.DEFAULTS, clips_dir=str(clips)))
    c.engine, c.obs, c.RECENT_WAIT = False, StartObs(order, slow), wait
    c.auto_setup = lambda *a: order.append("setup")
    c.check_storage = c.refresh_status = lambda: None
    c.ready = []
    c.recent_ready.connect(lambda: c.ready.append(1), QtCore.Qt.DirectConnection)
    media.make_thumb = make_thumb
    media.media_duration = lambda p: order.append("length") or 3.0
    c.startup((1920, 1080))
    return c


kept = media.make_thumb, media.media_duration
runtime.ALIVE = obs_client.BUFFER_DIR.parent / "alive"
with patch.object(runtime, "IS_WINDOWS", False):       # never the OBS on this PC
    order = []
    c = start(order, lambda p, d: order.append("thumb") or d / "made.jpg")
    wait_for(lambda: c.ready, "the bar is told when its pictures are there")
    assert order == ["setup", "record"] + ["thumb", "length"] * 3, order
    assert len(c.lengths) == 3 and c._lengths_file.exists() and c.ready == [1]

    order = []                                         # a capture that can't be read: the recording and the others go on
    def broken(p, d):
        order.append("thumb")
        raise OSError("can't be read")
    c = start(order, broken)
    wait_for(c._lengths_file.exists, "the lengths are saved whatever happened")
    assert order == ["setup", "record"] + ["thumb"] * 3, order

    order, slow = [], threading.Event()                # OBS takes long to start: the pictures don't wait for it
    c = start(order, lambda p, d: order.append("thumb") or d / "made.jpg", slow, wait=0.05)
    wait_for(lambda: c.ready, "pictures though nothing records yet")
    assert "record" not in order, order
    slow.set(); wait_for(lambda: "record" in order, "and it still records")
media.make_thumb, media.media_duration = kept
print("a start records before it makes thumbnails PASS")

# ---- a thumbnail being made isn't there for anyone until it's whole
thumbs, clip = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()) / "Clip.mp4"
clip.write_bytes(b"x")
final, seen = thumbs / (hashlib.md5(str(clip).encode()).hexdigest() + ".jpg"), []
def ffmpeg(cmd):
    Path(cmd[-1]).write_bytes(b"half"); seen.append(final.exists()); Path(cmd[-1]).write_bytes(b"whole")
with patch.object(media, "find_tool", lambda name: name), patch.object(media, "is_hdr", lambda p: False), \
        patch.object(media, "run_quiet", ffmpeg):
    assert media.make_thumb(clip, thumbs) == final and seen == [False]
assert final.read_bytes() == b"whole" and list(thumbs.iterdir()) == [final], list(thumbs.iterdir())
print("no half thumbnails PASS")

# ---- making the grey HDR thumbnails again asks FFmpeg only about captures that have a thumbnail or preview
preferences.STATE_PATH = Path(tempfile.mkdtemp()) / "state.json"
clips = Path(tempfile.mkdtemp())
with patch.object(capture_controller.Controller, "_remake_hdr_thumbs"):
    c = capture_controller.Controller(dict(preferences.DEFAULTS, clips_dir=str(clips)))
(clips / "Game").mkdir()
old = [clips / "Game" / f"Clip_{i}.mp4" for i in range(40)]
for p in old: p.write_bytes(b"x")
jpg = lambda p: c.thumbs_dir / (hashlib.md5(str(p).encode()).hexdigest() + ".jpg")
for p in (old[3], old[7]): jpg(p).write_bytes(b"grey")
c.preview_path(old[5]).write_bytes(b"grey")
asked, remade, told = [], [], []
c.library_changed.connect(lambda: told.append(1))
with patch.object(media, "is_hdr", lambda p: asked.append(p) or p != old[7]), \
        patch.object(media, "make_thumb", lambda p, d: remade.append(p)):
    c._remake_hdr_thumbs()
    assert sorted(asked) == sorted([old[3], old[5], old[7]]) and sorted(remade) == sorted([old[3], old[5]]), (asked, remade)
    assert not jpg(old[3]).exists() and jpg(old[7]).exists() and not c.preview_path(old[5]).exists() and told == [1]
    c._remake_hdr_thumbs()
    assert len(asked) == 3, "once per clips folder"
print("HDR thumbnails: only those made before are looked at PASS")
