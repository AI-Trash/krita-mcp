"""Batch-local references and canvas-space geometry. Never retains document state."""
import math
import re


IDS = ('layer_id', 'parent_id', 'above_id')
PRODUCERS = {'create_track', 'create_layer', 'create_group', 'duplicate_layer', 'merge_down', 'gradient_polygon'}


def check_references(entry, defined):
    if not isinstance(entry, dict):
        raise ValueError('Batch entry must be an object')
    params = entry.get('params', {})
    if not isinstance(params, dict):
        raise ValueError('Expected parameter object')
    for key in IDS:
        value = params.get(key)
        if isinstance(value, str) and value.startswith('$') and value[1:] not in defined:
            raise ValueError('Unknown or forward layer reference: ' + value)
    if 'as' in entry:
        alias = entry['as']
        if not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', alias):
            raise ValueError('Invalid alias')
        if alias in defined or entry.get('action') not in PRODUCERS:
            raise ValueError('Duplicate alias or unsupported producer')
        defined.add(alias)


def resolve(params, ids):
    updates = {}
    for key in IDS:
        value = params.get(key)
        if isinstance(value, str) and value.startswith('$'):
            updates[key] = ids[value[1:]]
    return dict(params, **updates) if updates else params


def geometry(params, mapping, sizes):
    x, y, sx, sy = mapping
    args = dict(params)
    for key, origin, step in [('x', x, sx), ('y', y, sy), ('x2', x, sx), ('y2', y, sy)]:
        if args.get(key) is not None:
            args[key] = round(origin + args[key] * step)
    for key, step in [('width', sx), ('height', sy)]:
        if args.get(key) is not None:
            args[key] = max(1, round(args[key] * step))
    def rect(box):
        a, b, w, h = box
        return [round(x+a*sx), round(y+b*sy), max(1, round(w*sx)), max(1, round(h*sy))]
    for key in ('crop', 'region'):
        if args.get(key) is not None:
            args[key] = rect(args[key])
    if args.get('regions'):
        args['regions'] = [dict(row, rect=rect(row['rect'])) for row in args['regions']]
    if args.get('translate') is not None:
        a, b = args['translate']
        args['translate'] = [round(a*sx), round(b*sy)]
    if sizes:
        scale = math.sqrt(sx * sy)
        for key in ('radius', 'line_width', 'size', 'feather'):
            if args.get(key) is not None:
                scaled = args[key] * scale
                args[key] = max(1, round(scaled)) if key == 'radius' else scaled
    return args
