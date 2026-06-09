# vsdx_flow_export

Ingest a sloppily drawn Visio flow diagram (`.vsdx`) and export its **logic and
copy** in clear, structured formats — both human-readable and ready to feed a
chatbot platform. Built for chatbot dialogue flows where connectors don't quite
touch the shapes they're meant to join, analytics tags float beside the branches
they mark, and annotation notes sit wherever the author dropped them.

Pure Python 3.8+, stdlib only (the CLI; the optional web UI uses Flask).

## Usage

```bash
python3 vsdx_flow_export.py your-diagram.vsdx -o out
```

Output (in the chosen directory, default `./<input-stem>_export/`):

| File | Contents |
|---|---|
| `flow.md` | Human-readable export: summary, **issue report**, indented flow walkthrough with all copy verbatim, floating-shape attachments, full copy inventory grouped by shape type |
| `flow.json` | Full graph: every node (type, text, position), every edge (source, target, label, per-endpoint resolution with method/distance/candidates), attached tags/notes, diagnostics |
| `flow.mmd` | Mermaid flowchart. Dotted edges = connections that were not glued in the source and were repaired by proximity |
| `conversation_flow.json` | **Vendor-neutral conversation model** (`conversation-flow/v1`) — typed states, transitions, events, copy, plus diagnostics. The faithful base for converting onward. |
| `dialogflow_cx.json` | **Google Dialogflow CX**-shaped agent — flows / pages / intents / transition routes. Structural representation. |
| `watson_v1.json` | **IBM Watson Assistant v1** workspace — intents + dialog_nodes with `jump_to` routing, option & `connect_to_agent` responses. |

Multi-page documents get one Mermaid file per page; the JSON/export files become
a list with one entry per page.

## Structured chatbot exports

All three platform exports derive from one shared **semantic model**, so they
agree with each other. The model normalizes the messy diagram:

- **Buttons are collapsed.** A single-target button becomes a quick-reply
  `option` on its parent (carrying the button's analytics tag as an event). A
  button that fans out to several targets is kept as a **router** state, so the
  brand/condition branch downstream of the click survives.
- **Labeled decision edges** become `condition` transitions; a lone unlabeled
  edge becomes `auto`.
- **Terminals are classified** `end` (resolved → `END_SESSION`) vs `handoff`
  (escalation → live-agent handoff / `connect_to_agent`).
- **Analytics tags** (`{{event:name,value:...}}`) become events / parameter sets
  / context on the transition that fires them.

Where a branch condition isn't derivable from the drawing (no analytics tag) or
an edge is broken, the conversion synthesizes a clear placeholder and records it
in each export's `_review` array — **these need a human before the flow will
run**. The neutral export instead represents broken edges honestly (`dead_end`,
plus the full `diagnostics`), which is why it's the best base to convert from.

### The web UI

```bash
pip install flask
python3 app.py          # opens http://localhost:5001
```

Drop a `.vsdx`, click **Ingest**, then browse three tabs: **Diagram** (rendered
Mermaid, layout toggle, zoom), **Walkthrough** (the flow with copy and tags
highlighted), and **Exports** (pick a format, review the notes banner, copy or
download the JSON).

## How it handles the sloppiness

Edges are resolved in order of trust:

1. **Visio glue records** (`<Connects>`) — authoritative when present.
2. **Proximity snap** — an unglued endpoint attaches to the nearest *visible*
   shape (rectangle distance to its bounding box). Invisible shapes — tags,
   markers, notes — are never snap targets.
3. **Self-loop avoidance** — if the nearest shape is the connector's other
   endpoint, it is skipped and the repair is flagged (this catches the classic
   "edge drawn from beside one box to another" phantom loop).
4. Snaps beyond `--snap-dist` (default 1.5 in) stay **dangling** (error);
   snaps with a close runner-up are flagged **ambiguous** with the candidates
   listed, so a human can adjudicate.

Every repair is reported — nothing is silently fixed.

Floating shapes are attached to what they annotate: a `{{event}}` tag within
0.75 in of a button marks **that button** (routed connectors bend, so raw
edge distance can mislead); otherwise tags attach to the nearest edge or node,
and notes/markers to the nearest node, each with the distance recorded.

## Brand-variation expansion

A floating **"Brand variations" / "Brand differences"** note is a common
shorthand: it means the nearest copy node has a different version per brand.
The tool expands it into an explicit brand branch — the anchor node splits once
per brand to a brand-specific copy node, and those rejoin before the flow
continues:

```
... ─▶ [anchor] ──brandA──▶ (copy A) ─┐
                ──brandB──▶ (copy B) ─┼─▶ (rejoin) ─▶ <anchor's successors>
                ──brandC──▶ (copy C) ─┘
```

Two note formats are handled: `Brand: copy` / `Brand- copy` (the separator is
the first `:` or `-` followed by whitespace, so URLs containing `://` don't
fool it), and `This content is X`, which means the anchor's own copy *is* brand
X's version — in that case the anchor becomes a bare split and its text moves
onto brand X's branch. The split flows through everywhere: a brand-coloured
fork in the Mermaid diagram, an indented branch in the walkthrough, and a real
conditional `switch` in the structured exports. Each expansion is reported as a
`BRAND_EXPANDED` info diagnostic. Disable with `--no-brand-expand` to keep the
notes as plain annotations instead.

The anchor is chosen by proximity (nearest copy node within `--brand-dist`,
default 3 in), matching how these notes are placed by hand — so on a messy
diagram the geometrically-nearest node may not be the topically-ideal one;
the `BRAND_EXPANDED` note names the anchor so you can check.

## Issues it reports

- `DANGLING_EDGE` (error) — endpoint attached to nothing within range
- `UNGLUED_ENDPOINT` / `AMBIGUOUS_SNAP` — every proximity repair, with distances
- `DEAD_END` — non-terminal node with inbound but no outbound edge (a missing link)
- `UNREACHABLE` — wired-up node no entry point can reach (the other half of a missing link)
- `ORPHAN_COPY` — copy connected to nothing
- `MALFORMED_TAG` — `{{event:...}}` text that doesn't parse (catches paste errors from other flows)
- `DUPLICATE_EDGE` — two connectors between the same pair (often a stray stub)
- `BRAND_EXPANDED` (info) — a brand-variation note was expanded into a brand split (names the anchor and brands)
- `SELF_LOOP`, `FLOATING`, `GLUED_TO_CONNECTOR`

## Shape conventions recognised

Text-based, defined in `classify_text` — extend there for other house styles:

| Pattern | Type |
|---|---|
| `{{event:NAME,value:VALUE}}` | `tag` (invisible analytics/branch marker) |
| `BUTTON <label>` | `button` (quick reply) |
| `Deeplink: ...` | `deeplink` |
| `Res N` / `Handoff N` / `End` | `terminal` |
| `$CONTEXT VARIABLE ...` | `switch` (context-variable router) |
| `#single_token` | `intent` (entry trigger) |
| `OPT FU` | `marker` |
| `Brand variations ...` / `Brand differences ...` | `brand_note` (expands into a brand split) |
| `$var`, `camelCaseIdentifier` | `note` |
| anything else | `message` (bot copy) |

Messages drawn on a Decision master, or with ≥2 labelled out-edges, are
upgraded to `decision`.

## Tuning

```
--snap-dist 1.5     max inches to snap an unglued endpoint
--ambig-ratio 1.5   runner-up/winner ratio that flags an ambiguous snap
--assoc-dist 2.5    max inches to attach floating tags/notes
--brand-dist 3.0    max inches from a brand-variation note to its anchor
--no-brand-expand   keep brand-variation notes as annotations (don't expand)
```

## Limitations

- Connector paths are modelled as straight begin→end chords (Visio's routed
  bends are ignored) — only relevant to floating-tag/edge association.
- Shape text inherited from master shapes is not pulled in (master *names* are
  used for classification); all text in a typical authored flow is inline.
