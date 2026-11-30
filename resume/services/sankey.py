"""
Application-flow Sankey — pure functions over plain data, no database access.

Each application contributes one path: the pipeline stages it actually visited
(from its stage events, plus its current stage) in pipeline order, ending in
its outcome. Paths are summed into node/link weights and laid out as SVG-ready
geometry, so the template only has to draw rectangles and curves.
"""
from ..models import Application

# Stages that appear as nodes. Saved / Resume Ready are pre-application drafting
# and are deliberately left out: the diagram starts at "Applied".
FORWARD = ['applied', 'phone_screen', 'interview', 'offer']
OUTCOMES = ['rejected', 'ghosted']
OPEN = 'open'  # synthetic sink: still active, no outcome yet

_LABELS = dict(Application.STAGE_CHOICES)
_LABELS[OPEN] = 'In progress'
_COLORS = dict(Application.STAGE_COLORS)
_COLORS[OPEN] = '#8892a4'
_COLUMN = {'applied': 0, 'phone_screen': 1, 'interview': 2, 'offer': 3,
           'rejected': 4, 'ghosted': 4, OPEN: 4}
_ORDER = FORWARD + OUTCOMES + [OPEN]


def application_path(current, visited):
    """Ordered node keys for one application, or [] if it never reached Applied.

    `visited` is every stage named in the application's events; `current` is
    where it sits now. With no history at all the current stage still yields a
    path, so applications created before event tracking are not dropped.
    """
    stages = set(visited) | {current}
    reached = [s for s in FORWARD if s in stages]
    if not reached:
        # Only drafting stages so far, or an outcome with no recorded forward
        # stage: nothing to draw unless it ended after being applied to.
        if current not in OUTCOMES:
            return []
        reached = ['applied']
    elif 'applied' not in reached:
        reached.insert(0, 'applied')  # later stages imply the application went out
    if current in OUTCOMES:
        return reached + [current]
    return reached + [OPEN] if current != 'offer' else reached


def compute_flows(paths):
    """Sum paths into ({node: count}, {(source, target): count})."""
    nodes, links = {}, {}
    for path in paths:
        for node in path:
            nodes[node] = nodes.get(node, 0) + 1
        for source, target in zip(path, path[1:]):
            links[(source, target)] = links.get((source, target), 0) + 1
    return nodes, links


def layout(nodes, links, width=880, height=360, node_width=16, pad=14, margin=(8, 8, 130, 8)):
    """Position nodes and links. Returns {'nodes': [...], 'links': [...], 'width', 'height'}.

    Node height is proportional to the larger of its in/out flow, on one shared
    scale chosen so the fullest column still fits in `height`.
    """
    if not nodes:
        return None
    left, top, right, bottom = margin
    inner_h = height - top - bottom
    columns = {}
    for key in _ORDER:
        if key in nodes:
            columns.setdefault(_COLUMN[key], []).append(key)
    scale = min(
        (inner_h - pad * (len(keys) - 1)) / sum(nodes[k] for k in keys)
        for keys in columns.values()
    )
    ncols = max(columns) + 1
    step = (width - left - right - node_width) / max(ncols - 1, 1)

    placed = {}
    for col, keys in columns.items():
        used = sum(nodes[k] * scale for k in keys) + pad * (len(keys) - 1)
        y = top + (inner_h - used) / 2
        for k in keys:
            h = nodes[k] * scale
            placed[k] = {'key': k, 'label': _LABELS[k], 'color': _COLORS[k], 'count': nodes[k],
                         'x': left + col * step, 'y': y, 'h': h, 'w': node_width,
                         'out_y': y, 'in_y': y}
            y += h + pad

    out_links = []
    # Stable order keeps stacked ribbons from crossing needlessly.
    for (src, dst), value in sorted(links.items(), key=lambda kv: (_ORDER.index(kv[0][1]), _ORDER.index(kv[0][0]))):
        s, d = placed[src], placed[dst]
        th = value * scale
        x0, x1 = s['x'] + s['w'], d['x']
        y0, y1 = s['out_y'] + th / 2, d['in_y'] + th / 2
        s['out_y'] += th
        d['in_y'] += th
        mid = (x0 + x1) / 2
        out_links.append({
            'source': _LABELS[src], 'target': _LABELS[dst], 'value': value,
            'color': _COLORS[dst] if dst in OUTCOMES + [OPEN] else _COLORS[src],
            'width': max(th, 1),
            'path': f'M{x0:.1f},{y0:.1f} C{mid:.1f},{y0:.1f} {mid:.1f},{y1:.1f} {x1:.1f},{y1:.1f}',
        })
    node_list = [placed[k] for k in _ORDER if k in placed]
    for n in node_list:
        # Templates can't do arithmetic: precompute the label anchor.
        n['label_x'] = n['x'] + n['w'] + 6
        n['label_y'] = n['y'] + n['h'] / 2
    return {'nodes': node_list, 'links': out_links, 'width': width, 'height': height}


def compute_sankey(applications, events, **layout_kwargs):
    """`applications`: [(id, current_stage)]; `events`: [(application_id, from_stage, to_stage)]."""
    visited = {}
    for app_id, from_stage, to_stage in events:
        bucket = visited.setdefault(app_id, set())
        bucket.add(to_stage)
        if from_stage:
            bucket.add(from_stage)
    paths = [p for p in (application_path(stage, visited.get(app_id, ()))
                         for app_id, stage in applications) if p]
    nodes, links = compute_flows(paths)
    return layout(nodes, links, **layout_kwargs)
