from __future__ import annotations

from dataclasses import FrozenInstanceError
from concurrent.futures import ThreadPoolExecutor
import importlib
import http.client
import json
from pathlib import Path
import sys
import tempfile
from threading import Event, Thread
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from PyQt5.QtCore import QByteArray, QPoint, QRect
from PyQt5.QtGui import QColor

STANDARD_SRGB = "sRGB-elle-V2-srgbtrc.icc"
LINEAR_PROFILE = "linear-test.icc"


class ManagedColorDouble:
    def __init__(self, model, depth, profile):
        self.model, self.depth, self.profile = model, depth, profile
        self.values = [0, 0, 0, 0]
        self.conversions = []

    def colorModel(self):
        return self.model

    def colorDepth(self):
        return self.depth

    def colorProfile(self):
        return self.profile

    def components(self):
        return list(self.values)

    def setComponents(self, values):
        self.values = list(values)

    def componentsOrdered(self):
        if self.model == "RGBA" and self.depth == "U8":
            blue, green, red, alpha = self.values
            return [red, green, blue, alpha]
        return list(self.values)

    def setColorSpace(self, model, depth, profile):
        if self.model == "CMYKA":
            cyan, magenta, yellow, black, alpha = self.values
            red, green, blue = ((1 - value) * (1 - black) for value in (cyan, magenta, yellow))
        else:
            red, green, blue, alpha = self.componentsOrdered()
        self.conversions.append((self.model, self.depth, self.profile, model, depth, profile))
        if self.profile == LINEAR_PROFILE and profile == STANDARD_SRGB:
            red, green, blue = (value ** .5 for value in (red, green, blue))
        elif self.profile == STANDARD_SRGB and profile == LINEAR_PROFILE:
            red, green, blue = (value ** 2 for value in (red, green, blue))
        self.values = [blue, green, red, alpha] if model == "RGBA" and depth == "U8" else [red, green, blue, alpha]
        self.model, self.depth, self.profile = model, depth, profile
        return True

    def colorForCanvas(self, canvas):
        return QColor.fromRgbF(*self.componentsOrdered())

    @staticmethod
    def fromQColor(color, canvas):
        if canvas is not None:
            red, green, blue, alpha = color.getRgb()
            return QColor(round(red ** 2 / 255), round(green ** 2 / 255), round(blue ** 2 / 255), alpha)
        return QColor(color)


class SelectionDouble:
    def x(self):
        return self.region[0]

    def y(self):
        return self.region[1]

    def width(self):
        return self.region[2]

    def height(self):
        return self.region[3]

    def __init__(self):
        self.region = (0, 0, 0, 0)
        self.data = b""
        self.reads = []

    def setPixelData(self, data, x, y, width, height):
        self.region = (x, y, width, height)
        self.data = bytes(data)

    def pixelData(self, x, y, width, height):
        self.reads.append((x, y, width, height))
        left, top, columns, rows = self.region
        return QByteArray(bytes(self.data[(vertical - top) * columns + horizontal - left]
                               if left <= horizontal < left + columns and top <= vertical < top + rows else 0
                               for vertical in range(y, y + height) for horizontal in range(x, x + width)))


PACKAGE = "kritamcp_command_tests"
package = ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "krita-plugin" / "kritamcp")]
sys.modules[PACKAGE] = package
krita_double = ModuleType("krita")
krita_double.InfoObject = lambda: None
krita_double.Selection = SelectionDouble
krita_double.ManagedColor = ManagedColorDouble
original_krita = sys.modules.get("krita")
sys.modules["krita"] = krita_double
importlib.import_module(PACKAGE + ".studio")
try:
    compiler = importlib.import_module(PACKAGE + ".compiler")
    jobs = importlib.import_module(PACKAGE + ".contract_gen").JOB_ACTIONS
    commands = importlib.import_module(PACKAGE + ".commands")
finally:
    if original_krita is None:
        sys.modules.pop("krita")
    else:
        sys.modules["krita"] = original_krita
bridge = importlib.import_module(PACKAGE + ".bridge")


class ViewDouble:
    def __init__(self, document=None):
        self.document_ref = document
        self.foreground = QColor("blue")
        self.size = 12
        self.opacity = .6
        self.flow, self.rotation, self.eraser = 1, 0, False
        self.mode = "normal"
        self.preset = SimpleNamespace(name=lambda: "Basic")

    def currentBlendingMode(self):
        return self.mode

    def setCurrentBlendingMode(self, value):
        self.mode = value
        self.eraser = False

    def foregroundColor(self):
        snapshot = ManagedColorDouble("RGBA", "U8", STANDARD_SRGB)
        red, green, blue, alpha = self.foreground.getRgbF()
        snapshot.setComponents([blue, green, red, alpha])
        return snapshot

    def setForeGroundColor(self, color):
        self.eraser = False
        self.foreground = QColor(color.colorForCanvas(None)) if hasattr(color, "colorForCanvas") else QColor(color)

    def brushSize(self):
        return self.size

    def setBrushSize(self, value):
        self.size = value

    def paintingOpacity(self):
        return self.opacity

    def setPaintingOpacity(self, value):
        self.opacity = value

    def paintingFlow(self):
        return self.flow

    def setPaintingFlow(self, value):
        self.flow = value

    def brushRotation(self):
        return self.rotation

    def setBrushRotation(self, value):
        self.rotation = value

    def eraserMode(self):
        return self.eraser

    def setEraserMode(self, value):
        self.eraser = value

    def currentBrushPreset(self):
        return self.preset

    def setCurrentBrushPreset(self, preset):
        self.preset = preset

    def canvas(self):
        return None

    def document(self):
        return self.document_ref


class NodeDouble:
    def __init__(self, document, name, uid, kind="paintlayer"):
        self.document = document
        self.label, self.uid, self.kind = name, uid, kind
        self.parent = None
        self.children = []
        self.alpha = False
        self.shown = True
        self.lock = False
        self.blend = "normal"
        self.opacity_value = 255
        self.calls = []
        self.fail_paint = False
        self.region = (0, 0, 0, 0)
        self.pixels = b""
        self.depth = "U8"
        self.model = "RGBA"
        self.profile = document.colorProfile()
        self.write_profiles = []

    def uniqueId(self):
        return self

    def toString(self):
        return self.uid

    def type(self):
        return self.kind

    def name(self):
        return self.label

    def setName(self, name):
        self.label = name

    def parentNode(self):
        return self.parent

    def childNodes(self):
        return list(self.children)

    def duplicate(self):
        copy = self.document.createNode(self.label, self.kind)
        for child in self.children:
            copy.addChildNode(child.duplicate(), None)
        return copy

    def addChildNode(self, node, above):
        if node.parent is not None:
            raise AssertionError("Test attachment must use a detached node")
        index = self.children.index(above) + 1 if above else len(self.children)
        self.children.insert(index, node)
        node.parent = self
        self.document.events.append(("attach", node.uid, above.uid if above else None))
        if self.document.auto_activate:
            self.document.pending_activation = node
        return True

    def remove(self):
        if self.parent is None:
            return False
        parent = self.parent
        index = parent.children.index(self)
        parent.children.remove(self)
        self.parent = None
        self.document.events.append(("remove", self.uid))
        active = self.document.active
        while active is not None and active != self:
            active = active.parent
        if active == self:
            self.document.active = (parent.children[max(0, index - 1)] if parent.children else
                                    parent if parent != self.document.root else None)
        return True

    def mergeDown(self):
        if self.parent is None:
            return None
        parent = self.parent
        index = parent.children.index(self)
        if index == 0:
            return None
        lower = parent.children[index - 1]
        merged = self.document.createNode("Merged", "paintlayer")
        merged.parent = parent
        parent.children[index - 1:index + 1] = [merged]
        self.parent = lower.parent = None
        self.document.active = merged
        self.document.events.append(("merge", self.uid, lower.uid, merged.uid))
        return None

    def setPixelData(self, pixels, x, y, width, height):
        if self.parent is not None:
            raise AssertionError("Attached raw write corrupts native history")
        self.region, self.pixels = (x, y, width, height), bytes(pixels)
        self.write_profiles.append(self.profile)
        self.document.events.append(("detached_write", self.uid))
        return True

    def pixelData(self, x, y, width, height):
        left, top, columns, rows = self.region
        data = bytearray()
        for vertical in range(y, y + height):
            for horizontal in range(x, x + width):
                index = ((vertical - top) * columns + horizontal - left) * 4
                data.extend(self.pixels[index:index + 4] if left <= horizontal < left + columns and top <= vertical < top + rows else b"\0" * 4)
        return QByteArray(bytes(data))

    def projectionPixelData(self, *args):
        return self.pixelData(*args)

    def bounds(self):
        return QRect(*self.region)

    def colorModel(self):
        return self.model

    def colorDepth(self):
        return self.depth

    def colorProfile(self):
        return self.profile

    def setColorSpace(self, model, depth, profile):
        if self.parent is not None:
            raise AssertionError("ICC conversion must remain detached")
        self.document.events.append(("convert", self.uid, self.profile, profile, bool(self.pixels)))
        if profile in self.document.app.node_conversion_failures:
            return False
        converted = bytearray()
        for offset in range(0, len(self.pixels), 4):
            managed = ManagedColorDouble(self.model, self.depth, self.profile)
            managed.setComponents(value / 255 for value in self.pixels[offset:offset + 4])
            managed.setColorSpace(model, depth, profile)
            converted.extend(max(0, min(255, round(value * 255))) for value in managed.components())
        self.pixels = bytes(converted)
        self.model, self.depth, self.profile = model, depth, profile
        return True

    def alphaLocked(self):
        return self.alpha

    def setAlphaLocked(self, value):
        self.alpha = value

    def visible(self):
        return self.shown

    def setVisible(self, value):
        self.shown = value

    def locked(self):
        return self.lock

    def setLocked(self, value):
        self.lock = value

    def setInheritAlpha(self, value):
        self.inherit = value

    def inheritAlpha(self):
        return getattr(self, "inherit", False)

    def setBlendingMode(self, value):
        self.blend = value

    def blendingMode(self):
        return self.blend

    def setOpacity(self, value):
        self.opacity_value = value

    def opacity(self):
        return self.opacity_value

    def paintPath(self, path, stroke, fill):
        self.calls.append(("path", path, stroke, fill, self.alpha, self.document.app.view.size,
                           self.document.app.view.opacity, self.document.app.view.foreground.getRgb()))
        if self.fail_paint:
            raise RuntimeError("Native paint failed")

    def paintLine(self, first, second, start_pressure, end_pressure, stroke):
        self.calls.append(("line", first, second, start_pressure, end_pressure, stroke))
        if self.fail_paint:
            raise RuntimeError("Native paint failed")


class DocumentDouble:
    def __init__(self, app, width=160, height=100):
        self.app = app
        self.columns, self.rows = width, height
        self.profile = STANDARD_SRGB
        self.events = []
        self.nodes = []
        self.root = NodeDouble(self, "root", "root", "grouplayer")
        self.target = NodeDouble(self, "target", "target")
        self.target.parent = self.root
        self.root.children.append(self.target)
        self.active = self.target
        self.auto_activate = True
        self.pending_activation = None
        self.selected = None
        self.waits = 0
        self.batch = False
        self.export_success = True
        self.filename = "original.kra"
        self.model, self.depth = "RGBA", "U8"

    def width(self):
        return self.columns

    def height(self):
        return self.rows

    def name(self):
        return "Document"

    def colorModel(self):
        return self.model

    def colorDepth(self):
        return self.depth

    def colorProfile(self):
        return self.profile

    def activeNode(self):
        return self.active

    def setActiveNode(self, node):
        self.active = node

    def rootNode(self):
        return self.root

    def createGroupLayer(self, name):
        return self.createNode(name, "grouplayer")

    def createNode(self, name, kind):
        node = NodeDouble(self, name, f"new-{len(self.nodes)}", kind)
        self.nodes.append(node)
        return node

    def waitForDone(self):
        self.waits += 1
        if self.pending_activation is not None:
            self.active = self.pending_activation
            self.pending_activation = None

    def refreshProjection(self):
        self.events.append(("refresh",))

    def selection(self):
        return self.selected

    def setSelection(self, selected):
        self.selected = selected

    def batchmode(self):
        return self.batch

    def setBatchmode(self, value):
        self.batch = value

    def exportImage(self, filename, info):
        if self.export_success:
            Path(filename).write_bytes(b"fake export")
        return self.export_success

    def saveAs(self, filename):
        self.filename = filename
        return self.exportImage(filename, None)

    def fileName(self):
        return self.filename

    def setFileName(self, filename):
        self.filename = filename


class AppDouble:
    def __init__(self):
        self.view = ViewDouble()
        self.document = DocumentDouble(self)
        self.view.document_ref = self.document
        self.extra_views = []
        self.other_windows = []
        self.triggers = []
        self.profile_names = [STANDARD_SRGB, LINEAR_PROFILE]
        self.node_conversion_failures = set()

    def activeDocument(self):
        return self.document

    def activeWindow(self):
        return SimpleNamespace(activeView=lambda: self.view, addView=self.add_view,
                               views=lambda: [self.view, *self.extra_views])

    def windows(self):
        return [self.activeWindow(), *self.other_windows]

    def add_view(self, document):
        self.document = document
        self.view.document_ref = document
        return self.view

    def createDocument(self, width, height, *args):
        document = DocumentDouble(self, width, height)
        document.profile = args[3] or LINEAR_PROFILE
        return document

    def profiles(self, model, depth):
        return list(self.profile_names)

    def resources(self, kind):
        return {"Basic": self.view.preset}

    def action(self, name):
        return SimpleNamespace(isEnabled=lambda: True, trigger=lambda: self.triggers.append(name))

    def openDocument(self, filename):
        return None


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.app = AppDouble()
        self.executor = commands.CommandExecutor(self.app, tempfile.gettempdir())
        self.document = self.app.document
        self.node = self.document.target

    def run_command(self, action, **params):
        return self.executor.execute({"action": action, "params": params})

    def test_key_navigation_uses_exact_keys_and_preserves_boundaries(self):
        doc = self.document
        doc.time = 7
        doc.currentTime = lambda: doc.time
        doc.setCurrentTime = lambda t: setattr(doc, 'time', t)
        doc.fullClipRangeStartTime = lambda: 3
        doc.fullClipRangeEndTime = lambda: 11
        self.node.animated = lambda: True
        self.node.hasKeyframeAtTime = {0, 6, 10, 12}.__contains__
        for direction, expected, found in [('previous', 6, True), ('previous', 6, False),
                                            ('next', 10, True), ('next', 10, False)]:
            result = self.run_command('keyframe', layer_id='target', direction=direction)
            self.assertEqual((result['current_frame'], doc.time, result['found']), (expected, expected, found))

    def test_transport_errors_precede_timeline_or_export_mutations(self):
        for action, params in [
            ("playback", {"operation": "toggle"}),
            ("playback", {"speed_percent": 201}),
            ("playback", {"speed_percent": 24}),
            ("playback", {"start": 0}),
            ("playback", {"start": 7, "end": 4}),
            ("keyframe", {"direction": "backward", "layer_id": "alpha"}),
            ("onion_skin", {"enabled": True}),
            ("onion_skin", {"layer_id": "a", "master": 1}),
            ("onion_skin", {"after": [25, 101]}),
            ("onion_skin", {"before": [10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10]}),
            ("onion_skin", {"past_color": "#1234"}),
            ("onion_skin", {"tint": 101}),
            ("export_animation", {"path": "/tmp/movie.mp4", "start": 4, "end": 604}),
            ("export_animation", {"path": "/tmp/movie.gif", "end": 3}),
            ('export_animation', {'path': 'movie.webm'}),
        ]:
            with self.subTest(action=action, params=params):
                self.assertFalse(self.run_command(action, **params)['execution_started'])
        self.assertEqual(self.document.events, [])

    def test_onion_directions_can_be_disabled_independently(self):
        values = [60, 0, 20]
        planned = compiler.prepare({'action': 'onion_skin', 'params': {'before': values, 'after': []}})
        values.clear()
        self.assertEqual((planned.params['before'], planned.params['after']), ((60, 0, 20), ()))

    def test_animation_playback_includes_the_last_frame(self):
        doc = self.document
        doc.framesPerSecond = lambda: 24
        doc.currentTime = lambda: 0
        doc.clip = [0, 11]
        doc.setFullClipRangeStartTime = lambda start: doc.clip.__setitem__(0, start)
        doc.setFullClipRangeEndTime = lambda end: doc.clip.__setitem__(1, end)
        doc.fullClipRangeStartTime = lambda: doc.clip[0]
        doc.fullClipRangeEndTime = lambda: doc.clip[1]
        # libkis accepts an exclusive stop but reports the last playable frame.
        doc.setPlayBackRange = lambda start, stop: setattr(doc, "playback", range(start, stop))
        doc.playBackStartTime = lambda: doc.playback[0]
        doc.playBackEndTime = lambda: doc.playback[-1]
        doc.setModified = lambda value: None
        for start, end in ((0, 11), (14, 14), (2, 8)):
            result = self.run_command("set_timeline", start=start, end=end)
            self.assertEqual(result["playback"], [start, end])
            self.assertEqual(result["range"], result["playback"])

    def test_timeline_preserves_leading_hold_and_rejects_paint_into_gap(self):
        doc = self.document
        doc.framesPerSecond = lambda: 24
        doc.currentTime = lambda: 7
        doc.fullClipRangeStartTime = doc.playBackStartTime = lambda: 0
        doc.fullClipRangeEndTime = doc.playBackEndTime = lambda: 11
        self.node.animated = lambda: True
        self.node.hasKeyframeAtTime = {0, 6, 10}.__contains__
        row = self.run_command("get_timeline", start=7, end=11)["layers"][0]
        self.assertEqual((row["keyframes"], row["source"]), ([10], 6))
        reply = self.run_command("draw", layer_id="target", frame=7, code="fill M1 1 L8 1 L8 8")
        self.assertIn("displayed source: 6", reply["error"])
        self.assertEqual(doc.events, [])

    def test_exposure_sheet_maps_holds_to_native_link_sources(self):
        animation = importlib.import_module(PACKAGE + '.animation')
        sheet = [['A1', 6], ['A2', 2], ['A3', 2], ['A2', 2], ['A1', 12]]
        plan = compiler.prepare({'action': 'create_track', 'params': {'name': 'eyes', 'sheet': sheet, 'start': 4}})
        sheet[0][1] = 1
        self.assertEqual(animation.exposures(plan.params['sheet'], 4),
                         ({'A1': 4, 'A2': 10, 'A3': 12}, [(10, 14), (4, 16)], 28))

    def test_held_key_label_does_not_recolor_earlier_keys(self):
        doc = self.document
        doc.fullClipRangeStartTime = lambda: 0
        doc.fullClipRangeEndTime = lambda: 23
        self.node.animated = lambda: True
        self.node.hasKeyframeAtTime = {0, 6, 8}.__contains__
        reply = self.run_command('label_frames', layer_id='target', frames=[0, 7], label=4)
        self.assertIn('displayed source: 6', reply['error'])
        self.assertEqual(doc.events, [])

    def test_animation_invalid_inputs_fail_before_batch_mutations(self):
        for action, params in [
            ("create_track", {"name": "A", "count": 4, "step": 0}),
            ("create_track", {"name": "A", "sheet": [["A1", 0]]}),
            ("create_track", {"name": "A", "sheet": [["A1", 2]], "step": 1}),
            ("create_track", {"name": "A", "start": 99999, "sheet": [["A", 2]]}),
            ("create_track", {"name": "A", "sheet": [["A", 1], ["B", 2]], "files": ["x.png"]}),
            ("copy_frame", {"layer_id": "target", "source": 3, "frame": 3}),
            ("label_frames", {"layer_id": "target", "frames": [0], "label": 9}),
            ("set_curve", {"layer_id": "target", "channel": "opacity", "keys": [[0, 1.2]]}),
            ("set_curve", {"layer_id": "target", "channel": "scale_y", "keys": [[0, 0]]}),
            ("set_curve", {"layer_id": "target", "channel": "x", "keys": [[3, 2], [2, 3]]}),
            ("set_curve", {"layer_id": "target", "channel": "x", "keys": [[1, 0], [1, 2]]}),
            ("get_timeline", {"details":  True}),
            ("create_track", {"name": "A", "count": 4, "start": 99999}),
            ("get_timeline", {"start": 0, "end": 4096}),
            ("set_timeline", {"fps": True}),
            ("set_timeline", {"start": 3, "end": 2}),
            ("seek", {"frame": -1}),
            ("draw", {"frame": 2, "code": "M1 1 L5 5"}),
            ("review_frames", {"frames": [1, 2, 3]}),
        ]:
            with self.subTest(action=action, params=params):
                result = self.run_command("batch", commands=[{"action": "create_layer", "params": {}},
                                                              {"action": action, "params": params}])
                self.assertIn("error", result)
                self.assertFalse(result["execution_started"])
                self.assertEqual(self.document.nodes, [])

    def test_saved_path_reuses_geometry_but_not_ink_or_local_names(self):
        saved = self.run_command('draw', code='path @arc M1 1 Q3 4 5 6')
        self.assertEqual(saved['saved_paths'], ['@arc'])
        self.assertEqual(self.node.calls, [])
        self.run_command('draw', code='ink #ff0000 5; use @arc', preview=False)
        self.run_command('draw', code='path arc M0 1 12 34; ink #0000ff 2; use @arc -2 0 0 2 30 3', preview=False)
        first, second = self.node.calls
        self.assertEqual((first[1].currentPosition().x(), first[1].currentPosition().y()), (5, 6))
        self.assertEqual((second[1].currentPosition().x(), second[1].currentPosition().y()), (20, 15))
        self.assertEqual((first[5], first[7]), (5, (255, 0, 0, 255)))
        self.assertEqual((second[5], second[7]), (2, (0, 0, 255, 255)))
        self.assertIn('error', self.run_command('draw', code='use arc'))
        self.assertEqual(self.run_command('context', operation='get')['paths'], ['@arc'])

    def test_path_definitions_publish_only_on_success_and_snapshot_before_queueing(self):
        raw = {'action': 'draw', 'params': {'code': 'path @a M0 0 L2 3; use @a', 'preview': False}}
        prepared = compiler.prepare(raw, path_lookup=self.executor.contexts.paths)
        self.assertEqual(prepared.plan(raw)['path_count'], 1)
        self.assertIn('error', self.run_command('draw', code='use @a'))
        self.assertEqual(self.executor.execute(prepared)['saved_paths'], ['@a'])
        self.node.fail_paint = True
        self.assertIn('error', self.run_command('draw', code='path @a M0 0 L10 10; use @a', preview=False))
        self.node.fail_paint = False
        self.run_command('draw', code='use @a', preview=False)
        self.assertEqual(self.node.calls[-1][1].currentPosition().x(), 2)
        self.assertIn('error', self.executor.execute(prepared))
        self.assertEqual(len(self.node.calls), 3)
        self.assertIn('error', self.run_command('draw', code='use @a', context='other'))
        self.assertNotIn('other', [item['context'] for item in self.run_command('context', operation='list')['contexts']])
        self.run_command('context', operation='clone', name='copy')
        self.run_command('context', operation='reset')
        self.assertIn('error', self.run_command('draw', code='use @a'))
        batch = self.run_command('batch', context='copy', commands=[{'action': 'draw', 'params': {'code': 'use @a'}}])
        self.assertEqual(batch['completed_count'], 1)
        self.run_command('context', context='copy', operation='delete')
        self.assertIn('error', self.run_command('draw', code='use @a', context='copy'))

    def test_tab_identity_and_paths_follow_documents_not_names_or_root_uuids(self):
        other = ViewDouble()
        other.document_ref = DocumentDouble(self.app)
        views = [self.app.view, other]
        def focus(view):
            self.app.view, self.app.document = view, view.document()
        window = SimpleNamespace(activeView=lambda: self.app.view, views=lambda: views, showView=focus)
        self.app.activeWindow = lambda: window
        for view in views:
            view.window = lambda: window
            view.setVisible = lambda: None
        self.run_command('draw', code='path @a M0 0 L1 2')
        a, b = self.run_command('list_tabs')['tabs']
        self.assertNotEqual(a['tab_id'], b['tab_id'])
        self.assertTrue(a['active'])
        self.assertEqual(self.run_command('switch_tab', tab_id=b['tab_id'])['status'], 'ok')
        self.assertIs(self.app.document, other.document())
        self.assertIn('error', self.run_command('draw', code='use @a'))
        self.run_command('draw', code='path @a M0 0 L4 5')
        self.run_command('switch_tab', tab_id=a['tab_id'])
        self.run_command('draw', code='use @a', preview=False)
        self.assertEqual(self.node.calls[0][1].currentPosition().x(), 1)
        views.remove(other)
        self.assertIn('error', self.run_command('switch_tab', tab_id=b['tab_id']))
        self.assertIs(self.app.document, self.document)
        self.app.document = self.app.view = None
        views.clear()
        self.assertEqual(self.run_command('list_tabs')['tabs'], [])

    def test_diff_preserves_native_alpha_count_and_absolute_bounds_before_scaling(self):
        self.node.region = (9, 4, 3, 2)
        self.node.pixels = bytes([0, 0, 0, 1] + [0] * 16 + [0, 0, 100, 0])
        layer = {'layer_id': 'target'}
        def compare(*sources):
            return self.run_command('diff', diff=list(sources), region=[8, 3, 6, 6], scale=.5)
        result = compare({}, layer)
        self.assertEqual((result['changed_pixels'], result['bounds'], result['preview_size']), (2, [9, 4, 3, 2], [3, 3]))
        same = compare(layer, layer)
        self.assertEqual((same['changed_pixels'], same['bounds']), (0, None))
        self.assertIn('error', compare({}, {'frame': True}))
        self.assertIn('error', compare({}, {'layer_id': 'target', 'reference': 'test.png'}))
        self.assertIn('error', self.run_command('diff', diff=[{}, {}], region=[159, 99, 2, 1]))
        self.assertIn('error', self.run_command('batch', commands=[{'action': 'list_tabs'}]))
    def test_draw_maps_preview_back_to_original_pixels_and_keeps_trial_separate(self):
        from PyQt5.QtGui import QImage
        command = compiler.prepare({"action": "draw", "params": {
            "code": "ink #205060 1; M10 10 Q12 4 15 10; fill M10 10 15 10 15 11",
            "trial": "Arc", "coordinate_space": [80, 50]}})
        with patch.object(self.document, "thumbnail", return_value=QImage(16, 10, QImage.Format_ARGB32), create=True):
            result = command.response(self.executor.execute(command))
        self.assertEqual(result["completed"], 3)
        self.assertEqual(result["trial_layer_id"], self.document.activeNode().uid)
        self.assertFalse(self.node.calls)
        self.assertEqual(result["native_calls"], 2)
        self.assertEqual(result["overview_size"], [16, 10])
        x, y, w, h = result["mapping"]["viewport"]
        self.assertLessEqual(x, 20)
        self.assertGreaterEqual(x + w, 30)
        self.assertLess(w, self.document.width())
        a, b = result["preview_size"]
        detail = compiler.prepare({"action": "draw", "params": {
            "code": f"M0 0 L{a} {b}", **result["mapping"]}})
        self.assertEqual(detail.children[0].params["points"][-1][:2], (x + w, y + h))

    def test_draw_trial_no_mutation_on_invalid_line_or_mapped_pressure_overflow(self):
        for code in ("M0 0 1 1; M1 1 Q2 3", "profile hair; M0 0 1 1; M0 0 100 0"):
            result = self.run_command("draw", trial="Rejected", code=code, coordinate_space=[1, 1])
            self.assertIn("error", result)
            self.assertEqual(self.document.nodes, [])
            self.assertFalse(self.node.calls)
        result = self.run_command("draw", trial="Kept", code="M1 1 2 2; brush missing; M2 2 3 3")
        self.assertEqual(result["completed_count"], 2)
        self.assertEqual(result["trial_layer_id"], self.document.activeNode().uid)
        self.assertFalse(result["retry_safe"])

    def test_draw_batch_alias_and_native_view_coordinates(self):
        result = self.run_command("batch", commands=[
            {"action": "create_layer", "as": "ink", "params": {}},
            {"action": "draw", "params": {"layer_id": "$ink", "code": "repeat 3 0 5 M0 10 Q10 0 20 10"}},
        ])
        self.assertEqual(result["completed_count"], 4)
        self.assertEqual(len(self.document.activeNode().calls), 3)
        self.assertNotIn("_png", result)
        with tempfile.TemporaryDirectory() as directory:
            self.executor.output_dir = directory
            full = self.run_command("get_canvas", scale=.22)
            self.assertEqual(full["mapping"], {"viewport": [0, 0, 160, 100], "coordinate_space": [35, 22]})
            self.assertEqual(full["preview_size"], [35, 22])
            crop = self.run_command("get_canvas_region", x=4, y=8, width=50, height=60, scale=2)
            self.assertEqual(crop["mapping"], {"viewport": [4, 8, 50, 60], "coordinate_space": [100, 120]})
            reflected = self.run_command("get_canvas", mirror=True, scale=.5)
            self.assertEqual(reflected["preview_size"], [80, 50])
            self.assertNotIn("mapping", reflected)
    def test_multi_path_expands_before_queue_and_maps_pressure(self):
        stroke = {"action": "stroke", "params": {"paths": [[[0, 0], [50, 50]], [[50, 50, .6], [100, 100]]]}}
        command = compiler.prepare({"action": "batch", "params": {
            "commands": [stroke, {"action": "get_current_brush"}],
            "viewport": [10, 20, 20, 40], "coordinate_space": [100, 100]}})
        self.assertEqual(command.children[1].params["points"][0], (20, 40, .6))
        queue = bridge.CommandQueue()
        pending = queue.submit(command)
        while pending.state is not bridge.State.COMPLETE:
            self.assertTrue(queue.process_one(self.executor.begin))
        self.assertEqual([c[0] for c in self.node.calls], ["path"] + ["line"] * (len(command.children[1].samples) - 1))
        reply = command.response(pending.wait())
        self.assertEqual(reply["completed"], 3)
        self.assertEqual(reply["results"][0][0], 2)
        self.assertIn("preset", reply["results"][0][1])
        self.assertIn("warnings", reply)

    def test_multi_path_prevalidates_and_preserves_failure_position(self):
        path = [[2, 3], [4, 5]]
        for args in ({"paths": [path, []]}, {"paths": [path], "points": path},
                     {"paths": [path], "viewport": [0, 0, 20, 40]},
                     {"paths": [path], "preview": {"region": [-1, 0, 20, 40]}}):
            self.assertIn("error", self.run_command("stroke", **args))
            self.assertFalse(self.node.calls)
        command = compiler.prepare({"action": "batch", "params": {"commands": [
            {"action": "stroke", "params": {"paths": [path, path]}},
            {"action": "stroke", "params": {"points": path, "layer_id": "missing"}}]}})
        reply = command.response(self.executor.execute(command))
        self.assertEqual((reply["completed"], reply["failed"], reply["partial"]), (2, 2, True))
        self.assertFalse(reply["retry_safe"])
        self.assertNotIn("results", reply)

    def test_target_restores_active_layer_and_summary_on_success_and_failure(self):
        previous = self.run_command("create_layer")["layer_id"]
        command = compiler.prepare({"action": "stroke", "params": {"points": [[1, 2], [3, 4]], "layer_id": "target"}})
        self.assertEqual(command.response(self.executor.execute(command)), {"ok": True})
        self.assertEqual(len(self.node.calls), 1)
        self.assertEqual(self.document.activeNode().uid, previous)
        self.node.fail_paint = True
        self.assertIn("error", self.executor.execute(command))
        self.assertEqual(self.document.activeNode().uid, previous)
        listing = compiler.prepare({"action": "list_layers"})
        rows = listing.response(self.executor.execute(listing))
        self.assertEqual(rows["active"], previous)
        self.assertEqual(rows["layers"][0][:2], ["target", self.node.name()])

    def test_preview_failure_does_not_reclassify_successful_paint(self):
        command = compiler.prepare({"action": "stroke", "params": {"points": [[0, 0], [3, 4]],
                                    "preview": {"region": [159, 1, 4, 4]}}})
        reply = command.response(self.executor.execute(command))
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["retry_safe"])
        self.assertIn("preview_error", reply)
        self.assertEqual(len(self.node.calls), 1)

    def test_erase_never_clears_the_whole_layer_without_a_selection(self):
        self.assertIn("error", self.run_command("fill_selection", erase=True))
        self.assertIn("error", self.run_command("fill_selection", erase=True, color="#ff0000"))
        self.assertFalse(self.app.triggers)
        self.assertFalse(self.node.calls)

    def test_child_context_switch_is_rejected_before_first_write(self):
        first = {"action": "stroke", "params": {"points": [[1, 1], [4, 4]]}}
        for child in ({"action": "set_color", "params": {"context": "other", "color": "red"}},
                      {"action": "context", "params": {"operation": "reset"}}):
            result = self.run_command("batch", commands=[first, child], context="hair")
            self.assertFalse(result["execution_started"])
            self.assertFalse(self.node.calls)

    def test_context_validation_and_multi_path_inheritance(self):
        for name in ("", "  ", "x" * 65, 1, None):
            with self.assertRaises(commands.CommandError):
                compiler.prepare({"action": "get_current_brush", "params": {"context": name}})
        multi = compiler.prepare({"action": "stroke", "params": {
            "context": "hair", "paths": [[[0, 0], [1, 1]], [[2, 2], [3, 3]]]}})
        self.assertEqual(multi.context, "hair")
        self.assertTrue(multi.use_defaults)
    def test_default_stroke_uses_one_real_qt_path(self):
        result = self.run_command("stroke", points=[[10, 10], [20, 30], [40, 10]])

        self.assertEqual((result["engine"], result["mode"], result["native_calls"], result["undo_steps"]), ("native", "path", 1, 1))
        self.assertIs(result["undo_steps_verified"], False)
        self.assertNotIn("undo_steps_observed", result)
        self.assertEqual(len(self.node.calls), 1)
        self.assertEqual(self.node.calls[0][2:4], ("ForegroundColor", "None"))
        self.assertGreater(self.node.calls[0][1].elementCount(), 3)

    def test_explicit_linear_overrides_smooth(self):
        result = self.run_command("stroke", points=[[10, 10], [20, 30], [40, 10]], curve="linear")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.node.calls[0][1].elementCount(), 3)

    def test_default_point_pressure_retains_single_native_path(self):
        result = self.run_command("stroke", points=[[10, 10, 1], [20, 20, 1]])

        self.assertEqual(result["mode"], "path")
        self.assertEqual(result["native_calls"], 1)
        self.assertEqual(self.node.calls[0][0], "path")

    def test_pressure_uses_native_integer_line_segments(self):
        result = self.run_command("stroke", points=[[10, 10, .2], [14, 10, .8]], pressure=.5, smooth=False)

        self.assertEqual(result["mode"], "pressure_segments")
        self.assertEqual(result["native_calls"], len(self.node.calls))
        self.assertEqual(result["undo_steps"], len(self.node.calls))
        self.assertIs(result["undo_steps_verified"], False)
        self.assertNotIn("undo_steps_observed", result)
        self.assertTrue(result["fidelity_warning"])
        self.assertTrue(all(isinstance(call[1], QPoint) for call in self.node.calls))
        self.assertAlmostEqual(self.node.calls[0][3], .1)
        self.assertAlmostEqual(self.node.calls[-1][4], .4)

    def test_taper_segments_begin_and_end_at_zero(self):
        result = self.run_command("stroke", points=[[10, 10], [18, 10]], taper_start=.3, taper_end=.3)

        self.assertEqual(result["mode"], "pressure_segments")
        self.assertEqual(self.node.calls[0][3], 0)
        self.assertEqual(self.node.calls[-1][4], 0)

    def test_pressure_flushes_groups_of_32_before_restoring_brush(self):
        flushes = []
        native_wait = self.document.waitForDone
        def wait():
            flushes.append((len(self.node.calls), self.app.view.size, self.app.view.opacity, self.node.alpha))
            native_wait()

        with patch.object(self.document, "waitForDone", side_effect=wait):
            result = self.run_command("stroke", points=[[0, 10], [300, 10]], pressure=.5, smooth=False,
                                      size=40, opacity=.2, preserve_alpha=True)

        calls = result["native_calls"]
        self.assertGreater(calls, 64)
        self.assertEqual([entry[0] for entry in flushes], [0, *range(32, calls + 1, 32), calls])
        self.assertEqual(flushes[1:], [(count, 40, .2, True) for count, *_ in flushes[1:]])
        self.assertEqual((self.app.view.size, self.app.view.opacity, self.node.alpha), (12, .6, False))

    def test_pressure_wait_failure_flushes_queued_calls_and_restores_brush(self):
        native_wait = self.document.waitForDone
        flushed = []
        def wait():
            native_wait()
            if self.document.waits == 2:
                raise RuntimeError("flush failed")
            if self.node.calls:
                flushed.append((len(self.node.calls), self.app.view.size))

        with patch.object(self.document, "waitForDone", side_effect=wait):
            result = self.run_command("stroke", points=[[0, 10], [130, 10]], pressure=.5,
                                      size=40, opacity=.2, preserve_alpha=True)

        self.assertIn("error", result)
        self.assertEqual((result["native_calls"], result["undo_steps"]), (32, 32))
        self.assertEqual(flushed, [(32, 40)])
        self.assertTrue(result["outcome_uncertain"])
        self.assertFalse(result["retry_safe"])
        self.assertEqual((self.app.view.size, self.app.view.opacity, self.node.alpha), (12, .6, False))

    def test_pressure_final_flush_failure_restores_all_settings(self):
        native_wait = self.document.waitForDone
        def wait():
            native_wait()
            if self.node.calls:
                raise RuntimeError("final flush failed")

        with patch.object(self.document, "waitForDone", side_effect=wait):
            result = self.run_command("stroke", points=[[10, 10], [18, 10]], pressure=.5,
                                      size=40, opacity=.2, color="red", preserve_alpha=True)

        self.assertIn("error", result)
        self.assertEqual(result["native_calls"], len(self.node.calls))
        self.assertGreater(result["native_calls"], 0)
        self.assertFalse(result["retry_safe"])
        self.assertEqual((self.app.view.size, self.app.view.opacity, self.node.alpha), (12, .6, False))
        self.assertEqual(self.app.view.foreground, QColor("blue"))

    def test_pressure_native_exception_flushes_prior_segments_without_retry(self):
        native = self.node.paintLine
        native_wait = self.document.waitForDone
        flushed = []
        def paint(*args):
            if len(self.node.calls) == 3:
                raise RuntimeError("line failed")
            native(*args)
        def wait():
            native_wait()
            if self.node.calls:
                flushed.append((len(self.node.calls), self.app.view.size))

        with patch.object(self.node, "paintLine", side_effect=paint), patch.object(self.document, "waitForDone", side_effect=wait):
            result = self.run_command("stroke", points=[[0, 10], [130, 10]], pressure=.5, size=40)

        self.assertEqual(result["native_calls"], 3)
        self.assertEqual(len(self.node.calls), 3)
        self.assertEqual(flushed, [(3, 40)])
        self.assertFalse(result["retry_safe"])
        self.assertEqual(self.app.view.size, 12)

    def test_pressure_focus_change_at_flush_stops_before_more_segments(self):
        for change in ("document", "view", "layer", "extra_view"):
            with self.subTest(change=change):
                self.setUp()
                other = NodeDouble(self.document, "other", "other")
                native_wait = self.document.waitForDone
                def wait():
                    native_wait()
                    if self.document.waits != 2:
                        return
                    if change == "document":
                        self.app.document = DocumentDouble(self.app)
                    elif change == "view":
                        self.app.view = ViewDouble(self.document)
                    elif change == "layer":
                        self.document.active = other
                    else:
                        self.app.extra_views.append(ViewDouble(self.document))

                with patch.object(self.document, "waitForDone", side_effect=wait):
                    result = self.run_command("batch", commands=[{"action": "stroke", "params": {
                        "points": [[0, 10], [130, 10]], "pressure": .5}}, {"action": "clear"}])

                self.assertEqual(result["completed_count"], 0)
                self.assertEqual(result["failing_result"]["native_calls"], 32)
                self.assertEqual(len(self.node.calls), 32)
                self.assertEqual(other.calls, [])

    def test_pressure_focus_change_during_final_flush_is_reported(self):
        native_wait = self.document.waitForDone
        other = NodeDouble(self.document, "other", "other")
        def wait():
            native_wait()
            if self.node.calls:
                self.document.active = other

        with patch.object(self.document, "waitForDone", side_effect=wait):
            result = self.run_command("stroke", points=[[10, 10], [18, 10]], pressure=.5)

        self.assertIn("error", result)
        self.assertEqual(result["native_calls"], len(self.node.calls))
        self.assertIs(self.document.active, other)

    def test_pressure_deadline_reports_completed_segments_and_restores_state(self):
        raw = {"action": "stroke", "params": {"points": [[10, 10], [18, 10]], "pressure": .5, "size": 40, "color": "red", "preserve_alpha": True}}
        checks = []
        def checkpoint():
            checks.append(1)
            if len(checks) == 4:
                raise bridge.CommandError("deadline")

        result = self.executor.execute(raw, checkpoint)

        self.assertEqual(result["native_calls"], 2)
        self.assertEqual(result["undo_steps"], 2)
        self.assertIs(result["undo_steps_verified"], False)
        self.assertFalse(result["retry_safe"])
        self.assertEqual((self.app.view.size, self.node.alpha, self.app.view.foreground.getRgb()), (12, False, (0, 0, 255, 255)))

    def test_pressure_call_cost_is_rejected_before_mutation(self):
        result = self.run_command("stroke", points=[[0, 0], [10000, 0]], pressure=.5)

        self.assertIn("error", result)
        self.assertEqual(self.node.calls, [])

    def test_long_pressure_stroke_within_sample_budget_is_accepted(self):
        result = self.run_command("stroke", points=[[0, 0], [3000, 0]], pressure=.5, smooth=False)

        self.assertEqual(result["status"], "ok")
        self.assertLessEqual(result["native_calls"], compiler.MAX_NATIVE_CALLS)

    def test_enormous_integer_is_a_command_error_not_overflow(self):
        with self.assertRaises(bridge.CommandError):
            compiler.number(10 ** 400, "x", -1e9, 1e9)

    def test_http_enormous_json_integer_returns_400_without_queueing(self):
        queue = bridge.CommandQueue()
        server = bridge.BridgeServer(0, queue, compiler.prepare, {}, job_actions=jobs)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            payload = json.dumps({"action": "fill", "params": {"x": 10 ** 400, "y": 0}})

            connection.request("POST", "/", payload, {"Content-Type": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read())

            self.assertEqual(response.status, 400)
            self.assertIn("error", result)
            self.assertEqual(len(queue.queue), 0)
        finally:
            connection.close()
            queue.close()
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_http_large_whole_batch_is_validated_and_completed_across_ticks(self):
        queue = bridge.CommandQueue()
        arrived = Event()
        submit = queue.submit
        def signal(*args, **kwargs):
            request = submit(*args, **kwargs)
            arrived.set()
            return request
        server = bridge.BridgeServer(0, queue, compiler.prepare, {}, job_actions=jobs)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        child = {"action": "list_brushes", "params": {"filter": "x" * 4096}}
        payload = json.dumps({"action": "batch", "params": {"commands": [child] * 520}}).encode()
        self.assertGreater(len(payload), 2 * 1024 * 1024)
        def post():
            connection = http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                connection.request("POST", "/", payload, {"Content-Type": "application/json"})
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()
        try:
            with patch.object(queue, "submit", side_effect=signal), ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(post)
                submitted = arrived.wait(2)
                if submitted:
                    for _ in range(520):
                        queue.process_one(self.executor.begin)
                status, result = future.result(5)

            self.assertTrue(submitted)
            self.assertEqual(status, 200)
            self.assertEqual(result["completed"], 520)
            self.assertEqual(len(result["results"]), 520)
        finally:
            queue.close()
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_rounded_no_op_segments_do_not_claim_observed_undo_steps(self):
        result = self.run_command("stroke", points=[[10.01, 10.01], [10.02, 10.02]], pressure=.5)

        self.assertEqual(result["native_calls"], 1)
        self.assertEqual(result["undo_steps"], 1)
        self.assertIs(result["undo_steps_verified"], False)
        self.assertEqual(self.node.calls[0][1], self.node.calls[0][2])
        self.assertNotIn("undo_steps_observed", result)

    def test_temporary_brush_and_alpha_are_restored(self):
        result = self.run_command("stroke", points=[[10, 10], [20, 10]], size=30, opacity=.2, color="red", preserve_alpha=True)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.node.calls[0][4:8], (True, 30, .2, (255, 0, 0, 255)))
        self.assertEqual((self.app.view.size, self.app.view.opacity, self.app.view.foreground.getRgb(), self.node.alpha), (12, .6, (0, 0, 255, 255), False))

    def test_canvas_inverse_double_changes_display_colors_but_not_canvasless_colors(self):
        supplied = QColor("#80804020")

        display_color = ManagedColorDouble.fromQColor(supplied, SimpleNamespace())
        standard_color = ManagedColorDouble.fromQColor(supplied, None)

        self.assertEqual(display_color.getRgb(), (64, 16, 4, 128))
        self.assertEqual(standard_color.getRgb(), (128, 64, 32, 128))

    def test_explicit_stroke_bypasses_canvas_inverse_transform(self):
        with patch.object(self.app.view, "canvas", return_value=SimpleNamespace()):
            result = self.run_command("stroke", points=[[10, 10], [20, 10]], color="#804020")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.node.calls[0][7], (128, 64, 32, 255))
        self.assertEqual(self.app.view.foreground.getRgb(), (0, 0, 255, 255))

    def test_set_color_bypasses_canvas_inverse_transform(self):
        with patch.object(self.app.view, "canvas", return_value=SimpleNamespace()):
            result = self.run_command("set_color", color="#80804020")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.app.view.foreground.getRgb(), (128, 64, 32, 128))

    def test_sampled_srgb_hex_roundtrips_to_native_color_without_display_inverse(self):
        self.document.profile = LINEAR_PROFILE
        self.document.root.region = (10, 20, 1, 1)
        self.document.root.pixels = bytes([16, 64, 144, 37])
        sampled = self.run_command("get_color_at", x=10, y=20)

        with patch.object(self.app.view, "canvas", return_value=SimpleNamespace()):
            selected = self.run_command("set_color", color=sampled["color"])
            painted = self.run_command("stroke", points=[[10, 10], [20, 10]], color=sampled["color"])

        self.assertEqual((selected["status"], painted["status"]), ("ok", "ok"))
        self.assertEqual(self.app.view.foreground.getRgb(), (192, 128, 64, 255))
        self.assertEqual(self.node.calls[0][7], (192, 128, 64, 255))

    def test_brush_is_restored_when_native_call_raises(self):
        self.node.fail_paint = True

        result = self.run_command("stroke", points=[[10, 10], [20, 10]], size=40, opacity=.1, color="red", preserve_alpha=True)

        self.assertIn("error", result)
        self.assertFalse(result["retry_safe"])
        self.assertEqual((self.app.view.size, self.app.view.opacity, self.node.alpha), (12, .6, False))
        self.assertEqual(self.app.view.foreground.getRgb(), (0, 0, 255, 255))

    def test_existing_alpha_lock_is_respected_and_restored(self):
        self.node.alpha = True

        result = self.run_command("fill_polygon", points=[[10, 10], [20, 10], [20, 20]])

        self.assertEqual(result["status"], "ok")
        self.assertTrue(self.node.calls[0][4])
        self.assertTrue(self.node.alpha)

    def test_batch_accepts_one_thousand_actions(self):
        raw = {"action": "batch", "params": {"commands": [{"action": "get_current_brush"}] * 1000}}

        result = self.executor.execute(raw)

        self.assertEqual(result["completed_count"], 1000)
        self.assertEqual(len(result["results"]), 1000)
        self.assertFalse(result["atomic"])

    def test_batch_accepts_more_than_one_thousand_commands(self):
        raw = {"action": "batch", "params": {"commands": [{"action": "set_color", "params": {"color": "red"}}] * 1001}}

        result = self.executor.execute(raw)

        self.assertEqual(result["completed_count"], 1001)
        self.assertEqual(self.app.view.foreground.getRgb(), (255, 0, 0, 255))

    def test_batch_accepts_more_than_4096_aggregate_native_calls(self):
        stroke = {"action": "stroke", "params": {"points": [[0, 0], [1000, 0]], "pressure": .5}}
        raw = {"action": "batch", "params": {"commands": [stroke] * 12}}

        result = self.executor.execute(raw)

        self.assertEqual(result["completed_count"], 12)
        self.assertGreater(len(self.node.calls), 4096)

    def test_batch_validates_last_action_before_first_mutation(self):
        raw = {"action": "batch", "params": {"commands": [{"action": "set_color", "params": {"color": "red"}}] * 1001 + [{"action": "stroke", "params": {"points": [[0, 0], [1, float("nan")]]}}]}}

        result = self.executor.execute(raw)

        self.assertIn("error", result)
        self.assertEqual(self.app.view.foreground.getRgb(), (0, 0, 255, 255))

    def test_batch_failure_returns_completed_prefix(self):
        raw = {"action": "batch", "params": {"commands": [{"action": "set_color", "params": {"color": "red"}}, {"action": "set_active_layer", "params": {"layer_id": "missing"}}, {"action": "set_color", "params": {"color": "green"}}]}}

        result = self.executor.execute(raw)

        self.assertEqual((result["completed_count"], result["failing_index"], len(result["results"])), (1, 1, 1))
        self.assertFalse(result["retry_safe"])
        self.assertEqual(self.app.view.foreground.getRgb(), (255, 0, 0, 255))

    def test_successful_batch_collects_warnings_once_for_40_strokes(self):
        stroke = {"action": "stroke", "params": {"points": [[10, 10], [18, 10]], "pressure": .5}}
        single = self.executor.execute(stroke)
        queue, request = self.queued_batch([stroke] * 40)
        queue.process_one(self.executor.begin)
        batch = request.batch
        while request.state is not bridge.State.COMPLETE:
            self.assertTrue(queue.process_one(self.executor.begin))


        result = request.wait()

        self.assertEqual(result["completed_count"], 40)
        self.assertEqual(result["warnings"], [single["undo_steps_note"], single["fidelity_warning"]])
        self.assertEqual(len(result["results"]), 40)
        for child in result["results"]:
            self.assertEqual(child, {key: value for key, value in single.items()
                                     if key not in ("undo_steps_note", "fidelity_warning")})
        self.assertTrue(all(child["undo_steps_note"] == single["undo_steps_note"]
                            and child["fidelity_warning"] == single["fidelity_warning"]
                            for child in batch.results))

    def test_successful_mixed_batch_preserves_all_other_child_data(self):
        child_results = [
            {"status": "ok", "path": "one.png", "diff_path": "diff.png", "undo_steps_note": "first", "fidelity_warning": "second"},
            {"status": "ok", "color": "#123456", "r": 18, "g": 52, "b": 86, "a": 255},
            {"status": "ok", "layer_id": "new-id", "active_layer_id": "new-id", "fidelity_warning": "third", "undo_steps_note": "first"},
            {"status": "ok", "native_calls": 3, "undo_steps": 3, "undo_steps_note": "", "fidelity_warning": None}]

        with patch.object(self.executor, "dispatch", side_effect=child_results):
            result = self.run_command("batch", commands=[{"action": "get_current_brush"}] * 4)

        self.assertEqual(result["warnings"], ["first", "second", "third"])
        expected = [{key: value for key, value in child.items()
                     if key not in ("undo_steps_note", "fidelity_warning") or not value}
                    for child in child_results]
        self.assertEqual(result["results"], expected)
        self.assertEqual(child_results[0]["undo_steps_note"], "first")

    def test_batch_failure_retains_full_completed_and_failing_warnings(self):
        stroke = {"action": "stroke", "params": {"points": [[10, 10], [18, 10]], "pressure": .5}}
        queue, request = self.queued_batch([stroke, stroke])
        native = self.node.paintLine
        def paint(*args):
            if len(self.node.calls) == len(request.command.children[0].samples) - 1:
                raise RuntimeError("second stroke failed")
            native(*args)

        completed = self.executor.execute(stroke)
        self.node.calls.clear()
        with patch.object(self.node, "paintLine", side_effect=paint):
            while request.state is not bridge.State.COMPLETE:
                self.assertTrue(queue.process_one(self.executor.begin))

        result = request.wait()
        self.assertEqual(result["results"], [completed])
        self.assertTrue(result["failing_result"]["fidelity_warning"])
        self.assertEqual(result["failing_result"]["undo_steps_note"], completed["undo_steps_note"])
        self.assertNotIn("warnings", result)

    def test_warning_free_batch_omits_warnings(self):
        result = self.run_command("batch", commands=[{"action": "get_current_brush"}])

        self.assertNotIn("warnings", result)

    def test_unexpected_runtime_exception_still_preserves_batch_prefix(self):
        raw = {"action": "batch", "params": {"commands": [{"action": "set_color", "params": {"color": "red"}}, {"action": "get_current_brush"}]}}

        with patch.object(self.app.view, "currentBrushPreset", side_effect=AttributeError("unavailable")), patch("traceback.print_exc"):
            result = self.executor.execute(raw)

        self.assertEqual(result["completed_count"], 1)
        self.assertEqual(result["failing_index"], 1)
        self.assertEqual(len(result["results"]), 1)
        self.assertFalse(result["retry_safe"])

    def test_batch_deadline_preserves_prefix_and_prevents_retry_claim(self):
        raw = {"action": "batch", "params": {"commands": [{"action": "set_color", "params": {"color": "red"}}, {"action": "set_color", "params": {"color": "green"}}]}}
        def checkpoint():
            if self.app.view.foreground == QColor("red"):
                raise bridge.CommandError("deadline")

        result = self.executor.execute(raw, checkpoint)

        self.assertEqual(result["completed_count"], 1)
        self.assertEqual(result["failing_index"], 1)
        self.assertFalse(result["retry_safe"])
        self.assertEqual(self.app.view.foreground.getRgb(), (255, 0, 0, 255))

    def queued_batch(self, children):
        queue = bridge.CommandQueue()
        request = queue.submit(compiler.prepare({"action": "batch", "params": {"commands": children}}))
        return queue, request

    def test_stroke_run_preserves_order_separate_paths_and_gui_state(self):
        view = self.app.view
        other = SimpleNamespace(name=lambda: "Other")
        active = self.run_command("create_layer")["layer_id"]
        args = {"preset": "Other", "layer_id": "target", "preserve_alpha": True, "size": 7, "color": "red"}
        paths = [[[0, y], [12, y]] for y in (1, 2, 3)]
        strokes = [{"action": "stroke", "params": dict(args, paths=paths)},
                   {"action": "stroke", "params": dict(args, points=paths[0], color="green", preserve_alpha=False)},
                   {"action": "get_current_brush"},
                   {"action": "stroke", "params": dict(args, points=paths[1])}]
        with patch.object(commands, "monotonic", return_value=0), \
             patch.object(self.app, "resources", return_value={"Other": other}), \
             patch.object(view, "setCurrentBrushPreset", wraps=view.setCurrentBrushPreset) as switch:
            queue, request = self.queued_batch(strokes)
            queue.process_one(self.executor.begin)
            self.assertEqual((request.completed, len(self.node.calls)), (3, 3))
            self.assertEqual([c.args[0].name() for c in switch.call_args_list], ["Other", "Basic"])
            self.assertEqual((view.size, view.foreground, self.node.alpha), (12, QColor("blue"), False))
            self.assertEqual(self.document.activeNode().uid, active)
            while request.state is not bridge.State.COMPLETE:
                self.assertTrue(queue.process_one(self.executor.begin))
        self.assertEqual([c[1].currentPosition().y() for c in self.node.calls], [1, 2, 3, 1, 2])
        self.assertEqual([c[4] for c in self.node.calls], [True, True, True, False, True])
        self.assertEqual(self.node.calls[3][7], QColor("green").getRgb())
        result = request.wait()
        self.assertEqual(result["results"][4]["preset"], "Basic")
        self.assertEqual([r["native_calls"] for r in result["results"] if "native_calls" in r], [1] * 5)

    def test_stroke_run_cancellation_finishes_current_path_and_restores_brush(self):
        raw = {"action": "draw", "params": {"code": "repeat 5 1 1 M0 0 L8 8", "preview": False,
                                             "size": 31, "color": "#ff0000", "result_mode": "full"}}
        command = compiler.prepare(raw)
        queue = bridge.CommandQueue()
        request = queue.submit(command, plan=command.plan(raw))
        other = queue.submit(compiler.prepare({"action": "clear"}))
        seen = []
        native = self.node.paintPath
        def paint(*args):
            seen.append(request.snapshot()["completed_count"])
            native(*args)
            if len(seen) == 2:
                request.cancel()

        with patch.object(self.node, "paintPath", side_effect=paint), patch.object(commands, "monotonic", return_value=0):
            queue.process_one(self.executor.begin)
        result = request.snapshot(include_result=True)
        self.assertEqual((result["state"], result["completed_count"], result["failing_index"]), ("cancelled", 2, 2))
        self.assertEqual(seen, [0, 1])
        self.assertEqual((len(result["results"]), len(self.node.calls)), (2, 2))
        self.assertEqual((self.app.view.size, self.app.view.foreground), (12, QColor("blue")))
        self.assertEqual(other.state, bridge.State.QUEUED)
        queue.close()

    def test_stroke_run_yields_and_releases_brush_before_next_turn(self):
        stroke = {"action": "stroke", "params": {"points": [[1, 2], [4, 5]], "size": 24}}
        queue, request = self.queued_batch([stroke] * 30)
        with patch.object(commands, "monotonic", return_value=0):
            queue.process_one(self.executor.begin)
        self.assertGreater(request.completed, 1)
        self.assertLess(request.completed, 30)
        self.assertEqual(request.completed, len(self.node.calls))
        self.assertEqual(self.app.view.size, 12)
        count = request.completed
        with patch.object(commands, "monotonic", side_effect=[0, 1]):
            queue.process_one(self.executor.begin)
        self.assertEqual(len(self.node.calls), count + 1)
        self.assertEqual(self.app.view.size, 12)
        queue.close()
        self.assertEqual(request.wait()["completed_count"], count + 1)

    def test_stroke_run_stops_on_external_focus_change_and_restores_alpha(self):
        stroke = {"action": "stroke", "params": {"points": [[0, 2], [10, 2]], "size": 8, "preserve_alpha": True}}
        other = self.document.createNode("other", "paintlayer")
        native = self.node.paintPath
        def paint(*args):
            native(*args)
            self.document.active = other
        with patch.object(self.node, "paintPath", side_effect=paint), patch.object(commands, "monotonic", return_value=0):
            result = self.run_command("batch", commands=[stroke, stroke])
        self.assertEqual((result["completed_count"], result["failing_index"]), (1, 1))
        self.assertFalse(result["failing_result"]["execution_started"])
        self.assertEqual((len(self.node.calls), other.calls), (1, []))
        self.assertEqual((self.app.view.size, self.node.alpha, self.document.activeNode()), (12, False, other))

    def test_stroke_run_respects_named_context_and_different_targets(self):
        first = self.run_command("create_layer")["layer_id"]
        self.run_command("set_brush", context="ink", size=17)
        def lines(layer):
            return {"action": "stroke", "params": {"layer_id": layer, "paths": [[[0, 1], [2, 1]], [[0, 2], [2, 2]]]}}
        result = self.run_command("batch", commands=[lines("target"), lines(first)], context="ink")
        self.assertEqual(result["completed_count"], 4)
        self.assertEqual([c[5] for c in self.node.calls], [17, 17])
        self.assertEqual(self.document.activeNode().uid, first)
        self.assertEqual([c[5] for c in self.document.activeNode().calls], [17, 17])
        self.assertEqual(self.app.view.size, 12)

    def test_nonstroke_batch_yields_one_child_per_tick_without_interleaving(self):
        children = [{"action": "set_color", "params": {"color": name}} for name in ("red", "green", "blue")]
        queue, request = self.queued_batch(children)
        second = queue.submit(compiler.prepare({"action": "set_color", "params": {"color": "yellow"}}))

        for index, name in enumerate(("red", "green", "blue")):
            queue.process_one(self.executor.begin)
            self.assertEqual(self.app.view.foreground, QColor(name))
            self.assertEqual(second.state, bridge.State.QUEUED)
            self.assertEqual(request.state, bridge.State.COMPLETE if index == 2 else bridge.State.RUNNING)
        queue.process_one(self.executor.begin)

        self.assertEqual([result["color"] for result in request.wait()["results"]], ["red", "green", "blue"])
        self.assertEqual(self.app.view.foreground, QColor("yellow"))

    def test_pressure_child_finishes_all_native_calls_in_one_tick(self):
        child = {"action": "stroke", "params": {"points": [[10, 10], [18, 10]], "pressure": .5}}
        queue, request = self.queued_batch([child, {"action": "get_current_brush"}])

        queue.process_one(self.executor.begin)

        self.assertEqual(request.state, bridge.State.RUNNING)
        self.assertGreater(len(self.node.calls), 1)
        self.assertEqual(request.batch.results[0]["native_calls"], len(self.node.calls))
        queue.close()

    def test_batch_context_is_captured_on_first_tick_not_submission(self):
        queue, request = self.queued_batch([{"action": "clear"}])
        replacement = DocumentDouble(self.app)
        self.app.document = replacement

        queue.process_one(self.executor.begin)

        self.assertEqual(request.wait()["completed_count"], 1)
        self.assertEqual(self.node.calls, [])
        self.assertEqual(len(replacement.target.calls), 1)

    def test_batch_rejects_multiple_document_views_before_first_mutation(self):
        for separate_window in (False, True):
            with self.subTest(separate_window=separate_window):
                self.setUp()
                unfocused = ViewDouble(self.document)
                unfocused.selected_node = self.document.createNode("unfocused", "paintlayer")
                unfocused.selected_node.parent = self.document.root
                self.document.root.children.append(unfocused.selected_node)
                self.app.view.selected_node = self.node
                if separate_window:
                    self.app.other_windows.append(SimpleNamespace(views=lambda: [unfocused]))
                else:
                    self.app.extra_views.append(unfocused)
                queue, request = self.queued_batch([{"action": "set_color", "params": {"color": "red"}}, {"action": "clear"}])
                with patch.object(self.document, "activeNode", return_value=unfocused.selected_node):
                    queue.process_one(self.executor.begin)
                queue.close()

                result = request.wait()
                self.assertEqual((result["completed_count"], result["failing_index"]), (0, 0))
                self.assertFalse(result["failing_result"]["execution_started"])
                self.assertFalse(result["outcome_uncertain"])
                self.assertEqual(self.app.view.foreground, QColor("blue"))
                self.assertEqual((self.node.calls, unfocused.selected_node.calls), ([], []))

    def test_second_document_view_appearing_between_ticks_stops_prefix(self):
        queue, request = self.queued_batch([{"action": "clear"}, {"action": "clear"}])
        queue.process_one(self.executor.begin)
        self.app.other_windows.append(SimpleNamespace(views=lambda: [ViewDouble(self.document)]))

        queue.process_one(self.executor.begin)

        result = request.wait()
        self.assertEqual((result["completed_count"], result["failing_index"]), (1, 1))
        self.assertFalse(result["failing_result"]["execution_started"])
        self.assertEqual(len(self.node.calls), 1)

    def test_views_of_other_documents_do_not_block_current_document_batch(self):
        other = DocumentDouble(self.app)
        self.app.extra_views.append(ViewDouble(other))
        queue, request = self.queued_batch([{"action": "clear"}])

        queue.process_one(self.executor.begin)

        self.assertEqual(request.wait()["completed_count"], 1)
        self.assertEqual(len(self.node.calls), 1)
        self.assertEqual(other.target.calls, [])

    def test_second_view_during_pressure_child_stops_next_native_segment(self):
        child = {"action": "stroke", "params": {"points": [[10, 10], [18, 10]], "pressure": .5}}
        queue, request = self.queued_batch([child])
        native_paint = self.node.paintLine
        def paint(*args):
            native_paint(*args)
            self.app.extra_views.append(ViewDouble(self.document))

        with patch.object(self.node, "paintLine", side_effect=paint):
            queue.process_one(self.executor.begin)

        result = request.wait()
        self.assertEqual(result["completed_count"], 0)
        self.assertEqual(result["failing_result"]["native_calls"], 1)
        self.assertEqual(len(self.node.calls), 1)

    def test_standalone_paint_rejects_ambiguous_document_views(self):
        self.app.extra_views.append(ViewDouble(self.document))

        result = self.run_command("clear")

        self.assertIn("error", result)
        self.assertEqual(self.node.calls, [])

    def test_external_document_view_layer_switch_or_close_stops_prefix(self):
        for change in ("document", "view", "layer", "close"):
            with self.subTest(change=change):
                self.setUp()
                queue, request = self.queued_batch([{"action": "clear"}, {"action": "clear"}])
                queue.process_one(self.executor.begin)
                if change == "document":
                    self.app.document = DocumentDouble(self.app)
                elif change == "view":
                    self.app.view = ViewDouble()
                elif change == "layer":
                    self.document.active = self.document.createNode("other", "paintlayer")
                else:
                    self.app.document = None

                queue.process_one(self.executor.begin)

                result = request.wait()
                self.assertEqual((result["completed_count"], result["failing_index"]), (1, 1))
                self.assertFalse(result["failing_result"]["execution_started"])
                self.assertFalse(result["outcome_uncertain"])
                self.assertEqual(len(self.node.calls), 1)
                if self.app.document is not None and change == "document":
                    self.assertEqual(self.app.document.target.calls, [])

    def test_wait_for_done_switch_stops_before_native_mutation(self):
        queue, request = self.queued_batch([{"action": "clear"}])
        replacement = DocumentDouble(self.app)
        def switch():
            self.app.document = replacement

        with patch.object(self.document, "waitForDone", side_effect=switch):
            queue.process_one(self.executor.begin)

        self.assertEqual(request.wait()["completed_count"], 0)
        self.assertEqual((self.node.calls, replacement.target.calls), ([], []))

    def test_reentrant_wait_for_done_cannot_advance_active_or_queued_request(self):
        queue, request = self.queued_batch([{"action": "clear"}, {"action": "clear"}])
        pending = queue.submit(compiler.prepare({"action": "clear"}))
        nested = []
        with patch.object(self.document, "waitForDone", side_effect=lambda: nested.append(queue.process_one(self.executor.begin))):
            queue.process_one(self.executor.begin)

        self.assertTrue(nested)
        self.assertEqual(set(nested), {False})
        self.assertEqual(len(self.node.calls), 1)
        self.assertEqual(pending.state, bridge.State.QUEUED)
        self.assertEqual(request.state, bridge.State.RUNNING)
        queue.close()

    def test_batch_ticks_survive_elapsed_120_seconds(self):
        with patch.object(bridge, "monotonic", return_value=0) as clock:
            queue, request = self.queued_batch([{"action": "clear"}, {"action": "clear"}])
            queue.process_one(self.executor.begin)
            clock.return_value = 121

            queue.process_one(self.executor.begin)

        self.assertEqual(request.wait()["completed_count"], 2)
        self.assertEqual(len(self.node.calls), 2)

    def test_shutdown_between_ticks_finishes_partial_batch_and_cancels_pending(self):
        queue, request = self.queued_batch([{"action": "clear"}, {"action": "clear"}])
        pending = queue.submit(compiler.prepare({"action": "clear"}))
        queue.process_one(self.executor.begin)

        queue.close()

        result = request.wait()
        self.assertEqual((result["completed_count"], result["failing_index"]), (1, 1))
        self.assertFalse(result["outcome_uncertain"])
        self.assertEqual(pending.state, bridge.State.CANCELLED)
        self.assertFalse(queue.process_one(self.executor.begin))
        self.assertEqual(len(self.node.calls), 1)

    def test_shutdown_reentrantly_during_pressure_stops_next_segment(self):
        child = {"action": "stroke", "params": {"points": [[10, 10], [18, 10]], "pressure": .5, "size": 40}}
        queue, request = self.queued_batch([child, {"action": "clear"}])
        native = self.node.paintLine
        def paint(*args):
            native(*args)
            queue.close()

        with patch.object(self.node, "paintLine", side_effect=paint):
            queue.process_one(self.executor.begin)

        result = request.wait()
        self.assertEqual(result["completed_count"], 0)
        self.assertEqual(result["failing_result"]["native_calls"], 1)
        self.assertEqual(len(self.node.calls), 1)
        self.assertEqual(self.app.view.size, 12)

    def test_shutdown_reentrantly_after_child_finalizes_completed_prefix(self):
        queue, request = self.queued_batch([{"action": "clear"}, {"action": "clear"}])
        native = self.node.paintPath
        def paint(*args):
            native(*args)
            queue.close()

        with patch.object(self.node, "paintPath", side_effect=paint):
            queue.process_one(self.executor.begin)

        self.assertEqual(request.wait()["completed_count"], 1)
        self.assertEqual(len(self.node.calls), 1)
        self.assertFalse(queue.process_one(self.executor.begin))

    def test_explicit_batch_layer_and_history_changes_update_expected_context(self):
        children = [{"action": "create_layer"}, {"action": "clear"},
                    {"action": "set_active_layer", "params": {"layer_id": "target"}},
                    {"action": "undo"}, {"action": "redo"}, {"action": "clear"}]
        queue, request = self.queued_batch(children)

        for _ in children:
            queue.process_one(self.executor.begin)

        self.assertEqual(request.wait()["completed_count"], len(children))
        self.assertEqual(len(self.document.nodes[0].calls), 1)
        self.assertEqual(len(self.node.calls), 1)

    def test_explicit_new_and_open_update_context_for_later_paint(self):
        for action in ("new_canvas", "open_file"):
            with self.subTest(action=action), tempfile.NamedTemporaryFile(suffix=".kra") as fixture:
                self.setUp()
                replacement = DocumentDouble(self.app)
                params = {"path": fixture.name} if action == "open_file" else {"width": 8, "height": 8}
                queue, request = self.queued_batch([{"action": action, "params": params}, {"action": "clear"}])
                with patch.object(self.app, "openDocument", return_value=replacement):
                    queue.process_one(self.executor.begin)
                    queue.process_one(self.executor.begin)

                self.assertEqual(request.wait()["completed_count"], 2)
                self.assertEqual(self.node.calls, [])
                self.assertEqual(len(self.app.document.active.calls), 1)

    def test_external_switch_during_create_layer_is_not_adopted(self):
        queue, request = self.queued_batch([{"action": "create_layer"}, {"action": "clear"}])
        replacement = DocumentDouble(self.app)
        def wait():
            if self.document.active is not self.node:
                self.app.document = replacement
        with patch.object(self.document, "waitForDone", side_effect=wait):
            queue.process_one(self.executor.begin)
        queue.process_one(self.executor.begin)

        self.assertEqual(request.wait()["completed_count"], 1)
        self.assertEqual(replacement.target.calls, [])

    def test_nested_batch_and_atomic_and_hardness_are_rejected(self):
        for raw in ({"action": "batch", "params": {"commands": [{"action": "batch", "params": {"commands": [{"action": "undo"}]}}]}},
                    {"action": "batch", "params": {"commands": [{"action": "undo"}], "atomic": True}},
                    {"action": "stroke", "params": {"points": [[0, 0], [1, 1]], "hardness": .5}}):
            with self.subTest(raw=raw):
                self.assertIn("error", self.executor.execute(raw))

    def test_all_invalid_types_are_rejected_before_mutation(self):
        for action, params in (("stroke", {"points": [[0, 0], [1, 1]], "opacity": 1.1}),
                               ("stroke", {"points": [[0, 0], [1, 1]], "pressure": None}),
                               ("stroke", {"points": [[0, 0], [1, 1]], "smooth": 1}),
                               ("set_color", {"color": "not-a-color"}),
                               ("create_layer", {"blending_mode": "erase"}),
                               ("select_rect", {"x": 0, "y": 0, "width": True, "height": 2}),
                               ("stroke", {"points": [[0, 0], [1, 1]], "curve": "bezier"})):
            with self.subTest(action=action, params=params):
                self.assertIn("error", self.run_command(action, **params))
        self.assertEqual(self.node.calls, [])
        self.assertEqual(self.document.nodes, [])

    def test_parsed_params_cannot_be_changed(self):
        raw = {"action": "stroke", "params": {"points": [[0, 0], [1, 1]]}}
        prepared = compiler.prepare(raw)
        raw["params"]["points"][0][0] = 99

        self.assertEqual(prepared.params["points"][0][0], 0)
        with self.assertRaises(TypeError):
            prepared.params["smooth"] = False
        with self.assertRaises(FrozenInstanceError):
            prepared.samples = ()

    def test_native_fill_uses_fill_style_without_outline(self):
        result = self.run_command("fill_polygon", points=[[10, 10], [20, 10], [20, 20]], color="red", smooth=False)

        self.assertEqual(result["engine"], "native")
        self.assertEqual(self.node.calls[0][2:4], ("None", "ForegroundColor"))
        self.assertEqual(self.document.nodes, [])

    def test_generated_gradient_writes_detached_then_attaches_above_target(self):
        before = (self.node.uid, self.node.pixels)

        result = self.run_command("gradient_polygon", points=[[10, 10], [20, 10], [20, 20]], color="red", gradient_end_color="blue", smooth=False)

        self.assertTrue(result["independent_layer"])
        self.assertEqual(result["target_layer_id"], "target")
        generated = self.document.nodes[0]
        self.assertEqual(self.document.root.children, [self.node, generated])
        self.assertEqual(self.document.events[:4], [("convert", generated.uid, STANDARD_SRGB, STANDARD_SRGB, False),
                                                   ("detached_write", generated.uid),
                                                   ("convert", generated.uid, STANDARD_SRGB, STANDARD_SRGB, True),
                                                   ("attach", generated.uid, "target")])
        self.assertEqual((self.node.uid, self.node.pixels), before)
        self.assertIs(self.document.active, generated)

    def test_generated_feather_is_independent_layer(self):
        result = self.run_command("fill_polygon", points=[[10, 10], [20, 10], [20, 20]], feather=3)

        self.assertEqual(result["mode"], "generated_layer")
        self.assertEqual(self.node.calls, [])
        self.assertEqual(len(self.document.nodes), 1)

    def test_generated_activation_targets_batch_preview_and_stroke(self):
        preview = ModuleType(PACKAGE + ".preview")
        preview_targets = []
        def export_preview(document, filename, **kwargs):
            preview_targets.append(document.activeNode())
            return {"path": "output.png", "width": 160, "height": 100}
        preview.export_preview = export_preview
        children = [{"action": "gradient_polygon", "params": {"points": [[10, 10], [20, 10], [20, 20]],
                      "color": "red", "gradient_end_color": "blue"}},
                    {"action": "get_canvas"},
                    {"action": "stroke", "params": {"points": [[10, 10], [20, 10]]}}]
        queue, request = self.queued_batch(children)

        with patch.dict(sys.modules, {preview.__name__: preview}):
            for _ in children:
                queue.process_one(self.executor.begin)

        self.assertEqual(request.wait()["completed_count"], 3)
        generated = self.document.nodes[0]
        self.assertEqual(preview_targets, [generated])
        self.assertIs(self.document.active, generated)
        self.assertEqual(self.node.calls, [])
        self.assertEqual(len(generated.calls), 1)

    def test_standalone_generated_keeps_native_autoactivation_after_wait(self):
        with patch.object(self.document, "setActiveNode", wraps=self.document.setActiveNode) as activate:
            result = self.run_command("gradient_polygon", points=[[10, 10], [20, 10], [20, 20]],
                                      color="red", gradient_end_color="blue")

        self.assertEqual(result["status"], "ok")
        activate.assert_not_called()
        self.assertIs(self.document.active, self.document.nodes[0])

    def test_generated_explicitly_activates_when_attachment_does_not(self):
        self.document.auto_activate = False
        with patch.object(self.document, "setActiveNode", wraps=self.document.setActiveNode) as activate:
            result = self.run_command("gradient_polygon", points=[[10, 10], [20, 10], [20, 20]],
                                      color="red", gradient_end_color="blue")

        self.assertEqual(result["status"], "ok")
        activate.assert_called_once_with(self.document.nodes[0])
        self.assertIs(self.document.active, self.document.nodes[0])

    def test_create_after_generated_places_b_above_g_above_a(self):
        children = [{"action": "gradient_polygon", "params": {"points": [[10, 10], [20, 10], [20, 20]],
                     "color": "red", "gradient_end_color": "blue"}},
                    {"action": "create_layer", "params": {"name": "B"}},
                    {"action": "stroke", "params": {"points": [[10, 10], [20, 10]]}}]

        result = self.run_command("batch", commands=children)

        generated, upper = self.document.nodes
        self.assertEqual(result["completed_count"], 3)
        self.assertEqual(self.document.root.children, [self.node, generated, upper])
        self.assertIs(self.document.active, upper)
        self.assertEqual(len(upper.calls), 1)
        self.assertEqual((self.node.calls, generated.calls), ([], []))

    def test_standalone_attachment_view_switch_does_not_restore_target(self):
        native_wait = self.document.waitForDone
        def wait():
            native_wait()
            if any(node.parent is not None for node in self.document.nodes):
                self.app.view = ViewDouble(self.document)
        with patch.object(self.document, "waitForDone", side_effect=wait), patch.object(self.document, "setActiveNode", wraps=self.document.setActiveNode) as activate:
            result = self.run_command("gradient_polygon", points=[[10, 10], [20, 10], [20, 20]],
                                      color="red", gradient_end_color="blue")

        self.assertIn("error", result)
        self.assertEqual(result["layer_id"], self.document.nodes[0].uid)
        activate.assert_not_called()
        self.assertIs(self.document.active, self.document.nodes[0])

    def test_attachment_context_changes_are_not_adopted_or_overwritten(self):
        for change in ("document", "view", "layer", "extra_view"):
            with self.subTest(change=change):
                self.setUp()
                unrelated = NodeDouble(self.document, "unrelated", "unrelated")
                replacement = DocumentDouble(self.app)
                native_wait = self.document.waitForDone
                def wait():
                    native_wait()
                    if not any(node.parent is not None for node in self.document.nodes):
                        return
                    if change == "document":
                        self.app.document = replacement
                    elif change == "view":
                        self.app.view = ViewDouble(self.document)
                    elif change == "layer":
                        self.document.active = unrelated
                    else:
                        self.app.extra_views.append(ViewDouble(self.document))
                children = [{"action": "set_color", "params": {"color": "red"}},
                            {"action": "gradient_polygon", "params": {"points": [[10, 10], [20, 10], [20, 20]],
                              "color": "red", "gradient_end_color": "blue"}}, {"action": "clear"}]
                queue, request = self.queued_batch(children)
                queue.process_one(self.executor.begin)

                with patch.object(self.document, "waitForDone", side_effect=wait), patch.object(self.document, "setActiveNode", wraps=self.document.setActiveNode) as activate:
                    queue.process_one(self.executor.begin)
                    queue.process_one(self.executor.begin)

                result = request.wait()
                self.assertEqual((result["completed_count"], result["failing_index"]), (1, 1))
                self.assertEqual(result["failing_result"]["layer_id"], self.document.nodes[0].uid)
                self.assertFalse(result["retry_safe"])
                activate.assert_not_called()
                self.assertEqual(self.node.calls, [])
                self.assertEqual(replacement.target.calls, [])
                if change == "layer":
                    self.assertIs(self.document.active, unrelated)
                else:
                    self.assertIs(self.document.active, self.document.nodes[0])

    def test_generated_preserve_alpha_is_rejected_for_both_operations(self):
        for action, extra in (("fill_polygon", {"feather": 2}), ("gradient_polygon", {"color": "red", "gradient_end_color": "blue"})):
            with self.subTest(action=action):
                result = self.run_command(action, points=[[10, 10], [20, 10], [20, 20]], preserve_alpha=True, **extra)

                self.assertIn("error", result)
        self.assertEqual(self.document.nodes, [])

    def test_generated_selection_reads_exact_global_patch_bbox(self):
        selected = SelectionDouble()
        selected.setPixelData(bytes((128, 255)), 15, 10, 2, 1)
        self.document.selected = selected
        expected = b"".join(bytes((0, 0, 255, 128 if horizontal == 15 else 255))
                            if vertical == 10 and horizontal in (15, 16) else bytes(4)
                            for vertical in range(9, 21) for horizontal in range(9, 21))

        result = self.run_command("gradient_polygon", points=[[10, 10], [20, 10], [20, 20], [10, 20]], color="red", gradient_end_color="red", smooth=False)

        self.assertEqual(result["status"], "ok")
        layer = self.document.nodes[0]
        self.assertEqual(layer.region, (9, 9, 12, 12))
        self.assertEqual(selected.reads, [(9, 9, 12, 12)])
        self.assertEqual(layer.pixels, expected)

    def test_generated_rejects_unsupported_color_depth_without_attachment(self):
        self.document.depth = "U16"

        result = self.run_command("gradient_polygon", points=[[10, 10], [20, 10], [20, 20]], color="red", gradient_end_color="blue")

        self.assertIn("error", result)
        self.assertEqual(self.document.nodes, [])
        self.assertEqual(self.document.root.children, [self.node])

    def test_managed_color_double_converts_nonlinear_rgb_and_preserves_alpha(self):
        managed = ManagedColorDouble("RGBA", "F32", LINEAR_PROFILE)
        managed.setComponents([.25, .0625, 1, .4])

        managed.setColorSpace("RGBA", "U8", STANDARD_SRGB)

        self.assertEqual(managed.components(), [1, .25, .5, .4])
        self.assertEqual(managed.componentsOrdered(), [.5, .25, 1, .4])

    def test_generated_gradient_converts_whole_raster_after_srgb_write(self):
        self.document.profile = LINEAR_PROFILE
        points = [[10, 10], [20, 10], [20, 20], [10, 20]]
        patch = commands.polygon_patch(points, 160, 100, smooth=False,
                                       color=(64, 128, 192, 255), gradient_end_color=(192, 128, 64, 255))
        expected = bytes(value if index % 4 == 3 else round((value / 255) ** 2 * 255)
                         for index, value in enumerate(patch[4]))
        before = (self.node.pixels, self.node.profile)

        result = self.run_command("gradient_polygon", points=points, color="#4080c0",
                                  gradient_end_color="#c08040", smooth=False)

        self.assertEqual(result["status"], "ok")
        generated = self.document.nodes[0]
        self.assertEqual(generated.pixels, expected)
        self.assertEqual(generated.write_profiles, [STANDARD_SRGB])
        self.assertEqual(generated.profile, LINEAR_PROFILE)
        self.assertEqual(self.document.events[:4], [("convert", generated.uid, LINEAR_PROFILE, STANDARD_SRGB, False),
                                                   ("detached_write", generated.uid),
                                                   ("convert", generated.uid, STANDARD_SRGB, LINEAR_PROFILE, True),
                                                   ("attach", generated.uid, "target")])
        self.assertEqual((self.node.pixels, self.node.profile), before)
        self.assertIs(self.document.active, generated)

    def test_feathered_foreground_copies_original_space_without_display_conversion(self):
        self.document.profile = LINEAR_PROFILE
        foreground = ManagedColorDouble("RGBA", "F32", LINEAR_PROFILE)
        foreground.setComponents([.25, .0625, 1, .4])
        original = foreground.components()
        points = [[10, 10], [20, 10], [20, 20], [10, 20]]
        selected = SelectionDouble()
        selected.setPixelData(bytes([128]) * 160 * 100, 0, 0, 160, 100)
        self.document.selected = selected
        raster = commands.polygon_patch(points, 160, 100, smooth=False, feather=2, color=(128, 64, 255, 102))
        x, y, width, height, pixels = raster
        masked = commands.apply_selection_bgra(pixels, selected.pixelData(x, y, width, height))
        expected = bytes(value if index % 4 == 3 else round((value / 255) ** 2 * 255)
                         for index, value in enumerate(masked))

        with patch.object(self.app.view, "foregroundColor", return_value=foreground), patch.object(foreground, "colorForCanvas", side_effect=AssertionError("Display conversion must not be used")):
            result = self.run_command("fill_polygon", points=points, feather=2, smooth=False)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.document.nodes[0].pixels, expected)
        self.assertEqual(foreground.components(), original)
        self.assertEqual((foreground.model, foreground.depth, foreground.profile), ("RGBA", "F32", LINEAR_PROFILE))
        self.assertEqual(foreground.conversions, [])

    def test_unavailable_generated_source_or_target_profile_prevents_attachment(self):
        for missing in (STANDARD_SRGB, LINEAR_PROFILE):
            with self.subTest(missing=missing):
                self.setUp()
                self.document.profile = LINEAR_PROFILE
                self.app.profile_names.remove(missing)

                result = self.run_command("gradient_polygon", points=[[10, 10], [20, 10], [20, 20]],
                                          color="#808080", gradient_end_color="#404040")

                self.assertIn("error", result)
                self.assertEqual(self.document.nodes, [])
                self.assertEqual(self.document.root.children, [self.node])
                self.assertEqual(self.node.pixels, b"")

    def test_failed_detached_profile_conversion_does_not_attach_or_mutate_target(self):
        for failing in (STANDARD_SRGB, LINEAR_PROFILE):
            with self.subTest(failing=failing):
                self.setUp()
                self.document.profile = LINEAR_PROFILE
                self.app.node_conversion_failures.add(failing)

                result = self.run_command("gradient_polygon", points=[[10, 10], [20, 10], [20, 20]],
                                          color="#808080", gradient_end_color="#404040")

                self.assertIn("error", result)
                self.assertEqual(self.document.root.children, [self.node])
                self.assertEqual(self.node.pixels, b"")
                self.assertIsNone(self.document.nodes[0].parent)
                self.assertEqual(self.document.nodes[0].write_profiles, [] if failing == STANDARD_SRGB else [STANDARD_SRGB])

    def test_foreground_conversion_failure_prevents_generated_attachment(self):
        with patch.object(ManagedColorDouble, "setColorSpace", return_value=False):
            result = self.run_command("fill_polygon", points=[[10, 10], [20, 10], [20, 20]], feather=2)

        self.assertIn("error", result)
        self.assertEqual(self.document.nodes, [])
        self.assertEqual(self.document.root.children, [self.node])

    def test_foreground_conversion_copies_non_rgba_source_components(self):
        source = ManagedColorDouble("CMYKA", "F32", LINEAR_PROFILE)
        source.setComponents([.75, .9375, 0, 0, .4])

        rgba = self.executor.srgb_components(source)

        self.assertEqual(rgba, (128, 64, 255, 102))
        self.assertEqual(source.components(), [.75, .9375, 0, 0, .4])
        self.assertEqual((source.model, source.depth, source.profile), ("CMYKA", "F32", LINEAR_PROFILE))
        self.assertEqual(source.conversions, [])

    def test_unregistered_foreground_profile_prevents_generated_attachment(self):
        foreground = ManagedColorDouble("RGBA", "F32", "unavailable.icc")
        foreground.setComponents([.25, .5, .75, 1])
        with patch.object(self.app.view, "foregroundColor", return_value=foreground):
            result = self.run_command("fill_polygon", points=[[10, 10], [20, 10], [20, 20]], feather=2)

        self.assertIn("error", result)
        self.assertEqual(self.document.nodes, [])
        self.assertEqual(self.document.root.children, [self.node])
        self.assertEqual(foreground.components(), [.25, .5, .75, 1])

    def test_get_color_at_converts_document_bgra_to_srgb_preserving_alpha(self):
        self.document.profile = LINEAR_PROFILE
        self.document.root.region = (10, 20, 1, 1)
        self.document.root.pixels = bytes([16, 64, 144, 37])

        result = self.run_command("get_color_at", x=10, y=20)

        self.assertEqual(result, {"status": "ok", "color": "#c08040", "r": 192, "g": 128, "b": 64, "a": 37})
        self.assertEqual(self.document.root.pixels, bytes([16, 64, 144, 37]))

    def test_get_color_at_rounds_clamps_rgb_and_keeps_original_alpha(self):
        self.document.root.region = (10, 20, 1, 1)
        self.document.root.pixels = bytes([16, 64, 144, 37])
        with patch.object(ManagedColorDouble, "componentsOrdered", return_value=[-.1, .501, 1.2, .9]):
            result = self.run_command("get_color_at", x=10, y=20)

        self.assertEqual(result, {"status": "ok", "color": "#0080ff", "r": 0, "g": 128, "b": 255, "a": 37})

    def test_get_color_at_rejects_unavailable_profiles_and_failed_conversion(self):
        for failure in ("source", "destination", "conversion"):
            with self.subTest(failure=failure):
                self.setUp()
                self.document.profile = LINEAR_PROFILE
                self.document.root.region = (10, 20, 1, 1)
                self.document.root.pixels = bytes([16, 64, 144, 37])
                if failure != "conversion":
                    self.app.profile_names.remove(LINEAR_PROFILE if failure == "source" else STANDARD_SRGB)
                with patch.object(ManagedColorDouble, "setColorSpace", return_value=failure != "conversion"):
                    result = self.run_command("get_color_at", x=10, y=20)

                self.assertIn("error", result)
                self.assertEqual(self.document.root.pixels, bytes([16, 64, 144, 37]))

    def test_get_color_at_retains_non_rgba_u8_rejection(self):
        self.document.depth = "U16"

        result = self.run_command("get_color_at", x=10, y=20)

        self.assertIn("error", result)

    def test_select_rect_global_bbox_and_deselect_none(self):
        result = self.run_command("select_rect", x=20, y=30, width=4, height=3)

        self.assertEqual(result["bbox"], [20, 30, 4, 3])
        self.assertEqual(self.document.selected.region, (20, 30, 4, 3))
        self.assertEqual(self.document.selected.data, bytes([255]) * 12)
        self.assertEqual(self.run_command("deselect")["status"], "ok")
        self.assertIsNone(self.document.selected)

    def test_select_ellipse_has_real_qt_coverage(self):
        result = self.run_command("select_ellipse", x=20, y=30, width=10, height=10)

        self.assertEqual(result["bbox"], [20, 30, 10, 10])
        self.assertEqual(self.document.selected.data[55], 255)
        self.assertLess(self.document.selected.data[0], 255)

    def test_select_polygon_defaults_to_linear(self):
        result = self.run_command("select_polygon", points=[[20, 30], [30, 30], [30, 40]])

        self.assertEqual(result["bbox"], [20, 30, 10, 10])
        self.assertGreater(sum(self.document.selected.data), 0)

    def test_select_by_alpha_thresholds_bytes_in_node_bbox(self):
        self.node.region = (20, 30, 2, 2)
        self.node.pixels = bytes([0, 0, 255, 0, 0, 0, 255, 20, 0, 0, 255, 128, 0, 0, 255, 255])

        result = self.run_command("select_by_alpha", threshold=128)

        self.assertEqual(result["bbox"], [20, 30, 2, 2])
        self.assertEqual(self.document.selected.data, bytes([0, 0, 255, 255]))

    def test_fill_selection_requires_selection_before_paint(self):
        result = self.run_command("fill_selection")

        self.assertIn("error", result)
        self.assertEqual(self.node.calls, [])

    def test_fill_selection_is_native_and_restores_alpha(self):
        self.document.selected = SelectionDouble()

        result = self.run_command("fill_selection", color="red", preserve_alpha=True)

        self.assertEqual(result["engine"], "native")
        self.assertEqual(self.node.calls[0][2:5], ("None", "ForegroundColor", True))
        self.assertFalse(self.node.alpha)

    def test_legacy_fill_circle_and_clear_never_write_attached_pixels(self):
        fill_result = self.run_command("fill", x=10, y=20, radius=5)
        clear_result = self.run_command("clear")

        self.assertEqual((fill_result["engine"], clear_result["engine"]), ("native", "native"))
        self.assertEqual(self.node.calls[0][1].boundingRect().toRect(), QRect(5, 15, 10, 10))
        self.assertEqual(self.document.events, [])

    def test_draw_shape_filled_outline_and_line(self):
        for shape in ("rectangle", "ellipse", "line"):
            with self.subTest(shape=shape):
                result = self.run_command("draw_shape", shape=shape, x=10, y=20, width=20, height=10, fill=False)

                self.assertEqual(result["status"], "ok")
                self.assertEqual(self.node.calls[-1][2:4], ("ForegroundColor", "None"))

    def test_nested_group_order_copy_and_ungroup_preserve_children(self):
        outer = self.run_command("create_group")["layer_id"]
        inner = self.run_command("create_group", parent_id=outer)["layer_id"]
        first = self.run_command("create_layer", parent_id=inner)["layer_id"]
        last = self.run_command("create_layer", above_id=first)["layer_id"]
        self.run_command("move_layer", layer_id="target", parent_id=inner, above_id=first)
        copy = self.run_command("duplicate_layer", layer_id=outer, name="Copy")["layer_id"]
        self.assertNotEqual(outer, copy)
        self.assertEqual(len(self.document.root.children[-1].children[0].children), 3)
        lifted = self.run_command("ungroup", layer_id=inner)
        self.assertEqual(lifted["child_ids"], [first, "target", last])
        self.assertEqual(lifted["active_layer_id"], last)
        self.assertEqual([n.uid for n in self.document.root.children[0].children], lifted["child_ids"])

    def test_batch_aliases_resolve_ids_and_keep_alpha_settings(self):
        commands_list = [{"action": "create_group", "as": "hair"},
                         {"action": "create_layer", "as": "shadow", "params": {"parent_id": "$hair", "inherit_alpha": True}},
                         {"action": "set_layer_properties", "params": {"layer_id": "$shadow", "locked": True}}]
        result = self.run_command("batch", commands=commands_list)
        self.assertEqual(result["results"][1]["parent_id"], result["aliases"]["hair"])
        self.assertTrue(result["results"][2]["locked"])
        self.assertTrue(result["results"][2]["inherit_alpha"])
        for invalid in [commands_list[::-1], commands_list[:1] * 2]:
            before = self.run_command("list_layers")
            self.assertIn("error", self.run_command("batch", commands=invalid))
            self.assertEqual(self.run_command("list_layers"), before)
    def test_whole_canvas_mapping_reuses_validated_points(self):
        result = self.run_command("stroke", coordinate_space=[80, 50], points=[[1, 2], [6, 8]])
        self.assertEqual(result["status"], "ok")
        path = self.node.calls[0][1]
        self.assertEqual((path.currentPosition().x(), path.currentPosition().y()), (12, 16))

    def test_invalid_moves_leave_tree_unchanged(self):
        outer = self.run_command("create_group")["layer_id"]
        inner = self.run_command("create_group", parent_id=outer)["layer_id"]
        before = self.run_command("list_layers")
        for parent, above in [(inner, None), (outer, None), ("target", None), ("root", inner)]:
            result = self.run_command("move_layer", layer_id=outer, parent_id=parent, above_id=above)
            self.assertIn("error", result)
            self.assertEqual(self.run_command("list_layers"), before)

    def test_uuid_round_trip(self):
        from PyQt5.QtCore import QUuid
        uid = "5979982d-88d7-4d5e-82fb-b3f90ed2fb4a"
        with patch.object(self.node, "uniqueId", return_value=QUuid(uid)):
            listing = self.run_command("list_layers")
            self.assertEqual(listing["active_layer_id"], uid)
            self.assertEqual(listing["layers"][0]["layer_id"], uid)
            self.assertEqual(self.run_command("set_active_layer", layer_id=uid)["layer_id"], uid)
            self.assertIn("error", self.run_command("set_active_layer", layer_id=str(QUuid(uid))))

    def test_layers_preserve_ids_and_properties(self):
        created = self.run_command("create_layer", name="Overlay", blending_mode="overlay")
        layer_id = created["layer_id"]

        changed = self.run_command("set_layer_properties", layer_id=layer_id, opacity=.5, visible=False, preserve_alpha=True, name="Changed")

        self.assertEqual(changed["layer_id"], layer_id)
        self.assertEqual(changed["name"], "Changed")
        self.assertAlmostEqual(changed["opacity"], 128 / 255)
        self.assertFalse(changed["visible"])
        self.assertTrue(changed["preserve_alpha"])
        self.assertEqual(self.run_command("set_active_layer", layer_id="target")["layer_id"], "target")
        self.assertEqual(len(self.run_command("list_layers")["layers"]), 2)

    def test_layer_operations_require_explicit_valid_id_and_known_params(self):
        for action in ("delete_layer", "merge_down"):
            for params in ({}, {"layer_id": None}, {"layer_id": ""}, {"layer_id": 7},
                           {"layer_id": "target", "unknown": True}):
                with self.subTest(action=action, params=params):
                    result = self.run_command(action, **params)

                    self.assertIn("error", result)
                    self.assertFalse(result["execution_started"])
        self.assertEqual(self.document.events, [])

    def test_layer_operations_refuse_root_missing_detached_and_locks(self):
        for action in ("delete_layer", "merge_down"):
            for invalid in ("root", "missing", "detached", "node_lock", "parent_lock"):
                with self.subTest(action=action, invalid=invalid):
                    self.setUp()
                    upper = self.document.createNode("upper", "paintlayer")
                    self.document.root.addChildNode(upper, self.node)
                    self.document.waitForDone()
                    self.document.events.clear()
                    layer_id = upper.uid
                    if invalid in ("root", "missing"):
                        layer_id = invalid
                    elif invalid == "detached":
                        with patch.object(self.executor, "layer", return_value=self.document.createNode("detached", "paintlayer")):
                            result = self.run_command(action, layer_id=layer_id)
                    elif invalid == "node_lock":
                        upper.lock = True
                    else:
                        self.document.root.lock = True
                    if invalid != "detached":
                        result = self.run_command(action, layer_id=layer_id)

                    self.assertIn("error", result)
                    self.assertFalse(result["execution_started"])
                    self.assertEqual(self.document.events, [])

    def test_delete_active_layer_reacquires_survivor_for_batch_stroke(self):
        upper = self.run_command("create_layer")["layer_id"]
        children = [{"action": "delete_layer", "params": {"layer_id": upper}},
                    {"action": "stroke", "params": {"points": [[10, 10], [20, 10]]}}]

        result = self.run_command("batch", commands=children)

        self.assertEqual(result["completed_count"], 2)
        self.assertEqual(result["results"][0], {"status": "ok", "deleted_layer_id": upper, "active_layer_id": "target"})
        self.assertIs(self.document.active, self.node)
        self.assertEqual(self.document.root.children, [self.node])
        self.assertEqual(len(self.node.calls), 1)
        self.assertIsNone(self.document.nodes[0].parent)

    def test_delete_inactive_layer_keeps_existing_focus(self):
        upper_id = self.run_command("create_layer")["layer_id"]
        upper = self.document.active

        result = self.run_command("delete_layer", layer_id="target")

        self.assertEqual(result, {"status": "ok", "deleted_layer_id": "target", "active_layer_id": upper_id})
        self.assertIs(self.document.active, upper)
        self.assertEqual(self.document.root.children, [upper])

    def test_delete_last_layer_returns_null_active_and_allows_batch_query(self):
        result = self.run_command("batch", commands=[{"action": "delete_layer", "params": {"layer_id": "target"}},
                                                    {"action": "list_layers"}])

        self.assertEqual(result["completed_count"], 2)
        self.assertEqual(result["results"][0], {"status": "ok", "deleted_layer_id": "target", "active_layer_id": None})
        self.assertEqual(result["results"][1]["layers"], [])
        self.assertIsNone(self.document.active)

    def test_delete_group_with_active_child_selects_attached_sibling(self):
        group = self.document.createNode("group", "grouplayer")
        self.document.root.addChildNode(group, self.node)
        child = self.document.createNode("child", "paintlayer")
        group.addChildNode(child, None)
        self.document.waitForDone()

        result = self.run_command("delete_layer", layer_id=group.uid)

        self.assertEqual(result["active_layer_id"], "target")
        self.assertIs(self.document.active, self.node)
        self.assertEqual(self.document.root.children, [self.node])

    def test_delete_false_result_is_not_success(self):
        with patch.object(self.node, "remove", return_value=False):
            result = self.run_command("delete_layer", layer_id="target")

        self.assertIn("error", result)
        self.assertTrue(result["outcome_uncertain"])
        self.assertFalse(result["retry_safe"])
        self.assertEqual(self.document.root.children, [self.node])

    def test_merge_none_result_reacquires_new_uuid_for_batch_stroke(self):
        upper_id = self.run_command("create_layer")["layer_id"]
        self.document.active = self.node

        result = self.run_command("batch", commands=[{"action": "merge_down", "params": {"layer_id": upper_id}},
                                                    {"action": "stroke", "params": {"points": [[10, 10], [20, 10]]}}])

        merged = self.document.nodes[-1]
        self.assertEqual(result["completed_count"], 2)
        self.assertEqual(result["results"][0]["merged_layer_id"], upper_id)
        self.assertEqual(result["results"][0]["layer_id"], merged.uid)
        self.assertEqual(result["results"][0]["active_layer_id"], merged.uid)
        self.assertNotIn(merged.uid, (upper_id, "target"))
        self.assertEqual(self.document.root.children, [merged])
        self.assertIs(self.document.active, merged)
        self.assertEqual(len(merged.calls), 1)
        self.assertEqual(self.document.events[-1][0], "merge")

    def test_merge_handles_attached_or_stale_returned_wrapper(self):
        for returned_attached in (True, False):
            with self.subTest(returned_attached=returned_attached):
                self.setUp()
                self.run_command("create_layer")
                upper = self.document.active
                native = upper.mergeDown
                def merge():
                    native()
                    return self.document.active if returned_attached else upper

                with patch.object(upper, "mergeDown", side_effect=merge):
                    result = self.run_command("merge_down", layer_id=upper.uid)

                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["layer_id"], self.document.active.uid)
                self.assertEqual(self.document.root.children, [self.document.active])

    def test_merge_refuses_bottom_or_locked_lower_sibling_before_selection(self):
        for locked in (False, True):
            with self.subTest(locked=locked):
                self.setUp()
                layer_id = "target"
                if locked:
                    layer_id = self.run_command("create_layer")["layer_id"]
                    self.node.lock = True
                self.document.active = self.node
                self.document.events.clear()
                with patch.object(self.document, "setActiveNode", wraps=self.document.setActiveNode) as activate:
                    result = self.run_command("merge_down", layer_id=layer_id)

                self.assertIn("error", result)
                self.assertFalse(result["execution_started"])
                self.assertEqual(self.document.events, [])
                activate.assert_not_called()

    def test_merge_noop_or_ambiguous_mutation_never_deletes_input_as_fallback(self):
        for ambiguous in (False, True):
            with self.subTest(ambiguous=ambiguous):
                self.setUp()
                self.run_command("create_layer")
                upper = self.document.active
                native = upper.mergeDown
                def merge():
                    if ambiguous:
                        native()
                        extra = self.document.createNode("unexpected", "paintlayer")
                        self.document.root.addChildNode(extra, None)
                    return None

                with patch.object(upper, "mergeDown", side_effect=merge), patch.object(upper, "remove", wraps=upper.remove) as remove:
                    result = self.run_command("merge_down", layer_id=upper.uid)

                self.assertIn("error", result)
                self.assertTrue(result["outcome_uncertain"])
                self.assertFalse(result["retry_safe"])
                remove.assert_not_called()
                self.assertEqual(len(self.document.root.children), 2)

    def test_layer_operation_external_focus_changes_stop_without_overwrite(self):
        for action in ("delete_layer", "merge_down"):
            for change in ("document", "view", "layer", "extra_view"):
                with self.subTest(action=action, change=change):
                    self.setUp()
                    upper_id = self.run_command("create_layer")["layer_id"]
                    upper = self.document.active
                    spacer = self.document.createNode("spacer", "paintlayer")
                    self.document.root.addChildNode(spacer, upper)
                    other = self.document.createNode("other", "paintlayer")
                    self.document.root.addChildNode(other, spacer)
                    self.document.waitForDone()
                    self.document.active = upper
                    native_wait = self.document.waitForDone
                    native = upper.remove if action == "delete_layer" else upper.mergeDown
                    mutated = []
                    def mutate():
                        returned = native()
                        mutated.append(True)
                        return returned
                    def wait():
                        native_wait()
                        if not mutated:
                            return
                        if change == "document":
                            self.app.document = DocumentDouble(self.app)
                        elif change == "view":
                            self.app.view = ViewDouble(self.document)
                        elif change == "layer":
                            self.document.active = other
                        else:
                            self.app.extra_views.append(ViewDouble(self.document))
                    method = "remove" if action == "delete_layer" else "mergeDown"
                    queue, request = self.queued_batch([{"action": action, "params": {"layer_id": upper_id}}, {"action": "clear"}])
                    with patch.object(upper, method, side_effect=mutate), patch.object(self.document, "waitForDone", side_effect=wait), patch.object(self.document, "setActiveNode", wraps=self.document.setActiveNode) as activate:
                        queue.process_one(self.executor.begin)

                    result = request.wait()
                    self.assertEqual(result["completed_count"], 0)
                    self.assertTrue(result["outcome_uncertain"])
                    self.assertFalse(result["retry_safe"])
                    self.assertEqual(activate.call_count, 1 if action == "merge_down" else 0)
                    self.assertEqual(other.calls, [])
                    if change == "layer":
                        self.assertIs(self.document.active, other)

    def test_temporary_mode_restores_eraser_after_composite_change(self):
        self.run_command("set_brush", blending_mode="screen")
        before = self.run_command("set_brush", eraser=True)
        self.assertTrue(before["eraser"])
        self.run_command("stroke", points=[[0, 0], [10, 10]], blending_mode="multiply")
        self.assertTrue(self.node.calls)
        self.assertEqual(self.run_command("get_current_brush"), before)

    def test_color_change_and_plain_stroke_keep_eraser(self):
        self.run_command("set_brush", eraser=True)
        self.run_command("set_color", color="#aa8080")
        self.assertTrue(self.app.view.eraserMode())
        self.run_command("stroke", points=[[0, 0], [6, 12]])
        self.assertTrue(self.node.calls)
        self.assertTrue(self.app.view.eraserMode())

    def test_temporary_mode_restores_named_brush_and_gui_on_failure(self):
        self.run_command("set_brush", blending_mode="screen", context="ink")
        modes = []
        def fail(*args):
            modes.append(self.app.view.currentBlendingMode())
            raise RuntimeError("brush failed")
        with patch.object(self.node, "paintPath", side_effect=fail):
            result = self.run_command("draw", context="ink", code="M0 0 L40 40", blending_mode="multiply")
        self.assertIn("brush failed", result["error"])
        self.assertEqual(modes, ["multiply"])
        self.assertEqual(self.run_command("get_current_brush", context="ink")["blending_mode"], "screen")
        self.assertEqual(self.app.view.currentBlendingMode(), "normal")

    def test_preset_remembers_its_own_mode_after_temporary_stroke(self):
        view = self.app.view
        modes = {"Other": "screen"}
        def switch(preset):
            modes[view.preset.name()] = view.mode
            view.preset = preset
            view.mode = modes[preset.name()]
        other = SimpleNamespace(name=lambda: "Other")
        with patch.object(view, "setCurrentBrushPreset", side_effect=switch), \
             patch.object(self.app, "resources", return_value={"Other": other}):
            self.run_command("stroke", points=[[1, 2], [4, 5]], preset="Other", blending_mode="multiply")
        self.assertTrue(self.node.calls)
        self.assertEqual((view.preset.name(), view.mode, modes["Other"]), ("Basic", "normal", "screen"))

    def test_compiled_plan_counts_top_level_commands_and_expanded_paths(self):
        raw = {"action": "batch", "params": {"commands": [
            {"action": "create_layer"}, {"action": "draw", "params": {"code": "repeat 3 1 1 M0 0 L5 6"}},
            {"action": "stroke", "params": {"paths": [[[1, 2], [3, 4]], [[4, 6], [7, 9]]]}}]}}
        plan = compiler.prepare(raw).plan(raw)
        self.assertEqual((plan["command_count"], plan["step_count"], plan["path_count"]), (3, 6, 5))

    def test_invalid_blend_cannot_create_a_trial_layer(self):
        for code, mode in (("M0 0 L1 1", "unknown"), ("taper M0 0 L20 20", "screen")):
            result = self.run_command("draw", code=code, size=2, blending_mode=mode, trial="Draft")
            self.assertIn("error", result)
        self.assertEqual(self.document.root.children, [self.node])

    def test_temporary_brush_restored_after_paint_failure(self):
        before = self.run_command("set_brush", size=2.5, flow=.4, rotation=23, eraser=True)
        self.assertEqual((before["size"], before["flow"], before["rotation"], before["eraser"]), (2.5, .4, 23, True))
        self.node.fail_paint = True
        result = self.run_command("stroke", points=[[0, 0], [1, 1]], preset="Basic", exact_match=True,
                                  size=7, rotation=90, flow=0, eraser=False)
        self.assertIn("error", result)
        self.assertEqual(self.run_command("get_current_brush"), before)
        self.assertIn("error", self.run_command("set_brush", preset="Bas", exact_match=True))
        for field in ({"flow": 2}, {"rotation": 361}, {"eraser": 1}, {"exact_match": "false"}):
            self.assertIn("error", self.run_command("set_brush", **field))

    def test_catalog_and_brush_pagination_share_installed_names(self):
        presets = {name: object() for name in ("Ink C", "Ink a", "INK B", "Other")}
        with patch.object(self.app, "resources", return_value=presets):
            first = self.run_command("list_resources", kind="preset", filter="ink", limit=2)
            self.assertEqual((first["items"], first["next_offset"], first["total"]), (["Ink a", "INK B"], 2, 3))
            last = self.run_command("list_brushes", filter="Ink", offset=first["next_offset"])
            self.assertEqual((last["brushes"], last["next_offset"]), (["Ink C"], None))
            self.assertEqual(self.run_command("list_brushes", offset=55)["count"], 0)
            self.assertIn("Ambiguous", self.run_command("set_brush", preset="Ink")["error"])
            self.assertEqual(self.app.view.preset.name(), "Basic")

    def test_engine_filter_precedes_page_limit_and_does_not_guess_from_names(self):
        catalog = importlib.import_module(PACKAGE + ".catalog")
        presets = {"A Smudge": "paintbrush", "B": "colorsmudge", "C": "colorsmudge"}
        with patch.object(self.app, "resources", return_value=presets), patch.object(catalog, "_engine", side_effect=lambda r: r):
            page = self.run_command("list_resources", kind="preset", engine="colorsmudge", limit=1)
            self.assertEqual((page["items"], page["total"], page["next_offset"]), (["B"], 2, 1))
            tail = self.run_command("list_brushes", engine="colorsmudge", offset=page["next_offset"])
            self.assertEqual(tail["brushes"], ["C"])
            self.assertIn("error", self.run_command("list_resources", kind="palette", engine="paintbrush"))

    def test_unknown_presets_fail_before_allocating_a_preview(self):
        with patch.object(self.app, "createDocument") as create:
            for options in ({"presets": ["Basic", "unknown"]}, {"presets": ["Basic"]},
                            {"presets": ["A", "A"]}, {"preset": "A", "presets": ["A", "B"]}):
                self.assertIn("error", self.run_command("preview_brush", **options))
            create.assert_not_called()

    def test_only_registered_extensions_receive_valid_arguments(self):
        extensions = importlib.import_module(PACKAGE + ".extensions")
        called = []
        def measure(amount):
            called.append(amount)
            return self.document.width() * amount
        extensions.register("test.measure", measure, description="Scaled width", parameters={"amount": "integer"}, effects="read")
        self.addCleanup(extensions.unregister, "test.measure")
        entry = self.run_command("list_resources", kind="extension", filter="test.measure")["items"][0]
        self.assertEqual(entry["parameters"], {"amount": "integer"})
        for name, args in (("test.measure", {"amount": True}), ("test.measure", {}), ("test.absent", {})):
            failure = self.run_command("run_extension", name=name, arguments=args)
            self.assertIn("error", failure)
            self.assertFalse(failure["execution_started"])
        self.assertEqual(called, [])
        value = self.run_command("run_extension", name="test.measure", arguments={"amount": 2})
        self.assertEqual(value["result"], 2 * self.document.width())
        self.assertEqual(called, [2])

    def test_deform_category_and_preview_grid(self):
        brushes = importlib.import_module(PACKAGE + ".brushes")
        for preset in ("v) Distort Move", "DISTORT grow", "De-form", "液化"):
            self.assertTrue(brushes.matches(preset, "deform"))
        self.assertFalse(brushes.matches("Brush remover", "deform"))
        sample = self.document.createNode("Sample", "paintlayer")
        brushes.seed_grid(sample, ["#ffffff", "#112233"])
        pixels = sample.pixels
        self.assertEqual(pixels[:512*80*4], pixels[512*80*4:])
        self.assertEqual(pixels[:4], bytes.fromhex("332211ff"))
        self.assertEqual(pixels[32:36], bytes.fromhex("ffffffff"))

    def test_get_current_brush_and_persistent_opacity(self):
        self.run_command("set_brush", size=33, opacity=.25)

        result = self.run_command("get_current_brush")

        self.assertEqual((result["preset"], result["size"], result["opacity"]), ("Basic", 33, .25))

    def test_undo_and_redo_report_request_not_proven_history(self):
        results = [self.run_command(action) for action in ("undo", "redo")]

        self.assertEqual(self.app.triggers, ["edit_undo", "edit_redo"])
        self.assertTrue(all(result["history_verified"] is False for result in results))
        self.assertEqual([result["requested"] for result in results], ["undo", "redo"])

    def test_compact_modes_keep_fidelity_but_not_static_undo_note(self):
        for mode in ("errors", "summary", "full"):
            for pressure in (1, .5):
                stroke = {"action": "stroke", "params": {"points": [[10, 10], [18, 10]], "pressure": pressure}}
                command = compiler.prepare({"action": "batch", "params": {"commands": [stroke] * 2, "result_mode": mode}})
                reply = command.response(self.executor.execute(command))
                warnings = reply.get("warnings", [])
                self.assertEqual(commands.UNDO_STEPS_NOTE in warnings, mode == "full")
                self.assertEqual(len(warnings), int(mode == "full") + int(pressure < 1))

    def test_new_canvas_background_written_before_attachment(self):
        result = self.run_command("new_canvas", width=8, height=8, background="#80ff0000")

        self.assertEqual(result["status"], "ok")
        document = self.app.document
        self.assertEqual(document.events[0][0], "detached_write")
        self.assertEqual(document.events[1][0], "attach")
        self.assertEqual(document.nodes[0].pixels[:4], bytes([0, 0, 255, 128]))
        self.assertEqual([n.name() for n in document.root.childNodes()], ["Background", "paint"])
        self.assertIs(document.activeNode(), document.root.childNodes()[1])
        self.assertFalse(document.activeNode().pixels)
        self.assertEqual(document.profile, STANDARD_SRGB)

    def test_new_canvas_rejects_unavailable_standard_srgb_before_creation(self):
        self.app.profile_names.remove(STANDARD_SRGB)
        with patch.object(self.app, "createDocument", wraps=self.app.createDocument) as create:
            result = self.run_command("new_canvas", width=8, height=8)

        self.assertIn("error", result)
        create.assert_not_called()
        self.assertIs(self.app.document, self.document)

    def test_save_failure_restores_batch_mode(self):
        self.document.export_success = False
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_command("save", path=str(Path(directory) / "test.png"))

        self.assertIn("error", result)
        self.assertFalse(self.document.batch)

    def test_save_kra_uses_checked_file_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = str(Path(directory) / "test.kra")

            result = self.run_command("save", path=filename)

            self.assertEqual(result["path"], filename)
            self.assertTrue(Path(filename).is_file())
            self.assertEqual(self.document.filename, filename)
        self.assertFalse(self.document.batch)

    def test_kra_false_or_exception_restores_original_filename(self):
        for raises in (False, True):
            with self.subTest(raises=raises), tempfile.TemporaryDirectory() as directory:
                self.setUp()
                def save(filename):
                    self.document.filename = filename
                    if raises:
                        raise RuntimeError("Save failed")
                    return False
                with patch.object(self.document, "saveAs", side_effect=save):
                    result = self.run_command("save", path=str(Path(directory) / "failed.kra"))

                self.assertIn("error", result)
                self.assertEqual(self.document.filename, "original.kra")
                self.assertFalse(self.document.batch)

    def test_open_failure_is_not_reported_as_success(self):
        with tempfile.NamedTemporaryFile(suffix=".kra") as fixture:
            result = self.run_command("open_file", path=fixture.name)

        self.assertIn("error", result)
        self.assertIs(self.app.document, self.document)

    def test_preview_uses_lazy_worker_contract(self):
        preview = ModuleType(PACKAGE + ".preview")
        calls = []
        def export_preview(document, filename, **kwargs):
            calls.append((document, filename, kwargs))
            return {"path": "output.png", "width": 160, "height": 100}
        preview.export_preview = export_preview

        with patch.dict(sys.modules, {preview.__name__: preview}):
            result = self.run_command("get_canvas", show_grid=True, grid_spacing=20, inline=False)

        self.assertEqual(result["path"], "output.png")
        self.assertEqual(calls[0][1], "canvas.png")
        self.assertEqual(calls[0][2]["show_grid"], True)
        self.assertEqual(self.document.events, [])

    def test_region_reads_only_requested_layer_pixels_without_changing_focus(self):
        from PyQt5.QtGui import QImage
        with tempfile.TemporaryDirectory() as directory:
            self.executor.output_dir = directory
            self.node.region = (3, 5, 1, 1)
            self.node.pixels = bytes((19, 37, 71, 128))
            self.node.setVisible(False)
            with patch.object(self.node, "projectionPixelData", wraps=self.node.projectionPixelData) as read:
                result = self.run_command("get_canvas_region", layer_id="target", x=3, y=5, width=1, height=1)
                read.assert_called_once_with(3, 5, 1, 1)
            self.assertEqual(QImage(result["path"]).pixelColor(0, 0).getRgb(), (71, 37, 19, 128))
            self.assertFalse(self.node.visible())
            self.assertIs(self.document.activeNode(), self.node)
            result = self.run_command("get_canvas_region", x=159, y=99, width=1, height=1, filename="edge")
            self.assertIsNone(result["layer_id"])
            self.assertEqual(QImage(result["path"]).pixelColor(0, 0).alpha(), 0)

    def test_region_rejects_invalid_geometry_before_batch_mutation(self):
        for fields in ({"x": -1}, {"y": False}, {"width": 0}, {"height": 1.5}, {"filename": "../x"},
                       {"width": 4001, "height": 4000}, {"width": 32769}):
            params = dict(x=0, y=0, width=1, height=1) | fields
            with self.subTest(fields=fields):
                result = self.run_command("batch", commands=[{"action": "undo"},
                                                             {"action": "get_canvas_region", "params": params}])
                self.assertIn("error", result)
                self.assertFalse(result["execution_started"])
                self.assertEqual(self.app.triggers, [])

    def test_region_preserves_source_and_rejects_invalid_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            self.executor.output_dir = directory
            source = Path(directory) / "region.png"
            source.write_bytes(b"original")
            self.document.filename = str(source)
            params = dict(x=0, y=0, width=1, height=1)
            with patch.object(self.document.root, "projectionPixelData", return_value=b"") as read:
                for fields in ({}, {"filename": "other", "x": 160}, {"layer_id": "absent"}):
                    self.assertIn("error", self.run_command("get_canvas_region", **(params | fields)))
                read.assert_not_called()
                self.assertIn("error", self.run_command("get_canvas_region", **params, filename="other"))
                read.assert_called_once()
            self.assertEqual(source.read_bytes(), b"original")
            self.assertEqual(list(Path(directory).iterdir()), [source])

    def test_preview_path_traversal_is_rejected(self):
        result = self.run_command("get_canvas", filename="../escape.png")

        self.assertIn("error", result)

    def test_preview_shape_errors_prevalidate_before_batch_mutation(self):
        for params in ({"filename": "canvas.jpg"}, {"filename": ".hidden.png"}, {"grid_spacing": 2}, {"grid_spacing": 10.5}):
            raw = {"action": "batch", "params": {"commands": [{"action": "set_color", "params": {"color": "red"}}, {"action": "get_canvas", "params": params}]}}

            with self.subTest(params=params):
                result = self.executor.execute(raw)

                self.assertIn("error", result)
                self.assertEqual(self.app.view.foreground.getRgb(), (0, 0, 255, 255))


if __name__ == "__main__":
    unittest.main()
