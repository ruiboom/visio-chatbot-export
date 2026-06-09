#!/usr/bin/env python3
"""flow_targets.py — convert a parsed Visio flow into structured chatbot formats.

Consumes the page graph produced by vsdx_flow_export.build_page() and emits:

  build_semantic(page)        a normalized, vendor-neutral conversation model
  to_neutral_json(...)        conversation-flow/v1 JSON (the semantic model + meta)
  to_dialogflow_cx(...)       a Dialogflow CX-shaped agent (flows/pages/intents)
  to_watson_v1(...)           an IBM Watson Assistant v1 workspace (dialog_nodes)
  build_exports(page, src)    -> dict of all three, ready to json.dumps

Design: everything derives from one semantic model so the three formats agree.

The semantic layer normalizes the messy diagram into states + transitions:

  * Button shapes are COLLAPSED — a button is a user-facing quick reply, not a
    state, so each button becomes an `option` transition on its parent pointing
    at the button's onward target, carrying the button's analytics tag as an
    event.
  * Labeled edges off a decision become `condition` transitions.
  * A lone unlabeled edge becomes an `auto` transition.
  * Terminals are classified `end` (resolved) vs `handoff` (escalation), so the
    converters can map them to END_SESSION / live-agent handoff.

Every format inevitably needs human review where the source diagram is broken
(dangling edges, unreachable nodes) or where a branch condition isn't derivable
from the drawing — those are surfaced in each export's `_review` notes and in
the shared diagnostics.
"""

import re
from collections import defaultdict, OrderedDict

from vsdx_flow_export import int_id, short

# ---------------------------------------------------------------- small helpers
def slug(s, maxlen=64):
    s = re.sub(r'[^A-Za-z0-9]+', '_', (s or '').strip()).strip('_').lower()
    return (s[:maxlen].strip('_') or 'x')


def split_blocks(text):
    """Split copy into paragraphs on blank lines; keep list items together."""
    if not text:
        return []
    blocks = [b.strip() for b in re.split(r'\n\s*\n', text) if b.strip()]
    return blocks or [text.strip()]


def events_from_tags(tags):
    out = []
    for t in tags or []:
        if t.get('malformed'):
            out.append({'name': None, 'value': None,
                        'raw': t.get('raw'), 'malformed': True})
        else:
            out.append({'name': t['event'], 'value': t['value'], 'malformed': False})
    return out


def good_events(events):
    return [e for e in events if not e.get('malformed') and e.get('name')]


# --------------------------------------------------------------- semantic model
TERMINAL_HANDOFF_RE = re.compile(r'handoff|hand[\s-]?off|agent|call', re.I)


def build_semantic(page):
    """Normalize the parsed page graph into a vendor-neutral conversation model."""
    nodes, edges = page['nodes'], page['edges']
    out_e, in_e = page['out'], page['in']

    # --- collapse buttons into option transitions on their parents ----------
    # A button with one onward edge is a plain quick-reply: fold it into an
    # `option` on each parent pointing at the button's target. A button that
    # fans out to several (often brand-labelled) targets is a ROUTER: keep it
    # as its own state so the branch survives — the parent's option points at
    # the button-state, which then carries the condition transitions.
    button_ids = {nid for nid, n in nodes.items() if n['type'] == 'button'}
    router_buttons = {b for b in button_ids if len(out_e.get(b, [])) >= 2}
    collapse_buttons = button_ids - router_buttons
    injected = defaultdict(list)   # parent_state_id -> [option transition]
    consumed = set()               # edge ids absorbed by button collapse
    for bid in button_ids:
        b = nodes[bid]
        parents = in_e.get(bid, [])
        children = out_e.get(bid, [])
        label = b.get('label') or b['text']
        if bid in collapse_buttons:
            for e in parents + children:
                consumed.add(e['id'])
            targets = children or [None]
            for pe in parents:
                if pe['from'] in button_ids:
                    continue
                for ce in targets:
                    to = ce['to'] if ce else None
                    evs = (events_from_tags(b['tags']) + events_from_tags(pe['tags'])
                           + (events_from_tags(ce['tags']) if ce else []))
                    injected[pe['from']].append({
                        'to': to,
                        'trigger': {'type': 'option', 'label': label},
                        'events': evs,
                        'via_button': bid,
                        'repaired': bool(pe['repaired'] or (ce['repaired'] if ce else False)),
                        'dead': to is None,
                    })
        else:   # router button: keep as a state; absorb only the parent edges
            for pe in parents:
                consumed.add(pe['id'])
                if pe['from'] in button_ids:
                    continue
                injected[pe['from']].append({
                    'to': bid,
                    'trigger': {'type': 'option', 'label': label},
                    'events': events_from_tags(b['tags']) + events_from_tags(pe['tags']),
                    'via_button': bid,
                    'repaired': bool(pe['repaired']),
                    'dead': False,
                })

    # --- build a state per non-collapsed node -------------------------------
    def classify(n, has_options, is_router):
        t = n['type']
        if t == 'intent':
            return 'intent'
        if t == 'terminal':
            return 'handoff' if TERMINAL_HANDOFF_RE.search(n['text'] or '') else 'end'
        if is_router:             # a fan-out button: a system branch after a click
            return 'router'
        if t == 'brand_split':    # a system brand router (one branch per brand)
            return 'switch'
        if has_options:           # presenting buttons => a user-facing prompt,
            return 'prompt'       # even if the parser typed it a decision
        if t in ('switch', 'deeplink', 'decision'):
            return t
        return 'message'          # incl. brand_variant / brand_merge

    states = []
    by_id = {}
    for nid in sorted(nodes, key=int_id):
        n = nodes[nid]
        if n['type'] in ('tag', 'marker', 'note', 'brand_note', 'unlabeled') \
                or nid in collapse_buttons:
            continue
        transitions = list(injected.get(nid, []))
        for e in out_e.get(nid, []):
            if e['id'] in consumed or e['to'] in collapse_buttons:
                continue
            label = e['label']
            trig = ({'type': 'condition', 'label': label} if label
                    else {'type': 'auto', 'label': None})
            transitions.append({
                'to': e['to'],
                'trigger': trig,
                'events': events_from_tags(e['tags']),
                'via_button': None,
                'repaired': bool(e['repaired']),
                'dead': False,
            })
        has_options = any(t['trigger']['type'] == 'option' for t in transitions)
        kind = classify(n, has_options, nid in router_buttons)
        text = '' if kind in ('intent', 'end', 'handoff', 'router') else (n['text'] or '')
        deeplink = None
        if kind == 'deeplink':
            deeplink = (n['text'].split(':', 1)[1].strip()
                        if ':' in n['text'] else n['text'])
        st = {
            'id': nid,
            'kind': kind,
            'text': text,
            'messages': split_blocks(text),
            'deeplink': deeplink,
            'terminal_kind': ({'handoff': 'handoff', 'end': 'resolved'}.get(kind)),
            'label': (n['text'] or '').strip() if kind in ('end', 'handoff') else None,
            'entry_events': events_from_tags(n['tags']),
            'annotations': [{'kind': a['kind'], 'text': a['text']} for a in n['attached']],
            'transitions': transitions,
        }
        states.append(st)
        by_id[nid] = st

    # --- entry & catalogs ----------------------------------------------------
    entry = None
    for ent in page['entries']:
        st = by_id.get(ent)
        if st:
            name = re.sub(r'^#', '', (nodes[ent]['text'] or '').strip())
            entry = {'state': ent, 'intent': name or 'start'}
            break

    events_catalog = defaultdict(set)
    var_set = set()
    for n in nodes.values():
        for t in n['tags']:
            if not t.get('malformed') and t.get('event'):
                events_catalog[t['event']].add(t.get('value'))
        for m in re.findall(r'\$\(?([A-Za-z_][\w]*)', n['text'] or ''):
            if m.upper() not in ('CONTEXT', 'VARIABLE'):
                var_set.add(m)
    for e in edges:
        for t in e['tags']:
            if not t.get('malformed') and t.get('event'):
                events_catalog[t['event']].add(t.get('value'))

    return {
        'name': page['name'],
        'entry': entry,
        'states': states,
        '_by_id': by_id,
        'variables': sorted(var_set),
        'events': {k: sorted(v for v in vals if v) for k, vals in sorted(events_catalog.items())},
        'diagnostics': page['issues'],
        'stats': page['endpoint_stats'],
    }


# ---------------------------------------------------------------- neutral JSON
def to_neutral_json(sem, source):
    states = []
    for s in sem['states']:
        out = OrderedDict()
        out['id'] = s['id']
        out['kind'] = s['kind']
        if s['label']:
            out['label'] = s['label']
        if s['messages']:
            out['say'] = s['messages']
        if s['deeplink']:
            out['deeplink'] = s['deeplink']
        if s['terminal_kind']:
            out['terminal'] = s['terminal_kind']
        if s['entry_events']:
            out['on_entry'] = s['entry_events']
        if s['annotations']:
            out['annotations'] = s['annotations']
        trs = []
        for t in s['transitions']:
            tr = OrderedDict()
            tr['to'] = t['to']
            tr['trigger'] = t['trigger']['type']
            if t['trigger']['label']:
                tr['label'] = t['trigger']['label']
            if t['events']:
                tr['events'] = t['events']
            if t['via_button']:
                tr['from_button'] = t['via_button']
            if t['repaired']:
                tr['repaired'] = True
            if t['dead']:
                tr['dead_end'] = True
            trs.append(tr)
        out['transitions'] = trs
        states.append(out)
    return OrderedDict([
        ('schema', 'conversation-flow/v1'),
        ('source', source),
        ('name', sem['name']),
        ('entry', sem['entry']),
        ('variables', sem['variables']),
        ('events', sem['events']),
        ('states', states),
        ('diagnostics', sem['diagnostics']),
        ('endpoint_stats', sem['stats']),
    ])


# ---------------------------------------------------------------- Dialogflow CX
def _cx_page(st):
    return slug(f"{st['id']}_{st['text'] or st['kind']}", 60)


def to_dialogflow_cx(sem, agent_name, source):
    by_id = sem['_by_id']
    id2page = {s['id']: _cx_page(s) for s in sem['states']
               if s['kind'] not in ('intent', 'end', 'handoff')}
    intents = OrderedDict()
    review = []

    def ensure_intent(label):
        name = slug(label)
        intents.setdefault(name, set()).add(label or name)
        return name

    def param_actions(events):
        return [{'parameter': e['name'], 'value': e['value']} for e in good_events(events)]

    def route_target(tr):
        """(target_dict, trigger_fulfillment_extra)."""
        to = tr['to']
        st = by_id.get(to)
        if to is None:
            review.append(f"transition with no target left as END_SESSION (dead end)")
            return {'targetPage': 'END_SESSION'}, {}
        if st and st['kind'] == 'handoff':
            return {'targetPage': 'END_SESSION'}, {'liveAgentHandoff': {'metadata': {}}}
        if st is None or st['kind'] == 'end':
            return {'targetPage': 'END_SESSION'}, {}
        return {'targetPage': id2page.get(to, slug(to))}, {}

    pages = []
    for st in sem['states']:
        if st['kind'] in ('intent', 'end', 'handoff'):
            continue
        messages = [{'text': {'text': [b]}} for b in st['messages']]
        if st['kind'] == 'deeplink' and st['deeplink']:
            messages.append({'payload': {'richContent': [[
                {'type': 'button', 'text': st['deeplink'],
                 'event': {'name': 'deeplink', 'parameters': {'target': st['deeplink']}}}]]}})
        opt_labels = [t['trigger']['label'] for t in st['transitions']
                      if t['trigger']['type'] == 'option']
        if opt_labels:
            messages.append({'payload': {'richContent': [[
                {'type': 'chips', 'options': [{'text': l} for l in opt_labels]}]]}})

        routes = []
        for t in st['transitions']:
            target, tf_extra = route_target(t)
            tf = dict(tf_extra)
            acts = param_actions(t['events'])
            if acts:
                tf['setParameterActions'] = acts
            r = OrderedDict(target)
            if t['trigger']['type'] == 'option':
                r['intent'] = ensure_intent(t['trigger']['label'])
            elif t['trigger']['type'] == 'condition':
                ge = good_events(t['events'])
                if ge:
                    r['condition'] = ' AND '.join(
                        f'$session.params.{e["name"]} = "{e["value"]}"' for e in ge)
                else:
                    r['condition'] = (f'$session.params.branch_{slug(st["id"])} = '
                                      f'"{slug(t["trigger"]["label"])}"')
                    review.append(f"page {_cx_page(st)}: branch "
                                  f"'{t['trigger']['label']}' has no analytics tag — "
                                  f"synthesized a placeholder condition; set the real one")
            else:
                r['condition'] = 'true'
            if tf:
                r['triggerFulfillment'] = tf
            routes.append(r)

        entry_fulfillment = OrderedDict()
        if messages:
            entry_fulfillment['messages'] = messages
        ea = param_actions(st['entry_events'])
        if ea:
            entry_fulfillment['setParameterActions'] = ea
        pages.append(OrderedDict([
            ('displayName', _cx_page(st)),
            ('entryFulfillment', entry_fulfillment),
            ('transitionRoutes', routes),
        ]))

    start_routes = []
    entry = sem['entry']
    if entry:
        ist = by_id.get(entry['state'])
        first = next((t['to'] for t in ist['transitions']), None) if ist else None
        iname = ensure_intent(entry['intent'])
        fst = by_id.get(first)
        tgt = ('END_SESSION' if (fst is None or fst['kind'] in ('end', 'handoff'))
               else id2page.get(first, slug(first or 'x')))
        start_routes.append(OrderedDict([('intent', iname), ('targetPage', tgt)]))

    return OrderedDict([
        ('_format', 'dialogflow-cx (structural representation)'),
        ('_source', source),
        ('_review', sorted(set(review))),
        ('agent', OrderedDict([
            ('displayName', agent_name),
            ('defaultLanguageCode', 'en'),
            ('timeZone', 'Europe/London'),
        ])),
        ('intents', [OrderedDict([
            ('displayName', name),
            ('trainingPhrases', [{'parts': [{'text': p}]} for p in sorted(ph)]),
        ]) for name, ph in intents.items()]),
        ('flows', [OrderedDict([
            ('displayName', sem['name'] or 'Flow'),
            ('startPage', {'transitionRoutes': start_routes}),
            ('pages', pages),
        ])]),
    ])


# ------------------------------------------------------------- Watson v1 export
def _wt_title(st):
    if st['label']:
        return short(st['label'], 60)
    return short(st['text'] or st['kind'], 60) or st['kind']


def _wt_output(messages):
    if not messages:
        return {}
    return {'generic': [{'response_type': 'text', 'values': [{'text': m} for m in messages],
                         'selection_policy': 'sequential'}]}


def _wt_context(events):
    ctx = {e['name']: e['value'] for e in good_events(events)}
    return ctx or None


def to_watson_v1(sem, name, source):
    by_id = sem['_by_id']
    entry = sem['entry']
    intent_name = slug(entry['intent']) if entry else 'start'
    review = []

    nodes_out = []
    prev_top = [None]   # mutable holder for previous top-level sibling id

    def nid(x):
        return f'node_{x}'

    def add_top(node):
        node['parent'] = None
        node['previous_sibling'] = prev_top[0]
        nodes_out.append(node)
        prev_top[0] = node['dialog_node']

    def jump(node, to):
        st = by_id.get(to)
        if to is None or st is None:
            return        # dead end -> conversation falls through (flagged elsewhere)
        node['next_step'] = {'behavior': 'jump_to', 'selector': 'body',
                             'dialog_node': nid(to)}

    def wt_condition(tr, st):
        ge = good_events(tr['events'])
        if ge:
            return ' && '.join(f'${e["name"]} == \'{e["value"]}\'' for e in ge)
        review.append(f"node {nid(st['id'])}: branch '{tr['trigger']['label']}' has no "
                      f"tag — synthesized placeholder condition; set the real one")
        return f'$branch_{slug(st["id"])} == \'{slug(tr["trigger"]["label"])}\''

    for st in sem['states']:
        node = OrderedDict()
        node['type'] = 'standard'
        node['title'] = _wt_title(st)
        node['dialog_node'] = nid(st['id'])

        # --- terminal nodes -------------------------------------------------
        if st['kind'] == 'handoff':
            node['conditions'] = 'false'
            node['output'] = {'generic': [{'response_type': 'connect_to_agent',
                              'message_to_human_agent': st['label'] or 'Handoff',
                              'agent_available': {'message': 'Connecting you to an agent…'},
                              'agent_unavailable': {'message': 'All agents are busy.'}}]}
            add_top(node)
            continue
        if st['kind'] == 'end':
            node['conditions'] = 'false'
            node['output'] = {}
            add_top(node)
            continue

        # --- entry vs interior conditions ----------------------------------
        node['conditions'] = f'#{intent_name}' if st['kind'] == 'intent' else 'false'
        node['output'] = _wt_output(st['messages'])
        ctx = _wt_context(st['entry_events'])
        if ctx:
            node['context'] = ctx

        opt = [t for t in st['transitions'] if t['trigger']['type'] == 'option']
        cond = [t for t in st['transitions'] if t['trigger']['type'] == 'condition']
        auto = [t for t in st['transitions'] if t['trigger']['type'] == 'auto']

        # A lone auto edge and nothing else: jump straight from the node body.
        if auto and not opt and not cond:
            jump(node, auto[0]['to'])
            c = _wt_context(auto[0]['events'])
            if c:
                node.setdefault('context', {}).update(c)
            add_top(node)
            continue

        # Otherwise branch via child nodes. Options wait for user input; a pure
        # condition branch evaluates immediately (skip_user_input). A node with
        # both (the diagram's ambiguous spots) keeps the options and folds the
        # conditions/auto in as further children — flagged for review.
        if opt:
            node['output'].setdefault('generic', [])
            node['output']['generic'].append({
                'response_type': 'option',
                'title': st['text'] or 'Choose an option',
                'options': [{'label': t['trigger']['label'],
                             'value': {'input': {'text': t['trigger']['label']}}} for t in opt],
            })
            if cond or auto:
                review.append(f"node {nid(st['id'])}: mixes button options with "
                              f"system branches — review the routing")
        elif cond:
            node['next_step'] = {'behavior': 'skip_user_input'}   # evaluate children now
        add_top(node)

        branches = ([('opt', t) for t in opt] + [('cond', t) for t in cond]
                    + [('auto', t) for t in auto])
        cprev = None
        for idx, (typ, t) in enumerate(branches):
            if typ == 'opt':
                conditions = f'input.text:"{t["trigger"]["label"]}"'
            elif typ == 'auto':
                conditions = 'anything_else'
            else:
                conditions = ('anything_else' if idx == len(branches) - 1
                              else wt_condition(t, st))
            child = OrderedDict([
                ('type', 'standard'),
                ('title', short(f"{st['id']}: {t['trigger']['label'] or 'next'}", 60)),
                ('dialog_node', nid(f"{st['id']}_b{idx}_{slug(t['trigger']['label'] or 'next', 24)}")),
                ('parent', nid(st['id'])),
                ('previous_sibling', cprev),
                ('conditions', conditions),
                ('output', {}),
            ])
            c = _wt_context(t['events'])
            if c:
                child['context'] = c
            jump(child, t['to'])
            nodes_out.append(child)
            cprev = child['dialog_node']

    return OrderedDict([
        ('name', name),
        ('language', 'en'),
        ('description', f'Imported from {source} via vsdx_flow_export'),
        ('_review', sorted(set(review))),
        ('intents', [OrderedDict([
            ('intent', intent_name),
            ('description', ''),
            ('examples', [{'text': entry['intent'] if entry else 'start'}]),
        ])]),
        ('entities', []),
        ('dialog_nodes', nodes_out),
        ('counterexamples', []),
        ('metadata', {'api_version': {'major_version': 'v1', 'minor_version': '2018-09-20'}}),
        ('learning_opt_out', False),
    ])


# ----------------------------------------------------------------- entry point
def build_exports(page, source, agent_name=None):
    sem = build_semantic(page)
    name = agent_name or (sem['name'] or 'Conversation')
    return {
        'neutral': to_neutral_json(sem, source),
        'dialogflow_cx': to_dialogflow_cx(sem, name, source),
        'watson_v1': to_watson_v1(sem, name, source),
        'semantic': sem,
    }
