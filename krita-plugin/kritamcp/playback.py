"""Bounded access to Krita's own transport and onion skin dockers."""
from contextlib import contextmanager

from PyQt5.QtCore import (QEvent, QItemSelection, QItemSelectionModel, QMimeData,
                          QPoint, QPointF, QRect, QSignalBlocker, Qt)
from PyQt5.QtGui import QColor, QDragEnterEvent, QDropEvent, QImage, QMouseEvent, QPainter
from PyQt5.QtWidgets import (QAbstractButton, QAbstractSlider, QApplication, QDockWidget,
                             QSpinBox, QTableView, QWidget)

from . import animation, timeline
from .bridge import CommandError
from .compiler import text


_COLORS = {'past_color': ('btnBackwardColor', 'onionSkinTintColorBackward', '255,0,0'),
           # The spelling of the forward key is part of Krita's own configuration.
           'future_color': ('btnForwardColor', 'oninSkinTintColorForward', '0,255,0')}


def validate_range(p):
    start, end = p['start'], p['end']
    if (start is None) != (end is None):
        raise CommandError('Supply both start and end')
    if start is not None and animation.frame_number(start) > animation.frame_number(end):
        raise CommandError('Expected start <= end')


def validate(action, p):
    if action == 'keyframe':
        text(p['layer_id'], 'layer_id')
        if p['direction'] not in ('previous', 'next'):
            raise CommandError('Expected previous or next')
        return
    if action == 'playback':
        validate_range(p)
        if p['operation'] not in ('status', 'play', 'pause', 'stop'):
            raise CommandError('Expected status, play, pause or stop')
        if p['speed_percent'] is not None:
            animation._integer(p['speed_percent'], 'speed_percent', 25, 200)
        if p['drop_frames'] is not None and type(p['drop_frames']) is not bool:
            raise CommandError('drop_frames must be boolean')
        return
    if p['layer_id'] is not None:
        text(p['layer_id'], 'layer_id')
    if p['enabled'] is not None and not p['layer_id']:
        raise CommandError('enabled requires a layer_id')
    for name in ('master', 'enabled'):
        if p[name] is not None and type(p[name]) is not bool:
            raise CommandError(f'{name} must be boolean')
    for side in ('before', 'after'):
        values = p[side]
        if values is not None:
            if not isinstance(values, list) or len(values) > 10:
                raise CommandError(f'{side} expects at most 10 opacity percentages')
            p[side] = tuple(animation._integer(v, side, 0, 100) for v in values)
    if p['tint'] is not None:
        animation._integer(p['tint'], 'tint', 0, 100)
    for key in _COLORS:
        if p[key] is not None:
            value = text(p[key], key)
            if len(value) != 7 or not value.startswith('#') or not QColor(value).isValid():
                raise CommandError(f'{key} must be #RRGGBB')


def _navigate(doc, layer, direction):
    if layer.type() != 'paintlayer' or not layer.animated():
        raise CommandError('Expected an animated paint layer')
    start, end, now = doc.fullClipRangeStartTime(), doc.fullClipRangeEndTime(), doc.currentTime()
    times = (range(min(end, now - 1), start - 1, -1) if direction == 'previous'
             else range(max(start, now + 1), end + 1))
    for t in times:
        if layer.hasKeyframeAtTime(t):
            animation._seek(doc, t)
            return {'current_frame': t, 'found': True}
    return {'current_frame': now, 'found': False}


def _playing(app, transport):
    # Krita's toggle action is not checkable. The native play/pause button
    # always displays the opposite action. Match theme icons, not translations.
    icons = {app.icon('animation_play').cacheKey(): False, app.icon('animation_pause').cacheKey(): True}
    matches = [icons[b.icon().cacheKey()] for b in transport.findChildren(QAbstractButton)
               if b.icon().cacheKey() in icons]
    if len(icons) != 2 or len(matches) != 1:
        raise CommandError('Cannot read native play/pause state')
    return matches[0]


def _set_range(docker, doc, start, end):
    if start < doc.fullClipRangeStartTime() or end > doc.fullClipRangeEndTime():
        raise CommandError('Playback must lie inside the document clip')
    # A pending timeline selection change otherwise overwrites the range on play.
    table = timeline._widget(docker, QTableView, 'KisAnimTimelineFramesView')
    model = table.model()
    row = table.currentIndex().row()
    if row < 0:
        row = 0
    if model is None or row >= model.rowCount():
        raise CommandError('Select a layer in the timeline before setting a loop')
    timeline._columns(doc, model, end)
    if not start <= doc.currentTime() <= end:
        animation._seek(doc, start)
    cells = QItemSelection(model.index(row, start), model.index(row, end))
    with QSignalBlocker(table.selectionModel()):
        table.selectionModel().select(cells, QItemSelectionModel.ClearAndSelect)
    doc.setPlayBackRange(start, end + 1)
    if (doc.playBackStartTime(), doc.playBackEndTime()) != (start, end):
        raise CommandError('Krita did not accept the playback range')


def _playback(executor, doc, p):
    app = executor.app
    docker = timeline._widget(app.activeWindow().qwindow(), QDockWidget, 'KisAnimTimelineDocker')
    transport = timeline._widget(docker, QWidget, 'KisTransportControls')
    speed = next((q for q in docker.findChildren(QWidget) if q.metaObject().className() == 'KisSliderSpinBox'
                  and q.property('minimum') == 25 and q.property('maximum') == 200), None)
    register = next((q for q in docker.findChildren(QSpinBox) if q.prefix().strip() == '#'), None)
    drop = app.action('drop_frames')
    if speed is None or register is None or not drop or not drop.isCheckable():
        raise CommandError('Native timeline preview controls unavailable')
    playing = _playing(app, transport)
    op = p['operation']
    if p['start'] is not None:
        if playing:
            raise CommandError('Pause before changing the playback range')
        _set_range(docker, doc, p['start'], p['end'])
    if p['speed_percent'] is not None:
        speed.setProperty('value', p['speed_percent'])
    if p['drop_frames'] is not None and drop.isChecked() != p['drop_frames']:
        drop.trigger()
    if op == 'stop' or (op == 'play' and not playing) or (op == 'pause' and playing):
        action = app.action('stop_playback' if op == 'stop' else 'toggle_playback')
        if not action or not action.isEnabled():
            raise CommandError('Krita playback is unavailable on this canvas')
        action.trigger()
        if op != 'play':
            doc.waitForDone()
        playing = _playing(app, transport)
        if playing != (op == 'play'):
            raise CommandError(f'Krita could not {op} playback')
    result = animation._settings(doc)
    if playing:
        result['current_frame'] = register.value()
    return {**result, 'playing': playing, 'speed_percent': speed.property('value'), 'drop_frames': drop.isChecked()}


def _bulb(app, header, row):
    # Python cannot unpack KisBaseNode::PropertyList. Paint just the native
    # header into memory and require an exact on/off icon match before acting.
    viewport = header.viewport()
    header.ensurePolished()
    viewport.ensurePolished()
    if not header.isVisible():
        # Resolve the hidden docker layout before measuring the icon slot.
        viewport.render(QImage(1, 1, QImage.Format_ARGB32))
    buffer = QImage(viewport.size(), QImage.Format_ARGB32)
    viewport.render(buffer)
    y = header.sectionViewportPosition(row) + (header.sectionSize(row) - 16) // 2
    rect = QRect(viewport.width() - 18, y, 16, 16)
    if (not buffer.rect().contains(rect) or rect.left() < header.sectionSize(row)
            or header.logicalIndexAt(rect.center().y()) != row):
        raise CommandError('Animation layer switch is outside the visible timeline rows')
    actual = buffer.copy(rect)
    matches = []
    for enabled, name in ((True, 'onionOn'), (False, 'onionOff')):
        icon = app.icon(name)
        if icon.isNull():
            continue
        sample = QImage(16, 16, QImage.Format_ARGB32)
        sample.fill(buffer.pixelColor(rect.left() - 1, rect.center().y()))
        painter = QPainter(sample)
        painter.setOpacity(1 if enabled else .35)
        icon.paint(painter, sample.rect())
        painter.end()
        if sample == actual:
            matches.append(enabled)
    if len(matches) != 1:
        raise CommandError('Cannot identify the native onion-skin switch on this layer')
    return matches[0], rect.center()


def _layer_switch(executor, doc, p):
    layer = executor.layer(doc, p['layer_id'])
    if layer.type() != 'paintlayer' or not layer.animated():
        raise CommandError('Onion skins require an animated paint layer')
    with timeline.editing(executor, doc, layer, 0) as edit:
        header = edit.table.verticalHeader()
        enabled, point = _bulb(executor.app, header, edit.row)
        if p['enabled'] is not None and enabled != p['enabled']:
            executor.check_unlocked(layer)
            edit.check()
            event = QMouseEvent(QEvent.MouseButtonPress, QPointF(point), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            QApplication.sendEvent(header.viewport(), event)
            doc.waitForDone()
            edit.check()
            enabled, _ = _bulb(executor.app, header, edit.row)
            if enabled != p['enabled']:
                raise CommandError('Krita declined onion skins; check layer background transparency')
        return enabled


@contextmanager
def clean_projection(executor):
    """Krita clones retain layer lightbulbs. Suppress guides only while projecting."""
    window = executor.app.activeWindow().qwindow()
    docker = timeline._widget(window, QDockWidget, 'KisOnionSkinsDocker')
    switch = next((b for b in docker.findChildren(QAbstractButton)
                   if b.parent().metaObject().className() == 'KisEqualizerColumn' and b.text() == '0'), None)
    if switch is None:
        raise CommandError('Cannot isolate artwork from onion skins')
    if not switch.isChecked():
        yield
        return
    # Avoid deferred equalizer events after the caller has restored the GUI.
    with QSignalBlocker(switch):
        switch.setChecked(False)
        try:
            timeline._invoke(docker, 'changed')
            yield
        finally:
            switch.setChecked(True)
            timeline._invoke(docker, 'changed')


def _color(app, name):
    _, setting, default = _COLORS[name]
    rgb = app.readSetting('', setting, default).split(',')
    return QColor(*map(int, rgb[:3])).name()


def _set_color(button, value):
    # KoColor is opaque to PyQt. Use the button's own in-process color drop.
    mime = QMimeData()
    mime.setColorData(QColor(value))
    event = QDragEnterEvent(QPoint(2, 2), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(button, event)
    if not event.isAccepted():
        raise CommandError('Onion tint control unavailable')
    drop = QDropEvent(QPointF(2, 2), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(button, drop)


def _onion(executor, doc, p):
    app = executor.app
    docker = timeline._widget(app.activeWindow().qwindow(), QDockWidget, 'KisOnionSkinsDocker')
    columns = {}
    for button in docker.findChildren(QAbstractButton):
        if button.parent().metaObject().className() == 'KisEqualizerColumn':
            columns[int(button.text())] = (button, button.parent().findChild(QAbstractSlider))
    tint = docker.findChild(QWidget, 'doubleTintFactor')
    if set(columns) != set(range(-10, 11)) or tint is None:
        raise CommandError('Native onion controls unavailable')
    result = {}
    if p['layer_id'] is not None:
        result.update(layer_id=p['layer_id'], enabled=_layer_switch(executor, doc, p))
    if p['master'] is not None:
        columns[0][0].setChecked(p['master'])
    for side, sign in (('before', -1), ('after', 1)):
        values = p[side]
        active = []
        for i in range(1, 11):
            button, slider = columns[sign * i]
            if values is not None:
                if i <= len(values):
                    slider.setValue(values[i - 1])
                button.setChecked(i <= len(values) and values[i - 1] > 0)
            active.append(slider.value() if button.isChecked() else 0)
        while active and not active[-1]:
            active.pop()
        result[side] = active
    if p['tint'] is not None:
        tint.setProperty('value', p['tint'])
    for name, (button, _, _) in _COLORS.items():
        if p[name] is not None:
            _set_color(docker.findChild(QWidget, button), p[name])
    if any(p[k] is not None for k in ('before', 'after', 'master', 'tint', *_COLORS)):
        timeline._invoke(docker, 'changed')
    result.update(master=columns[0][0].isChecked(), tint=tint.property('value'))
    for name in _COLORS:
        result[name] = _color(app, name)
        if p[name] and result[name] != p[name].lower():
            raise CommandError(f'Cannot verify {name}')
    return result


def execute(executor, action, p):
    # Waiting for strokes emits sigStrokeEndRequested, which cancels playback.
    doc = executor.document(wait=action != 'playback')
    if action == 'playback':
        return _playback(executor, doc, p)
    if action == 'keyframe':
        return _navigate(doc, executor.layer(doc, p['layer_id']), p['direction'])
    return _onion(executor, doc, p)
