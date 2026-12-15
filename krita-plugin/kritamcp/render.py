"""Render bounded, silent animation previews without touching the live playhead."""
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from PyQt5.QtCore import QCoreApplication, QRect

from . import animation, proof
from .bridge import CommandError
from .compiler import text
from .playback import clean_projection, validate_range


def validate(p):
    validate_range(p)
    if p['start'] is not None and p['end'] - p['start'] >= 600:
        raise CommandError('Export at most 600 frames')
    raw = text(p['path'], 'path')
    if '://' in raw or raw.startswith(('//', '\\')):
        raise CommandError('Export requires a local path')
    path = Path(raw).expanduser().absolute()
    if path.suffix.lower() not in ('', '.gif', '.mp4'):
        raise CommandError('Use a new directory for PNGs or a .gif or .mp4 path')
    if not path.parent.is_dir():
        raise CommandError('Export parent directory does not exist')
    p['path'] = str(path)


def _encoder():
    for name in ('ffmpeg', 'ffmpeg.exe'):
        path = Path(QCoreApplication.applicationDirPath()) / name
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    path = shutil.which('ffmpeg')
    if not path:
        raise CommandError('FFmpeg is required for GIF/MP4; export to a new PNG directory instead')
    return path


def _encode(program, output, fps, start):
    args = [program, '-nostdin', '-v', 'error', '-framerate', str(fps), '-start_number', str(start),
            '-i', 'frame-%05d.png', '-an']
    if output.suffix == '.gif':
        args += ['-vf', 'split[a][b];[a]palettegen[p];[b][p]paletteuse=dither=bayer', '-loop', '0']
    else:
        args += ['-vf', 'pad=ceil(iw/2)*2:ceil(ih/2)*2', '-pix_fmt', 'yuv420p', '-c:v', 'mpeg4',
                 '-q:v', '2', '-movflags', '+faststart']
    try:
        result = subprocess.run([*args, output.name], cwd=output.parent, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=90, check=False)
    except subprocess.TimeoutExpired as error:
        raise CommandError('FFmpeg timed out') from error
    if result.returncode or not output.is_file() or not output.stat().st_size:
        raise CommandError('Animation encoding failed: ' + result.stderr.decode(errors='replace')[-400:])


def export_animation(executor, p, checkpoint):
    doc = executor.document()
    start = doc.fullClipRangeStartTime() if p['start'] is None else p['start']
    end = doc.fullClipRangeEndTime() if p['end'] is None else p['end']
    count, fps = end - start + 1, doc.framesPerSecond()
    area = doc.width() * doc.height()
    if start < doc.fullClipRangeStartTime() or end > doc.fullClipRangeEndTime():
        raise CommandError('Export outside clip; inspect get_timeline')
    if count > 600 or count * area > 256_000_000 or area > 16_000_000:
        raise CommandError('Export at most 600 frames, 16M pixels per frame and 256M total')
    if not proof._srgb(doc):
        raise CommandError('Animation export requires standard sRGB RGBA/U8')
    dest = Path(p['path'])
    suffix = dest.suffix.lower()
    if suffix == '.gif' and fps > 50:
        raise CommandError('Use MP4 or PNG for more than 50 fps')
    if os.path.lexists(dest):
        raise CommandError('Output already exists; choose a new export path')
    program = _encoder() if suffix else None
    rect = QRect(0, 0, doc.width(), doc.height())
    try:
        with TemporaryDirectory(prefix='.krita-frames-', dir=dest.parent) as tmp:
            folder = Path(tmp)
            with clean_projection(executor):
                clone = doc.clone()
                if not clone:
                    raise CommandError('Cannot clone document for export')
                for frame in range(start, end + 1):
                    checkpoint()
                    animation._seek(clone, frame)
                    image = proof._projection(clone.rootNode(), rect)
                    if not image.save(str(folder / f'frame-{frame:05d}.png'), 'PNG'):
                        raise CommandError(f'Cannot render frame {frame}')
                del clone
            checkpoint()
            if suffix:
                encoded = folder / ('preview' + suffix)
                _encode(program, encoded, fps, start)
                checkpoint()
                os.link(encoded, dest)
            else:
                dest.mkdir()
                try:
                    for image in folder.iterdir():
                        image.rename(dest / image.name)
                except OSError:
                    for frame in range(start, end + 1):
                        name = f'frame-{frame:05d}.png'
                        if not (folder / name).exists():
                            (dest / name).unlink(missing_ok=True)
                    dest.rmdir()
                    raise
    except OSError as error:
        raise CommandError(f'Cannot export animation: {error}') from error
    return {'path': str(dest), 'format': suffix[1:] or 'png', 'range': [start, end],
            'frame_count': count, 'fps': fps, 'width': doc.width(), 'height': doc.height()}
