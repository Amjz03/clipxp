"""GitHub release lookup and verified installer download/handoff."""
from __future__ import annotations

from PySide6 import QtCore, QtGui, QtWidgets
from pathlib import Path
import hashlib
import json
import os
import re
import tempfile
import time

from . import runtime, version, windows


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def latest_release(timeout: float = 10) -> dict:
    """The newest release on GitHub: its version, page, and the Setup.exe to download."""
    import urllib.request
    req = urllib.request.Request(f"https://api.github.com/repos/{version.REPO}/releases/latest",
                                 headers={"User-Agent": f"ClipXP/{version.APP_VERSION}",
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)
    asset = next((a for a in data.get("assets", []) if a.get("name") == "ClipXP-Setup.exe"), None)
    return {"version": str(data.get("tag_name", "")).lstrip("v"), "page": data.get("html_url", ""),
            "url": asset["browser_download_url"] if asset else None, "size": asset["size"] if asset else 0,
            "digest": asset.get("digest") if asset else None}


def update_sha256(size: int, digest: str) -> str:
    """Require the SHA-256 supplied by GitHub over HTTPS; older assets may lack it."""
    if type(size) is not int or size <= 0:
        raise ValueError("missing or invalid installer size")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
        raise ValueError("missing or invalid installer SHA-256")
    return digest.split(":", 1)[1].lower()


def verify_update(exe: Path, size: int, digest: str):
    expected = update_sha256(size, digest)
    with exe.open("rb") as f:
        length = os.fstat(f.fileno()).st_size
        actual = hashlib.file_digest(f, "sha256").hexdigest()
    if length != size or actual != expected:
        raise RuntimeError("installer integrity check failed")


RESUME_SECONDS = 30     # after a drop: how long to keep trying without getting any further
RESUME_TRIES = 20       # and never more tries than this for one download


def _worth_retrying(e: Exception) -> bool:
    """A dropped or busy connection, not a refusal (missing file, bad certificate)."""
    import ssl
    import urllib.error
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (408, 429) or e.code >= 500
    return not isinstance(getattr(e, "reason", e), ssl.SSLCertVerificationError)


def download_update(url: str, size: int, out: Path, on_progress=None, *, digest: str):
    """Download to a unique partial file; promote it only after size and SHA-256 match.
    A connection that drops midway goes on from the last byte; the check is always of the whole file."""
    import http.client
    import urllib.request
    update_sha256(size, digest)
    if not isinstance(url, str) or not re.fullmatch(
            rf"https://github\.com/{re.escape(version.REPO)}/releases/download/[^/?#]+/ClipXP-Setup\.exe", url):
        raise ValueError("unexpected installer URL")
    done, shown = 0, -1
    furthest = reached = 0          # the most bytes any try got to, now and at the last drop
    etag, tries, pause, since = None, 0, 1, 0.0
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=out.parent, prefix=out.name, suffix=".part", delete=False) as f:
            tmp = Path(f.name)
            while True:
                headers = {"User-Agent": f"ClipXP/{version.APP_VERSION}"}
                if done:
                    headers["Range"] = f"bytes={done}-"
                    if etag and not etag.startswith("W/"):
                        headers["If-Range"] = etag      # the file changed: the server sends all of it again
                # only network errors may be retried: a full drive or a failing callback ends the download
                error = None
                try:
                    # always the release URL: the storage address it redirects to expires
                    r = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15 if tries else 30)
                except (OSError, http.client.HTTPException) as e:
                    if not _worth_retrying(e):
                        raise
                    error = e
                else:
                    with r:
                        if not r.geturl().startswith("https://"):
                            raise ValueError("installer download requires HTTPS")
                        if done and r.status == 206 and (r.headers.get("ETag") != etag or
                                r.headers.get("Content-Range") != f"bytes {done}-{size - 1}/{size}"):
                            error = ConnectionError("the server resumed with something else")
                            done = 0                    # not the rest of this file: ask for all of it
                        elif done and r.status != 206:
                            done = 0                    # no resuming here: this is the whole file again
                        if not done:
                            f.seek(0)
                            f.truncate()
                            etag = r.headers.get("ETag")
                        while error is None:
                            try:
                                chunk = r.read(1 << 16)
                            except (OSError, http.client.HTTPException) as e:
                                error = e
                                break
                            if not chunk:
                                break
                            done += len(chunk)
                            if done > size:
                                raise RuntimeError("installer exceeds expected size")
                            f.write(chunk)
                            pct = min(99, done * 100 // size)
                            if on_progress and pct != shown:
                                shown = pct
                                on_progress(pct)
                        # all the server had, even if too short: the check below judges it
                        if done == size or (error is None and r.length == 0):
                            break
                furthest = max(furthest, done)
                now = time.monotonic()
                if furthest > reached:
                    reached, since, pause = furthest, now, 1
                # nothing ever arrived (no network): say so now, there is nothing to resume
                if not furthest or tries >= RESUME_TRIES or now - since >= RESUME_SECONDS:
                    raise ConnectionError(f"installer download interrupted at {furthest} of {size} bytes") from error
                tries += 1
                runtime.log.info("update download dropped at %d of %d bytes, trying again: %r", done, size, error)
                time.sleep(pause)
                pause = min(8, pause * 2)
        verify_update(tmp, size, digest)
        os.replace(tmp, out)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def run_update_installer(exe: Path, *, size: int, digest: str):
    """Recheck immediately before launch; leave ClipXP running if launch fails."""
    verify_update(exe, size, digest)
    # before Setup starts, so nothing after it can fail: the watch task mustn't start it mid-install
    runtime.ALIVE.unlink(missing_ok=True)     # (it comes back with the next heartbeat if the launch fails)
    # VERYSILENT: no Setup window, an update isn't a first install (Setup still says if something went wrong)
    windows.launch_outside([str(exe), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], flags=0x00000008)
    QtWidgets.QApplication.quit()
