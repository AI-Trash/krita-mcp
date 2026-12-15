"""Bounded raster animation commands. All document access runs on Krita's GUI thread."""
from __future__ import annotations

from pathlib import Path

from PyQt5.QtCore import QRect, Qt
from PyQt5.QtGui import QColor, QImage, QImageReader, QPainter

from . import preview, proof, timeline
from .bridge import CommandError
from .commands import _node_id
from .compiler import number, text


MAX_FRAME = 99_999
MAX_SCAN = 4096


def _integer(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise CommandError(f"{name} must be an integer in {low}..{high}")
    return value


def frame_number(value):
    return _integer(value, "frame", 0, MAX_FRAME)


def _pairs(rows, name):
    if (not isinstance(rows, list) or not 1 <= len(rows) <= 120
            or any(not isinstance(row, list) or len(row) != 2 for row in rows)):
        raise CommandError(f'Expected 1..120 pairs for {name}')
    return rows


def exposures(sheet, start):
    drawings, links = {}, []
    time = start
    for name, duration in sheet:
        if name in drawings:
            links.append((drawings[name], time))
        else:
            drawings[name] = time
        time += duration
    return drawings, links, time


def validate(action, p):
    if action in ('copy_frame', 'make_unique', 'label_frames', 'set_curve', 'get_curve'):
        text(p['layer_id'], 'layer_id')
    if action == 'get_timeline' and p['details'] is not None:
        if type(p['details']) is not bool or (p['details'] and not p['layer_id']):
            raise CommandError('details must be boolean and requires layer_id')
    if action in ('copy_frame', 'make_unique'):
        frame_number(p['frame'])
        if action == 'copy_frame':
            if frame_number(p['source']) == p['frame'] or type(p['linked']) is not bool:
                raise CommandError('Use different frames and a boolean linked flag')
    elif action == 'label_frames':
        _integer(p['label'], 'label', 0, 8)
        if not isinstance(p['frames'], list) or not 1 <= len(p['frames']) <= 120:
            raise CommandError('Expected 1..120 frames')
        p['frames'] = tuple(dict.fromkeys(frame_number(f) for f in p['frames']))
    elif action in ('get_curve', 'set_curve'):
        name = text(p['channel'], 'channel')
        if name not in timeline.CHANNELS:
            raise CommandError('Unknown animation channel')
        if action == 'get_curve':
            if p['frame'] is not None:
                frame_number(p['frame'])
            return
        if p['interpolation'] not in ('linear', 'hold', 'bezier'):
            raise CommandError('Expected linear, hold or bezier interpolation')
        limits = (0, 1) if name == 'opacity' else (0.01, 100) if name.startswith('scale_') else (-1e9, 1e9)
        keys = []
        for frame, value in _pairs(p['keys'], 'keys'):
            frame_number(frame)
            if keys and frame <= keys[-1][0]:
                raise CommandError('Curve frames must strictly increase')
            keys.append((frame, number(value, name, *limits)))
        p['keys'] = tuple(keys)
    elif action in ("get_timeline", "set_timeline"):
        if p["start"] is not None or p["end"] is not None:
            span = frame_number(p["end"]) - frame_number(p["start"])
            if span < 0 or (action == "get_timeline" and span >= MAX_SCAN):
                raise CommandError("Expected start <= end; query at most 4096 frames")
        if action == "set_timeline":
            if p["fps"] is not None or p["start"] is None:
                _integer(p["fps"], "fps", 1, 240)
        elif p["frame"] is not None:
            frame_number(p["frame"])
    elif action == "seek":
        frame_number(p["frame"])
    elif action == "create_track":
        text(p["name"], "name")
        frame_number(p["start"])
        files, sheet = p["files"], p["sheet"]
        if sheet is not None:
            if p["count"] is not None or p["step"] is not None:
                raise CommandError('Use sheet instead of count and step')
            pairs = []
            for name, duration in _pairs(sheet, 'sheet'):
                if not text(name, 'drawing').strip() or len(name) > 32:
                    raise CommandError('Drawing IDs must be 1..32 nonblank characters')
                pairs.append((name, _integer(duration, 'duration', 1, MAX_FRAME + 1)))
            p['sheet'] = tuple(pairs)
            drawings, _, stop = exposures(pairs, p['start'])
            frame_number(stop - 1)
        elif (p["count"] is None) == (files is None):
            raise CommandError('Supply count or files, not both')
        if files is not None:
            if not isinstance(files, list) or not 1 <= len(files) <= 120:
                raise CommandError('Expected 1..120 PNG paths')
            if sheet is not None and len(files) != len(drawings):
                raise CommandError('Supply one PNG per drawing in first appearance order')
            paths = tuple(Path(text(f, 'file')).expanduser().absolute() for f in files)
            if any(f.suffix.lower() != '.png' or not f.is_file() for f in paths):
                raise CommandError('Expected existing local PNG files')
            p['files'] = tuple(map(str, paths))
        if sheet is None:
            step = 1 if p['step'] is None else _integer(p['step'], 'step', 1, MAX_FRAME + 1)
            count = len(files) if files else _integer(p['count'], 'count', 1, 120)
            frame_number(p['start'] + (count - 1) * step)
            p['step'] = step
    elif action == "review_frames":
        frames = p["frames"]
        if not isinstance(frames, list) or not 1 <= len(frames) <= 16:
            raise CommandError("Expected 1..16 frame numbers")
        p["frames"] = tuple(frame_number(f) for f in frames)
        if p["mode"] == "onion":
            if not p["layer_id"] or len(frames) != 3 or not frames[0] < frames[1] < frames[2]:
                raise CommandError("onion requires layer_id and three increasing frame numbers")
        elif p["mode"] != "sheet":
            raise CommandError("Expected sheet or onion")
        _integer(p["columns"], "columns", 1, 8)
        _integer(p["thumbnail_size"], "thumbnail_size", 32, 1024)
        if p["region"] is not None:
            region = p["region"]
            if not isinstance(region, list) or len(region) != 4 or any(type(v) is not int or v < 0 for v in region):
                raise CommandError("Expected a pixel region [x,y,width,height]")
            preview.validate_dimensions(*region[2:])
            p["region"] = tuple(region)


def _source(node, frame):
    # pixelDataAtTime only accepts exact keys; a held frame has no data of its own.
    for t in range(frame, max(-1, frame - MAX_SCAN), -1):
        if node.hasKeyframeAtTime(t):
            return t
    if frame >= MAX_SCAN:
        raise CommandError("No source key within 4096 frames; inspect an earlier frame")
    return None


def _settings(doc):
    return {"fps": doc.framesPerSecond(), "current_frame": doc.currentTime(),
            "range": [doc.fullClipRangeStartTime(), doc.fullClipRangeEndTime()],
            "playback": [doc.playBackStartTime(), doc.playBackEndTime()]}


def _paint_layers(parent):
    for node in parent.childNodes():
        if node.type() == "paintlayer":
            yield node
        elif node.type() == "grouplayer":
            yield from _paint_layers(node)


def _timeline(executor, doc, p, checkpoint):
    result = _settings(doc)
    start, end = result["range"] if p["start"] is None else (p["start"], p["end"])
    if end - start >= MAX_SCAN:
        raise CommandError("Specify start/end covering at most 4096 frames")
    frame = p["frame"] if p["frame"] is not None else result["current_frame"]
    nodes = [executor.layer(doc, p["layer_id"])] if p["layer_id"] else _paint_layers(doc.rootNode())
    rows = []
    for node in nodes:
        checkpoint()
        if node.type() != "paintlayer":
            raise CommandError("Expected a paint layer")
        row = {"layer_id": _node_id(node), "name": node.name(), "animated": node.animated()}
        if node.animated():
            keys = [t for t in range(start, end + 1) if node.hasKeyframeAtTime(t)]
            source = next((t for t in reversed(keys) if t <= frame), None) if frame <= end else None
            if source is None:
                source = _source(node, min(start - 1, frame) if frame <= end else frame)
            row.update(keyframes=keys, source=source)
            if p['details']:
                with timeline.editing(executor, doc, node, end) as edit:
                    row['details'] = edit.details(keys)
        rows.append(row)
    return {**result, "scan": [start, end], "frame": frame, "layers": rows}


def _seek(doc, frame):
    if doc.currentTime() != frame:
        doc.setCurrentTime(frame)
        doc.waitForDone()
    if doc.currentTime() != frame:
        raise CommandError("Krita did not switch to the requested frame")


def target_frame(executor, layer_id, frame):
    doc = executor.document()
    node = executor.layer(doc, layer_id)
    executor.check_unlocked(node)
    if node.type() != "paintlayer" or not node.visible() or not node.animated():
        raise CommandError("frame requires a visible animated paint layer")
    if frame < doc.fullClipRangeStartTime() or frame > doc.fullClipRangeEndTime():
        raise CommandError("Paint outside clip; inspect get_timeline")
    if not node.hasKeyframeAtTime(frame):
        source = _source(node, frame)
        raise CommandError(f"No keyframe at {frame}; displayed source: {source}. Target an exact key with get_timeline")
    _seek(doc, frame)


def _read_png(path, width, height):
    reader = QImageReader(path)
    if (reader.format() != b"png" or reader.size().width() != width
            or reader.size().height() != height or reader.supportsAnimation()):
        raise CommandError("Expected still PNGs matching the canvas dimensions")
    image = reader.read()
    if image.isNull():
        raise CommandError(f"Cannot decode PNG: {reader.errorString()}")
    if image.colorSpace().isValid():
        from PyQt5.QtGui import QColorSpace
        image.convertToColorSpace(QColorSpace(QColorSpace.SRgb))
    return image.convertToFormat(QImage.Format_ARGB32)


def _track(executor, doc, p, checkpoint):
    files, sheet = p['files'], p['sheet']
    start, end = p['start'], doc.fullClipRangeEndTime()
    links, drawings = [], {}
    if sheet:
        drawings, links, stop = exposures(sheet, start)
        times = list(drawings.values())
        last = stop - 1
        if stop <= end:
            times.append(stop)  # A short exposure sheet ends in transparency.
    else:
        count = len(files) if files else p['count']
        times = [start + i * p['step'] for i in range(count)]
        last = times[-1]
    if last > end or start < doc.fullClipRangeStartTime():
        raise CommandError('Track outside clip; use set_timeline first')
    width, height = doc.width(), doc.height()
    if width * height * (len(drawings) or len(times)) > 64_000_000:
        raise CommandError('Track exceeds 64M input pixels; use fewer drawings')
    images = []
    if files:
        if not proof._srgb(doc):
            raise CommandError('PNG tracks require standard sRGB RGBA/U8')
        for path in files:
            checkpoint()
            images.append(_read_png(path, width, height))
    checkpoint()
    layer = doc.createNode(p['name'], 'paintlayer')
    with timeline.editing(executor, doc, layer, max(last, times[-1]), parent=doc.rootNode()) as edit:
        edit.select_action(times, 'slotAddBlankFrame')
        if not all(layer.hasKeyframeAtTime(t) for t in times):
            raise CommandError('Krita did not create all requested keys')
        for t, image in zip(times, images):
            _seek(doc, t)
            edit.check()
            pixels = image.constBits().asstring(image.sizeInBytes())
            # Background cache renders can temporarily change the paint device's
            # time. Check and write under one image lock, then verify the exact key.
            doc.lock()
            try:
                if doc.currentTime() != t or not layer.setPixelData(pixels, 0, 0, width, height):
                    raise CommandError(f'Cannot write PNG at frame {t}')
                if layer.pixelDataAtTime(0, 0, width, height, t) != pixels:
                    raise CommandError(f'PNG pixels do not match key {t}')
            finally:
                doc.unlock()
        if images:
            doc.refreshProjection()
            doc.waitForDone()
        for source, dest in links:
            edit.copy(source, dest, True)
    if start and layer.hasKeyframeAtTime(0):
        times.insert(0, 0)
    result = {'layer_id': _node_id(layer), 'name': layer.name(), 'keyframes': sorted(times + [t for _, t in links])}
    if sheet:
        result.update(drawings=drawings, end=last)
    return result


def _edit_keys(executor, doc, action, p):
    node = executor.layer(doc, p['layer_id'])
    executor.check_unlocked(node)
    if node.type() != 'paintlayer' or not node.visible() or not node.animated():
        raise CommandError('Expected a visible animated paint layer')
    frames = p['frames'] if action == 'label_frames' else (p['frame'],)
    needed = (p['source'],) if action == 'copy_frame' else frames
    if min(frames + needed) < doc.fullClipRangeStartTime() or max(frames + needed) > doc.fullClipRangeEndTime():
        raise CommandError('Frame outside clip; use set_timeline first')
    for t in needed:
        if not node.hasKeyframeAtTime(t):
            raise CommandError(f'No keyframe at {t}; displayed source: {_source(node, t)}')
    with timeline.editing(executor, doc, node, max(frames + needed)) as edit:
        if action == 'copy_frame':
            edit.copy(p['source'], p['frame'], p['linked'])
        elif action == 'make_unique':
            edit.detach(p['frame'])
        else:
            edit.label(frames, p['label'])
        return {'layer_id': p['layer_id'], 'details': edit.details(frames)}


def _cel(node, source, rect):
    if source is None:
        empty = QImage(rect.size(), QImage.Format_ARGB32)
        empty.fill(Qt.transparent)
        return empty
    pixels = bytes(node.pixelDataAtTime(*rect.getRect(), source))
    if len(pixels) != 4 * rect.width() * rect.height():
        raise CommandError(f"Cannot read raster key {source}")
    return QImage(pixels, rect.width(), rect.height(), QImage.Format_ARGB32).copy()


def _onion(images, width, height):
    onion = QImage(width, height, QImage.Format_ARGB32_Premultiplied)
    onion.fill(Qt.transparent)
    painter = QPainter(onion)
    try:
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        for index, tint in ((0, "#00b5cb"), (2, "#ed445b"), (1, None)):
            image = images(index)
            if tint:
                brush = QPainter(image)
                brush.setCompositionMode(QPainter.CompositionMode_SourceIn)
                brush.fillRect(image.rect(), QColor(tint))
                brush.end()
            painter.setOpacity(0.45 if tint else 1.0)
            painter.drawImage(onion.rect(), image)
    finally:
        painter.end()
    return onion


def _review(executor, doc, p, checkpoint):
    frames = p["frames"]
    if any(f < doc.fullClipRangeStartTime() or f > doc.fullClipRangeEndTime() for f in frames):
        raise CommandError("Review outside clip; inspect get_timeline")
    rect = QRect(*(p["region"] or (0, 0, doc.width(), doc.height())))
    preview.validate_dimensions(rect.width(), rect.height())
    if not QRect(0, 0, doc.width(), doc.height()).contains(rect):
        raise CommandError("Review region outside canvas")
    node = executor.layer(doc, p["layer_id"]) if p["layer_id"] else None
    if node and (node.type() != "paintlayer" or not node.animated()):
        raise CommandError("Expected an animated paint layer; omit layer_id for the composite")
    if not proof._srgb(node or doc):
        raise CommandError("Frame review requires standard sRGB RGBA/U8")
    result = {"frames": list(frames), "region": list(rect.getRect()), "mode": p["mode"]}
    if node:
        result["sources"] = [_source(node, f) for f in frames]
    # Timeline changes carry undo history. Never scrub the live document for a proof.
    copy = None if node else doc.clone()
    if not node and not copy:
        raise CommandError("Cannot clone document for review")

    def image(index):
        checkpoint()
        if node:
            return _cel(node, result["sources"][index], rect)
        _seek(copy, frames[index])
        return proof._projection(copy.rootNode(), rect)

    factor = min(1, p["thumbnail_size"] / max(rect.width(), rect.height()))
    w, h = max(1, round(rect.width() * factor)), max(1, round(rect.height() * factor))
    if p["mode"] == "onion":
        picture = _onion(image, w, h)
    else:
        layout = proof._layout(len(frames), p["columns"], w, h, True)
        result["columns"] = layout[0]
        tiles = ((image(i), QRect(0, 0, rect.width(), rect.height()), w, h, f"F{f}")
                 for i, f in enumerate(frames))
        picture = proof._sheet(layout, tiles, False)
    if max(picture.width(), picture.height()) > 1536:
        picture = picture.scaled(1536, 1536, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return {**result, **preview._encode(picture)}


def execute(executor, action, p, checkpoint):
    doc = executor.document()
    if action == "get_timeline":
        return _timeline(executor, doc, p, checkpoint)
    if action == "create_track":
        return _track(executor, doc, p, checkpoint)
    if action in ('copy_frame', 'label_frames', 'make_unique'):
        return _edit_keys(executor, doc, action, p)
    if action in ('get_curve', 'set_curve'):
        return timeline.curve(executor, doc, p, action == 'set_curve')
    if action == "review_frames":
        if p['layer_id']:
            return _review(executor, doc, p, checkpoint)
        from .playback import clean_projection
        with clean_projection(executor):
            return _review(executor, doc, p, checkpoint)
    if action == "seek":
        _seek(doc, p["frame"])
    else:
        if p["fps"] is not None:
            doc.setFramesPerSecond(p["fps"])
        if p["start"] is not None:
            if p["start"] > doc.fullClipRangeEndTime():
                doc.setFullClipRangeEndTime(p["end"])
            doc.setFullClipRangeStartTime(p["start"])
            doc.setFullClipRangeEndTime(p["end"])
            # libkis takes an exclusive stop; playBackEndTime returns the inclusive end.
            doc.setPlayBackRange(p["start"], p["end"] + 1)
        doc.waitForDone()
        doc.setModified(True)
    return _settings(doc)
