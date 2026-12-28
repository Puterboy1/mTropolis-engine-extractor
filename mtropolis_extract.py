#!/usr/bin/env python3
"""Asset extractor for mTropolis 1.x titles, such as Muppet Treasure Island
(MTI1.MPL + MTI2.MPX...) and FairyTale: A True Story - Activity Center
(FT_1.MPL + FT_2.MPX), SPQR (SPQR.MPL + S_6842.MPX).

    python3 mtropolis_extract.py MTI1.MPL [MTI2.MPX ...] -o out/

Exports audio (WAV; MACE as AIFF-C), still images and mToon animation frames
(PNG), text, palettes and QuickTime movies, plus manifest.json. Also pulls
Standard MIDI Files out of MIDIModf plug-in modifiers and AlphaMatic alpha
sprites (RGBA PNG) out of scene streams ("midi" and "sprite" types).
Needs Python 3.8+ and nothing else.

Format knowledge comes from the ScummVM mTropolis engine
(engines/mtropolis/data.cpp, assets.cpp, runtime.cpp), GPL-3.0-or-later.
Plug-in layouts, the embedded-colour-table rule, text revision 2 and the built-in
default palette follow the mTropolis format notes in Sembiance/dexvert
(bin/vibeExtract/mTropolisArchive). Treat this script as GPL-3.0-or-later too.
"""
import argparse, shutil
import io
import json
import os
import re
import struct
import sys
import zlib

# object type IDs
PROJECT_HEADER, PROJECT_CATALOG, STREAM_HEADER = 0x3EA, 0x3E8, 0x3E9
PRESENTATION, ASSET_CATALOG = 0x3EC, 0x0D
UNKNOWN_19, UNKNOWN_2B = 0x19, 0x2B
IMAGE, MTOON, MOVIE, AUDIO, CTAB, TEXT, AVI = 0x0E, 0x0F, 0x10, 0x11, 0x1E, 0x1F, 0x24
KINDS = {IMAGE: "image", MTOON: "mtoon", MOVIE: "movie", AUDIO: "audio",
         CTAB: "palette", TEXT: "text", AVI: "avi_reference"}
REVISIONS = {IMAGE: (0, 1, 2), MTOON: (0, 1), MOVIE: (0, 1), AUDIO: (0, 2),
             CTAB: (0,), TEXT: (2, 3), AVI: (0,)}

RLE_CODEC = 0x2E524C45
RLE_KEYFRAME = 0x524C4520
MAX_PIXELS = 4096 * 4096


class FormatError(Exception):
    pass


class UnsupportedError(FormatError):
    """A record revision nobody has documented (not a sign of damaged data)."""


class Reader:
    """Bounds-checked cursor. Windows data is little-endian, Mac big-endian."""

    def __init__(self, f, size, mac, pos=0):
        self.f, self.size, self.mac, self.pos = f, size, mac, pos
        self.e = ">" if mac else "<"

    def raw(self, n):
        if n < 0 or self.pos < 0 or self.pos + n > self.size:
            raise FormatError(f"read of {n} bytes at {self.pos} is outside the file")
        self.f.seek(self.pos)
        b = self.f.read(n)
        self.pos += n
        return b

    def partial(self, n):
        """Like raw(), but returns whatever part of the n bytes exists in a cut-short file."""
        if n < 0 or self.pos < 0 or self.pos >= self.size:
            raise FormatError(f"read of {n} bytes at {self.pos} is outside the file")
        return self.raw(min(n, self.size - self.pos))

    def skip(self, n):
        self.raw(n)

    def get(self, fmt):
        return struct.unpack(self.e + fmt, self.raw(struct.calcsize("<" + fmt)))

    def u8(self): return self.get("B")[0]
    def u16(self): return self.get("H")[0]
    def u32(self): return self.get("I")[0]

    def string(self, n):
        return self.raw(n).split(b"\0")[0].decode("mac_roman" if self.mac else "cp1252", "replace")

    def rect(self):
        a, b, c, d = self.get("hhhh")
        top, left, bottom, right = (a, b, c, d) if self.mac else (b, a, d, c)
        return {"left": left, "top": top, "right": right, "bottom": bottom}

    def point(self):
        a, b = self.get("hh")
        return {"x": b, "y": a} if self.mac else {"x": a, "y": b}


def dims(rect):
    w, h = rect["right"] - rect["left"], rect["bottom"] - rect["top"]
    if w <= 0 or h <= 0 or w * h > MAX_PIXELS:
        raise FormatError(f"implausible dimensions {w}x{h}")
    return w, h


# ---------------------------------------------------------------- project -----

class Project:
    def __init__(self, main_path, extra_paths):
        self.files = {}
        f, size = self._open(main_path)
        marker = f.read(2)
        if marker == b"\x01\x00":
            self.mac = False
        elif marker == b"\x00\x00":
            self.mac = True
        elif marker == b"\x08\x00":      # cross-platform: catalog and assets are Windows-format
            self.mac = False
        else:
            raise FormatError("not an mTropolis main segment (unknown start marker)")
        r = Reader(f, size, self.mac, 2)
        magic, hdr1, hdr2 = r.get("III")
        if magic != 0xAA55A5A5 or hdr2 != 14:
            raise FormatError("bad segment header")
        if hdr1 not in (0, 0x2000000):
            raise FormatError(f"unknown project header value {hdr1:#x}")
        self.v2 = hdr1 == 0x2000000
        self._expect(r, PROJECT_HEADER)
        r.skip(14)
        self._read_project_catalog(r)
        self.files[0] = (f, size, main_path)
        self._attach(extra_paths, main_path)
        self._read_boot_stream()


    @classmethod
    def from_streams(cls, paths):
        """Build a project from loose stream files named like 001.bootStream, 007.sceneStream.

        The number in each name is the stream's 0-based position in the project (a catalog entry's
        stream number is that plus one), and streams sit end to
        end in the segment, so the layout follows once the start of the first one is found by
        checking asset catalog entries against the data (the segment header is not needed)."""
        found = {}
        for path in paths:
            m = re.search(r"(?:^|[^0-9])(\d{1,4})\.(boot|scene|asset)stream$", os.path.basename(path), re.I)
            if not m:
                raise FormatError(f"{os.path.basename(path)}: stream files must be named like 001.bootStream")
            with open(path, "rb") as f:
                found[int(m.group(1))] = (m.group(2).lower() + "Stream", f.read(), path)
        first = min(found)
        chain = [first]
        while chain[-1] + 1 in found:
            chain.append(chain[-1] + 1)
        skipped = sorted(set(found) - set(chain))
        boots = [n for n in chain if found[n][0] == "bootStream"]
        if not boots:
            raise FormatError("no bootStream among the stream files (it holds the asset catalog)")
        head = found[boots[0]][1][:4]
        self = cls.__new__(cls)
        self.mac = head == struct.pack(">I", STREAM_HEADER)
        if not self.mac and head != struct.pack("<I", STREAM_HEADER):
            raise FormatError("the bootStream does not start with a stream header")
        self.v2 = False
        self.loose = True
        self.skipped_streams = skipped
        self.segments = ["Startup Segment"]
        # pass 1: lay the streams out from 0 just to read the asset catalog
        def layout(base):
            self.streams, blob, pos = [], io.BytesIO(), base
            for n in range(0, max(found) + 1):
                if n in chain:
                    kind, data, _ = found[n]
                    self.streams.append({"type": kind, "segment": 0, "pos": pos, "size": len(data)})
                    blob.seek(pos); blob.write(data); pos += len(data)
                else:
                    self.streams.append({"type": "absent", "segment": 0, "pos": 0, "size": 0, "absent": True})
            return blob
        blob = layout(0)
        self.files = {0: (blob, blob.getbuffer().nbytes, "streams")}
        self._read_boot_stream()
        # pass 2: find where the first stream starts, using asset records as landmarks
        cum, start_of = 0, {}
        for n in chain:
            start_of[n] = cum
            cum += len(found[n][1])
        landmarks = []
        for a in self.assets:
            if a["stream"] - 1 in start_of and a["stream"] - 1 != boots[0]:
                landmarks.append(a)
        landmarks.sort(key=lambda a: a["pos"])
        step = max(1, len(landmarks) // 8)
        sample = landmarks[::step][:8]
        if not sample:
            raise FormatError("no asset in these streams to place them with")
        def fits(base, a, strict):
            n = a["stream"] - 1
            off = a["pos"] - base - start_of[n]
            data = found[n][1]
            if not 0 <= off < len(data) - 18:
                return False
            if struct.unpack(">I" if self.mac else "<I", data[off:off + 4])[0] not in KINDS:
                return False
            if not strict:
                return True
            try:
                read_record(Reader(io.BytesIO(data), len(data), self.mac, off), a["id"])
            except UnsupportedError:
                return True
            except (FormatError, struct.error):
                return False
            return True
        base = None
        for cand in range(0, 4 * 1024 * 1024):
            if fits(cand, sample[0], False) and all(fits(cand, a, True) for a in sample):
                base = cand
                break
        if base is None:
            raise FormatError("couldn't work out where these streams belong in the segment; "
                              "include the first stream (001.bootStream) and its neighbours")
        blob = layout(base)
        self.files = {0: (blob, blob.getbuffer().nbytes, "streams")}
        self.base = base
        return self

    @staticmethod
    def _open(path):
        f = open(path, "rb")
        return f, os.fstat(f.fileno()).st_size

    @staticmethod
    def _expect(r, wanted):
        kind, rev = r.u32(), r.u16()
        if kind != wanted:
            raise FormatError(f"expected object {wanted:#x}, found {kind:#x}")
        return rev

    def _read_project_catalog(self, r):
        rev = self._expect(r, PROJECT_CATALOG)
        if rev not in (2, 3):
            raise FormatError(f"unsupported project catalog revision {rev}")
        _, _, nstreams, _, _, nsegments = r.get("IIHHHH")
        self.streams = []
        for _ in range(nstreams):
            name = r.string(24)
            segment = r.u16() - 1
            if rev >= 3:
                mac_pos, mac_size, win_pos, win_size = r.get("IIII")
                pos, size = (mac_pos, mac_size) if self.mac else (win_pos, win_size)
            else:
                pos, size = r.get("II")
            self.streams.append({"type": name, "segment": segment, "pos": pos, "size": size})
        if r.u32() != 1:
            raise FormatError("unrecognized segment list")
        self.segments = []
        for _ in range(nsegments):
            r.u32()
            label = r.string(r.u16())
            r.skip(r.u16())
            self.segments.append(label)

    def _attach(self, extra_paths, main_path):
        """Find the other segment files.

        Accepted: NAMEn.MPX (n = segment number), N=path to say which segment a
        file is, or any other path when only one segment is still unaccounted
        for (SPQR's S_6842.MPX). Files next to the main segment are also found.
        """
        numbered = re.compile(r"(\d+)\.(mpx|mxx)$", re.I)
        loose = []
        for arg in extra_paths:
            m = re.match(r"^(\d+)=(.+)$", arg)
            path = m.group(2) if m else arg
            n = int(m.group(1)) if m else None
            if n is None:
                m2 = numbered.search(os.path.basename(path))
                if m2 and 2 <= int(m2.group(1)) <= len(self.segments):
                    n = int(m2.group(1))
            if n is None:
                loose.append(path)
                continue
            if not 2 <= n <= len(self.segments):
                raise FormatError(f"segment {n} doesn't exist (project has {len(self.segments)})")
            f, size = self._open(path)
            self.files[n - 1] = (f, size, path)
        folder = os.path.dirname(os.path.abspath(main_path))
        stem = re.sub(r"1$", "", os.path.splitext(os.path.basename(main_path))[0])
        present = {n.lower(): n for n in os.listdir(folder)}
        for i in range(1, len(self.segments)):
            for ext in (".mpx", ".mxx", ""):
                name = f"{stem}{i + 1}{ext}".lower()
                if i not in self.files and name in present:
                    path = os.path.join(folder, present[name])
                    if os.path.isfile(path):
                        f, size = self._open(path)
                        self.files[i] = (f, size, path)
        missing = [i for i in range(1, len(self.segments)) if i not in self.files]
        if not loose and len(missing) == 1:     # a lone .mpx in the folder
            used = {os.path.abspath(v[2]) for v in self.files.values()}
            cands = [os.path.join(folder, n) for n in sorted(os.listdir(folder))
                     if n.lower().endswith((".mpx", ".mxx"))
                     and os.path.abspath(os.path.join(folder, n)) not in used]
            if len(cands) == 1:
                loose = cands
        if loose:
            if len(loose) != len(missing):
                raise FormatError(f"can't tell which segment {', '.join(loose)} is; "
                                  f"{len(missing)} segment(s) still missing. Use N=path, e.g. 2={loose[0]}")
            for i, path in zip(missing, loose):
                f, size = self._open(path)
                self.files[i] = (f, size, path)

    def _read_boot_stream(self):
        boot = next((s for s in self.streams if s["type"].lower() == "bootstream"), None)
        if boot is None or boot["segment"] not in self.files:
            raise FormatError("boot stream not found")
        f, size, _ = self.files[boot["segment"]]
        r = Reader(f, size, self.mac, boot["pos"])
        while r.pos < boot["pos"] + boot["size"]:
            start = r.pos
            kind, rev = r.u32(), r.u16()
            if kind == STREAM_HEADER:
                r.skip(32)
            elif kind == PRESENTATION:
                r.skip(18)
            elif kind in (UNKNOWN_19, UNKNOWN_2B):  # ignored by the engine too
                r.skip(4)                           # persist flags
                length = r.u32()                    # includes the 14 bytes read
                if not 14 <= length <= 100000:
                    raise FormatError(f"bad length for boot object {kind:#x}")
                r.skip(length - 14)
            elif kind == ASSET_CATALOG:
                self._read_asset_catalog(r, rev)
                return
            else:
                raise FormatError(f"unexpected object {kind:#x} at {start} before asset catalog")
        raise FormatError("no asset catalog in boot stream")

    def _read_asset_catalog(self, r, rev):
        if rev not in (2, 3, 4):
            raise FormatError(f"unsupported asset catalog revision {rev}")
        r.skip(12)
        count = r.u32()
        self.assets = []
        for index in range(count):
            flags, name_len, _, stream, pos = r.get("IHHII")
            if rev >= 3:
                r.skip(8)
            name = r.string(name_len)
            if not flags & 1:  # bit 0 = deleted
                # Some titles (FairyTale) set flag bits above the stream number.
                asset = {"id": index + 1, "name": name, "stream": stream & 0xFFFF, "pos": pos}
                if stream >> 16:
                    asset["stream_flags"] = stream >> 16
                self.assets.append(asset)


# ----------------------------------------------------------- asset records ----

def read_record(r, asset_id):
    """Parse the asset record at r.pos and check that it belongs to asset_id."""
    rec_start = r.pos
    kind, rev = r.u32(), r.u16()
    if kind not in KINDS:
        raise FormatError(f"no asset record here (found type {kind:#x})")
    if rev not in REVISIONS[kind]:
        raise UnsupportedError(f"{KINDS[kind]} revision {rev} is not supported")
    a = {"kind": kind, "rev": rev}
    mac = r.mac
    # Revision 0 (the 1.0 SDK sample project) stores each asset's data inline, right after its
    # record: the u32 at +10 is record size + data size, so the data starts at start + total - size.
    inline = rev == 0 and kind in (IMAGE, MTOON, AUDIO)
    if inline:
        if mac:
            raise UnsupportedError(f"Macintosh {KINDS[kind]} revision 0 is not supported")
        start = r.pos - 6
        total = Reader(r.f, r.size, r.mac, start + 10).u32()

    def check_id():
        found = r.u32()
        if found != asset_id:
            raise FormatError(f"record belongs to asset {found}, wrong segment file?")

    if kind == AVI:
        r.skip(12); check_id(); r.skip(4)
        n = r.u16(); r.skip(60)
        a["external_file"] = r.string(n)
    elif kind == MTOON:
        r.skip(12); check_id()
        if inline:
            r.skip(38); a["data_size"] = r.u32(); r.skip(12)
            a["data_pos"] = start + total - a["data_size"]
        else:
            r.skip(88 if mac else 54)
            a["data_pos"], a["data_size"] = r.get("II")
        if r.get("II") != (0, 0x546F6F6E):
            raise FormatError("bad mToon header")
        r.skip(6)
        a["flags"] = r.u32()
        a["rect"] = r.rect()
        nframes = r.u16(); r.skip(14)
        a["bpp"] = r.u16()
        a["codec"] = r.u32(); r.skip(8)
        codec_size = r.u32()
        a["registration"] = r.point()
        a["frames"] = []
        for _ in range(nframes):
            r.skip(4)
            frame = {"rect": r.rect(), "offset": r.u32()}
            r.skip(2)
            frame["size"] = r.u32(); r.skip(1)
            frame["keyframe"] = bool(r.u8()); r.skip(2)
            r.rect(); r.skip(8 + 2 + 4)
            frame["stride"] = r.u16()
            r.skip(4 if mac else 2)
            r.u32()
            a["frames"].append(frame)
        a["codec_data"] = r.raw(codec_size)
        a["ranges"] = []
        if a["flags"] & 0x20000000:
            tag, _, count = r.get("III")
            if tag != 1 and inline:
                count = 0            # revision 0 sets the flag without storing a range table
            elif tag != 1:
                raise FormatError("bad mToon frame range table")
            for _ in range(count):
                start, end, n = r.get("IIB"); r.skip(1)
                a["ranges"].append({"name": r.string(n), "start": start, "end": end})
    else:
        r.skip(4)                    # persist flags
        r.skip(4)                    # size / unknown
        r.skip(4); check_id()

    if kind == CTAB:
        r.skip(4)
        if mac:
            r.skip(28)
            raw = r.raw(2048)
            a["colors"] = [(raw[i + 2], raw[i + 4], raw[i + 6]) for i in range(0, 2048, 8)]
        else:
            r.skip(14)
            raw = r.raw(1024)
            a["colors"] = [tuple(raw[i:i + 3]) for i in range(0, 1024, 4)]
    elif kind == AUDIO:
        r.skip(20)
        if mac:
            r.skip(4); a["rate"] = r.u16(); r.skip(5)
            a["bits"], a["encoding"], a["channels"] = r.get("BBB")
            r.skip(4 + 20 + 2)
        else:
            a["rate"], a["bits"] = r.u16(), r.u8(); r.skip(3)
            a["encoding"], a["channels"] = r.u8(), r.u8()
            r.skip(4 + 18 + 2 + 2)
        cue_bytes, ncues = r.u32(), r.u16(); r.skip(4)
        a["data_pos"], a["data_size"] = r.get("II")
        if inline:
            a["data_pos"] = start + total - a["data_size"]
        if ncues * 14 > cue_bytes:
            raise FormatError("bad cue point table")
        a["cue_points"] = []
        for _ in range(ncues):
            r.skip(6)
            position, cue_id = r.get("II")
            a["cue_points"].append({"id": cue_id, "position": position})
    elif kind == IMAGE:
        r.skip(4); r.skip(44 if mac else 10)
        a["rect"] = r.rect()
        r.skip(8)
        a["bpp"] = r.u16()
        if inline:
            r.skip(6); a["data_size"] = r.u32(); r.skip(4)
        else:
            r.skip(14)
        r.rect()
        if inline:
            a["data_pos"] = start + total - a["data_size"]
        else:
            a["data_pos"], a["data_size"] = r.get("II")
    elif kind == TEXT:
        r.skip(4); r.skip(44 if mac else 10)
        a["rect"] = r.rect()
        r.skip(10)
        hi, lo = r.get("BB")
        a["pitch"] = hi << 8 | lo
        r.skip(4)
        bitmap_size = r.u32(); r.skip(20)
        text_size = r.u32(); r.skip(8)
        # revision 2 (Windows) ends its fixed header at the alignment word; revision 3 adds a
        # representation word (bit 0 = inline one-bit bitmap)
        a["alignment"] = r.u16()
        flags = r.u16() if rev >= 3 else 0
        a["is_bitmap"] = bool(flags & 1)
        if a["is_bitmap"]:
            a["bitmap"] = r.raw(bitmap_size)
        else:
            a["text"] = r.raw(text_size).decode("mac_roman" if mac else "cp1252", "replace")
    elif kind == MOVIE:
        r.skip(4)
        name_len = r.u16()
        r.skip(66 if mac else 32)
        a["data_size"] = r.u32(); r.skip(12)
        a["moov_pos"] = r.u32()
        r.skip((4 if a["rev"] >= 1 else 0) if mac else 12)
        a["external_file"] = r.string(name_len)
        a["data_pos"] = r.pos
        if rev == 0 and not mac and a["data_size"]:
            # SDK-sample revision 0: the QuickTime file follows the record and ends where the
            # record's own total size (u32 at +10) says; use that start when it begins on an atom
            rec = Reader(r.f, r.size, r.mac, rec_start + 10).u32()
            alt = rec_start + rec - a["data_size"]
            if 0 < alt - rec_start < 4096 and \
                    Reader(r.f, r.size, r.mac, alt + 4).raw(4) in (b"mdat", b"moov", b"free", b"wide", b"skip"):
                a["data_pos"] = alt
    return a


# ------------------------------------------------------------------ images ----

KEY = None   # (r, g, b) treated as transparent in PNG output, set by --key


def apply_key(channels, pixels):
    out = bytearray()
    step = channels
    for i in range(0, len(pixels), step):
        r, g, b = pixels[i], pixels[i + 1], pixels[i + 2]
        a = 0 if (r, g, b) == KEY or (step == 4 and pixels[i + 3] == 0) else 255
        out += bytes((r, g, b, a))
    return bytes(out)


def write_png(path, w, h, channels, pixels):
    if KEY is not None:
        pixels, channels = apply_key(channels, pixels), 4
    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))
    stride = w * channels
    rows = b"".join(b"\0" + bytes(pixels[y * stride:(y + 1) * stride]) for y in range(h))
    color_type = {3: 2, 4: 6}[channels]
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, color_type, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def write_apng(path, frames, fps=15):
    """Animated PNG from equal-sized RGBA frames [(w, h, rgba bytes)] (needs 2 or more)."""
    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))
    w, h = frames[0][0], frames[0][1]
    out = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)),
           chunk(b"acTL", struct.pack(">II", len(frames), 0))]
    seq = 0
    for n, (_, _, rgba) in enumerate(frames):
        pixels = apply_key(4, rgba) if KEY is not None else rgba
        rows = b"".join(b"\0" + bytes(pixels[y * w * 4:(y + 1) * w * 4]) for y in range(h))
        out.append(chunk(b"fcTL", struct.pack(">IIIIIHHBB", seq, w, h, 0, 0, 1, fps, 1, 0)))
        seq += 1
        data = zlib.compress(rows, 6)
        if n == 0:
            out.append(chunk(b"IDAT", data))
        else:
            out.append(chunk(b"fdAT", struct.pack(">I", seq) + data))
            seq += 1
    out.append(chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(b"".join(out))


def rgb555(v):
    return tuple((c << 3 | c >> 2) for c in (v >> 10 & 31, v >> 5 & 31, v & 31))


def row_to_rgb(row, w, bpp, palette, mac):
    """One stored scanline -> list of (r, g, b)."""
    if bpp in (1, 2, 4, 8):
        per, mask = 8 // bpp, (1 << bpp) - 1
        idx = [row[x // per] >> (8 - bpp * (x % per + 1)) & mask for x in range(w)]
        if bpp == 1:                         # no palette: 0 = white, 1 = black
            return [(0, 0, 0) if i else (255, 255, 255) for i in idx]
        return [palette[i] for i in idx]
    if bpp == 16:
        return [rgb555(v) for v in struct.unpack_from(f"{'>' if mac else '<'}{w}H", row)]
    if bpp == 32:
        if mac:
            return [(row[i + 1], row[i + 2], row[i + 3]) for i in range(0, w * 4, 4)]
        return [(row[i + 2], row[i + 1], row[i]) for i in range(0, w * 4, 4)]
    raise FormatError(f"unsupported bit depth {bpp}")


def decode_bitmap(data, w, h, bpp, stride, palette, mac):
    if stride * 8 < w * bpp or len(data) < stride * h:
        raise FormatError("bitmap data is shorter than its dimensions require")
    out = bytearray()
    for y in range(h):
        src = y if mac else h - 1 - y        # Windows bitmaps are bottom-up
        for px in row_to_rgb(data[src * stride:(src + 1) * stride], w, bpp, palette, mac):
            out.extend(px)
    return out


def decode_rle(codes, canvas, w, h, mask, mac):
    """Apply one mToon RLE frame to canvas (list; None = transparent)."""
    i, x, y, n = 0, 0, 0, len(codes)

    def put(count, values):
        start = (y if mac else h - 1 - y) * w + x
        canvas[start:start + count] = values

    while y < h:
        if i >= n:
            raise FormatError("RLE data ended early")
        code = codes[i]; i += 1
        if code == 0:
            if i >= n:
                raise FormatError("RLE data ended early")
            skip = codes[i]; i += 1
            if skip & mask:                  # skip whole rows
                y += skip - mask
                x = 0
                continue
            if skip > w - x:
                raise FormatError("RLE skip overruns row")
            x += skip
        elif code & mask:                    # literal run
            count = code - mask
            if count > w - x or count > n - i:
                raise FormatError("RLE literal overruns")
            put(count, codes[i:i + count])
            i += count; x += count
        else:                                # repeat run
            if code > w - x or i >= n:
                raise FormatError("RLE run overruns")
            value = codes[i]; i += 1
            put(code, [value] * code)
            x += code
            # encoder flush bug seen in MTI: zero-length run after a maximal run
            if code == mask - 1 and n - i >= 2 and codes[i] == 0 and codes[i + 1] == value:
                i += 2
        if x == w:
            x, y = 0, y + 1


def canvas_to_rgba(canvas, bpp, palette):
    out = bytearray()
    for v in canvas:
        if v is None:
            out += b"\0\0\0\0"
        else:
            out.extend(palette[v] if bpp == 8 else rgb555(v))
            out.append(255)
    return out


def mtoon_to_mov(a, data, path, fps=10):
    """Wrap the frames of a QuickTime-codec mToon in a .mov. Returns False if
    that isn't possible. mToons carry no frame rate (the scene element does),
    so fps is a placeholder."""
    desc, frames = bytearray(a["codec_data"]), a["frames"]
    if len(desc) < 86 or not frames:
        return False
    length = struct.unpack_from(">I", desc)[0]
    if not 86 <= length <= len(desc) or struct.unpack_from(">I", desc, 4)[0] != a["codec"]:
        return False
    sizes = {dims(f["rect"]) for f in frames}
    if len(sizes) != 1:                      # one sample description = one size
        return False
    w, h = sizes.pop()
    samples = [data[f["offset"]:f["offset"] + f["size"]] for f in frames]
    if any(len(s) != f["size"] or not s for s, f in zip(samples, frames)):
        return False
    desc = desc[:length]
    struct.pack_into(">H", desc, 14, 1)      # data reference index
    struct.pack_into(">HH", desc, 32, w, h)

    def box(tag, *parts):
        body = b"".join(parts)
        return struct.pack(">I4s", len(body) + 8, tag) + body

    def full(tag, fmt, *values, flags=0):
        return box(tag, struct.pack(">I" + fmt, flags, *values))

    count, n = len(samples), len(samples)
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    ftyp = box(b"ftyp", b"qt  ", struct.pack(">I", 0), b"qt  ")
    mdat = box(b"mdat", *samples)
    offsets, cursor = [], len(ftyp) + 8
    for s in samples:
        offsets.append(cursor)
        cursor += len(s)
    keys = [i + 1 for i, f in enumerate(frames) if f["keyframe"]] or [1]
    stbl = box(b"stbl",
               box(b"stsd", struct.pack(">II", 0, 1), bytes(desc)),
               full(b"stts", "III", 1, count, 1),
               full(b"stss", f"I{len(keys)}I", len(keys), *keys),
               full(b"stsc", "IIII", 1, 1, 1, 1),
               full(b"stsz", f"II{n}I", 0, n, *map(len, samples)),
               full(b"stco", f"I{n}I", n, *offsets))
    dinf = box(b"dinf", box(b"dref", struct.pack(">II", 0, 1), full(b"url ", "", flags=1)))
    minf = box(b"minf", full(b"vmhd", "4H", 0, 0, 0, 0, flags=1), dinf, stbl)
    hdlr = box(b"hdlr", struct.pack(">I4s4s12xB", 0, b"mhlr", b"vide", 0))
    mdia = box(b"mdia", full(b"mdhd", "IIIIHH", 0, 0, fps, count, 0, 0), hdlr, minf)
    tkhd = box(b"tkhd", struct.pack(">IIIIII8xHHHH", 7, 0, 0, 1, 0, count, 0, 0, 0, 0),
               matrix, struct.pack(">II", w << 16, h << 16))
    mvhd = box(b"mvhd", struct.pack(">IIIIIIH10x", 0, 0, 0, fps, count, 0x10000, 0x100),
               matrix, struct.pack(">6II", 0, 0, 0, 0, 0, 0, 2))
    with open(path, "wb") as f:
        f.write(ftyp + mdat + box(b"moov", mvhd, box(b"trak", tkhd, mdia)))
    return True


def export_mtoon(a, data, base, palette, mac, pick=None, info=None):
    os.makedirs(base, exist_ok=True)
    meta = {k: a[k] for k in ("rect", "registration", "bpp", "flags", "ranges")}
    meta["codec"] = f"{a['codec']:#010x}"
    meta["frames"] = a["frames"]
    full = dims(a["rect"]) if a["frames"] else (0, 0)
    canvas, previous_size, errors, picked = None, None, [], False
    apng = [] if a["codec"] == RLE_CODEC else None
    raw_codec = a["codec"] not in (0, RLE_CODEC)
    for number, fr in enumerate(a["frames"]):
        blob = data[fr["offset"]:fr["offset"] + fr["size"]]
        target = os.path.join(base, f"frame_{number:04d}")
        try:
            if len(blob) != fr["size"]:
                raise FormatError("frame lies outside the animation data")
            if raw_codec:                    # QuickTime codec: keep the compressed frame
                with open(target + ".bin", "wb") as f:
                    f.write(blob)
                continue
            if a["codec"] == 0:
                w, h = dims(fr["rect"])
                start = data[fr["offset"]:fr["offset"] + fr["stride"] * h]
                write_png(target + ".png", w, h, 3,
                          decode_bitmap(start, w, h, a["bpp"], fr["stride"], palette, mac))
                continue
            if a["bpp"] not in (8, 16):
                raise FormatError(f"unsupported RLE bit depth {a['bpp']}")
            if not blob:                     # empty frame repeats the previous one
                if canvas is None:
                    w, h = full
                    canvas, previous_size = [None] * (w * h), full
                w, h = previous_size
                if fr["keyframe"]:           # an empty key frame clears to colour 0 (as ScummVM does)
                    canvas = [0] * (w * h)
            else:
                if len(blob) < 20:
                    raise FormatError("truncated RLE frame header")
                prefix, version, w, h, payload = struct.unpack(">5I", blob[:20])
                # 0x81000001 appears in 2.0 projects (Easy-Bake Kitchen); the data
                # decodes as ordinary 8-bit RLE, so the high bit is ignored.
                if version & 0x7FFFFFFF != {8: 0x01000001, 16: 0x01000002}[a["bpp"]]:
                    raise FormatError(f"unknown RLE version {version:#x}")
                if not (0 < w * h <= MAX_PIXELS):
                    raise FormatError("implausible RLE frame size")
                keyframe = prefix == RLE_KEYFRAME
                if keyframe or canvas is None or previous_size != (w, h):
                    canvas = [None] * (w * h)
                previous_size = (w, h)
                body = blob[20:]
                if payload and body:
                    if a["bpp"] == 8:
                        codes = list(body)
                    else:
                        codes = list(struct.unpack(f"{'>' if mac else '<'}{len(body) // 2}H",
                                                   body[:len(body) // 2 * 2]))
                    decode_rle(codes, canvas, w, h, 0x80 if a["bpp"] == 8 else 0x8000, mac)
            if pick and a["bpp"] == 8 and not picked:
                picked = True            # choose the palette once, from the first drawn frame
                better = pick(canvas, w, h, palette)
                if better:
                    info["palette"], palette = better
            rgba = canvas_to_rgba(canvas, a["bpp"], palette)
            write_png(target + ".png", w, h, 4, rgba)
            if apng is not None:
                apng.append((w, h, bytes(rgba)))
                if (w, h) != (apng[0][0], apng[0][1]) or len(apng) * w * h * 4 > 400_000_000:
                    apng = None               # sizes differ or too big: skip the animated preview
        except FormatError as e:
            errors.append(f"frame {number}: {e}")
    if apng and len(apng) > 1 and not errors:
        write_apng(os.path.join(base, "animation.png"), apng)   # preview at 15 frames/second
    wrapped = False
    if raw_codec:
        with open(os.path.join(base, "codec_data.bin"), "wb") as f:
            f.write(a["codec_data"])
        if not errors:
            wrapped = mtoon_to_mov(a, data, os.path.join(base, "animation.mov"))
    with open(os.path.join(base, "animation.json"), "w") as f:
        json.dump(meta, f, indent=1)
    if errors:
        raise FormatError(f"{len(errors)} frame(s) failed; first: {errors[0]}")
    return "raw_frames" if raw_codec and not wrapped else "ok"


# ------------------------------------------------------------------- audio ----

def write_wav(path, rate, channels, bits, pcm):
    align = channels * bits // 8
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * align, align, bits)
    pad = b"\0" * (len(pcm) & 1)
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 36 + len(pcm) + len(pad)) + b"WAVEfmt "
                + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(pcm)) + pcm + pad)


def write_aifc(path, rate, channels, codec, packet_bytes, data):
    exponent = rate.bit_length() - 1
    extended = struct.pack(">HQ", 16383 + exponent, rate << (63 - exponent))
    comm = struct.pack(">hIh", channels, len(data) // (packet_bytes * channels), 8) + extended + codec + b"\0\0"

    def chunk(tag, body):
        return tag + struct.pack(">I", len(body)) + body + b"\0" * (len(body) & 1)
    body = (b"AIFC" + chunk(b"FVER", struct.pack(">I", 0xA2805140)) + chunk(b"COMM", comm)
            + chunk(b"SSND", b"\0" * 8 + data))
    with open(path, "wb") as f:
        f.write(chunk(b"FORM", body))


def export_audio(a, data, base, mac):
    rate, channels, bits = a["rate"], a["channels"], a["bits"]
    if not rate or channels not in (1, 2):
        raise FormatError(f"implausible audio format: {rate} Hz, {channels} channels")
    if a["encoding"] == 0:
        if bits not in (8, 16):
            raise FormatError(f"unsupported PCM depth {bits}")
        if bits == 16:
            data = bytearray(data[:len(data) // 2 * 2])
            if mac:
                data[0::2], data[1::2] = data[1::2], data[0::2]
            data = bytes(data)
        write_wav(base + ".wav", rate, channels, bits, data)
        return base + ".wav"
    if a["encoding"] in (3, 4):
        codec, packet = (b"MAC3", 2) if a["encoding"] == 3 else (b"MAC6", 1)
        write_aifc(base + ".aifc", rate, channels, codec, packet, data)
        return base + ".aifc"
    raise FormatError(f"unknown audio encoding {a['encoding']}")


# --------------------------------------------------------------- QuickTime ----
# Chunk offsets inside mTropolis movies are absolute positions in the segment
# file, so they must be rewritten for a standalone .mov.

CONTAINERS = (b"moov", b"trak", b"mdia", b"minf", b"stbl")


def atoms(buf, start=0, end=None):
    end = len(buf) if end is None else end
    while start + 8 <= end:
        size, tag = struct.unpack_from(">I4s", buf, start)
        header = 8
        if size == 1 and start + 16 <= end:
            size, header = struct.unpack_from(">Q", buf, start + 8)[0], 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            return
        yield tag, start, start + header, start + size
        start += size


def sample_tables(buf, start, end, out):
    """Collect one dict of stbl child atoms per track."""
    for tag, _, body, stop in atoms(buf, start, end):
        if tag == b"stbl":
            out.append({t: (b, s) for t, _, b, s in atoms(buf, body, stop)})
        elif tag in CONTAINERS:
            sample_tables(buf, body, stop, out)
        elif tag == b"cmov":
            raise FormatError("compressed movie header (cmov) is not supported")


def table(buf, body, width, count_at=4):
    count = struct.unpack_from(">I", buf, body + count_at)[0]
    first = body + count_at + 4
    if first + count * width * 4 > len(buf):
        raise FormatError("truncated QuickTime table")
    return [struct.unpack_from(f">{width}I", buf, first + i * width * 4) for i in range(count)]


def chunk_sizes(buf, t, nchunks):
    runs = table(buf, t[b"stsc"][0], 3)
    stsd = t[b"stsd"][0] + 8
    fmt = bytes(buf[stsd + 4:stsd + 8])
    stsz = t[b"stsz"][0]
    uniform, nsamples = struct.unpack_from(">II", buf, stsz + 4)
    sizes = None if uniform else [v[0] for v in table(buf, stsz, 1, 8)]
    audio = fmt in (b"raw ", b"twos", b"sowt", b"ima4", b"MAC3", b"MAC6", b"ulaw", b"alaw", b"NONE", b"\0\0\0\0")
    result, sample = [], 0
    for chunk in range(1, nchunks + 1):
        per, desc = 0, 1
        for first, samples, d in runs:
            if first <= chunk:
                per, desc = samples, d
        if audio and uniform > 1:            # stsz already gives bytes per unit
            result.append(per * uniform)
        elif audio:
            version = struct.unpack_from(">H", buf, stsd + 16)[0]
            channels, bits = struct.unpack_from(">HH", buf, stsd + 24)
            per_packet = per_frame = 0
            if version == 1:
                per_packet, _, per_frame = struct.unpack_from(">III", buf, stsd + 36)
            if per_packet and per_frame:
                result.append(per // per_packet * per_frame)
            elif fmt == b"ima4":
                result.append(per // 64 * 34 * channels)
            elif fmt in (b"MAC3", b"MAC6"):
                result.append(per // 6 * (2 if fmt == b"MAC3" else 1) * channels)
            elif fmt in (b"ulaw", b"alaw"):
                result.append(per * channels)
            else:
                result.append(per * channels * bits // 8)
        else:
            if sample + per > nsamples:
                raise FormatError("inconsistent QuickTime sample tables")
            result.append(uniform * per if uniform else sum(sizes[sample:sample + per]))
        sample += per
    return result


MOVIE_FILES = None   # {lower-case name: [paths]} of loose .MOV files given with -m or found beside the project
AMBIGUOUS_MOVIES = set()


def find_external_movie(name):
    """Look up a movie the project only references (Free Willy and Hercules & Xena both keep
    1.MOV, 2.MOV ... outside the .MPL). Matches the name case-insensitively, also when a download
    added a prefix like 'a1b2c3d4-'. Different games use the same names, so when several files
    with different contents match, nothing is linked: guessing would attach another game's video."""
    key = os.path.basename(name.replace("\\", "/")).lower()
    hits = []
    for k, paths in (MOVIE_FILES or {}).items():
        if k == key or re.fullmatch(r"[0-9a-f]{8}-" + re.escape(key), k):
            hits += paths
    def fingerprint(path):
        with open(path, "rb") as f:
            return os.path.getsize(path), f.read(65536)
    if len({fingerprint(h) for h in hits}) > 1:
        AMBIGUOUS_MOVIES.add(key)
        return None
    return hits[0] if hits else None


def collect_movie_files(sources):
    found = {}
    for src in sources:
        paths = [os.path.join(src, n) for n in sorted(os.listdir(src))] if os.path.isdir(src) else [src]
        for p in paths:
            if p.lower().endswith((".mov", ".qt", ".avi")) and os.path.isfile(p):
                found.setdefault(os.path.basename(p).lower(), []).append(p)
    return found


def smoothest_palette(data, w, h, stride, current, named):
    """For art with no palette of its own, pick the stream palette under which neighbouring pixels
    differ least. Pictures drawn for one palette turn to noise under another (Hercules & Xena has
    both Mac256 and CinepakMac art), so a clear win beats the positional guess. Returns
    (name, colors) or None to keep the current choice."""
    cands = {}
    for name, colors in named.values():
        cands.setdefault(tuple(colors), name)
    if not 2 <= len(cands) <= 8 or w < 2:     # with many near-alike palettes the score can't tell them apart
        return None
    rows = range(0, h, max(1, h // 48))

    def score(colors):
        total = bright = n = 0
        for y in rows:
            row = data[y * stride:y * stride + w]
            prev = colors[row[0]]
            for v in row[1:]:
                c = colors[v]
                total += abs(c[0] - prev[0]) + abs(c[1] - prev[1]) + abs(c[2] - prev[2])
                bright += c[0] + c[1] + c[2]
                prev = c
            n += w - 1
        n = max(1, n)
        return total / n, bright / n / 3

    (base, base_light), best = score(current), None
    for c, name in cands.items():
        sc, light = score(c)
        if best is None or sc < best[0]:
            best = (sc, c, name, light)
    # a dark palette scores smooth just by being dark, so the mild rule compares contrast
    # relative to brightness; the strong rule (clear noise) doesn't need that
    relative = best[0] / (best[3] + 20) < 0.7 * base / (base_light + 20)
    if (base > 60 and best[0] < base * 0.85 or base > 8 and best[0] < base * 0.7 and relative) \
            and tuple(best[1]) != tuple(current):
        return best[2], list(best[1])
    return None


def smoothest_from_canvas(canvas, w, h, current, named):
    """Like smoothest_palette, for an mToon's decoded index canvas (None = transparent)."""
    cands = {}
    for name, colors in named.values():
        cands.setdefault(tuple(colors), name)
    if not 2 <= len(cands) <= 8 or w < 2:     # with many near-alike palettes the score can't tell them apart
        return None

    def score(colors):
        total = n = 0
        for y in range(0, h, max(1, h // 48)):
            row = canvas[y * w:(y + 1) * w]
            for u, v in zip(row, row[1:]):
                if u is not None and v is not None:
                    a, b = colors[u], colors[v]
                    total += abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])
                    n += 1
        return total / n if n else 0

    base = score(current)
    best = min(((score(c), c, name) for c, name in cands.items()), key=lambda t: t[0])
    if (base > 60 and best[0] < base * 0.85 or base > 8 and best[0] < base * 0.7) \
            and tuple(best[1]) != tuple(current):
        return best[2], list(best[1])
    return None


def export_movie(a, r, path):
    if a["data_size"]:
        base, region = a["data_pos"], Reader(r.f, r.size, r.mac, a["data_pos"]).raw(a["data_size"])
        moov = next(((s, e) for tag, s, _, e in atoms(region) if tag == b"moov"), None)
        if moov is None:
            raise FormatError("no moov atom in embedded movie")
        moov_bytes = bytearray(region[moov[0]:moov[1]])
    else:
        if a["external_file"] and a["moov_pos"] + 8 > r.size:
            return "external"        # a reference to a separate .MOV file (Free Willy)
        head = Reader(r.f, r.size, True, a["moov_pos"])      # atoms are big-endian
        size, tag = head.get("I4s")
        if tag != b"moov" or size < 8:
            if a["external_file"]:
                return "external"
            raise FormatError("moov atom not found at recorded position")
        moov_bytes = bytearray(Reader(r.f, r.size, True, a["moov_pos"]).raw(size))

    tracks = []
    sample_tables(moov_bytes, 0, len(moov_bytes), tracks)
    media, patches = [], []
    for t in tracks:
        if b"co64" in t or b"stco" not in t:
            raise FormatError("track without a 32-bit chunk offset table")
        body = t[b"stco"][0]
        offsets = [v[0] for v in table(moov_bytes, body, 1)]
        for i, (offset, size) in enumerate(zip(offsets, chunk_sizes(moov_bytes, t, len(offsets)))):
            patches.append((body + 8 + 4 * i, len(media)))
            media.append(Reader(r.f, r.size, r.mac, offset).raw(size))

    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"qt  ", 0, b"qt  ")
    positions, cursor = [], len(ftyp) + 8
    for m in media:
        positions.append(cursor)
        cursor += len(m)
    for at, index in patches:
        struct.pack_into(">I", moov_bytes, at, positions[index])
    with open(path, "wb") as f:
        f.write(ftyp + struct.pack(">I4s", cursor - len(ftyp), b"mdat"))
        for m in media:
            f.write(m)
        f.write(moov_bytes)
    return "ok"


# -------------------------------------------------------------------- main ----

def safe_name(asset):
    stem = re.sub(r"\.[A-Za-z0-9]{1,4}$", "", asset["name"])
    stem = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", stem).strip(" .")[:80]
    return f"{asset['id']:05d}_{stem or 'unnamed'}"


def grayscale():
    return [(i, i, i) for i in range(256)]



# ------------------------------------------------- default palette, plug-ins ----

def builtin_palette(v2):
    """The engine's built-in 6x6x6 colour cube plus ramps (dexvert format notes).
    Red varies fastest in 1.x projects, blue fastest in 2.x; 2.x swaps black and white."""
    levels = range(255, -1, -51)
    colors = [(r, g, b) if v2 else (b, g, r) for r in levels for g in levels for b in levels][:-1]
    for channel in range(4):
        for i in range(1, 15):
            if i % 3:
                colors.append(tuple(255 - i * 17 if channel in (j, 3) else 0 for j in range(3)))
    colors.append((0, 0, 0))
    if v2:
        colors[0], colors[-1] = (0, 0, 0), (255, 255, 255)
    return colors


EXTRA_TYPES = ("midi", "sprite", "brush")


def _tag(data, pos, order, tag, size):
    """Check a tagged persistence value header and return the position after it."""
    if pos + 2 + size > len(data) or struct.unpack_from(order + "H", data, pos)[0] != tag:
        raise FormatError(f"expected value tag {tag:#x}")
    return pos + 2


def _read_plugin_midi(data, ext, order, rev):
    pos = 0
    if rev == 2001:
        pos = 2                                   # private revision word
    pos = _tag(data, ext + pos, order, 0x17, 8) + 8 - ext      # execute event
    pos = _tag(data, ext + pos, order, 0x17, 8) + 8 - ext      # terminate event
    if ext + pos + 2 > len(data):
        raise FormatError("truncated MIDIModf")
    embedded, has_file = data[ext + pos], data[ext + pos + 1]
    if not embedded or not has_file:
        return None                               # note command, or no file stored
    pos += 2
    n = struct.unpack_from(">I", data, ext + pos)[0]
    start = ext + pos + 4
    if start + n > len(data) or data[start:start + 4] != b"MThd":
        raise FormatError("MIDI data is not a Standard MIDI File")
    return data[start:start + n]


def _read_plugin_sprites(data, ext, order, length):
    pos = ext
    if struct.unpack_from(order + "H", data, pos)[0] != 1:
        raise FormatError("unsupported AlphaMatic private revision")
    pos += 2
    pos = _tag(data, pos, order, 0x17, 8) + 8
    pos = _tag(data, pos, order, 0x17, 8) + 8
    pos = _tag(data, pos, order, 1, 4) + 4          # strength
    pos = _tag(data, pos, order, 1, 4)
    depth = struct.unpack_from(order + "i", data, pos)[0]; pos += 4
    pos = _tag(data, pos, order, 1, 4)
    count = struct.unpack_from(order + "i", data, pos)[0]; pos += 4
    if depth != 16 or not 0 <= count <= 4096:
        raise FormatError("unsupported AlphaMatic sprite layout")
    sprites = []
    for _ in range(count):
        pos = _tag(data, pos, order, 0x0A, 4)
        a, b = struct.unpack_from(order + "hh", data, pos); pos += 4
        w, h = (b, a) if order == ">" else (a, b)   # Mac points are y,x
        if w <= 0 or h <= 0 or w * h > MAX_PIXELS or pos + w * h * 4 > ext + length:
            raise FormatError("invalid AlphaMatic sprite")
        sprites.append((w, h, data[pos:pos + w * h * 4]))
        pos += w * h * 4
    return sprites


def _read_plugin_brushes(data, ext, order, end):
    """hlPainter private revision 2: settings, then 16x16 one-bit cursor brushes."""
    sizes = {23: 8, 0x64: 8, 1: 4, 20: 2}
    pos = ext
    if struct.unpack_from(order + "H", data, pos)[0] != 2:
        raise FormatError("unsupported hlPainter private revision")
    pos += 2
    for tag in (23, 23, 0x64, 1, 1, 20, 0x6C, 20, 0x6C, 20):
        pos = _tag(data, pos, order, tag, 0)
        pos += (6 if order == ">" else 4) if tag == 0x6C else sizes[tag]
    pos += 4                                        # private bytes
    pos = _tag(data, pos, order, 1, 4)
    count = struct.unpack_from(order + "i", data, pos)[0]; pos += 4
    if not 0 <= count <= 4096 or pos + count * 70 > end:
        raise FormatError("invalid hlPainter brush table")
    brushes = []
    for _ in range(count):
        ident, hx, hy = struct.unpack_from(order + "Hhh", data, pos)
        rows = struct.unpack_from(order + "16H", data, pos + 6)
        name = data[pos + 38:pos + 70].split(b"\0")[0].decode("latin-1")
        brushes.append((ident, hx, hy, rows, name))
        pos += 70
    return brushes


def extract_plugins(project, out, wanted, list_only):
    """Scan every available stream for MIDIModf and AlphaMatic plug-in records."""
    entries = []
    order = ">" if project.mac else "<"
    marker = [b"\xff\xff\xff\xff" + struct.pack(order + "H", rev) for rev in (1001, 2001)]
    seen = set()
    for number, stream in enumerate(project.streams, 1):
        if stream["segment"] not in project.files or not stream["size"]:
            continue
        f, fsize, _ = project.files[stream["segment"]]
        f.seek(stream["pos"])
        data = f.read(max(0, min(stream["size"], fsize - stream["pos"])))
        for m in marker:
            at = data.find(m)
            while at != -1:
                p = at
                at = data.find(m, at + 1)
                try:
                    rev = struct.unpack_from(order + "H", data, p + 4)[0]
                    size = struct.unpack_from(order + "I", data, p + 10)[0]
                    name = data[p + 14:p + 30].split(b"\0")[0]
                    if name not in (b"MIDIModf", b"AlphaMatic", b"hlPainter") or p + size > len(data):
                        continue
                    guid = struct.unpack_from(order + "I", data, p + 30)[0]
                    n = struct.unpack_from(order + "H", data, p + 50)[0]
                    head = 56 if rev == 2001 else 52
                    ext = p + head + n
                    if size < head + n or (stream["pos"] + p, number) in seen:
                        continue
                    seen.add((stream["pos"] + p, number))
                    inst = data[p + head:p + head + n].decode("latin-1").rstrip("\0")
                    end = p + size
                    rec = data[:end]
                    if name == b"MIDIModf":
                        label = "midi"
                        if wanted and label not in wanted:
                            continue
                        entry = {"type": label, "name": inst, "stream": number, "guid": guid,
                                 "segment": stream["segment"] + 1, "pos": stream["pos"] + p}
                        try:
                            blob = _read_plugin_midi(rec, ext, order, rev)
                        except (FormatError, struct.error) as e:
                            entry.update(status="failed", error=f"{type(e).__name__}: {e}")
                        else:
                            if blob is None:
                                continue
                            entry["status"] = "listed" if list_only else "ok"
                            if not list_only:
                                folder = os.path.join(out, "midi")
                                os.makedirs(folder, exist_ok=True)
                                target = os.path.join(folder, "midi-%08x%s.mid" % (
                                    guid, (" - " + re.sub(r'[\\/:*?"<>|]+', "_", inst)) if inst else ""))
                                with open(target, "wb") as g:
                                    g.write(blob)
                                entry["output"] = os.path.relpath(target, out)
                        entries.append(entry)
                    elif name == b"hlPainter":
                        label = "brush"
                        if wanted and label not in wanted:
                            continue
                        ext_rev = struct.unpack_from(order + "H", data, p + 40)[0]
                        entry = {"type": label, "name": inst, "stream": number, "guid": guid,
                                 "segment": stream["segment"] + 1, "pos": stream["pos"] + p}
                        try:
                            if rev != 2001 or ext_rev != 2:
                                raise UnsupportedError(f"hlPainter revision {ext_rev} is not supported")
                            brushes = _read_plugin_brushes(rec, ext, order, end)
                        except UnsupportedError as e:
                            entry.update(status="unsupported", error=str(e))
                        except (FormatError, struct.error) as e:
                            entry.update(status="failed", error=f"{type(e).__name__}: {e}")
                        else:
                            entry["status"] = "listed" if list_only else "ok"
                            outputs, hotspots = [], []
                            if not list_only:
                                folder = os.path.join(out, "brush")
                                os.makedirs(folder, exist_ok=True)
                                for ident, hx, hy, rows, bname in brushes:
                                    pix = bytearray()
                                    for row in rows:                      # MSB = leftmost pixel, 1 = black
                                        for x in range(16):
                                            pix.extend((0, 0, 0) if row >> (15 - x) & 1 else (255, 255, 255))
                                    target = os.path.join(folder, "brush-%05d%s.png" % (
                                        ident, (" - " + re.sub(r'[\\/:*?"<>|]+', "_", bname)) if bname else ""))
                                    write_png(target, 16, 16, 3, pix)
                                    outputs.append(os.path.relpath(target, out))
                                    hotspots.append({"id": ident, "x": hx, "y": hy})
                            entry["output"], entry["hotspots"] = outputs, hotspots
                        entries.append(entry)
                    else:
                        label = "sprite"
                        if wanted and label not in wanted:
                            continue
                        entry = {"type": label, "name": inst, "stream": number, "guid": guid,
                                 "segment": stream["segment"] + 1, "pos": stream["pos"] + p}
                        try:
                            if rev != 2001:
                                raise UnsupportedError("AlphaMatic revision 1001 is not supported")
                            sprites = _read_plugin_sprites(rec, ext, order, end - ext)
                        except UnsupportedError as e:
                            entry.update(status="unsupported", error=str(e))
                        except (FormatError, struct.error) as e:
                            entry.update(status="failed", error=f"{type(e).__name__}: {e}")
                        else:
                            entry["status"] = "listed" if list_only else "ok"
                            outputs = []
                            if not list_only:
                                folder = os.path.join(out, "sprite")
                                os.makedirs(folder, exist_ok=True)
                                for k, (w, h, raw) in enumerate(sprites, 1):
                                    rgba = bytearray()
                                    for i in range(0, len(raw), 4):
                                        v = struct.unpack_from(">H", raw, i + 2)[0]   # big-endian RGB555
                                        rgba.extend(rgb555(v)); rgba.append(raw[i + 1])  # alpha: low byte
                                    target = os.path.join(folder, "sprite-%08x-%03d%s.png" % (
                                        guid, k, (" - " + re.sub(r'[\\/:*?"<>|]+', "_", inst)) if inst else ""))
                                    write_png(target, w, h, 4, rgba)
                                    outputs.append(os.path.relpath(target, out))
                            entry["output"] = outputs
                        entries.append(entry)
                except (struct.error, IndexError):
                    continue
    return entries


def palette_named_in(asset_name, named):
    """Authors often name art after its palette: "button (xray CLUT)" -> "pelvis x-ray CLUT".
    Match the text in parentheses, or the words ending in CLUT/palette, against palette names."""
    squash = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())
    keys = [squash(m) for m in re.findall(r"\(([^)]*)\)", asset_name)]
    m = re.search(r"([\w\-]+\s*(?:clut|palette|pal))\s*$", asset_name, re.I)
    if m:
        keys.append(squash(m.group(1)))
    for key in keys:
        if len(key) < 5:
            continue
        hits = [v for k, v in named.items() if squash(k).endswith(key) or key.endswith(squash(k))]
        if len(hits) == 1:
            return hits[0]
    return None


def plugin_census(project):
    """Count the plug-in modifier classes used by the project (name -> number of records).
    Most of them are behaviour (dialogue, cursors, minigames) with nothing to export, but the
    list shows which plug-ins a title needs."""
    order = ">" if project.mac else "<"
    marker = [b"\xff\xff\xff\xff" + struct.pack(order + "H", rev) for rev in (1001, 2001)]
    counts = {}
    for stream in project.streams:
        if stream["segment"] not in project.files or not stream["size"]:
            continue
        f, fsize, _ = project.files[stream["segment"]]
        f.seek(stream["pos"])
        data = f.read(max(0, min(stream["size"], fsize - stream["pos"])))
        for m in marker:
            at = data.find(m)
            while at != -1:
                raw = data[at + 14:at + 30]
                name = raw.split(b"\0")[0]
                size = data[at + 10:at + 14]
                if (name and all(32 <= c < 127 for c in name) and raw[len(name):].strip(b"\0") == b""
                        and len(size) == 4 and at + struct.unpack(order + "I", size)[0] <= len(data)):
                    counts[name.decode()] = counts.get(name.decode(), 0) + 1
                at = data.find(m, at + 1)
    return counts


# Per-asset palette rules: (regex on the asset name, palette name). Built in: FairyTale's darkroom
# art is lit by the red safelight palette; --palette-for adds more.
PALETTE_RULES = [(r"^darkroom", "fairytale fairytheater.clut")]
TRY_PALETTES = None   # substring of an image name: also write it under every palette (--try-palettes)


def extract(project, out, wanted, palette_name, list_only):
    results, todo = [], []
    for asset in project.assets:
        entry = dict(asset)
        results.append(entry)
        if asset["stream"] == 0:
            entry["status"] = "no_data"           # placeholder entry, no stream assigned
            continue
        if getattr(project, "loose", False) and (
                asset["stream"] > len(project.streams) or project.streams[asset["stream"] - 1].get("absent")):
            entry["status"] = "not_in_file"           # that stream wasn't among the files you gave
            entry["error"] = "stream %d was not provided" % asset["stream"]
            continue
        if not 1 <= asset["stream"] <= len(project.streams):
            entry["status"] = "bad_stream"
            entry["error"] = ("stream number doesn't exist in this project; a stale catalog entry "
                              "(ScummVM can't load it either)")
            continue
        stream = project.streams[asset["stream"] - 1]
        entry["segment"] = stream["segment"] + 1
        if stream["size"] == 0:
            entry["status"] = "no_data"       # placeholder stream, nothing stored
        elif not stream["pos"] <= asset["pos"] < stream["pos"] + stream["size"]:
            entry["status"] = "bad_stream"        # catalog position outside its own stream
            entry["error"] = ("position lies outside its stream; a stale catalog entry "
                              "(ScummVM can't load it either)")
        elif stream["segment"] not in project.files:
            entry["status"] = "segment_missing"
        else:
            f, size, _ = project.files[stream["segment"]]
            if asset["pos"] >= size:
                entry["status"] = "not_in_file"    # the file is cut short (partial download or split)
                continue
            r = Reader(f, size, project.mac, asset["pos"])
            try:
                record = read_record(r, asset["id"])
                entry["type"] = KINDS[record["kind"]]
                todo.append((entry, record, r))
            except UnsupportedError as e:
                entry["status"], entry["error"] = "unsupported", str(e)
            except FormatError as e:
                entry["status"], entry["error"] = "failed", str(e)

    # Palette choice: the engine switches palettes from scripts, which this tool
    # doesn't run. Prefer a palette from the same stream; anything else is a guess.
    by_stream, named, default, scene_default = {}, {}, None, None
    scene_palettes = []
    for entry, record, _ in todo:
        if record["kind"] == CTAB:
            value = (entry["name"], record["colors"])
            by_stream.setdefault(entry["stream"], value)
            named[entry["name"].lower()] = value
            if project.streams[entry["stream"] - 1]["type"].lower() == "bootstream":
                default = default or value
            else:
                scene_palettes.append((entry["stream"], value))
                if scene_default is None or entry["stream"] < scene_default[0]:
                    scene_default = (entry["stream"], value)
    scene_palettes.sort(key=lambda t: t[0])
    # A stream without its own palette gets the title's first scene palette. The
    # boot stream's (often the Mac system palette) is the last resort.
    if scene_default:
        default = scene_default[1]
    forced = None
    builtin = ("built-in default", builtin_palette(project.v2))
    if palette_name and palette_name.lower() in ("builtin", "default", "built-in"):
        forced = builtin
    elif palette_name:
        forced = named.get(palette_name.lower())
        if not forced:
            raise FormatError(f"no palette named {palette_name!r}; available: {', '.join(sorted(named))}")

    for entry, record, r in todo:
        kind = record["kind"]
        label = KINDS[kind]
        if list_only:
            entry["status"] = "listed"
            continue
        if wanted and label not in wanted:
            entry["status"] = "filtered"
            continue
        folder = os.path.join(out, label)
        os.makedirs(folder, exist_ok=True)
        base = os.path.join(folder, safe_name(entry))
        own = by_stream.get(entry["stream"])
        if not own and not forced:
            for pattern, pal in PALETTE_RULES:
                if re.search(pattern, entry["name"], re.I) and pal.lower() in named:
                    own, entry["palette_basis"] = named[pal.lower()], "rule"
                    break
        if not own and not forced:
            own = palette_named_in(entry["name"], named)
            if own:
                entry["palette_basis"] = "name"       # the image's own name says which CLUT it uses
        if not own and not forced:
            # Muppet Treasure Island: art named for its chapter ("C01_popup_polly") uses "C01.pal"
            code = re.match(r"[A-Za-z]\d\d(?![0-9])", entry["name"])
            if code and (code.group(0) + ".pal").lower() in named:
                own, entry["palette_basis"] = named[(code.group(0) + ".pal").lower()], "name"
        if not own and not forced:
            # No palette in its own stream: the nearest palette in an earlier scene stream is
            # usually the one the title had loaded by then (Star Trek: Game Show's art).
            earlier = [v for st, v in scene_palettes if st < entry["stream"]]
            if earlier:
                own = earlier[-1]
                entry["palette_basis"] = "earlier stream"
        pal_name, palette = forced or own or default or builtin
        guessed = not forced and (not own or entry.get("palette_basis") == "earlier stream")
        try:
            status, target, status_override = "ok", None, None
            if kind == CTAB:
                target = base + ".pal"
                with open(target, "w", newline="\r\n") as f:
                    f.write("JASC-PAL\n0100\n256\n" + "".join("%d %d %d\n" % c for c in record["colors"]))
            elif kind == AUDIO:
                data = Reader(r.f, r.size, r.mac, record["data_pos"]).partial(record["data_size"])
                if len(data) < record["data_size"]:
                    # cut-short or damaged file: keep the audio that is there
                    unit = max(1, record["channels"]) * (record["bits"] // 8 if record["encoding"] == 0 else 1)
                    data = data[:len(data) // unit * unit]
                    if not data:
                        raise FormatError("read of audio data is outside the file")
                    status_override = "partial"
                    entry["bytes_available"], entry["bytes_expected"] = len(data), record["data_size"]
                target = export_audio(record, data, base, r.mac)
                entry.update({k: record[k] for k in ("rate", "bits", "channels", "cue_points")})
            elif kind == IMAGE:
                w, h = dims(record["rect"])
                bpp = record["bpp"]
                stride = w * 4 if bpp == 32 else (w * bpp + 31) // 32 * 4
                if not r.mac and bpp <= 8 and record["data_size"] == stride * h + 1024 and not forced:
                    # Windows images can carry their own 256-entry DIB colour table (B,G,R,unused)
                    # after the pixel rows; it overrides any stream or scene palette.
                    blob = Reader(r.f, r.size, r.mac, record["data_pos"]).raw(stride * h + 1024)
                    palette = [(blob[i + 2], blob[i + 1], blob[i]) for i in range(stride * h, stride * h + 1024, 4)]
                    data, pal_name, guessed = blob[:stride * h], "embedded", False
                else:
                    data = Reader(r.f, r.size, r.mac, record["data_pos"]).partial(stride * h)
                    if len(data) < stride * h:
                        # cut-short or damaged file: decode the rows that exist, leave the rest zero
                        if len(data) < stride:
                            raise FormatError("read of image data is outside the file")
                        status_override = "partial"
                        entry["rows_available"], entry["rows_expected"] = len(data) // stride, h
                        data = data + bytes(stride * h - len(data))
                if bpp == 8 and guessed and not forced:
                    better = smoothest_palette(data, w, h, stride, palette, named)
                    if better:
                        pal_name, palette = better
                        entry["palette_basis"] = "smoothest"
                target = base + ".png"
                write_png(target, w, h, 3, decode_bitmap(data, w, h, bpp, stride, palette, r.mac))
                if TRY_PALETTES and bpp == 8 and TRY_PALETTES.lower() in entry["name"].lower():
                    tries = os.path.join(out, "try_palettes")
                    os.makedirs(tries, exist_ok=True)
                    options = {n: c for n, c in named.values()}
                    options[builtin[0]] = builtin[1]
                    for pn, pc in options.items():
                        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", pn)
                        write_png(os.path.join(tries, f"{entry['id']:05d}_{safe}.png"), w, h, 3,
                                  decode_bitmap(data, w, h, bpp, stride, pc, r.mac))
                if bpp in (2, 4, 8):
                    entry.update(palette=pal_name, palette_guessed=guessed)
            elif kind == MTOON:
                data = Reader(r.f, r.size, r.mac, record["data_pos"]).raw(record["data_size"])
                target = base
                if record["bpp"] in (2, 4, 8):
                    entry.update(palette=pal_name, palette_guessed=guessed)
                info = {}
                pick = None
                if guessed and not forced and record["bpp"] == 8:
                    pick = lambda cv, cw, ch, cur: smoothest_from_canvas(cv, cw, ch, cur, named)
                status = export_mtoon(record, data, base, palette, r.mac, pick, info)
                if info.get("palette"):
                    entry.update(palette=info["palette"], palette_basis="smoothest")
            elif kind == TEXT:
                if record["is_bitmap"]:
                    w, h = dims(record["rect"])
                    target = base + ".png"
                    write_png(target, w, h, 3, decode_bitmap(record["bitmap"], w, h, 1,
                                                             record["pitch"], None, r.mac))
                else:
                    target = base + ".txt"
                    with open(target, "w", encoding="utf-8", newline="") as f:
                        f.write(record["text"])
            elif kind == MOVIE:
                target = base + ".mov"
                status = export_movie(record, r, target)
                if status == "external":
                    entry["external_file"] = record["external_file"]
                    found = find_external_movie(record["external_file"])
                    if found:
                        shutil.copyfile(found, target)
                        status, entry["source_file"] = "ok", os.path.basename(found)
                    else:
                        target = None
            else:
                status, entry["external_file"] = "external", record["external_file"]
            entry["status"] = status_override or status
            if target:
                entry["output"] = os.path.relpath(target, out)
        except (FormatError, struct.error, KeyError, IndexError) as e:
            entry["status"], entry["error"] = "failed", f"{type(e).__name__}: {e}"
            if "is outside the file" in str(e):
                entry["status"] = "not_in_file"   # data runs past the end of a cut-short file
    results.extend(extract_plugins(project, out, wanted, list_only))
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("main_segment", help="the .MPL (Windows) or main Mac segment file, or the first of several loose stream files named like 001.bootStream")
    ap.add_argument("segments", nargs="*", help="extra segment files: NAMEn.MPX, N=path, or just the path when one segment is missing (also auto-found next to the main file)")
    ap.add_argument("-o", "--output", default="extracted")
    ap.add_argument("-t", "--types", help="comma list: " + ",".join(list(KINDS.values()) + list(EXTRA_TYPES)))
    ap.add_argument("-p", "--palette", help="force this palette (by asset name, or \"builtin\" for the engine default) for all indexed art")
    ap.add_argument("--palette-for", action="append", default=[], metavar="REGEX=PALETTE",
                    help="use PALETTE for assets without their own palette whose name matches REGEX "
                    "(e.g. \"^darkroom=FairyTale FairyTheater.Clut\"). Repeatable")
    ap.add_argument("--try-palettes", metavar="NAME", help="also write every image whose name contains NAME once under each "
                    "palette of the project (into try_palettes/), to find the right one")
    ap.add_argument("-k", "--key", help="make this R,G,B color transparent in PNGs (e.g. 0,255,0; "
                    "Easy-Bake Kitchen art uses pure green as its background)")
    ap.add_argument("-m", "--movies", action="append", default=[], metavar="PATH",
                    help="a folder or file of the separate .MOV files a project refers to (Free Willy, Hercules & Xena). "
                    "Without -m the folder holding the main file is searched. If different files share a name "
                    "(two games both use 1.MOV) nothing is linked, so give -m a folder with just this game's movies. Repeatable")
    ap.add_argument("-l", "--list", action="store_true", help="list assets without writing anything")
    args = ap.parse_args()
    global KEY
    if args.key:
        try:
            KEY = tuple(int(v) for v in args.key.split(","))
            if len(KEY) != 3 or not all(0 <= v <= 255 for v in KEY):
                raise ValueError
        except ValueError:
            ap.error("--key needs three numbers 0-255, like 0,255,0")
    global MOVIE_FILES, TRY_PALETTES
    TRY_PALETTES = args.try_palettes
    for rule in args.palette_for:
        pattern, _, pal = rule.rpartition("=")
        if not pattern:
            raise SystemExit("--palette-for needs REGEX=PALETTE")
        PALETTE_RULES.insert(0, (pattern, pal))
    MOVIE_FILES = collect_movie_files(args.movies or [os.path.dirname(os.path.abspath(args.main_segment))])
    wanted = set(args.types.split(",")) if args.types else None
    if wanted and wanted - set(KINDS.values()) - set(EXTRA_TYPES):
        ap.error("unknown type: " + ", ".join(wanted - set(KINDS.values()) - set(EXTRA_TYPES)))

    try:
        if re.search(r"stream$", args.main_segment, re.I):
            project = Project.from_streams([args.main_segment] + args.segments)
            print(f"loose streams: placed at offset {project.base} in the segment"
                  + (f"; streams {project.skipped_streams} follow a gap and were ignored"
                     if project.skipped_streams else ""))
        else:
            project = Project(args.main_segment, args.segments)
        results = extract(project, args.output, wanted, args.palette, args.list)
    except (FormatError, OSError) as e:
        sys.exit(f"error: {e}")

    print(f"{'Mac' if project.mac else 'Windows'} project, {len(project.segments)} segment(s), "
          f"{len(project.assets)} catalog assets")
    for i, label in enumerate(project.segments):
        count = sum(1 for e in results if e.get("segment") == i + 1 and e["status"] != "no_data")
        found = project.files[i][2] if i in project.files else "MISSING"
        print(f"  segment {i + 1} ({label}): {count} assets, {found}")
    if args.list:
        for e in results:
            print(f"{e.get('id', '-'):>5} seg{e.get('segment', '?')} {e.get('type', e.get('status')):16} {e['name']}")
        return
    os.makedirs(args.output, exist_ok=True)
    with open(os.path.join(args.output, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=1)
    tally = {}
    for e in results:
        key = (e.get("type", "-"), e["status"])
        tally[key] = tally.get(key, 0) + 1
    for (kind, status), n in sorted(tally.items()):
        print(f"  {kind:14} {status:16} {n}")
    census = plugin_census(project)
    if census:
        print("plug-in modifiers used: " + ", ".join(f"{k} x{v}" for k, v in sorted(census.items())))
    cut = sum(1 for e in results if e["status"] == "not_in_file")
    if cut and getattr(project, "loose", False):
        print(f"{cut} asset(s) are in streams that weren't among the files you gave (status not_in_file). "
              "Add the other stream files (numbered from 0, e.g. 010.sceneStream).")
    elif cut:
        print(f"{cut} asset(s) lie beyond the end of their file: it looks cut short or incomplete "
              "(status not_in_file). Join split parts or re-download the full file.")
    partial = sum(1 for e in results if e["status"] == "partial")
    if partial:
        print(f"{partial} asset(s) were only partly present in the file; the part that exists was "
              "saved (status partial, see rows_available / bytes_available in manifest.json).")
    if AMBIGUOUS_MOVIES:
        print(f"{len(AMBIGUOUS_MOVIES)} movie name(s) matched several different files, so none was linked "
              "(e.g. two games' 1.MOV). Put just this game's movies in a folder and pass it with -m.")
    guesses = sum(1 for e in results if e.get("palette_guessed"))
    if guesses:
        print(f"{guesses} asset(s) had no palette in their stream and use a guess (palette_guessed in "
              "manifest.json). If colors look wrong, rerun with -p NAME.")
    if any(e["status"] == "failed" for e in results):
        print("Some assets failed; see manifest.json for reasons.")
        sys.exit(2)


if __name__ == "__main__":
    main()
