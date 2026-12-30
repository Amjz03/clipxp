"""Joins a manual recording while it runs, so Stop only has the last minutes left to copy.

One ffmpeg runs the same join as media.join (the concat demuxer, every track copied) over a list of files
that don't exist yet: it reads them from this app (127.0.0.1 only, a secret in the address), which holds
each one back until OBS has long finished it. What it writes is what media.join would have written, byte
for byte. OBS's files stay the recording: whenever anything here isn't as expected, finish() says False,
the half-made copy is deleted and Stop joins those files as it always has. If the app goes, ffmpeg's
connection ends and ffmpeg with it.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler
from pathlib import Path
import os
import secrets
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time

from . import media, runtime

PREFIX = "live-"            # the copy in the making: .thumbs/live-<...>.part, never listed as a capture
MAX_FILES = 5000            # names given to ffmpeg up front (OBS starts a file a minute: over three days)
BEHIND = 2                  # files kept back: the bar may have opened (where Stop cuts) a while before Stop
PACE_S = 20                 # one file's bytes are spread over this long, beside a game
GAP_S = 5                   # OBS stopped in between (as Controller.GAP)
MIN_FREE_GB = 10            # less room than this on a drive: the second copy waits until Stop, as it used to
STALL_S = 60                # Stop: nothing read or finished for this long, so join the usual way
CHUNK = 1 << 20


def mp4_tracks(path: Path) -> list[tuple[bytes, int, float]]:
    """(kind, packets, seconds) of each track, read from the file's index. Raises ValueError when the file isn't
    a finished MP4: cut short, or its index is missing or empty (OBS writes it as the last thing)."""
    tracks = []
    with open(path, "rb") as f:
        size = f.seek(0, 2)

        def boxes(at, end):
            while at + 8 <= end:
                f.seek(at)
                head = f.read(16)
                n, kind, start = int.from_bytes(head[:4], "big"), head[4:8], at + 8
                if n == 1:
                    n, start = int.from_bytes(head[8:16], "big"), at + 16
                elif n == 0:
                    n = end - at
                if n < start - at or at + n > end:
                    raise ValueError(f"{path.name} is cut short")
                yield kind, start, at + n
                at += n

        def find(at, end, *names):
            for name in names:
                at, end = next(((s, e) for k, s, e in boxes(at, end) if k == name), (0, 0))
                if not end:
                    raise ValueError(f"{path.name} has no {name.decode()}")
            return at

        def read(at, n):
            f.seek(at)
            return f.read(n)
        index = [(s, e) for k, s, e in boxes(0, size) if k == b"moov"]
        for k, s, e in boxes(*index[-1]) if index else ():
            if k == b"trak":
                mdhd = read(find(s, e, b"mdia", b"mdhd"), 32)
                scale, length = ((mdhd[20:24], mdhd[24:32]) if mdhd[0] else (mdhd[12:16], mdhd[16:20]))
                packets = read(find(s, e, b"mdia", b"minf", b"stbl", b"stsz"), 12)[8:12]
                tracks.append((read(find(s, e, b"mdia", b"hdlr"), 12)[8:12], int.from_bytes(packets, "big"),
                               int.from_bytes(length, "big") / (int.from_bytes(scale, "big") or 1)))
    if not tracks or not all(t[1] for t in tracks):
        raise ValueError(f"{path.name} isn't finished")
    return tracks


def _numbers(data: bytes, size: int = 4) -> list[int]:
    return [int.from_bytes(data[i:i + size], "big") for i in range(0, len(data), size)]


def _box(kind: bytes, data: bytes) -> bytes:
    return (len(data) + 8).to_bytes(4, "big") + kind + data


def shortened(path: Path, last: list[tuple[int, int]]) -> tuple[int, bytes, list[int]]:
    """The MP4 without the packets after `last` (each track's last one: where in the file it is, when it ends):
    how much of the file to keep, the index to put after it, and the packets per track. The sound and picture
    themselves are untouched. (ffmpeg's list could cut it, but that list is fixed when the recording starts.)"""
    whole = path.stat().st_size
    with open(path, "rb") as f:
        at, moov, start = 0, b"", 0
        while at < whole:
            f.seek(at)
            head = f.read(16)
            n = int.from_bytes(head[:4], "big")
            n = int.from_bytes(head[8:16], "big") if n == 1 else n or whole - at
            if n < 8 or moov and head[4:8] in (b"mdat", b"moof"):
                raise ValueError(f"{path.name} isn't laid out as expected")
            if head[4:8] == b"moov":
                f.seek(at + 8)
                start, moov = at, f.read(n - 8)
            at += n
    counts: list[int] = []

    def rebuilt(data: bytes) -> bytes:
        out, at = [], 0
        while at + 8 <= len(data):
            n, kind = int.from_bytes(data[at:at + 4], "big"), data[at + 4:at + 8]
            if n < 8 or at + n > len(data):
                raise ValueError(f"{path.name} has an index that can't be read")
            inside = data[at + 8:at + n]
            if kind in (b"trak", b"mdia", b"minf"):
                inside = rebuilt(inside)
            elif kind == b"mdhd":                    # its length (version 1: 64-bit times)
                ends, place, size = last[len(counts)][1], *((24, 8) if inside[0] == 1 else (16, 4))
                inside = inside[:place] + max(0, ends).to_bytes(size, "big") + inside[place + size:]
            elif kind == b"stbl":
                inside = tables(inside, *last[len(counts)])
            out.append(_box(kind, inside))
            at += n
        return b"".join(out)

    def tables(data: bytes, end: int, ends: int) -> bytes:
        at, found = 0, {}
        while at + 8 <= len(data):
            n = int.from_bytes(data[at:at + 4], "big")
            if n < 8:
                raise ValueError(f"{path.name} has an index that can't be read")
            found[data[at + 4:at + 8]] = data[at + 8:at + n]
            at += n
        same, count = _numbers(found[b"stsz"][4:12])
        sizes = [same] * count if same else _numbers(found[b"stsz"][12:])
        where = b"co64" if b"co64" in found else b"stco"
        width = 8 if where == b"co64" else 4
        chunks = _numbers(found[where][8:], width)
        runs = _numbers(found[b"stsc"][8:])
        runs = list(zip(runs[::3], runs[1::3], runs[2::3]))
        # the packet at `end`: the n-th of the track, the m-th in chunk c
        n = run = 0
        for c, place in enumerate(chunks, 1):
            while run + 1 < len(runs) and runs[run + 1][0] <= c:
                run += 1
            for m in range(1, runs[run][1] + 1):
                if place == end:
                    break
                place += sizes[n]
                n += 1
            else:
                continue
            break
        else:
            raise ValueError(f"{path.name}: its last packet isn't in the index")
        n += 1
        counts.append(n)
        first, _, kind = runs[run]
        runs = runs[:run] + ([(first, runs[run][1], kind)] if first < c else []) + [(c, m, kind)]
        table = lambda head, values, size=4: head[:4] + b"".join(v.to_bytes(size, "big") for v in values)
        new = {b"stsz": found[b"stsz"][:8] + n.to_bytes(4, "big") + (b"" if same else found[b"stsz"][12:12 + 4 * n]),
               where: table(found[where], [c]) + found[where][8:8 + width * c],
               b"stsc": table(found[b"stsc"], [len(runs)] + [v for r in runs for v in r])}
        for name in (b"stts", b"ctts"):              # (how many packets, their time)
            if name in found:
                left, pairs = n, []
                values = _numbers(found[name][8:])
                for many, value in zip(values[::2], values[1::2]):
                    if left > 0:
                        pairs += [min(many, left), value]
                        left -= many
                if name == b"stts" and ends > sum(m * v for m, v in zip(pairs[::2], pairs[1::2])):
                    pairs += [1, pairs[-1]]          # a track that starts later ends later too: room for that
                new[name] = table(found[name], [len(pairs) // 2] + pairs)
        if b"stss" in found:                         # the keyframes
            keys = [k for k in _numbers(found[b"stss"][8:]) if k <= n]
            new[b"stss"] = table(found[b"stss"], [len(keys)] + keys)
        return b"".join(_box(k, new.get(k, v)) for k, v in found.items())
    index = _box(b"moov", rebuilt(moov))
    if len(counts) != len(last):
        raise ValueError(f"{path.name} has {len(counts)} tracks, not {len(last)}")
    return start, index, counts


def _stamp(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_size, st.st_mtime_ns


class LiveJoin:
    """segments() gives the recording's files so far, [(path, started, ended)], the last one still being written."""

    def __init__(self, folder: Path, segments):
        self.part = folder / f"{PREFIX}{secrets.token_hex(6)}.part"
        self._segments = segments
        self._cond = threading.Condition(threading.RLock())
        self._fed: list[tuple[Path, tuple, list]] = []       # handed to ffmpeg: path, (size, time), its tracks
        self._files: list[Path] | None = None                # set by finish(): every file of the recording...
        self._outpoint: float | None = None                  # ...and where in the last one it ends
        self._short: tuple[int, bytes] | None = None         # the last file as ffmpeg gets it, when Stop cuts it
        self._said: int | None = None                        # ffmpeg asked for more than there is, the end: how
        #                                                      much it had said in its error output by then
        self._why = ""                                       # why it was given up; the log says so once
        self._moved = time.monotonic()                       # when ffmpeg last got something
        self._told = False
        self._secret = secrets.token_urlsafe(24)
        self._server = self._proc = self._errors = None
        threading.Thread(target=self._run, daemon=True).start()

    # ---- while it records
    def _run(self):
        """Nothing runs until the first file is ready, so a short recording never starts ffmpeg here."""
        try:
            if not self._wait_for(0):
                return
            with self._cond:
                if self._why:
                    return
                self._server = server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), self._handler())
                server.daemon_threads = True
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self._errors = tempfile.TemporaryFile()
                self._moved = time.monotonic()
                url = f"http://127.0.0.1:{server.server_address[1]}/{self._secret}/list"
                # (a proxy set for the PC isn't for this address)
                self._proc = proc = subprocess.Popen(
                    [media.find_tool("ffmpeg") or "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
                     "-f", "concat", "-safe", "0", "-i", url, "-map", "0", "-c", "copy",
                     "-avoid_negative_ts", "make_zero", "-f", "mp4", str(self.part)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self._errors, creationflags=media.QUIET,
                    env=self._env())
            proc.wait()
            if self._files is None:              # before Stop: a full drive, or something ended it
                self._give_up("ffmpeg ended early")
        except Exception as e:
            self._give_up(f"couldn't start: {e}")

    @staticmethod
    def _env() -> dict:
        return {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "all_proxy")}

    def _wait_for(self, n: int) -> bool:
        """Waits until file n may be read. False: there is no file n (the end), or this was given up."""
        with self._cond:
            while not self._why:
                if n > len(self._fed):
                    self._why = "files asked for out of order"
                elif n < len(self._fed):
                    return True
                elif self._files is not None:                # Stop: the rest at once
                    if n >= len(self._files):
                        self._said = os.fstat(self._errors.fileno()).st_size
                        return False
                    return self._take(self._files[n])
                else:
                    segs = self._segments()
                    paths = [s[0] for s in segs]
                    if paths[:n] != [f[0] for f in self._fed]:
                        self._why = "a file of the recording is gone"
                    elif any(b[1] - a[2] > GAP_S for a, b in zip(segs, segs[1:])):
                        self._why = "the recording was interrupted"
                    elif len(segs) > n + BEHIND:
                        return self._take(paths[n])
                    else:
                        self._cond.wait(10)
        self._give_up(self._why)
        return False

    def _take(self, path: Path) -> bool:
        try:
            if path.suffix.lower() != ".mp4":
                raise ValueError("not an MP4")
            stamp, tracks = _stamp(path), mp4_tracks(path)
            # (at Stop the room that's left is judged as media.join's always was: by writing)
            for folder in () if self._files is not None else (path.parent, self.part.parent):
                if shutil.disk_usage(folder).free - stamp[0] < MIN_FREE_GB * 1024 ** 3:
                    raise ValueError(f"little room left in {folder}")
        except (OSError, ValueError) as e:
            self._give_up(str(e))
            return False
        self._fed.append((path, stamp, tracks))
        return True

    def _handler(self):
        live = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                secret, _, name = self.path.strip("/").partition("/")
                self.close_connection = True
                try:
                    if not secrets.compare_digest(secret.encode(), live._secret.encode()):
                        self.send_error(404)
                    elif name == "list":
                        self._text("".join(f"file {i}.mp4\n" for i in range(MAX_FILES)))
                    elif name.startswith("last"):
                        self._file(int(name[4:-4]))
                    elif name == "cut":
                        self._text(f"file last{len(live._fed) - 1}.mp4\noutpoint {live._outpoint:.3f}\n")
                    else:
                        n = int(name[:-4])
                        if not live._wait_for(n):
                            return               # hung up without a word: to ffmpeg that's the end of the list
                        self._file(n, live._cut(n))
                except (OSError, ValueError):
                    pass                         # ffmpeg hung up: it does, to read on from somewhere else

            def _text(self, text: str):
                data = ("ffconcat version 1.0\n" + text).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _file(self, n: int, short: tuple[int, bytes] | None = None):
                """File n, or as much of it as `short` says and the index that goes with that."""
                path, (size, _), _ = live._fed[n]
                body, index = short or (size, b"")
                size = body + len(index)
                start = int((self.headers.get("Range") or "bytes=0-").partition("=")[2].partition("-")[0] or 0)
                self.send_response(206 if start < size else 416)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}" if start < size else f"bytes */{size}")
                self.send_header("Content-Length", str(max(0, size - start)))
                self.end_headers()
                with open(path, "rb") as f:
                    f.seek(start)
                    while start < body and (data := f.read(min(CHUNK, body - start))):
                        self.wfile.write(data)
                        start += len(data)
                        live._pace(len(data) / size)
                if start >= body:
                    self.wfile.write(index[start - body:])
        return Handler

    def _cut(self, n: int) -> tuple[int, bytes] | None:
        """Where Stop cuts file n: the last one, when it goes on after the moment Stop was asked for."""
        if self._files is None or not self._outpoint or n != len(self._files) - 1:
            return None
        if not self._short:
            path, stamp, tracks = self._fed[n]
            try:
                start, index, counts = shortened(path, self._last_packets(len(tracks)))
            except (OSError, ValueError, LookupError) as e:
                self._give_up(f"couldn't cut the last file: {e}")
                raise ValueError(str(e))
            if counts == [count for _, count, _ in tracks]:      # it ended just before the cut: whole
                start, index = stamp[0], b""
            self._fed[n] = path, stamp, [(kind, count, min(length, self._outpoint))
                                         for (kind, _, length), count in zip(tracks, counts)]
            self._short = start, index
        return self._short

    def _last_packets(self, tracks: int) -> list[tuple[int, int]]:
        """Each track's last packet before the cut in the last file: what ffmpeg reads of it from media.join's own
        list, cut and all."""
        host, port = self._server.server_address

        def probe(what: str, name: str, *how) -> list[list[str]]:
            r = subprocess.run([media.find_tool("ffprobe") or "ffprobe", "-v", "error", *how, "-show_entries", what,
                                "-of", "csv=p=0", f"http://{host}:{port}/{self._secret}/{name}"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, creationflags=media.QUIET, env=self._env())
            if r.returncode:
                raise ValueError(r.stderr.strip()[-200:].replace(self._secret, ""))
            return [line.split(",") for line in r.stdout.splitlines() if line.strip()]
        name = f"last{len(self._fed) - 1}.mp4"
        rates = [int(row[0].partition("/")[2]) for row in probe("stream=time_base", name)]
        start = float(probe("format=start_time", name)[0][0])         # the list counts from here
        last = {}
        for track, ends, lasts, pos in (row[:4] for row in probe("packet=stream_index,dts,duration,pos", "cut", "-f", "concat", "-safe", "0")):
            last[int(track)] = int(pos), int(ends) + int(lasts)
        if sorted(last) != list(range(tracks)) or len(rates) != tracks:
            raise ValueError("a track has nothing before the cut")
        return [(last[i][0], last[i][1] + round(start * rates[i])) for i in range(tracks)]

    def _pace(self, share: float):
        with self._cond:
            self._moved = time.monotonic()
            if self._files is None and not self._why:
                self._cond.wait(share * PACE_S)

    # ---- Stop
    def finish(self, files: list[Path], outpoint: float | None, out: Path) -> bool:
        """Copies what's left and puts the finished recording at out. False: nothing was made, join the files."""
        began = time.monotonic()
        with self._cond:
            proc = self._proc
            if not proc:
                self._why = self._why or "it was short"
            elif not self._why:
                n = len(self._fed)
                if files[:n] != [f[0] for f in self._fed] or outpoint and n >= len(files):
                    self._why = "Stop cuts before what was already copied"
            if not self._why:
                self._files, self._outpoint, self._moved = list(files), outpoint, time.monotonic()
            self._cond.notify_all()
        while not self._why and proc.poll() is None:
            if time.monotonic() - self._moved > STALL_S:
                self._give_up("ffmpeg stood still")
            time.sleep(0.02)
        try:
            if not self._why:
                self._check(proc.returncode, files)
                os.replace(self.part, out)
                self._close()
                runtime.log.info("recording joined while it ran: %d files, %.1f s after Stop", len(files), time.monotonic() - began)
                return True
        except (OSError, ValueError) as e:
            self._why = str(e)
        self._give_up(self._why)
        return False

    def _check(self, code: int, files: list[Path]):
        """Raises ValueError unless the copy is whole: ffmpeg read every file to the end without a complaint, none
        changed since, and the copy's own index holds their packets and their length."""
        self._errors.seek(0)
        said = self._errors.read()
        # nothing may be said before the end; then only that there's no file after the last
        late = [e for e in said[self._said or 0:].decode("utf-8", "replace").splitlines() if e.strip()]
        if (code or self._said != 0 or [f[0] for f in self._fed] != files
                or not all(e.startswith("[http @") or f"/{len(files)}.mp4" in e for e in late)):
            raise ValueError(f"ffmpeg ended with {code}: " + " | ".join(
                said.decode("utf-8", "replace").replace(self._secret, "").split("\n"))[-300:])
        if any(_stamp(path) != stamp for path, stamp, _ in self._fed):
            raise ValueError("a file changed after it was copied")
        made, parts = mp4_tracks(self.part), [tracks for _, _, tracks in self._fed]
        if any([t[0] for t in p] != [t[0] for t in made] for p in parts):
            raise ValueError("the tracks don't match")
        length = sum(max(t[2] for t in p) for p in parts)
        for i, (_, packets, seconds) in enumerate(made):
            there = sum(p[i][1] for p in parts)
            # (a file's sound can start with a packet or two that only prepare the decoder, and aren't copied)
            if not there - 3 * len(parts) <= packets <= there or abs(seconds - length) > 1.5 + 0.05 * len(parts):
                raise ValueError(f"track {i} has {packets} packets of {there}, {seconds:.1f} s of {length:.1f}")

    def _give_up(self, why: str):
        with self._cond:
            self._why = self._why or why
            told, self._told = self._told, True
            self._cond.notify_all()
        if not told:
            runtime.log.info("the recording is joined at Stop instead: %s", self._why)
        self._close()

    def drop(self):
        """The app closes: ffmpeg ends and its unfinished copy goes. The recording's files stay."""
        self._give_up("closing")

    def _close(self):
        with self._cond:
            proc, server, errors = self._proc, self._server, self._errors
            self._proc = self._server = self._errors = None
        if proc and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                pass
        if errors:
            errors.close()
        if server:
            threading.Thread(target=lambda: (server.shutdown(), server.server_close()), daemon=True).start()
        try:
            self.part.unlink(missing_ok=True)
        except OSError:
            pass                                 # still held for a moment: the next start clears it (clear_old)


def clear_old(folder: Path):
    """Copies a crash or a power cut left half made."""
    for old in folder.glob(f"{PREFIX}*.part"):
        try:
            old.unlink()
        except OSError:
            pass
