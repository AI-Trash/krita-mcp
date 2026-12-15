"""Narrow adapter for Krita's native timeline and animation curves dockers."""
from contextlib import contextmanager
import struct

from PyQt5.QtCore import (QCoreApplication, QEvent, QItemSelection, QItemSelectionModel,
                          QMetaObject, QSignalBlocker, Qt)
from PyQt5.QtWidgets import QAbstractItemView, QDockWidget, QTableView

from .bridge import CommandError
from .commands import _node_id


# ItemDataRole in KisTimeBasedItemModel, KisAnimTimelineFramesModel and KisAnimCurvesModel.
_CLONES = Qt.UserRole + 104
_RASTER = Qt.UserRole + 105
_SPECIAL = Qt.UserRole + 106
_ACTIVE = Qt.UserRole + 112
_LABEL = _ACTIVE + 4
_VALUE = _ACTIVE + 101
_INTERPOLATION = _VALUE + 1
_NEXT = _VALUE + 8
_CHANNEL = _VALUE + 9
_MODES = ('hold', 'linear', 'bezier')
CHANNELS = {'opacity': 'opacity', 'x': 'transform_pos_x', 'y': 'transform_pos_y',
            'scale_x': 'transform_scale_x', 'scale_y': 'transform_scale_y',
            'rotation': 'transform_rotation_z', 'rotation_x': 'transform_rotation_x',
            'rotation_y': 'transform_rotation_y', 'shear_x': 'transform_shear_x', 'shear_y': 'transform_shear_y'}


def _widget(parent, kind, name):
    for widget in parent.findChildren(kind):
        if widget.metaObject().className() == name:
            return widget
    raise CommandError(f"Krita animation docker unavailable: {name}")


def _invoke(widget, slot):
    if widget.metaObject().indexOfSlot((slot + '()').encode()) < 0:
        raise CommandError(f"This Krita version lacks {slot}")
    QMetaObject.invokeMethod(widget, slot, Qt.DirectConnection)


def _columns(doc, model, last):
    # Krita 5.3 uses the playback end as the hidden model's column count.
    if last >= model.columnCount():
        doc.setPlayBackRange(0, last + 2)
        _invoke(model, 'slotPlaybackRangeChanged')
        if last >= model.columnCount():
            raise CommandError("Frame unavailable in Krita's timeline")


@contextmanager
def editing(executor, doc, layer, last, *, parent=None):
    """Temporarily address one node. Only a new, unfinished node can be removed."""
    from .animation import _seek
    view, previous, frame = executor.view(), doc.activeNode(), doc.currentTime()
    window = executor.app.activeWindow().qwindow()
    table = _widget(window, QTableView, 'KisAnimTimelineFramesView')
    model, selection = table.model(), table.selectionModel()
    if model is None or selection is None:
        raise CommandError('Animation Timeline is not connected to this canvas')
    playback = doc.playBackStartTime(), doc.playBackEndTime()
    # QModelIndexes of an unpinned row expire when focus changes.
    saved = [(r.top(), r.left(), r.bottom(), r.right()) for r in selection.selection()]
    if parent is not None:
        executor.attach(doc, layer, parent, None)
    complete = False
    try:
        executor.check_focus(doc, view, (previous, layer))
        if doc.activeNode() != layer:
            doc.setActiveNode(layer)
            doc.waitForDone()
        executor.check_focus(doc, view, (layer,))
        _columns(doc, model, last)
        rows = [r for r in range(model.rowCount()) if model.index(r, 0).data(_ACTIVE) is True]
        if len(rows) != 1 or model.headerData(rows[0], Qt.Vertical, Qt.ToolTipRole) != layer.name():
            raise CommandError('Cannot isolate the active timeline row')
        yield Timeline(table, rows[0], doc, layer, view, executor)
        complete = True
    finally:
        executor.check_focus(doc, view, (previous, layer))
        _seek(doc, frame)
        if previous is not None and doc.activeNode() != previous:
            doc.setActiveNode(previous)
            doc.waitForDone()
        executor.check_focus(doc, view, (previous,))
        if not complete and parent is not None:
            layer.remove()
            doc.waitForDone()
        restored = QItemSelection()
        for top, left, bottom, right in saved:
            restored.select(model.index(top, left), model.index(bottom, right))
        selection.select(restored, QItemSelectionModel.ClearAndSelect)
        if playback != (doc.playBackStartTime(), doc.playBackEndTime()):
            doc.setPlayBackRange(playback[0], playback[1] + 1)


class Timeline:
    def __init__(self, table, row, doc, layer, view, executor):
        self.table, self.row, self.model = table, row, table.model()
        self.doc, self.layer, self.view, self.executor = doc, layer, view, executor

    def check(self):
        self.executor.check_focus(self.doc, self.view, (self.layer,))
        if self.model.index(self.row, 0).data(_ACTIVE) is not True:
            raise CommandError('Active timeline row changed')

    def index(self, frame):
        index = self.model.index(self.row, frame)
        if not index.isValid():
            raise CommandError(f'Frame {frame} unavailable in the Animation Timeline')
        return index

    def select_action(self, times, slot):
        selection = self.table.selectionModel()
        cells = QItemSelection()
        for t in times:
            index = self.index(t)
            cells.select(index, index)
        # Never send a temporary selection to the playback-range timer.
        with QSignalBlocker(selection):
            selection.select(cells, QItemSelectionModel.ClearAndSelect)
        self.check()
        if {(i.row(), i.column()) for i in selection.selectedIndexes()} != {(self.row, t) for t in times}:
            raise CommandError('Cannot isolate the selected animation keys')
        _invoke(self.table, slot)
        self.doc.waitForDone()
        self.check()

    def copy(self, source, target, linked):
        self.check()
        src, dst = self.index(source), self.index(target)
        if not src.data(_RASTER) or not self.layer.hasKeyframeAtTime(source):
            raise CommandError(f'Expected an exact source key at {source}')
        if dst.data(_RASTER) or self.layer.hasKeyframeAtTime(target):
            raise CommandError(f'Existing key at {target}; choose an empty frame')
        # The native drag moves every channel. Never copy or replace scalar keys.
        if src.data(_SPECIAL) or dst.data(_SPECIAL):
            raise CommandError('Source or destination contains a curve key')
        # mimeData anchors the drag to the user's last click. Rebase only the
        # four coordinates of a verified single-cell drag, never the clipboard.
        mime = self.model.mimeData([src])
        kind = 'application/x-krita-frame'
        data = bytearray(mime.data(kind))
        if (len(data) != 64 or data[4:20] != bytes(self.doc.rootNode().uniqueId().toRfc4122())
                or data[44:60] != bytes(self.layer.uniqueId().toRfc4122())
                or struct.unpack_from('>i', data, 20)[0] != 1 or data[60:] != bytes(4)):
            raise CommandError('Unsupported Krita frame transfer format')
        struct.pack_into('>iiii', data, 24, self.row, source, 0, 0)
        mime.setData(kind, bytes(data))
        mode = Qt.LinkAction if linked else Qt.CopyAction
        if not self.model.dropMimeData(mime, mode, -1, -1, dst):
            raise CommandError('Krita rejected the frame transfer')
        self.doc.waitForDone()
        self.check()
        if (not self.layer.hasKeyframeAtTime(target) or not self.layer.hasKeyframeAtTime(source)
                or bool(self.index(target).data(_CLONES)) != linked):
            raise CommandError('Cannot verify frame transfer; inspect get_timeline with details')

    def details(self, times):
        return [[t, self.index(t).data(_LABEL) or 0, self.index(t).data(_CLONES)] for t in times]

    def label(self, times, label):
        for t in times:
            index = self.index(t)
            # Krita's label setter falls through and returns false. Read back the role.
            self.model.setData(index, label, _LABEL)
            if (index.data(_LABEL) or 0) != label:
                raise CommandError(f'Cannot verify key color at {t}')
        self.doc.setModified(True)
        self.table.viewport().update()

    def detach(self, frame):
        if not self.index(frame).data(_CLONES):
            raise CommandError(f'Key {frame} is already independent')
        self.select_action([frame], 'slotMakeClonesUnique')
        if not self.layer.hasKeyframeAtTime(frame) or self.index(frame).data(_CLONES):
            raise CommandError('Krita could not unlink the selected key')


def _curve_row(model, channel):
    return next((r for r in range(model.rowCount()) if model.index(r, 0).data(_CHANNEL) == channel), None)


def _curve_target(doc, node, channel, writing):
    if channel == 'opacity':
        if node.type() not in ('paintlayer', 'grouplayer'):
            raise CommandError('Opacity targets a paint or group layer')
        return node, None
    if node.type() == 'transformmask':
        return node, None
    if node.type() not in ('paintlayer', 'grouplayer'):
        raise CommandError('Transform curves require a layer or transform mask')
    masks = [n for n in node.childNodes() if n.type() == 'transformmask']
    if len(masks) > 1:
        raise CommandError('Several transform masks; specify the intended mask layer_id')
    if masks:
        return masks[0], None
    if not writing:
        raise CommandError('This layer has no transform mask')
    return doc.createTransformMask('Motion'), node


def curve(executor, doc, p, writing):
    from .animation import _seek
    name = p['channel']
    channel = CHANNELS[name]
    keys = p['keys'] if writing else ()
    frame = doc.currentTime() if writing or p['frame'] is None else p['frame']
    if keys and (keys[0][0] < doc.fullClipRangeStartTime() or keys[-1][0] > doc.fullClipRangeEndTime()):
        raise CommandError('Curve keys outside clip; use set_timeline first')
    node = executor.layer(doc, p['layer_id'])
    if writing:
        executor.check_unlocked(node)
    target, parent = _curve_target(doc, node, channel, writing)
    if writing:
        executor.check_unlocked(target)
    window = executor.app.activeWindow().qwindow()
    docker = _widget(window, QDockWidget, 'KisAnimCurvesDocker')
    model = _widget(docker, QAbstractItemView, 'KisAnimCurvesView').model()
    if model is None:
        raise CommandError('Animation Curves is not connected to the canvas')
    last = max(frame, keys[-1][0]) if keys else frame
    scale = 100 if name == 'opacity' else 1
    with editing(executor, doc, target, last, parent=parent) as timeline:
        _columns(doc, model, last)
        QCoreApplication.sendPostedEvents(None, QEvent.MetaCall)
        timeline.check()
        row = _curve_row(model, channel)
        if row is None and writing:
            _seek(doc, keys[0][0])
            timeline.check()
            _invoke(docker, 'slotAddOpacityKey' if name == 'opacity' else 'slotAddAllEnabledKeys')
            doc.waitForDone()
            # Channel creation posts the curve rows back to the GUI thread.
            QCoreApplication.sendPostedEvents(None, QEvent.MetaCall)
            timeline.check()
            row = _curve_row(model, channel)
        if row is None:
            raise CommandError(f'No native {name} curve on this layer')
        result = {'layer_id': _node_id(target), 'channel': name}
        if writing:
            mode = _MODES.index(p['interpolation'])
            for t, value in keys:
                index = model.index(row, t)
                if (not index.isValid() or index.data(_CHANNEL) != channel
                        or not model.setData(index, value * scale, _VALUE)
                        or not model.setData(index, mode, _INTERPOLATION)
                        or index.data(_INTERPOLATION) != mode):
                    raise CommandError(f'Cannot set {name} at frame {t}')
            doc.refreshProjection()
            doc.waitForDone()
            return {**result, 'keyframes': [k[0] for k in keys]}
        sampled = model.index(row, frame).data(_VALUE)
        found = []
        time = 0
        while time is not None:
            _columns(doc, model, time)
            index = model.index(row, time)
            mode = index.data(_INTERPOLATION)
            if mode is not None:
                found.append([time, index.data(_VALUE) / scale, _MODES[mode]])
            following = index.data(_NEXT)
            if following is not None and (following <= time or len(found) >= 4096):
                raise CommandError('Cannot enumerate more than 4096 ordered curve keys')
            time = following
        return {**result, 'frame': frame, 'value': sampled / scale, 'keys': found}
