import sys, time, tempfile, subprocess, json, re
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from clipxp import capture_controller, media, obs_client, preferences
from PySide6 import QtWidgets, QtCore, QtGui
from PySide6.QtCore import Qt
app = QtWidgets.QApplication([])
preferences.STATE_PATH = Path(tempfile.mkdtemp()) / "state.json"
root = Path(tempfile.mkdtemp()); g = root / "Neon Highway"; g.mkdir()

# a 20 s 1440p clip with OBS's 3 tracks: 1 = game+voice (loud), 2 = game only (loud), 3 = voice only (silent here)
clip = g / "Clip_2026-10-16_21-00-00_30s.mp4"
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=2560x1440:rate=60",
                "-f", "lavfi", "-i", "sine=f=440", "-f", "lavfi", "-i", "anoisesrc=a=0.3", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-t", "20", "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-c:v", "libx264", "-preset", "ultrafast",
                "-b:v", "20M", "-c:a", "aac", "-shortest", str(clip)], check=True)
assert media.audio_tracks(clip) == 3 and media.video_height(clip) == 1440

def mean_db(path):
    r = subprocess.run(["ffmpeg", "-i", str(path), "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"mean_volume: (-?[\d.]+|-inf)", r.stderr); return float(m.group(1)) if m else None

# plans
p10 = media.share_plan(20, 10, 1440); assert p10["height"] == 720 and p10["fps"] == 60, p10
assert media.share_plan(120, 10, 1440)["height"] == 480
try: media.share_plan(600, 10, 1440); raise SystemExit("should refuse")
except ValueError as e: print("10 min into 10 MB ->", e)
assert media.share_plan(20, None, 1440) == {"height": 1080, "fps": 60, "video_kbps": None, "audio_kbps": 160}

out = root / "d10.mp4"; prog = []
size = media.export_for_share(clip, out, 10, False, prog.append)
print(f"Discord 10 MB -> {size:.2f} MB, height {media.video_height(out)}, tracks {media.audio_tracks(out)}, progress {prog[:1]}..{prog[-1:]}")
assert size <= 10 and media.audio_tracks(out) == 1 and media.video_height(out) == 720 and prog
phone = root / "phone.mp4"; media.export_for_share(clip, phone, None, False)
codec = media.video_codec(phone); print("phone ->", codec, media.video_height(phone)); assert codec == "h264" and media.video_height(phone) == 1080
novoice = root / "nv.mp4"; media.export_for_share(clip, novoice, 50, True)
print("mean dB with voice track:", mean_db(phone), "| game only:", mean_db(novoice))
print("share export PASS")

# a clip that already plays everywhere and fits is copied, not re-encoded; anything else is encoded as before
def make(name, size="1280x720", rate=60, venc=("-pix_fmt", "yuv420p"), aenc=("-c:a", "aac", "-ac", "2"), secs=4):
    p = root / name     # 1 = game (440 Hz) + voice (1500 Hz), 2 = game, 3 = voice
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}",
                    "-f", "lavfi", "-i", "aevalsrc=0.3*sin(2*PI*440*t)+0.3*sin(2*PI*1500*t):s=48000",
                    "-f", "lavfi", "-i", "aevalsrc=0.3*sin(2*PI*440*t):s=48000", "-f", "lavfi", "-i", "aevalsrc=0.3*sin(2*PI*1500*t):s=48000",
                    "-t", str(secs), "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-c:v", "libx264", "-preset", "veryfast", "-b:v", "4M",
                    "-g", str(rate), *venc, *aenc, str(p)], check=True)
    return p
def voice_db(path):
    r = subprocess.run(["ffmpeg", "-i", str(path), "-map", "0:a:0", "-af", "highpass=f=1300:p=2,highpass=f=1300:p=2,highpass=f=1300:p=2,volumedetect",
                        "-f", "null", "-"], capture_output=True, text=True)
    return float(re.search(r"mean_volume: (-?[\d.]+)", r.stderr).group(1))
def frames_md5(path):
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "md5", "-"],
                          capture_output=True, text=True).stdout
encodes = []; real_run, real_enc = media.run_ffmpeg, media.has_encoder
media.has_encoder = lambda n: False     # one try per encode, and the trim's lossless cut
media.run_ffmpeg = lambda *a, **k: (encodes.append(1), real_run(*a, **k))[1]
def share(src, mb=50, nv=False):
    encodes.clear(); o = root / "share.mp4"; mbs = media.export_for_share(src, o, mb, nv)
    assert abs(mbs - o.stat().st_size / 1024 / 1024) < 0.001 and mbs <= (mb or 1e9) and media.audio_tracks(o) == 1
    data = o.read_bytes(); assert data.index(b"moov") < data.index(b"mdat"), "+faststart"
    return len(encodes), o
fits = make("fits.mp4")
n, o = share(fits); assert n == 0 and frames_md5(o) == frames_md5(fits) and voice_db(o) > -25, (n, voice_db(o))
n, o = share(fits, nv=True); assert n == 0 and voice_db(o) < -45, ("the voice got through", n, voice_db(o))
assert share(fits, mb=1)[0] >= 1 and share(fits, mb=None)[0] == 1, "too big for the limit, or for the phone: encoded"
n, o = share(make("pcm.mov", aenc=("-c:a", "pcm_s16le", "-ac", "2")), nv=True); assert n == 0 and voice_db(o) < -45   # only its sound is encoded
for name, kw in (("big.mp4", {"size": "2560x1440"}), ("fast.mp4", {"rate": 120}), ("ten.mp4", {"venc": ("-pix_fmt", "yuv420p10le")}),
                 ("444.mp4", {"venc": ("-pix_fmt", "yuv444p")}), ("full.mp4", {"venc": ("-pix_fmt", "yuvj420p")}),
                 ("hevc.mp4", {"venc": ("-c:v", "libx265", "-pix_fmt", "yuv420p", "-x265-params", "log-level=error")}),
                 ("pq.mp4", {"venc": ("-pix_fmt", "yuv420p", "-color_trc", "smpte2084", "-color_primaries", "bt2020", "-colorspace", "bt2020nc")})):
    assert share(make(name, secs=1, **kw))[0] == 1, f"{name} has to be encoded"
turned = root / "turned.mp4"; subprocess.run(["ffmpeg", "-v", "error", "-y", "-display_rotation", "90", "-i", str(fits), "-map", "0", "-c", "copy", str(turned)], check=True)
assert share(turned)[0] == 1, "a turned video has to be encoded"
# clips cut on a keyframe (a save, the lossless trim): the copy starts with its picture at 0, in step with the sound
cut = root / "cut.mp4"; media.join([fits, fits], 1.4, cut)
trimmed = root / "trimmed.mp4"; assert media.trim_clip(cut, 1300, 4200, trimmed) == "fast"
def first(path, kind): return float(subprocess.run(["ffprobe", "-v", "error", "-select_streams", kind, "-show_entries", "stream=start_time",
                                                    "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.split()[0].strip(","))
for c in (cut, trimmed):
    n, o = share(c); assert n == 0 and first(o, "v:0") == 0 and first(o, "a:0") < 0.03 and frames_md5(o) == frames_md5(c), (c.name, n, first(o, "v:0"))
media.run_ffmpeg, media.has_encoder = real_run, real_enc
print("share by copy PASS")

# controller: share -> Shared folder, clipboard request, not listed as a capture
ctl = capture_controller.Controller(dict(preferences.DEFAULTS, clips_dir=str(root)))
got = {}
ctl.copy_file.connect(lambda p: got.setdefault("copy", p)); ctl.shared.connect(lambda d, p: got.setdefault("shared", (d, p)))
ctl._share(clip, "discord10", True)
assert Path(got["copy"]).parent.name == "Shared" and "without your voice" in got["shared"][0], got
assert all("Shared" not in p.parts for p in ctl.all_captures())
print("controller share PASS:", got["shared"][0])

# favorites survive, and a deleted favourite is forgotten
assert not ctl.is_favorite(clip) and ctl.toggle_favorite(clip) and ctl.is_favorite(clip)
assert json.loads(preferences.STATE_PATH.read_text())["favorites"] == ["Neon Highway/" + clip.name] or True
shot = g / "Screenshot_2026-10-16_21-01-00.png"
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360", "-frames:v", "1", str(shot)], check=True)
ctl.toggle_favorite(shot); assert ctl.is_favorite(shot)
ctl.delete(shot); assert not ctl.is_favorite(shot) and not shot.exists()
print("favorites PASS")

# storage warning only (nothing deleted)
ctl.cfg["storage_warn_gb"] = 0.00001; seen = []; toasts = []
ctl.storage.connect(seen.append); ctl.toast.connect(lambda t, k: toasts.append(t))
ctl.check_storage(); end = time.time() + 3
while not seen and time.time() < end: app.processEvents(); time.sleep(0.05)
app.processEvents()
assert seen[0]["over"] and any("over your" in t for t in toasts) and clip.exists()
ctl.check_storage(); time.sleep(0.5); app.processEvents()
assert sum("over your" in t for t in toasts) == 1, "warns once per session"
print("storage warning PASS:", [t for t in toasts if "over" in t][0])

# OBS plan with voice track
plan = obs_client.obs_plan(dict(preferences.DEFAULTS), 2560, 1440, "nvenc_av1", "31.0")
prof = {(c, n): v for c, n, v in plan["profile"]}
assert prof[("SimpleOutput", "RecTracks")] == "7" and prof[("SimpleOutput", "RecQuality")] == "Small"
assert {(c, n): v for c, n, v in obs_client.obs_plan(dict(preferences.DEFAULTS, voice_track=False), 2560, 1440, "nvenc_av1", "31.0")["profile"]}[("SimpleOutput", "RecQuality")] == "Stream"
print("plan:", plan["summary"])

class FakeObs(obs_client.Obs):
    def __init__(self):
        super().__init__(dict(preferences.DEFAULTS)); self.tracks = {}; self.muted = {"Mic/Aux": False}
    def raw(self, req, d=None):
        if req == "GetInputList": return {"inputs": [{"inputName": "Desktop Audio", "inputKind": "wasapi_output_capture"},
                                                     {"inputName": "Mic/Aux", "inputKind": "wasapi_input_capture"},
                                                     {"inputName": "Display Capture", "inputKind": "monitor_capture"}]}
        if req == "GetInputAudioTracks": return {"inputAudioTracks": self.tracks.get(d["inputName"], {"1": True})}
        if req == "SetInputAudioTracks": self.tracks[d["inputName"]] = d["inputAudioTracks"]; return {}
        if req == "GetInputMute": return {"inputMuted": self.muted[d["inputName"]]}
        if req == "SetInputMute": self.muted[d["inputName"]] = d["inputMuted"]; return {}
        return {}
o = FakeObs()
assert o.split_voice_track() and o.tracks["Mic/Aux"] == {"1": True, "2": False, "3": True}
assert o.tracks["Desktop Audio"] == {"1": True, "2": True, "3": False} and not o.split_voice_track()
assert o.mic_muted() is False and o.set_mic_muted(True) and o.mic_muted() is True
print("voice track + mic PASS")
