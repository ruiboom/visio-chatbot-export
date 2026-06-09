#!/usr/bin/env python3
"""vsdx_flow_export.py — export the logic and copy of a (sloppy) Visio flow diagram.

A .vsdx is a ZIP of Visio XML. This tool reads the diagram straight from the
archive, rebuilds the node/edge graph, repairs connectors whose endpoints were
never actually glued to a shape (the hallmark of hand-drawn "sloppy" diagrams),
attaches floating annotation shapes to whatever they sit next to, and writes:

    flow.json   full structured graph, per-endpoint resolution, diagnostics
    flow.md     readable walkthrough, issue report, verbatim copy inventory
    flow.mmd    Mermaid flowchart (dotted edges = repaired connections)

Shape conventions recognised (tuned for chatbot dialogue flows; extend in
classify_text below):

    {{event:...,value:...}}   invisible analytics/branch tag
    BUTTON <label>            quick-reply button
    Deeplink: ...             deeplink action
    Res N / Handoff N / End   terminal states
    $CONTEXT VARIABLE ...     context-variable switch
    OPT FU                    marker (e.g. "optional follow-up")
    Brand differences ...     annotation note
    $identifier / camelCase   floating variable-reference note

How edges are resolved, in order:
  1. Visio glue records (<Connects>) — authoritative when present.
  2. Unglued endpoints snap to the nearest visible shape (rectangle distance
     to the shape's bounding box). Invisible shapes (tags, markers, notes)
     are never snap targets.
  3. If the nearest shape is the connector's *other* endpoint (which would
     create a self-loop), it is skipped and flagged.
  4. Snaps farther than --snap-dist stay dangling and are reported as errors;
     snaps with a close runner-up are flagged ambiguous with the candidates.

Usage:
    python3 vsdx_flow_export.py diagram.vsdx [-o OUTDIR]
        [--snap-dist 1.5] [--ambig-ratio 1.5] [--assoc-dist 2.5]

Stdlib only — no dependencies.
"""

import argparse
import json
import math
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

V = '{http://schemas.microsoft.com/office/visio/2012/main}'
R_ID = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
PKG_R = '{http://schemas.openxmlformats.org/package/2006/relationships}'

# ------------------------------------------------------------------ tunables
SNAP_MAX_DIST = 1.5      # inches: unglued endpoint farther than this from every
                         # shape is reported as dangling instead of repaired
AMBIG_RATIO = 1.5        # runner-up within winner*ratio => snap flagged ambiguous
ASSOC_MAX_DIST = 2.5     # inches: max distance to attach floating tags/notes
TAG_BUTTON_DIST = 0.75   # inches: a tag this close to a button marks that button
                         # (routed connectors bend, so chord distance to an edge
                         # can beat the right button; the button wins up close)
BRAND_ANCHOR_DIST = 3.0  # inches: max distance from a brand-variation note to the
                         # copy node it annotates (and expands into a brand split)
EXPAND_BRANDS = True     # expand "Brand variations" notes into real brand branches
DEFAULT_W, DEFAULT_H = 0.5, 0.3   # bbox for shapes that carry no Width/Height
SNAP_EXCLUDE = {'tag', 'marker', 'note', 'brand_note', 'unlabeled'}  # never snap onto these
ANCHOR_TYPES = {'message', 'decision', 'switch', 'deeplink'}  # what a brand note can expand

TAG_RE = re.compile(r'^\s*\{\{\s*event\s*:', re.I)
TAG_OK_RE = re.compile(
    r'^\s*\{\{\s*event\s*:\s*([^,{}]+?)\s*,\s*value\s*:\s*([^{}]*?)\s*\}\}\s*$',
    re.I | re.S)
TERMINAL_RE = re.compile(r'^(res(olution)?|handoff|end)\s*\d*$', re.I)
IDENT_RE = re.compile(r'^[$_][\w$]*$|^(?=\w*[a-z][A-Z])[A-Za-z][\w$]*$')
# "Brand variations" / "Brand differences" header on a floating annotation
BRAND_HDR_RE = re.compile(r'^\s*brand\s+(variation|difference)s?\b', re.I)
# a line that says the anchor's own copy IS a particular brand's version
PRIMARY_RE = re.compile(r'^\s*this\s+content\s+is\s+(.+?)\.?\s*$', re.I)

TYPE_ORDER = ['intent', 'message', 'decision', 'switch', 'brand_split',
              'brand_variant', 'brand_merge', 'button', 'deeplink', 'terminal',
              'tag', 'marker', 'note', 'brand_note', 'unlabeled']


# ------------------------------------------------------------------- helpers
def int_id(s):
    s = str(s)
    return (0, int(s), '') if s.isdigit() else (1, 0, s)


def short(s, n=60):
    s = re.sub(r'\s+', ' ', s or '').strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + '…'


def clean_label(s):
    s = re.sub(r'\s+', ' ', s or '').strip()
    return s or None


def rect_dist(x, y, n):
    """Distance from point to a node's bounding box (0 inside the box)."""
    if n['x'] is None or n['y'] is None:
        return math.inf
    hw = (n['w'] or DEFAULT_W) / 2
    hh = (n['h'] or DEFAULT_H) / 2
    return math.hypot(max(abs(x - n['x']) - hw, 0.0), max(abs(y - n['y']) - hh, 0.0))


def seg_dist(p, a, b):
    """Distance from point p to segment a-b."""
    px, py = p
    ax, ay = a
    bx, by = b
    vx, vy = bx - ax, by - ay
    l2 = vx * vx + vy * vy
    if l2 == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / l2))
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


# -------------------------------------------------------------- vsdx reading
def shape_text(sh):
    t = sh.find(V + 'Text')
    if t is None:
        return ''
    raw = ''.join(t.itertext())
    lines = [ln.rstrip() for ln in raw.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    return '\n'.join(lines).strip('\n').strip()


def shape_cells(sh):
    return {c.get('N'): c.get('V') for c in sh.findall(V + 'Cell')}


def descendants(sh):
    box = sh.find(V + 'Shapes')
    if box is None:
        return
    for child in box.findall(V + 'Shape'):
        yield child
        yield from descendants(child)


def load_masters(zf):
    try:
        root = ET.fromstring(zf.read('visio/masters/masters.xml'))
    except KeyError:
        return {}
    return {m.get('ID'): (m.get('NameU') or m.get('Name') or '')
            for m in root.findall(V + 'Master')}


def page_list(zf):
    """Return [(page_name, archive_path)] for foreground pages."""
    out = []
    try:
        proot = ET.fromstring(zf.read('visio/pages/pages.xml'))
        rels = {}
        try:
            rroot = ET.fromstring(zf.read('visio/pages/_rels/pages.xml.rels'))
            rels = {r.get('Id'): r.get('Target')
                    for r in rroot.findall(PKG_R + 'Relationship')}
        except KeyError:
            pass
        for pg in proot.findall(V + 'Page'):
            if pg.get('Background') == '1':
                continue
            rel = pg.find(V + 'Rel')
            target = rels.get(rel.get(R_ID)) if rel is not None else None
            if target:
                path = posixpath.normpath(posixpath.join('visio/pages', target))
                out.append((pg.get('Name') or pg.get('NameU') or path, path))
    except KeyError:
        pass
    if not out:
        out = [(p.rsplit('/', 1)[-1], p) for p in sorted(zf.namelist())
               if re.fullmatch(r'visio/pages/page\d+\.xml', p)]
    return out


# ----------------------------------------------------------- classification
def classify_text(text):
    t = (text or '').strip()
    if not t:
        return 'unlabeled'
    first = t.split('\n', 1)[0].strip()
    fu = first.upper()
    if TAG_RE.match(t):
        return 'tag'
    if fu.startswith('BUTTON'):
        return 'button'
    if fu.startswith('$CONTEXT VARIABLE'):
        return 'switch'
    if fu.startswith('DEEPLINK'):
        return 'deeplink'
    if fu.startswith('OPT FU'):
        return 'marker'
    if BRAND_HDR_RE.match(t):
        return 'brand_note'   # "Brand variations/differences" — a brand split shorthand
    if '\n' not in t:
        if first.startswith('#'):
            return 'intent'
        if TERMINAL_RE.match(first):
            return 'terminal'
        if IDENT_RE.match(first):
            return 'note'   # floating variable reference, e.g. $ProductTypeDescription
    return 'message'


def button_label(text):
    lines = text.split('\n')
    rest = '\n'.join(lines[1:]).strip()
    if rest:
        return re.sub(r'\s+', ' ', rest)
    m = re.match(r'BUTTON\s*[:\-]?\s*(.*)', lines[0], re.I)
    return (m.group(1).strip() if m else lines[0]) or lines[0]


def parse_tag(text):
    m = TAG_OK_RE.match(text)
    if m:
        return {'event': m.group(1).strip(), 'value': m.group(2).strip(),
                'malformed': False}
    return {'event': None, 'value': None, 'malformed': True}


def parse_brand_variations(text):
    """Parse a 'Brand variations/differences' note into ordered (brand, copy) pairs.

    Handles both seen formats:
      Paints 4 U: https://...            (colon separator, copy may wrap to next line)
      World's Best Logs- Our service...  (hyphen separator)
      This content is Loggerheads        (the anchor's OWN copy is this brand's version
                                          -> emitted as (brand, None), 'None' = use anchor)
    Returns (pairs, has_primary) where has_primary means at least one (brand, None).
    """
    lines = (text or '').split('\n')
    start = 0
    for i, ln in enumerate(lines):
        if BRAND_HDR_RE.match(ln):
            start = i + 1
            break
    body = '\n'.join(lines[start:])
    pairs, has_primary = [], False
    for ent in re.split(r'\n\s*\n', body):
        ent = ent.replace('\xa0', ' ').strip()
        if not ent:
            continue
        m = PRIMARY_RE.match(ent)
        if m:
            pairs.append((re.sub(r'\s+', ' ', m.group(1).strip()), None))
            has_primary = True
            continue
        # the separator is the first ':' or '-' that is followed by whitespace or
        # end — a URL's '://' is followed by '/', so it never false-matches
        sm = re.search(r'[:\-](?=\s|$)', ent)
        if not sm:
            continue
        brand = re.sub(r'\s+', ' ', ent[:sm.start()].strip())
        copy = ' '.join(s.strip() for s in ent[sm.end():].strip().split('\n') if s.strip())
        if brand and copy:
            pairs.append((brand, copy))
    return pairs, has_primary


def node_disp(n):
    if n['type'] == 'button':
        return '[' + (n.get('label') or '') + ']'
    if n['type'] == 'brand_split' and not (n['text'] or '').strip():
        return 'Brand split'
    if n['type'] == 'brand_merge':
        return '↳ brand branches rejoin'
    return short(n['text'], 60) or f"({n.get('master') or n.get('name') or 'no text'})"


# ------------------------------------------------------------- graph builder
def parse_connects(root, owner_of):
    glue = defaultdict(dict)
    el = root.find(V + 'Connects')
    if el is None:
        return glue
    for c in el.findall(V + 'Connect'):
        cell = c.get('FromCell') or ''
        side = 'begin' if cell.startswith('Begin') else ('end' if cell.startswith('End') else None)
        if side is None:
            continue
        frm = c.get('FromSheet')
        glue[owner_of.get(frm, frm)][side] = c.get('ToSheet')
    return glue


def snap_endpoint(pt, nodes, avoid):
    """Resolve an unglued endpoint to the nearest visible node."""
    x, y = pt
    cands = sorted(
        ((rect_dist(x, y, n), nid) for nid, n in nodes.items()
         if n['type'] not in SNAP_EXCLUDE),
        key=lambda t: (t[0], int_id(t[1])))
    cands = [c for c in cands if c[0] < math.inf]
    flags = []
    while cands and avoid is not None and cands[0][1] == avoid and cands[0][0] > 0.05:
        flags.append('self-loop-avoided')
        cands.pop(0)
    top = [{'node': nid, 'dist': round(d, 3)} for d, nid in cands[:3]]
    if not cands or cands[0][0] > SNAP_MAX_DIST:
        return {'node': None, 'method': 'dangling',
                'dist': round(cands[0][0], 3) if cands else None,
                'flags': flags, 'candidates': top}
    d, nid = cands[0]
    if len(cands) > 1 and d > 0.1 and cands[1][0] < d * AMBIG_RATIO:
        flags.append('ambiguous')
    return {'node': nid, 'method': 'snapped', 'dist': round(d, 3),
            'flags': flags, 'candidates': top}


def expand_brand_variations(nodes, edges, out_e, in_e, issue):
    """Turn floating 'Brand variations' notes into explicit brand branches.

    A brand-variation note is shorthand: the nearest copy node has per-brand
    versions. We expand it into a brand split — the anchor branches once per
    brand to a brand-specific copy node, and those rejoin before continuing:

        ... -> [anchor] --brandA--> (copyA) --+
                         --brandB--> (copyB) --+--> (rejoin) -> <anchor's successors>
                         --brandC--> (copyC) --+

    When the note says "This content is X", the anchor's own copy IS brand X's
    version, so the anchor is blanked into a bare split and its text becomes
    that brand's variant. Otherwise the anchor keeps its copy as a shared
    lead-in shown before the split. Returns the number of notes expanded.
    """
    def add_edge(eid, src, dst, label):
        e = {'id': eid, 'from': src, 'to': dst, 'label': label, 'tags': [],
             'repaired': False, 'begin': (None, None), 'end': (None, None)}
        edges.append(e)
        out_e[src].append(e)
        in_e[dst].append(e)
        return e

    expanded = 0
    used_anchors = set()
    brand_notes = [nid for nid, n in nodes.items() if n['type'] == 'brand_note']
    for bid in sorted(brand_notes, key=int_id):
        b = nodes[bid]
        pairs, has_primary = parse_brand_variations(b['text'])
        if len(pairs) < 2 or b['x'] is None:
            continue   # not enough to branch on — leave as a plain note
        anchor = min(
            ((rect_dist(b['x'], b['y'], nodes[a]), a) for a in nodes
             if nodes[a]['type'] in ANCHOR_TYPES and a not in used_anchors
             and nodes[a]['x'] is not None),
            default=(math.inf, None))
        dist, aid = anchor
        if aid is None or dist > BRAND_ANCHOR_DIST:
            continue   # nothing close enough; the floating pass will note it
        a = nodes[aid]
        used_anchors.add(aid)
        succ = list(out_e.get(aid, []))         # the anchor's onward edges
        anchor_copy = a['text']
        if has_primary:                          # anchor's own copy is one brand's
            a['text'] = ''
        a['type'] = 'brand_split'
        a['brand_source'] = bid

        # one variant copy node per brand, branching off the split
        ax, ay = a['x'], a['y']
        variants = []
        for i, (brand, copy) in enumerate(pairs):
            vid = f'bv{bid}_{i}'
            nodes[vid] = {
                'id': vid, 'name': None, 'master': None, 'type': 'brand_variant',
                'text': anchor_copy if copy is None else copy, 'brand': brand,
                'x': ax + (i - (len(pairs) - 1) / 2) * 0.7, 'y': ay - 1.0,
                'w': a['w'], 'h': a['h'], 'begin': (None, None), 'end': (None, None),
                'tags': [], 'attached': [], 'assoc': None}
            add_edge(f'be{bid}_{i}', aid, vid, brand)
            variants.append(vid)

        # rejoin the brands, then continue to wherever the anchor went
        if succ:
            mid = f'bm{bid}'
            nodes[mid] = {
                'id': mid, 'name': None, 'master': None, 'type': 'brand_merge',
                'text': '', 'x': ax, 'y': ay - 2.0, 'w': a['w'], 'h': a['h'],
                'begin': (None, None), 'end': (None, None),
                'tags': [], 'attached': [], 'assoc': None}
            for i, vid in enumerate(variants):
                add_edge(f'bj{bid}_{i}', vid, mid, None)
            for j, e in enumerate(succ):           # re-root anchor's out-edges at merge
                out_e[aid].remove(e)
                e['from'] = mid
                out_e[mid].append(e)
        b['assoc'] = {'kind': 'brand_expand', 'anchor': aid,
                      'variants': variants, 'brands': [p[0] for p in pairs]}
        issue('info', 'BRAND_EXPANDED',
              f"#{bid} brand note expanded into a {len(pairs)}-way brand split at "
              f"anchor #{aid} ({', '.join(p[0] for p in pairs)})"
              + ('' if succ else ' — anchor had no successor, branches do not rejoin'))
        expanded += 1
    return expanded


def build_page(name, root, masters):
    issues = []

    def issue(sev, code, msg):
        issues.append({'severity': sev, 'code': code, 'msg': msg})

    nodes, conns, owner_of = {}, {}, {}
    shapes_el = root.find(V + 'Shapes')
    for sh in (shapes_el.findall(V + 'Shape') if shapes_el is not None else []):
        sid = sh.get('ID')
        cells = shape_cells(sh)

        def fv(nm, _c=cells):
            v = _c.get(nm)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        text = shape_text(sh)
        extra = []
        for child in descendants(sh):
            owner_of[child.get('ID')] = sid
            ct = shape_text(child)
            if ct:
                extra.append(ct)
        if extra:
            text = '\n'.join(([text] if text else []) + extra)
        rec = {'id': sid, 'name': sh.get('NameU') or sh.get('Name'),
               'master': masters.get(sh.get('Master')),
               'text': text,
               'x': fv('PinX'), 'y': fv('PinY'), 'w': fv('Width'), 'h': fv('Height'),
               'begin': (fv('BeginX'), fv('BeginY')),
               'end': (fv('EndX'), fv('EndY'))}
        if all(v is not None for v in rec['begin'] + rec['end']):
            conns[sid] = rec
        else:
            nodes[sid] = rec

    for n in nodes.values():
        n['type'] = classify_text(n['text'])
        n['tags'] = []        # invisible tags attached to this node
        n['attached'] = []    # notes/markers pinned to this node
        n['assoc'] = None     # where this shape was attached, if floating
        if n['type'] == 'button':
            n['label'] = button_label(n['text'])
        if n['type'] == 'tag':
            n['tag'] = parse_tag(n['text'])
            if n['tag']['malformed']:
                issue('warning', 'MALFORMED_TAG',
                      f"#{n['id']}: tag text is not well-formed "
                      f"{{{{event:...,value:...}}}} syntax — check for paste "
                      f"errors: {short(n['text'], 90)}")

    # ---- edges: glue first, then snap the loose endpoints
    glue = parse_connects(root, owner_of)
    edges = []
    stats = {'glued': 0, 'snapped': 0, 'dangling': 0}
    for cid in sorted(conns, key=int_id):
        c = conns[cid]
        lbl = clean_label(c['text'])
        lbl_s = f" ('{lbl}')" if lbl else ''
        ep = {}
        for side in ('begin', 'end'):
            target = glue.get(cid, {}).get(side)
            if target is None:
                continue
            owner = owner_of.get(target, target)
            if owner in conns:
                issue('warning', 'GLUED_TO_CONNECTOR',
                      f"connector #{cid}{lbl_s}: {side} is glued to another "
                      f"connector (#{owner}); treating as unglued")
                continue
            if owner in nodes:
                ep[side] = {'node': owner, 'method': 'glued', 'dist': 0.0,
                            'flags': [], 'candidates': []}
        for side in ('begin', 'end'):
            if side in ep:
                continue
            other_side = 'end' if side == 'begin' else 'begin'
            other = ep.get(other_side, {}).get('node')
            pt = c[side]
            res = snap_endpoint(pt, nodes, other)
            ep[side] = res
            if res['method'] == 'dangling':
                near = ', '.join(f"#{t['node']} ({t['dist']}in)" for t in res['candidates'])
                issue('error', 'DANGLING_EDGE',
                      f"connector #{cid}{lbl_s}: {side} endpoint at "
                      f"({pt[0]:.2f},{pt[1]:.2f}) is not glued and no shape is "
                      f"within {SNAP_MAX_DIST}in — left unconnected. Nearest: {near or 'none'}")
            else:
                msg = (f"connector #{cid}{lbl_s}: {side} endpoint was not glued; "
                       f"snapped to #{res['node']} "
                       f"({short(node_disp(nodes[res['node']]), 50)}) {res['dist']}in away")
                if 'self-loop-avoided' in res['flags']:
                    msg += (" — nearest shape was the connector's other end; "
                            "skipped it to avoid a self-loop")
                issue('warning', 'UNGLUED_ENDPOINT', msg)
                if 'ambiguous' in res['flags'] and len(res['candidates']) > 1:
                    ru = res['candidates'][1]
                    issue('warning', 'AMBIGUOUS_SNAP',
                          f"connector #{cid}{lbl_s}: {side} snap is ambiguous — "
                          f"runner-up #{ru['node']} "
                          f"({short(node_disp(nodes[ru['node']]), 40)}) at {ru['dist']}in")
        stats['glued'] += sum(1 for s in ('begin', 'end') if ep[s]['method'] == 'glued')
        stats['snapped'] += sum(1 for s in ('begin', 'end') if ep[s]['method'] == 'snapped')
        stats['dangling'] += sum(1 for s in ('begin', 'end') if ep[s]['method'] == 'dangling')
        edges.append({'id': cid, 'from': ep['begin']['node'], 'to': ep['end']['node'],
                      'label': lbl, 'tags': [],
                      'repaired': any(ep[s]['method'] != 'glued' for s in ('begin', 'end')),
                      'begin': ep['begin'], 'end': ep['end']})

    # ---- adjacency
    out_e, in_e = defaultdict(list), defaultdict(list)
    for e in edges:
        if e['from'] and e['to']:
            out_e[e['from']].append(e)
            in_e[e['to']].append(e)
            if e['from'] == e['to']:
                issue('warning', 'SELF_LOOP',
                      f"connector #{e['id']} loops #{e['from']} onto itself")

    # ---- refine: messages with a Decision master or >=2 labelled out-edges
    for nid, n in nodes.items():
        if n['type'] == 'message':
            labelled = sum(1 for e in out_e.get(nid, []) if e['label'])
            if 'decision' in (n['master'] or '').lower() or labelled >= 2:
                n['type'] = 'decision'

    # ---- duplicate edges (often stray stubs)
    pairs = defaultdict(list)
    for e in edges:
        if e['from'] and e['to']:
            pairs[(e['from'], e['to'])].append(e)
    for (a, b), es in sorted(pairs.items(), key=lambda kv: int_id(kv[1][0]['id'])):
        if len(es) > 1:
            ids = ', '.join('#' + e['id'] for e in es)
            issue('info', 'DUPLICATE_EDGE',
                  f"{len(es)} connectors run #{a}→#{b} ({ids}) — an unlabelled "
                  f"one may be a stray stub")

    # ---- expand 'Brand variations' notes into explicit brand branches
    if EXPAND_BRANDS:
        expand_brand_variations(nodes, edges, out_e, in_e, issue)

    # ---- attach floating shapes (tags to edges/nodes, notes/markers to nodes)
    for nid, n in sorted(list(nodes.items()), key=lambda kv: int_id(kv[0])):
        if out_e.get(nid) or in_e.get(nid) or n['x'] is None or n.get('assoc'):
            continue
        host = min(((rect_dist(n['x'], n['y'], m), mid) for mid, m in nodes.items()
                    if mid != nid and m['type'] not in SNAP_EXCLUDE),
                   default=(math.inf, None))
        best_edge = (math.inf, None)
        btn = (math.inf, None)
        if n['type'] == 'tag':
            for e in edges:
                if not (e['from'] and e['to']) or e['id'] not in conns:
                    continue
                c = conns[e['id']]
                d = seg_dist((n['x'], n['y']), c['begin'], c['end'])
                if d < best_edge[0]:
                    best_edge = (d, e)
            btn = min(((rect_dist(n['x'], n['y'], m), mid)
                       for mid, m in nodes.items() if m['type'] == 'button'),
                      default=(math.inf, None))
        if n['type'] == 'tag' and btn[1] is not None and btn[0] <= TAG_BUTTON_DIST:
            host = btn                      # the button wins up close...
            best_edge = (math.inf, None)    # ...so skip edge attachment
        if n['type'] == 'tag' and best_edge[1] is not None \
                and best_edge[0] <= min(host[0], ASSOC_MAX_DIST):
            d, e = best_edge
            info = {'id': nid, 'event': n['tag']['event'], 'value': n['tag']['value'],
                    'malformed': n['tag']['malformed'], 'raw': n['text'],
                    'dist': round(d, 2)}
            e['tags'].append(info)
            n['assoc'] = {'kind': 'edge', 'edge': e['id'],
                          'from': e['from'], 'to': e['to'], 'dist': round(d, 2)}
        elif n['type'] in ('tag', 'marker', 'note', 'brand_note') and host[1] is not None \
                and host[0] <= ASSOC_MAX_DIST:
            d, hid = host
            if n['type'] == 'tag':
                nodes[hid]['tags'].append(
                    {'id': nid, 'event': n['tag']['event'], 'value': n['tag']['value'],
                     'malformed': n['tag']['malformed'], 'raw': n['text'],
                     'dist': round(d, 2)})
            else:
                nodes[hid]['attached'].append(
                    {'id': nid, 'kind': n['type'], 'text': n['text'], 'dist': round(d, 2)})
            n['assoc'] = {'kind': 'node', 'node': hid, 'dist': round(d, 2)}
        elif n['type'] in ('tag', 'marker', 'note', 'brand_note'):
            issue('warning', 'FLOATING',
                  f"#{nid} {n['type']} could not be attached to anything within "
                  f"{ASSOC_MAX_DIST}in: {short(n['text'], 70)}")
        elif n['type'] != 'unlabeled':
            near = f" — nearest shape #{host[1]} ({round(host[0], 2)}in)" if host[1] else ''
            n['assoc'] = ({'kind': 'orphan', 'nearest': host[1],
                           'dist': round(host[0], 2)} if host[1] else None)
            issue('warning', 'ORPHAN_COPY',
                  f"#{nid} {n['type']} has no connections{near}: {short(n['text'], 70)}")

    # ---- entries / terminals / reachability
    entries = sorted((nid for nid, n in nodes.items() if n['type'] == 'intent'),
                     key=int_id)
    if not entries:
        entries = sorted((nid for nid, n in nodes.items()
                          if out_e.get(nid) and not in_e.get(nid)
                          and n['type'] not in ('tag', 'marker', 'note', 'brand_note')),
                         key=int_id)
    terminals = sorted((nid for nid, n in nodes.items() if n['type'] == 'terminal'),
                       key=int_id)

    reached = set()
    stack = list(entries)
    while stack:
        nid = stack.pop()
        if nid in reached:
            continue
        reached.add(nid)
        stack.extend(e['to'] for e in out_e.get(nid, []))

    for nid, n in sorted(nodes.items(), key=lambda kv: int_id(kv[0])):
        connected = bool(out_e.get(nid) or in_e.get(nid))
        if connected and not out_e.get(nid) and n['type'] not in (
                'terminal', 'tag', 'marker', 'note', 'brand_note',
                'brand_variant', 'brand_merge'):
            issue('warning', 'DEAD_END',
                  f"#{nid} {n['type']} ({short(node_disp(n), 50)}) has incoming "
                  f"connections but no outgoing edge and is not a terminal — "
                  f"likely a missing link")
        if connected and nid not in reached:
            issue('warning', 'UNREACHABLE',
                  f"#{nid} {n['type']} ({short(node_disp(n), 50)}) is wired into "
                  f"the diagram but unreachable from any entry — likely a "
                  f"missing inbound link")

    sev_rank = {'error': 0, 'warning': 1, 'info': 2}
    issues.sort(key=lambda i: sev_rank[i['severity']])
    return {'name': name, 'nodes': nodes, 'edges': edges, 'conns': conns,
            'issues': issues, 'entries': entries, 'terminals': terminals,
            'out': out_e, 'in': in_e, 'reached': reached, 'endpoint_stats': stats}


# ------------------------------------------------------------------ markdown
def fmt_tagref(t):
    if t.get('malformed'):
        return f"⟦MALFORMED TAG #{t['id']}: {short(t.get('raw', ''), 70)}⟧"
    return f"⟦{t['event']} = {t['value']}⟧"


def render_md(page, source_name):
    nodes, edges = page['nodes'], page['edges']
    out_e, in_e = page['out'], page['in']
    L = []

    # --- summary
    by_type = defaultdict(list)
    for nid, n in nodes.items():
        by_type[n['type']].append(nid)
    st = page['endpoint_stats']
    total_ep = st['glued'] + st['snapped'] + st['dangling']
    L += [f"# Flow export — {page['name']}", '',
          f"_Source: `{source_name}` · generated by vsdx_flow_export.py_", '',
          '## Summary', '',
          f"- {len(nodes)} shapes, {len(edges)} connectors",
          f"- Connector endpoints: {st['glued']}/{total_ep} properly glued, "
          f"**{st['snapped']} repaired by proximity**, {st['dangling']} dangling",
          '- Node types: ' + ', '.join(
              f"{len(by_type[t])} {t}" for t in TYPE_ORDER if by_type[t])]
    for ent in page['entries']:
        L.append(f"- Entry point: **#{ent}** {short(nodes[ent]['text'], 60)}")
    term_by_text = defaultdict(list)
    for tid in page['terminals']:
        term_by_text[nodes[tid]['text']].append(tid)
    for txt, ids in sorted(term_by_text.items()):
        L.append(f"- Terminal: **{txt}** ×{len(ids)} ({', '.join('#' + i for i in ids)})")
    L.append('')

    # --- issues
    sev_names = [('error', 'Errors'), ('warning', 'Warnings'), ('info', 'Info')]
    L += ['## Issues found in the source diagram', '']
    any_issue = False
    for sev, title in sev_names:
        items = [i for i in page['issues'] if i['severity'] == sev]
        if not items:
            continue
        any_issue = True
        L.append(f"### {title} ({len(items)})")
        L += [f"- **{i['code']}** — {i['msg']}" for i in items]
        L.append('')
    if not any_issue:
        L += ['_None — the diagram is fully glued and connected._', '']

    # --- walkthrough
    L += ['## Flow walkthrough', '',
          'Legend: `(LABEL)` = edge label · ⟦event = value⟧ = hidden analytics '
          'tag · ⚠repaired = this connector was not glued in Visio and was '
          'reattached by proximity · ↩ = continues at a node already shown.', '']
    visited = set()

    def xpos(nid):
        x = nodes[nid]['x']
        return x if x is not None else 1e9

    def emit(nid, depth, edge):
        ind = '  ' * depth
        n = nodes[nid]
        pfx = '→ '
        if edge is not None:
            bits = []
            if edge['label']:
                bits.append(f"**({edge['label']})**")
            bits += [fmt_tagref(t) for t in edge['tags']]
            if edge['repaired']:
                bits.append('⚠repaired')
            pfx = (' '.join(bits) + ' → ') if bits else '→ '
        if edge is None:
            pfx = ''
        if nid in visited:
            L.append(f"{ind}- {pfx}↩ **#{nid}** {short(node_disp(n), 60)} _(shown above)_")
            return
        visited.add(nid)
        ntags = ' '.join(fmt_tagref(t) for t in n['tags'])
        ntags = (' ' + ntags) if ntags else ''
        t, text = n['type'], n['text']
        if t == 'button':
            L.append(f"{ind}- {pfx}**#{nid} button** [{n.get('label') or ''}]{ntags}")
        elif t == 'intent':
            L.append(f"{ind}- {pfx}**#{nid} intent** `{text}`{ntags}")
        elif t == 'terminal':
            L.append(f"{ind}- {pfx}**#{nid} terminal** {short(text, 40)}{ntags}")
        elif t in ('brand_split', 'brand_merge') and not text.strip():
            L.append(f"{ind}- {pfx}**#{nid} {t}** — {node_disp(n)}{ntags}")
        elif text and '\n' not in text and len(text) <= 110:
            L.append(f"{ind}- {pfx}**#{nid} {t}** — “{text}”{ntags}")
        else:
            L.append(f"{ind}- {pfx}**#{nid} {t}**{ntags}")
            for ln in (text or '').split('\n'):
                L.append(f"{ind}  > {ln}".rstrip())
        for att in n['attached']:
            L.append(f"{ind}  - _{att['kind']} #{att['id']} pinned here "
                     f"({att['dist']}in away): {short(att['text'], 90)}_")
        outs = sorted(out_e.get(nid, []), key=lambda e: (xpos(e['to']), int_id(e['id'])))
        if not outs and t != 'terminal' and (out_e.get(nid) is not None or in_e.get(nid)):
            L.append(f"{ind}  - ⚠ _dead end — no outgoing connector_")
        for e in outs:
            emit(e['to'], depth + 1, e)

    for i, ent in enumerate(page['entries'], 1):
        L.append(f"### Entry {i}")
        emit(ent, 0, None)
        L.append('')

    remaining = [nid for nid in sorted(nodes, key=int_id)
                 if nid not in visited and (out_e.get(nid) or in_e.get(nid))]
    frag = 0
    while remaining:
        roots = [nid for nid in remaining
                 if all(e['from'] in visited for e in in_e.get(nid, []))]
        start = (roots or remaining)[0]
        frag += 1
        L.append(f"### Disconnected fragment {frag} — not reachable from any entry")
        emit(start, 0, None)
        L.append('')
        remaining = [nid for nid in remaining if nid not in visited]

    # --- floating shapes
    floating = [nid for nid in sorted(nodes, key=int_id)
                if not out_e.get(nid) and not in_e.get(nid)
                and nodes[nid]['type'] != 'unlabeled']
    if floating:
        L += ['## Floating shapes (no connectors)', '',
              'Invisible tags, annotation notes and orphan copy, with the shape '
              'each one was attached to by proximity.', '']
        for nid in floating:
            n = nodes[nid]
            a = n['assoc']
            if a is None:
                where = '**unattached** (nothing close enough)'
            elif a['kind'] == 'edge':
                where = f"attached to edge #{a['from']}→#{a['to']} ({a['dist']}in)"
            elif a['kind'] == 'node':
                where = f"attached to #{a['node']} ({a['dist']}in)"
            elif a['kind'] == 'brand_expand':
                where = (f"**expanded** into a {len(a['brands'])}-way brand split at "
                         f"anchor #{a['anchor']} ({', '.join(a['brands'])})")
            else:
                where = (f"**orphan copy** — nearest shape #{a['nearest']} "
                         f"({a['dist']}in), not attached")
            L.append(f"- **#{nid} {n['type']}** — {where}")
            if n['type'] == 'tag' and not n['tag']['malformed']:
                L.append(f"  - ⟦{n['tag']['event']} = {n['tag']['value']}⟧")
            else:
                for ln in n['text'].split('\n'):
                    L.append(f"  > {ln}".rstrip())
        L.append('')

    # --- copy inventory
    L += ['## Copy inventory (verbatim)', '',
          'Every piece of text in the diagram, grouped by shape type.', '']
    for t in TYPE_ORDER:
        ids = sorted(by_type.get(t, []), key=int_id)
        ids = [i for i in ids if nodes[i]['text']]
        if not ids:
            continue
        L.append(f"### {t} ({len(ids)})")
        for nid in ids:
            n = nodes[nid]
            if t == 'button':
                L.append(f"- **#{nid}** — {n.get('label')}")
            elif t == 'tag':
                tg = n['tag']
                if tg['malformed']:
                    L.append(f"- **#{nid}** — ⚠ MALFORMED: `{short(n['text'], 100)}`")
                else:
                    L.append(f"- **#{nid}** — {tg['event']} = {tg['value']}")
            elif '\n' not in n['text'] and len(n['text']) <= 110:
                L.append(f"- **#{nid}** — “{n['text']}”")
            else:
                L.append(f"- **#{nid}**")
                for ln in n['text'].split('\n'):
                    L.append(f"  > {ln}".rstrip())
        L.append('')
    return '\n'.join(L)


# ------------------------------------------------------------------- mermaid
MM_SHAPE = {'intent': ('(["', '"])'), 'message': ('["', '"]'),
            'decision': ('{"', '"}'), 'switch': ('{{"', '"}}'),
            'deeplink': ('[["', '"]]'), 'terminal': ('(("', '"))'),
            'button': ('[/"', '"/]'), 'brand_split': ('{{"', '"}}'),
            'brand_variant': ('["', '"]'), 'brand_merge': ('(("', '"))')}
MM_CLASS = {'intent': 'fill:#4361ee,color:#fff,stroke:#1d2d50',
            'decision': 'fill:#f9c74f,stroke:#7f6000',
            'switch': 'fill:#f8961e,stroke:#7f4f00',
            'button': 'fill:#90be6d,stroke:#3a5a26',
            'deeplink': 'fill:#bde0fe,stroke:#1d3557',
            'terminal': 'fill:#577590,color:#fff,stroke:#22333b',
            'brand_split': 'fill:#e8a0bf,stroke:#7a2e4a',
            'brand_variant': 'fill:#fbe0ec,stroke:#a64d79',
            'brand_merge': 'fill:#d9d9d9,stroke:#666,color:#333'}


def mm_esc(s, n=60):
    return short(s, n).replace('"', '#quot;').replace('|', '/')


def render_mermaid(page):
    nodes, edges = page['nodes'], page['edges']
    used = sorted({e['from'] for e in edges if e['from']} |
                  {e['to'] for e in edges if e['to']}, key=int_id)
    L = ['%% Generated by vsdx_flow_export.py',
         '%% dotted edge = endpoint was not glued in the source (repaired by proximity)',
         '%% hidden {{event}} tags are omitted here — see flow.md / flow.json',
         'flowchart TD']
    for nid in used:
        n = nodes[nid]
        o, c = MM_SHAPE.get(n['type'], ('["', '"]'))
        if n['type'] == 'button':
            disp = 'BUTTON: ' + (n.get('label') or '')
        elif n['type'] in ('brand_split', 'brand_merge'):
            disp = n['text'] or node_disp(n)         # blanked split/merge -> label
        else:
            disp = n['text'] or n.get('master') or n.get('name') or nid
        L.append(f"  n{nid}{o}{mm_esc(disp)}{c}")
    L.append('')
    for e in edges:
        if not (e['from'] and e['to']):
            continue
        arrow = '-.->' if e['repaired'] else '-->'
        if e['label']:
            L.append(f"  n{e['from']} {arrow}|\"{mm_esc(e['label'], 40)}\"| n{e['to']}")
        else:
            L.append(f"  n{e['from']} {arrow} n{e['to']}")
    L.append('')
    for t, style in MM_CLASS.items():
        members = [f"n{nid}" for nid in used if nodes[nid]['type'] == t]
        if members:
            L.append(f"  classDef {t} {style}")
            L.append(f"  class {','.join(members)} {t}")
    return '\n'.join(L) + '\n'


# ---------------------------------------------------------------------- json
def page_to_json(page):
    nodes_j = []
    for nid in sorted(page['nodes'], key=int_id):
        n = page['nodes'][nid]
        nodes_j.append({
            'id': n['id'], 'type': n['type'], 'master': n['master'],
            'text': n['text'], 'button_label': n.get('label'),
            'tag': n.get('tag'),
            'x': round(n['x'], 4) if n['x'] is not None else None,
            'y': round(n['y'], 4) if n['y'] is not None else None,
            'w': round(n['w'], 4) if n['w'] is not None else None,
            'h': round(n['h'], 4) if n['h'] is not None else None,
            'tags_attached': n['tags'], 'annotations_attached': n['attached'],
            'float_assoc': n['assoc'],
            'in': [e['id'] for e in page['in'].get(nid, [])],
            'out': [e['id'] for e in page['out'].get(nid, [])]})
    edges_j = [{'id': e['id'], 'from': e['from'], 'to': e['to'],
                'label': e['label'], 'repaired': e['repaired'], 'tags': e['tags'],
                'begin': e['begin'], 'end': e['end']} for e in page['edges']]
    return {'name': page['name'], 'endpoint_stats': page['endpoint_stats'],
            'entries': page['entries'], 'terminals': page['terminals'],
            'nodes': nodes_j, 'edges': edges_j, 'issues': page['issues']}


# ---------------------------------------------------------------------- main
def main(argv=None):
    global SNAP_MAX_DIST, AMBIG_RATIO, ASSOC_MAX_DIST, EXPAND_BRANDS, BRAND_ANCHOR_DIST
    ap = argparse.ArgumentParser(
        description='Export the logic and copy of a (sloppy) Visio .vsdx flow '
                    'diagram as JSON, Markdown and Mermaid.')
    ap.add_argument('vsdx', help='path to the .vsdx file')
    ap.add_argument('-o', '--outdir', help='output directory '
                    '(default: ./<input-stem>_export)')
    ap.add_argument('--snap-dist', type=float, default=SNAP_MAX_DIST,
                    help='max inches to snap an unglued endpoint (default %(default)s)')
    ap.add_argument('--ambig-ratio', type=float, default=AMBIG_RATIO,
                    help='runner-up/winner distance ratio that flags an ambiguous '
                         'snap (default %(default)s)')
    ap.add_argument('--assoc-dist', type=float, default=ASSOC_MAX_DIST,
                    help='max inches to attach floating tags/notes (default %(default)s)')
    ap.add_argument('--no-brand-expand', action='store_true',
                    help="don't expand 'Brand variations' notes into brand branches; "
                         "attach them as plain annotations instead")
    ap.add_argument('--brand-dist', type=float, default=BRAND_ANCHOR_DIST,
                    help='max inches from a brand-variation note to its anchor copy '
                         'node (default %(default)s)')
    args = ap.parse_args(argv)
    SNAP_MAX_DIST, AMBIG_RATIO, ASSOC_MAX_DIST = \
        args.snap_dist, args.ambig_ratio, args.assoc_dist
    EXPAND_BRANDS = not args.no_brand_expand
    BRAND_ANCHOR_DIST = args.brand_dist

    src = Path(args.vsdx)
    outdir = Path(args.outdir) if args.outdir else Path(f'{src.stem}_export')
    outdir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(src) as zf:
        masters = load_masters(zf)
        pages = page_list(zf)
        if not pages:
            raise SystemExit(f'No pages found in {src} — is this a .vsdx?')
        import flow_targets
        md_parts, json_pages = [], []
        neutral_pages, cx_pages, watson_pages = [], [], []
        for name, path in pages:
            page = build_page(name, ET.fromstring(zf.read(path)), masters)
            md_parts.append(render_md(page, src.name))
            json_pages.append(page_to_json(page))
            ex = flow_targets.build_exports(page, src.name)
            neutral_pages.append(ex['neutral'])
            cx_pages.append(ex['dialogflow_cx'])
            watson_pages.append(ex['watson_v1'])
            slug = re.sub(r'[^A-Za-z0-9_-]+', '-', name).strip('-') or 'page'
            mmd = outdir / ('flow.mmd' if len(pages) == 1 else f'flow-{slug}.mmd')
            mmd.write_text(render_mermaid(page), encoding='utf-8')
            st = page['endpoint_stats']
            sev = defaultdict(int)
            for i in page['issues']:
                sev[i['severity']] += 1
            total = st['glued'] + st['snapped'] + st['dangling']
            print(f"✔ {name}: {len(page['nodes'])} shapes, {len(page['edges'])} "
                  f"connectors · endpoints {st['glued']}/{total} glued, "
                  f"{st['snapped']} repaired, {st['dangling']} dangling · "
                  f"issues: {sev['error']} errors, {sev['warning']} warnings, "
                  f"{sev['info']} info")

    def dump(obj):
        return json.dumps(obj, indent=2, ensure_ascii=False)

    (outdir / 'flow.md').write_text('\n\n---\n\n'.join(md_parts), encoding='utf-8')
    (outdir / 'flow.json').write_text(dump(
        {'source': src.name, 'tool': 'vsdx_flow_export.py',
         'settings': {'snap_max_dist': SNAP_MAX_DIST, 'ambig_ratio': AMBIG_RATIO,
                      'assoc_max_dist': ASSOC_MAX_DIST},
         'pages': json_pages}), encoding='utf-8')

    # one-or-many helper: single page -> bare object; multi-page -> list
    one = lambda lst: lst[0] if len(lst) == 1 else lst
    (outdir / 'conversation_flow.json').write_text(dump(one(neutral_pages)), encoding='utf-8')
    (outdir / 'dialogflow_cx.json').write_text(dump(one(cx_pages)), encoding='utf-8')
    (outdir / 'watson_v1.json').write_text(dump(one(watson_pages)), encoding='utf-8')

    print(f"Wrote {outdir}/: flow.md, flow.json, "
          f"{'flow.mmd' if len(pages) == 1 else 'flow-<page>.mmd'}, "
          f"conversation_flow.json, dialogflow_cx.json, watson_v1.json")


if __name__ == '__main__':
    main()
