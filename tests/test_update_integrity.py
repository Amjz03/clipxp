"""Offline updater regression tests. Never launch an executable or use the network."""
import hashlib
import io
import json
import sys
import tempfile
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from PySide6 import QtWidgets
from clipxp import updates, version, windows

DATA = b"disposable installer fixture, not an executable"
DIGEST = "sha256:" + hashlib.sha256(DATA).hexdigest()
URL = f"https://github.com/{version.REPO}/releases/download/v9.9.9/ClipXP-Setup.exe"


class Response(io.BytesIO):
    status, headers, length = 200, {}, 0        # length 0: the server sent all it promised
    def geturl(self):
        return URL


def fails(call):
    try:
        call()
    except (ValueError, RuntimeError, OSError):
        return
    raise AssertionError("unsafe operation was accepted")


with tempfile.TemporaryDirectory() as folder:
    out = Path(folder) / "Setup.exe"
    def download(data=DATA, size=len(DATA), digest=DIGEST, url=URL, progress=None):
        with patch("urllib.request.urlopen", return_value=Response(data)):
            updates.download_update(url, size, out, progress, digest=digest)

    progress = []
    download(progress=progress.append)
    assert out.read_bytes() == DATA and progress == [99]
    assert list(Path(folder).glob("*.part")) == []
    print("verified download PASS")

    # A stale destination is never promoted as the result of a failed download.
    for data in (DATA[:-1], DATA + b"x", b"X" * len(DATA)):
        out.write_bytes(b"old")
        fails(lambda: download(data=data))
        assert out.read_bytes() == b"old" and not list(Path(folder).glob("*.part"))
    for digest in (None, "", "sha256:abc", "md5:" + "0" * 64, "sha256:" + "g" * 64):
        with patch("urllib.request.urlopen") as network:
            fails(lambda: updates.download_update(URL, len(DATA), out, digest=digest))
            network.assert_not_called()
    for size in (0, -1, None, True, "5"):
        fails(lambda: download(size=size))
    for url in (URL.replace("https:", "http:"), URL.replace("github.com", "evil.example"),
                URL.replace(version.REPO, "other/repo"), "file:///tmp/setup.exe"):
        fails(lambda: download(url=url))
    print("length, digest and source validation PASS")

    class Interrupted(Response):
        def read(self, n):
            if self.tell():
                raise OSError("connection interrupted")
            return super().read(3)
    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: Interrupted(DATA)), patch("time.sleep"):
        fails(lambda: updates.download_update(URL, len(DATA), out, digest=DIGEST))
    def broken_progress(pct):
        raise RuntimeError("callback failed")
    fails(lambda: download(progress=broken_progress))
    with patch("os.replace", side_effect=OSError("destination locked")):
        fails(download)
    with patch.object(Response, "geturl", return_value="http://example.com/Setup.exe"):
        fails(download)
    assert not list(Path(folder).glob("*.part")) and out.read_bytes() == b"old"
    print("failed download cleanup PASS")

    # A dropped connection goes on from the last byte; whatever else comes back, only the exact file is accepted.
    class Server:
        """Answers each request with the next plan: (bytes sent before the drop or None, what it does wrong)."""
        def __init__(self, *plans, data=DATA):
            self.plans, self.data, self.asked, self.sent, self.clock = list(plans), data, [], 0, 0.0
        def urlopen(self, req, timeout):
            assert req.full_url == URL                      # never the storage address, it expires
            self.asked.append((req.get_header("Range"), req.get_header("If-range")))
            cut, fault = self.plans.pop(0) if self.plans else (None, "")
            if isinstance(fault, Exception):
                self.clock += cut                           # how long it took to fail
                raise fault
            data, tag = (b"N" * len(DATA), '"new"') if fault == "changed" else (self.data, '"v1"')
            start = int(req.get_header("Range")[6:-1]) if req.get_header("Range") and fault != "no range" else 0
            if req.get_header("If-range") not in (None, tag) and fault != "changed":
                start = 0
            r = Response(data[start:][:cut])
            r.status = 206 if start else 200
            r.length = len(data) - start - len(r.getvalue())
            r.headers = {"ETag": tag}
            if start:
                first = start - 1 if fault == "wrong range" else start
                r.headers["Content-Range"] = f"bytes {first}-{len(data) - 1}/{len(data)}"
            self.sent += len(r.getvalue())
            return r
        def sleep(self, seconds):
            self.clock += seconds
        def get(self):
            with patch("urllib.request.urlopen", self.urlopen), patch("time.sleep", self.sleep), \
                 patch("time.monotonic", lambda: self.clock):
                updates.download_update(URL, len(DATA), out, digest=DIGEST)

    def message(call):
        try:
            call()
        except (ValueError, RuntimeError, OSError) as e:
            assert not list(Path(folder).glob("*.part")) and out.read_bytes() == b"old"
            return str(e)
        raise AssertionError("unsafe operation was accepted")

    n, down = len(DATA), OSError("no network")
    for plans, asked, sent in (
            ([(40, "")], [None, "bytes=40-"], n),                                   # only the missing bytes again
            ([(10, ""), (10, ""), (0.1, down), (10, "")], [None, "bytes=10-", "bytes=20-", "bytes=20-", "bytes=30-"], n),
            ([(40, ""), (None, "no range")], [None, "bytes=40-"], 40 + n),          # Range ignored: all of it, once
            ([(40, ""), (None, "wrong range")], [None, "bytes=40-", None], 2 * n)):  # not our bytes: from the start
        out.write_bytes(b"old")
        server = Server(*plans)
        server.get()
        assert out.read_bytes() == DATA and [a[0] for a in server.asked] == asked, server.asked
        assert server.sent == sent, server.sent
        assert all(tag == '"v1"' for rng, tag in server.asked if rng)
        assert not list(Path(folder).glob("*.part"))
    out.write_bytes(b"old")
    server = Server((40, ""), (None, "changed"), (None, "changed"))
    assert "integrity" in message(server.get)                                       # another file: never mixed or kept
    assert "integrity" in message(Server(data=b"X" * n).get)
    assert "integrity" in message(Server((20, ""), data=b"X" * n).get)
    assert "integrity" in message(Server(data=DATA[:-1]).get)                       # the server's file is really shorter
    assert "exceeds" in message(Server(data=DATA + b"x").get)
    server = Server((30, down))
    assert "interrupted at 0" in message(server.get) and len(server.asked) == 1     # no network: no retries at all
    server = Server((40, ""), *[(0, down)] * 99)
    assert f"interrupted at 40 of {n}" in message(server.get) and server.clock < 45, server.clock
    server = Server((40, ""), *[(15, TimeoutError())] * 99)                         # silent: a minute at most
    assert "interrupted" in message(server.get) and server.clock < 60, server.clock
    server = Server(*[(1, "")] * 99)
    assert "interrupted" in message(server.get) and len(server.asked) == updates.RESUME_TRIES + 1
    refused = [urllib.error.HTTPError(URL, code, "", {}, None) for code in (404, 503)]
    server = Server((40, ""), (0, refused[0]))
    assert "404" in message(server.get) and len(server.asked) == 2                  # a refusal is final
    server = Server((40, ""), (0, refused[1]))
    server.get()                                                                    # busy: worth another try
    assert out.read_bytes() == DATA and len(server.asked) == 3
    out.write_bytes(b"old")
    def full(pct):
        raise OSError(28, "No space left on device")
    server = Server((40, ""))
    with patch("urllib.request.urlopen", server.urlopen):
        assert "No space" in message(lambda: updates.download_update(URL, n, out, full, digest=DIGEST))
    assert len(server.asked) == 1                                                   # local trouble is never retried
    print("dropped connection resumes PASS")

    with patch.object(windows, "launch_outside") as launch, patch.object(QtWidgets.QApplication, "quit") as quit_app:
        out.write_bytes(b"X" * len(DATA))
        fails(lambda: updates.run_update_installer(out, size=len(DATA), digest=DIGEST))
        launch.assert_not_called(); quit_app.assert_not_called()
        out.write_bytes(DATA)
        launch.side_effect = OSError("launch refused")
        fails(lambda: updates.run_update_installer(out, size=len(DATA), digest=DIGEST))
        quit_app.assert_not_called()
        launch.side_effect = None
        updates.run_update_installer(out, size=len(DATA), digest=DIGEST)
        quit_app.assert_called_once()
    print("prelaunch verification and launch failure PASS (launch mocked)")

    payload = {"tag_name": "v9.9.9", "assets": [{"name": "ClipXP-Setup.exe",
               "browser_download_url": URL, "size": len(DATA), "digest": DIGEST}]}
    with patch("urllib.request.urlopen", return_value=Response(json.dumps(payload).encode())):
        assert updates.latest_release()["digest"] == DIGEST
    del payload["assets"][0]["digest"]
    with patch("urllib.request.urlopen", return_value=Response(json.dumps(payload).encode())):
        assert updates.latest_release()["digest"] is None
    print("release digest metadata PASS")
