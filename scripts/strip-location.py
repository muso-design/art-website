#!/usr/bin/env python3
"""
strip-location.py — remove hidden location data from photos before they go online.

Phones store GPS coordinates inside every photo. The originals on the site can be
downloaded, so anyone could read where a photo was taken. deploy.bat runs this
script first; you never need to run it yourself.

What it does
------------
  • Looks at every photo in the site folder (JPEG, WebP, PNG).
  • Photos without location data are left completely alone.
  • Photos with location data lose their hidden info block (GPS, place names,
    camera details). The picture itself is NOT re-compressed: every pixel, the
    colour profile, the rotation and any artist/copyright note stay the same.
  • Other file types (HEIC, TIFF, AVIF, GIF, videos) cannot be cleaned here. If one
    contains location data the deploy stops and tells you which file it is.

Exit codes: 0 = nothing left that reveals a location, 1 = a file needs attention.

Usage:
    python scripts/strip-location.py            # clean
    python scripts/strip-location.py --check    # only report, change nothing
"""
import io
import os
import re
import struct
import sys
import zlib

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
SKIP_DIRS = {'.git', '.claude', 'node_modules', '__pycache__'}
CLEANABLE = ('.jpg', '.jpeg', '.jfif', '.webp', '.png')
REPORT_ONLY = ('.heic', '.heif', '.avif', '.tif', '.tiff', '.dng', '.gif',
               '.mov', '.mp4', '.m4v')

# EXIF entry that points to the GPS block (tag 0x8825, one LONG), both byte orders.
GPS_POINTER = (b'\x88\x25\x00\x04\x00\x00\x00\x01', b'\x25\x88\x04\x00\x01\x00\x00\x00')
XMP_PLACE = re.compile(rb'exif:GPS|photoshop:(City|State|Country)|'
                       rb'Iptc4xmpCore:(Location|CountryCode)|Location(Created|Shown)')
# IPTC fields: city, sub-location, province/state, country code, country name.
IPTC_PLACE = tuple(bytes((0x1c, 2, n)) for n in (90, 92, 95, 100, 101))
VIDEO_PLACE = (b'\xa9xyz', b'com.apple.quicktime.location')


def reveals_place(block):
    return any(p in block for p in GPS_POINTER) or bool(XMP_PLACE.search(block))


class Unreadable(Exception):
    pass


# ── JPEG ───────────────────────────────────────────────────────────────
def split_jpeg(d):
    """-> (header segments [(marker, bytes)], picture data, anything after it)"""
    if d[:2] != b'\xff\xd8':
        raise Unreadable('not a JPEG')
    segs, i = [], 2
    while True:
        while d[i:i + 2] == b'\xff\xff':
            i += 1
        if i + 4 > len(d) or d[i] != 0xFF:
            raise Unreadable('damaged JPEG header')
        if d[i + 1] == 0xDA:
            break
        n = 2 + struct.unpack('>H', d[i + 2:i + 4])[0]
        segs.append((d[i + 1], d[i:i + n]))
        i += n
    start = i
    while True:   # walk the scans to the end-of-image marker
        i += 2 + struct.unpack('>H', d[i + 2:i + 4])[0]
        while True:
            i = d.find(b'\xff', i)
            if i < 0 or i + 1 >= len(d):
                return segs, d[start:], b''           # no end marker: keep as is
            if d[i + 1] == 0 or 0xD0 <= d[i + 1] <= 0xD7:
                i += 2
            elif d[i + 1] == 0xFF:
                i += 1
            else:
                break
        if d[i + 1] == 0xD9:
            return segs, d[start:i + 2], d[i + 2:]


def jpeg_reveals(d):
    segs, _pic, tail = split_jpeg(d)
    for m, s in segs:
        if m == 0xE1 and reveals_place(s):
            return True
        if m == 0xED and any(p in s for p in IPTC_PLACE):
            return True
    return reveals_place(tail)      # phones append extra pictures after the main one


def clean_jpeg(d, exif):
    segs, pic, _tail = split_jpeg(d)
    keep = [s for m, s in segs
            if not (m in (0xE1, 0xED) or (m == 0xE2 and s[4:8] == b'MPF\0'))]
    new = b''
    if exif:
        body = b'Exif\0\0' + exif
        new = b'\xff\xe1' + struct.pack('>H', len(body) + 2) + body
    at = 1 if keep and keep[0][1] == 0xE0 else 0      # JFIF header stays first
    return b'\xff\xd8' + b''.join(keep[:at]) + new + b''.join(keep[at:]) + pic


# ── WebP ───────────────────────────────────────────────────────────────
def split_webp(d):
    if d[:4] != b'RIFF' or d[8:12] != b'WEBP':
        raise Unreadable('not a WebP')
    out, i = [], 12
    while i + 8 <= len(d):
        n = struct.unpack('<I', d[i + 4:i + 8])[0]
        out.append((d[i:i + 4], d[i + 8:i + 8 + n]))
        i += 8 + n + (n & 1)
    return out


def webp_reveals(d):
    return any(t in (b'EXIF', b'XMP ') and reveals_place(b) for t, b in split_webp(d))


def clean_webp(d, exif):
    parts = [(t, b) for t, b in split_webp(d) if t not in (b'EXIF', b'XMP ')]
    if exif:
        parts.append((b'EXIF', exif))
    out = b''
    for t, b in parts:
        if t == b'VP8X':                              # flags: 8 = EXIF, 4 = XMP
            b = bytes([(b[0] & ~0x0C) | (8 if exif else 0)]) + b[1:]
        out += t + struct.pack('<I', len(b)) + b + (b'\0' if len(b) & 1 else b'')
    return b'RIFF' + struct.pack('<I', len(out) + 4) + b'WEBP' + out


# ── PNG ────────────────────────────────────────────────────────────────
PNG_SIG = b'\x89PNG\r\n\x1a\n'
PNG_TEXT = (b'tEXt', b'zTXt', b'iTXt')


def split_png(d):
    if d[:8] != PNG_SIG:
        raise Unreadable('not a PNG')
    out, i = [], 8
    while i + 12 <= len(d):
        n = struct.unpack('>I', d[i:i + 4])[0]
        out.append((d[i + 4:i + 8], d[i + 8:i + 8 + n]))
        i += 12 + n
    return out


def png_reveals(d):
    for t, b in split_png(d):
        if t == b'eXIf' and reveals_place(b):
            return True
        # Compressed or hex-coded info blocks can't be searched: treat as revealing.
        if t in PNG_TEXT and (reveals_place(b) or b.startswith(b'Raw profile type')
                              or (b.startswith(b'XML:com.adobe.xmp\0\1'))):
            return True
    return False


def clean_png(d, exif):
    out = PNG_SIG
    for t, b in split_png(d):
        if t == b'eXIf' or t in PNG_TEXT:
            continue
        out += struct.pack('>I', len(b)) + t + b + struct.pack('>I', zlib.crc32(t + b))
        if t == b'IHDR' and exif:
            out += (struct.pack('>I', len(exif)) + b'eXIf' + exif
                    + struct.pack('>I', zlib.crc32(b'eXIf' + exif)))
    return out


KINDS = ((b'\xff\xd8', jpeg_reveals, clean_jpeg),
         (b'RIFF', webp_reveals, clean_webp),
         (PNG_SIG, png_reveals, clean_png))


def kind_of(d):
    """By content, not by file name: a .jpg can really be a PNG."""
    return next((k for k in KINDS if d.startswith(k[0])), None)


# ── One photo ──────────────────────────────────────────────────────────
def cleaned(d, clean):
    """Return the photo without its info block, or raise if anything visible changed."""
    from PIL import Image
    with Image.open(io.BytesIO(d)) as im:
        old, info = im.getexif(), dict(im.info)
        mode, size, pixels = im.mode, im.size, im.tobytes()
    keep = Image.Exif()
    if old.get(0x0112) in range(2, 9):
        keep[0x0112] = old[0x0112]                    # rotation
    for tag in (0x013B, 0x8298):                      # artist, copyright
        if old.get(tag):
            keep[tag] = old[tag]
    exif = b''
    if len(keep):
        exif = keep.tobytes()
        if exif.startswith(b'Exif\0\0'):
            exif = exif[6:]
    new = clean(d, exif)
    with Image.open(io.BytesIO(new)) as im:
        same = (im.mode == mode and im.size == size and im.tobytes() == pixels
                and im.info.get('icc_profile') == info.get('icc_profile')
                and all(im.getexif().get(t) == v for t, v in keep.items()))
    if not same:
        raise Unreadable('the cleaned copy did not match the original')
    return new


def replace_file(path, data):
    """Write safely, and keep the file date so its small copies aren't rebuilt."""
    st = os.stat(path)
    tmp = path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, path)


def main():
    check = '--check' in sys.argv[1:]
    print('Checking photos for hidden location data...')
    seen, found, problems = 0, [], []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for name in sorted(files):
            ext = os.path.splitext(name)[1].lower()
            if ext not in CLEANABLE and ext not in REPORT_ONLY:
                continue
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, ROOT).replace(os.sep, '/')
            seen += 1
            try:
                with open(path, 'rb') as f:
                    d = f.read()
                kind = kind_of(d)
                if not kind:
                    if reveals_place(d) or any(p in d for p in VIDEO_PLACE):
                        problems.append(f'{rel}: contains location data and cannot be cleaned '
                                        'automatically. Export it again as a JPEG (or, for a '
                                        'video, without location).')
                    continue
                _sig, reveals, clean = kind
                if not reveals(d):
                    continue
                found.append(rel)
                if not check:
                    new = cleaned(d, clean)
                    if reveals(new):
                        raise Unreadable('location data is still there after cleaning')
                    replace_file(path, new)
            except ImportError:
                problems.append(f'{rel}: contains location data, but Pillow is missing. '
                                'Install it with:  pip install Pillow')
            except Exception as e:
                problems.append(f'{rel}: could not be checked or cleaned ({e})')

    for rel in found:
        if not any(p.startswith(rel + ':') for p in problems):
            print(f'  {"has location data" if check else "location removed"}: {rel}')
    if not found and not problems:
        print(f'  {seen} files checked, none reveals a location.')
    for p in problems:
        print(f'  ERROR: {p}')
    return 1 if problems or (check and found) else 0


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    sys.exit(main())
