"""Align an unsigned APK before signing, with a portable Termux fallback."""
from copy import copy
import logging
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from zipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED

log = logging.getLogger("dcc")


def find_zipalign(configured, ndk):
    if configured:
        found = shutil.which(os.path.expanduser(configured))
        if not found:
            raise FileNotFoundError(f"Configured zipalign is not executable: {configured}")
        return found
    roots = [os.getenv("ANDROID_SDK_ROOT"), os.getenv("ANDROID_HOME")]
    if ndk:
        roots.append(Path(ndk).expanduser().resolve().parent.parent)
    roots.append(Path.home() / "android-sdk")
    name = "zipalign.exe" if os.name == "nt" else "zipalign"
    for root in filter(None, roots):
        candidates = (Path(root) / "build-tools").glob("*/" + name)
        for tool in sorted(candidates, key=lambda p: tuple(
                int(n) for n in p.parent.name.split(".") if n.isdigit()), reverse=True):
            if os.access(tool, os.X_OK):
                return str(tool)
    return shutil.which(name)


def boundary(entry):
    return 16384 if entry.filename.endswith(".so") else 4


def portable_align(source, output):
    # Use each entry's actual header encoding. Extra fields are TLV records,
    # so a 1-3 byte gap needs an additional alignment unit for the header.
    with ZipFile(source) as src, ZipFile(output, "w", allowZip64=False) as dst:
        dst.comment = src.comment
        for entry in src.infolist():
            if entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or entry.flag_bits & 1:
                raise ValueError(f"Unsupported APK entry {entry.filename}")
            with src.open(entry) as data:
                item = copy(entry)
                if item.filename.endswith(".so"):
                    item.compress_type = ZIP_STORED
                if item.compress_type == ZIP_STORED and not item.is_dir():
                    unit = boundary(item)
                    offset = dst.fp.tell() + len(item.FileHeader(False))
                    gap = -offset % unit
                    if gap:
                        if gap < 4:
                            gap += unit
                        item.extra += struct.pack("<HH", 0xDCC1, gap - 4) + bytes(gap - 4)
                with dst.open(item, "w") as out:
                    shutil.copyfileobj(data, out, 1024 * 1024)


def verify(source, output):
    with ZipFile(source) as src, ZipFile(output) as dst, open(output, "rb") as raw:
        def inventory(z):
            return [(i.filename, i.CRC, i.file_size) for i in z.infolist()]
        if inventory(src) != inventory(dst):
            raise ValueError("Alignment changed the APK inventory")
        for item in dst.infolist():
            if item.is_dir() or item.compress_type != ZIP_STORED:
                continue
            raw.seek(item.header_offset + 26)
            name, extra = struct.unpack("<HH", raw.read(4))
            if (raw.tell() + name + extra) % boundary(item):
                raise ValueError(f"Unaligned entry: {item.filename}")
        bad = dst.testzip()
        if bad:
            raise ValueError(f"APK CRC failed: {bad}")


def align_apk(source, destination, configured=None, ndk=None):
    tool = find_zipalign(configured, ndk)
    destination = Path(destination).absolute()
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".dcc-align-") as work:
        out = Path(work) / "aligned.apk"
        with ZipFile(source) as z:
            compressed_libs = any(i.filename.endswith(".so") and i.compress_type != ZIP_STORED
                                  for i in z.infolist())
        if compressed_libs:
            prepared = Path(work) / "stored.apk"
            portable_align(source, prepared)
        else:
            prepared = source
        if tool:
            try:
                subprocess.check_call([tool, "-f", "-P", "16", "4", str(prepared), str(out)])
                subprocess.check_call([tool, "-c", "-P", "16", "4", str(out)])
            except (OSError, subprocess.CalledProcessError) as error:
                if configured:
                    raise
                log.warning("Auto-detected zipalign unavailable (%s), using Python", error)
                tool = None
        if not tool:
            if compressed_libs:
                os.replace(prepared, out)
            else:
                portable_align(source, out)
        verify(source, out)
        os.replace(out, destination)
        log.info("Verified 16 KiB library and 4-byte file alignment via %s", tool or "Python")
