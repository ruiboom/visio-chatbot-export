#!/usr/bin/env python3
"""app.py — web UI for vsdx_flow_export.

    python3 app.py
    # opens http://localhost:5001
"""
from flask import Flask, request, jsonify, Response
import zipfile, io, xml.etree.ElementTree as ET, sys, os
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import json
import vsdx_flow_export as vfe
import flow_targets as ft

app = Flask(__name__)

# --------------------------------------------------------------------------- HTML

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Visio Flow Export</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#f5f6fa;--surface:#fff;--border:#e1e4e8;
  --text:#24292e;--muted:#6a737d;
  --blue:#0366d6;--blue-lt:#ddf4ff;
  --orange:#e36209;--orange-lt:#fff8e1;
  --red:#d73a49;--red-lt:#ffeef0;
  --green:#28a745;--green-lt:#dcffe4;
  --purple:#6f42c1;--purple-lt:#f5f0ff;
  --r:6px;--shadow:0 1px 3px rgba(0,0,0,.12);
}
html,body{height:100%;overflow:hidden}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;
  font-size:14px;color:var(--text);background:var(--bg);display:flex;flex-direction:column}

/* ── header ── */
header{background:var(--surface);border-bottom:1px solid var(--border);
  padding:10px 16px;flex-shrink:0}
.hrow{display:flex;align-items:center;gap:10px}
h1{font-size:15px;font-weight:600;white-space:nowrap;user-select:none}
h1 em{color:var(--muted);font-style:normal;font-weight:400}

.drop{border:1.5px dashed var(--border);border-radius:var(--r);
  padding:7px 14px;cursor:pointer;background:var(--bg);
  transition:all .15s;flex:1;min-width:0;max-width:380px}
.drop:hover,.drop.drag{border-color:var(--blue);background:var(--blue-lt)}
.drop input{display:none}
.drop-lbl{color:var(--muted);font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.drop-lbl.has{color:var(--text)}

button{padding:7px 14px;border-radius:var(--r);border:none;font-size:13px;
  font-weight:500;cursor:pointer;transition:background .12s}
.btn-primary{background:var(--blue);color:#fff}
.btn-primary:hover:not(:disabled){background:#035fbe}
.btn-primary:disabled{background:#ccc;cursor:not-allowed}
.btn-ghost{background:transparent;border:1px solid var(--border);color:var(--text)}
.btn-ghost:hover{background:var(--bg)}
.btn-ghost.on{background:var(--blue);color:#fff;border-color:var(--blue)}
.btn-sm{padding:4px 9px;font-size:12px}

.spin{width:16px;height:16px;border:2px solid var(--border);
  border-top-color:var(--blue);border-radius:50%;
  animation:spin .7s linear infinite;display:none;flex-shrink:0}
.spin.on{display:inline-block}
@keyframes spin{to{transform:rotate(360deg)}}

/* stats row */
.stats{display:none;align-items:center;gap:10px;margin-top:8px;flex-wrap:wrap}
.stats.on{display:flex}
.badge{display:inline-flex;align-items:center;gap:3px;padding:2px 7px;
  border-radius:10px;font-size:11px;font-weight:600}
.b-blue{background:var(--blue-lt);color:var(--blue)}
.b-orange{background:var(--orange-lt);color:var(--orange)}
.b-red{background:var(--red-lt);color:var(--red)}
.b-green{background:var(--green-lt);color:var(--green)}
.b-muted{background:#eee;color:var(--muted)}

/* page-picker */
.pgrow{background:var(--surface);border-bottom:1px solid var(--border);
  padding:6px 16px;display:none;align-items:center;gap:8px;font-size:12px;color:var(--muted)}
.pgrow.on{display:flex}
.pgrow select{font-size:12px;padding:3px 6px;border:1px solid var(--border);
  border-radius:4px;background:var(--surface)}

/* tabs */
.tabs{background:var(--surface);border-bottom:1px solid var(--border);
  padding:0 16px;display:flex;gap:2px;flex-shrink:0}
.tab{padding:9px 14px;font-size:13px;cursor:pointer;
  border-bottom:2px solid transparent;color:var(--muted);transition:all .12s;user-select:none}
.tab:hover{color:var(--text)}
.tab.on{color:var(--blue);border-bottom-color:var(--blue);font-weight:500}

/* main */
main{flex:1;overflow:hidden;display:flex;flex-direction:column;min-height:0}
.panel{flex:1;overflow:hidden;display:none;flex-direction:column;min-height:0}
.panel.on{display:flex}

/* diagram */
.diag-bar{padding:7px 14px;border-bottom:1px solid var(--border);
  display:flex;gap:8px;align-items:center;background:var(--surface);
  font-size:12px;color:var(--muted);flex-shrink:0}
.diag-bar .right{margin-left:auto;display:flex;gap:6px;align-items:center}
.diag-scroll{flex:1;overflow:auto;background:#fafbfc;padding:20px}
.diag-scroll svg{display:block;max-width:none}
.placeholder{display:flex;flex-direction:column;align-items:center;
  justify-content:center;height:100%;gap:10px;color:var(--muted)}
.placeholder svg{opacity:.25}

/* walkthrough */
.wt-scroll{flex:1;overflow-y:auto;padding:28px 32px}
.wt-inner{max-width:860px;margin:0 auto}

/* markdown */
.md h1{font-size:20px;font-weight:700;margin-bottom:6px;
  padding-bottom:8px;border-bottom:1px solid var(--border)}
.md h2{font-size:16px;font-weight:600;margin-top:28px;margin-bottom:10px}
.md h3{font-size:12px;font-weight:600;margin-top:20px;margin-bottom:8px;
  color:var(--muted);text-transform:uppercase;letter-spacing:.5px}
.md p{margin-bottom:10px;line-height:1.6;color:var(--text)}
.md em{color:var(--muted);font-style:normal;font-size:12px}
.md strong{font-weight:600}
.md code{font-family:ui-monospace,'SF Mono','Fira Code',monospace;
  font-size:12px;background:#f6f8fa;padding:1px 5px;border-radius:3px}
.md ul{padding-left:0;list-style:none}
.md li{padding:2px 0 2px 18px;position:relative;line-height:1.55;font-size:13.5px}
.md blockquote{background:#f6f8fa;border-left:3px solid var(--border);
  margin:3px 0 3px 18px;padding:3px 10px;
  font-family:ui-monospace,'SF Mono',monospace;font-size:12px;color:#444}
.md table{border-collapse:collapse;width:100%;margin:10px 0}
.md th,.md td{border:1px solid var(--border);padding:6px 10px;font-size:13px;text-align:left}
.md th{background:var(--bg);font-weight:600}
.md hr{border:none;border-top:1px solid var(--border);margin:28px 0}

/* inline highlights (post-processing) */
.wt-repaired{background:#fff8c5;border-radius:3px;padding:1px 4px;
  font-size:11px;font-weight:500;color:#7d6000}
.wt-tag{background:var(--blue-lt);border-radius:3px;padding:1px 5px;
  font-size:11px;font-weight:500;color:var(--blue);
  font-family:ui-monospace,'SF Mono',monospace}
.wt-malformed{background:var(--red-lt);border-radius:3px;padding:1px 5px;
  font-size:11px;font-weight:500;color:var(--red);
  font-family:ui-monospace,'SF Mono',monospace}
.wt-dead{background:var(--red-lt);border-radius:3px;padding:1px 4px;
  font-size:11px;font-weight:500;color:var(--red)}
.wt-terminal{background:var(--green-lt);border-radius:3px;padding:1px 4px;
  font-size:11px;font-weight:500;color:var(--green)}
.wt-back{opacity:.55;font-style:italic}
.wt-btn{background:var(--green-lt);border-radius:3px;padding:1px 5px;
  font-size:11px;font-weight:600;color:var(--green)}
.wt-intent{background:var(--purple-lt);border-radius:3px;padding:1px 5px;
  font-size:12px;font-weight:600;color:var(--purple)}

/* exports */
.exp-note{padding:8px 16px;font-size:12px;color:var(--orange);background:var(--orange-lt);
  border-bottom:1px solid var(--border);display:none;line-height:1.45}
.exp-note.on{display:block}
.exp-note b{color:var(--text)}
.exp-scroll{flex:1;overflow:auto;background:#1e2127}
.exp-code{font-family:ui-monospace,'SF Mono','Fira Code',monospace;font-size:12px;
  line-height:1.55;color:#abb2bf;padding:16px 20px;white-space:pre;tab-size:2;margin:0}
.exp-code .k{color:#e06c75}      /* json keys */
.exp-code .s{color:#98c379}      /* strings */
.exp-code .n{color:#d19a66}      /* numbers/bools */

/* toast */
.toast{position:fixed;bottom:18px;right:18px;background:#d73a49;color:#fff;
  padding:10px 16px;border-radius:var(--r);font-size:13px;max-width:340px;
  display:none;z-index:999;box-shadow:0 4px 12px rgba(0,0,0,.2);line-height:1.4}
.toast.on{display:block}
</style>
</head>
<body>

<header>
  <div class="hrow">
    <h1>visio flow export <em>/ dialogue parser</em></h1>
    <div class="drop" id="drop">
      <input type="file" id="file" accept=".vsdx">
      <div class="drop-lbl" id="dropLbl">Drop .vsdx here or click to browse</div>
    </div>
    <button class="btn-primary" id="goBtn" disabled>Ingest</button>
    <div class="spin" id="spin"></div>
  </div>
  <div class="stats" id="stats"></div>
</header>

<div class="pgrow" id="pgrow">
  <span>Page:</span>
  <select id="pgSel"></select>
</div>

<div class="tabs">
  <div class="tab on" data-t="diag">Diagram</div>
  <div class="tab" data-t="walk">Walkthrough</div>
  <div class="tab" data-t="exp">Exports</div>
</div>

<main>
  <!-- diagram panel -->
  <div class="panel on" id="p-diag">
    <div class="diag-bar" id="diagBar" style="display:none">
      <span>Layout:</span>
      <button class="btn-ghost btn-sm on" id="btnTD" onclick="setDir('TD')">Top-Down</button>
      <button class="btn-ghost btn-sm" id="btnLR" onclick="setDir('LR')">Left-Right</button>
      <div class="right">
        <button class="btn-ghost btn-sm" onclick="zoom(-0.2)">−</button>
        <button class="btn-ghost btn-sm" id="zoomLbl" onclick="resetZoom()">100%</button>
        <button class="btn-ghost btn-sm" onclick="zoom(+0.2)">+</button>
        <button class="btn-ghost btn-sm" id="copyMmd" onclick="copyMermaid()">Copy .mmd</button>
      </div>
    </div>
    <div class="diag-scroll" id="diagScroll">
      <div class="placeholder" id="ph">
        <svg width="56" height="56" viewBox="0 0 24 24" fill="none"
             stroke="currentColor" stroke-width="1.5">
          <rect x="3" y="3" width="7" height="7" rx="1"/>
          <rect x="14" y="3" width="7" height="7" rx="1"/>
          <rect x="3" y="14" width="7" height="7" rx="1"/>
          <line x1="10" y1="6.5" x2="14" y2="6.5"/>
          <line x1="17.5" y1="10" x2="17.5" y2="14"/>
          <line x1="6.5" y1="10" x2="6.5" y2="14"/>
        </svg>
        <p>Drop a .vsdx file and click <strong>Ingest</strong></p>
      </div>
      <div id="diagSvg" style="display:none"></div>
    </div>
  </div>

  <!-- walkthrough panel -->
  <div class="panel" id="p-walk">
    <div class="wt-scroll">
      <div class="wt-inner md" id="wt">
        <p style="color:var(--muted);text-align:center;margin-top:80px">
          Load a .vsdx file and click Ingest to view the walkthrough
        </p>
      </div>
    </div>
  </div>

  <!-- exports panel -->
  <div class="panel" id="p-exp">
    <div class="diag-bar" id="expBar" style="display:none">
      <span>Format:</span>
      <button class="btn-ghost btn-sm on" data-fmt="neutral" onclick="setFmt('neutral')">Conversation Flow</button>
      <button class="btn-ghost btn-sm" data-fmt="dialogflow_cx" onclick="setFmt('dialogflow_cx')">Dialogflow CX</button>
      <button class="btn-ghost btn-sm" data-fmt="watson_v1" onclick="setFmt('watson_v1')">Watson v1</button>
      <div class="right">
        <button class="btn-ghost btn-sm" id="copyExp" onclick="copyExport()">Copy</button>
        <button class="btn-primary btn-sm" id="dlExp" onclick="downloadExport()">Download .json</button>
      </div>
    </div>
    <div class="exp-note" id="expNote"></div>
    <div class="exp-scroll" id="expScroll">
      <pre class="exp-code" id="expCode"><span style="color:var(--muted)">Load a .vsdx file and click Ingest to view structured exports</span></pre>
    </div>
  </div>
</main>

<div class="toast" id="toast"></div>

<script src="https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<script>
mermaid.initialize({
  startOnLoad: false,
  theme: 'base',
  securityLevel: 'loose',
  flowchart: { useMaxWidth: false, htmlLabels: true },
  maxTextSize: 500000,
});

// ── state ────────────────────────────────────────────────────────────────────
let pages = [], pageIdx = 0, dir = 'TD', scale = 1, svgCache = {};

// ── file drop ────────────────────────────────────────────────────────────────
const drop = document.getElementById('drop');
const fileIn = document.getElementById('file');
const dropLbl = document.getElementById('dropLbl');
const goBtn = document.getElementById('goBtn');
let chosenFile = null;

drop.addEventListener('click', () => fileIn.click());
drop.addEventListener('dragover', e => { e.preventDefault(); drop.classList.add('drag'); });
drop.addEventListener('dragleave', () => drop.classList.remove('drag'));
drop.addEventListener('drop', e => {
  e.preventDefault(); drop.classList.remove('drag');
  const f = e.dataTransfer.files[0];
  f && f.name.toLowerCase().endsWith('.vsdx') ? pick(f) : toast('Please drop a .vsdx file');
});
fileIn.addEventListener('change', () => fileIn.files[0] && pick(fileIn.files[0]));

function pick(f) {
  chosenFile = f;
  dropLbl.textContent = f.name;
  dropLbl.classList.add('has');
  goBtn.disabled = false;
}

// ── tabs ─────────────────────────────────────────────────────────────────────
document.querySelectorAll('.tab').forEach(t => t.addEventListener('click', () => {
  document.querySelectorAll('.tab').forEach(x => x.classList.remove('on'));
  document.querySelectorAll('.panel').forEach(x => x.classList.remove('on'));
  t.classList.add('on');
  document.getElementById('p-' + t.dataset.t).classList.add('on');
}));

// ── page selector ─────────────────────────────────────────────────────────────
document.getElementById('pgSel').addEventListener('change', function() {
  pageIdx = +this.value; svgCache = {}; renderPage();
});

// ── ingest ───────────────────────────────────────────────────────────────────
goBtn.addEventListener('click', async () => {
  if (!chosenFile) return;
  goBtn.disabled = true;
  document.getElementById('spin').classList.add('on');
  try {
    const fd = new FormData();
    fd.append('file', chosenFile);
    const res = await fetch('/ingest', { method: 'POST', body: fd });
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    pages = data.pages;
    pageIdx = 0; svgCache = {};
    setupPages();
    renderPage();
  } catch (e) { toast(e.message); }
  finally {
    goBtn.disabled = false;
    document.getElementById('spin').classList.remove('on');
  }
});

function setupPages() {
  const pgrow = document.getElementById('pgrow');
  const sel = document.getElementById('pgSel');
  if (pages.length > 1) {
    sel.innerHTML = pages.map((p, i) => `<option value="${i}">${p.name}</option>`).join('');
    pgrow.classList.add('on');
  } else {
    pgrow.classList.remove('on');
  }
}

// ── render ───────────────────────────────────────────────────────────────────
async function renderPage() {
  const pg = pages[pageIdx];
  if (!pg) return;

  // stats
  const s = pg.stats;
  const statsEl = document.getElementById('stats');
  const issEl = [
    s.errors   ? `<span class="badge b-red">${s.errors} error${s.errors>1?'s':''}</span>` : '',
    s.warnings ? `<span class="badge b-orange">${s.warnings} warning${s.warnings>1?'s':''}</span>` : '',
    s.repaired ? `<span class="badge b-orange">${s.repaired} repaired</span>` : '',
    s.dangling ? `<span class="badge b-red">${s.dangling} dangling</span>` : '',
  ].filter(Boolean).join('');
  statsEl.innerHTML =
    `<span class="badge b-blue">${s.nodes} nodes</span>` +
    `<span class="badge b-blue">${s.edges} connectors</span>` +
    (issEl || `<span class="badge b-green">no issues</span>`);
  statsEl.classList.add('on');

  // walkthrough
  document.getElementById('wt').innerHTML = postProcess(marked.parse(pg.walkthrough));

  // exports
  renderExport();

  // diagram
  await drawDiagram(pg.mermaid);
}

async function drawDiagram(src) {
  document.getElementById('diagBar').style.display = 'flex';
  document.getElementById('ph').style.display = 'none';
  document.getElementById('diagSvg').style.display = 'block';

  const key = dir;
  if (svgCache[key]) {
    setSvg(svgCache[key]); return;
  }

  document.getElementById('diagSvg').innerHTML =
    '<p style="text-align:center;color:var(--muted);padding:40px 20px">Rendering diagram…</p>';

  const mmd = src.replace(/^flowchart\s+\w+/m, `flowchart ${dir}`);
  try {
    const id = 'g' + Date.now();
    const { svg } = await mermaid.render(id, mmd);
    svgCache[key] = svg;
    setSvg(svg);
  } catch (err) {
    document.getElementById('diagSvg').innerHTML =
      `<p style="color:var(--red);padding:20px">Render error: ${err.message}</p>` +
      `<pre style="font-size:11px;padding:20px;overflow:auto;background:#f6f8fa">${mmd.slice(0,3000)}</pre>`;
  }
}

function setSvg(svgHtml) {
  const el = document.getElementById('diagSvg');
  el.innerHTML = svgHtml;
  const svgEl = el.querySelector('svg');
  if (svgEl) {
    // Store natural dimensions so zoom can scale width/height attributes
    svgEl.dataset.ow = parseFloat(svgEl.getAttribute('width') || svgEl.viewBox.baseVal.width || 800);
    svgEl.dataset.oh = parseFloat(svgEl.getAttribute('height') || svgEl.viewBox.baseVal.height || 600);
    svgEl.style.display = 'block';
    autoFit();
  }
}

// ── zoom ──────────────────────────────────────────────────────────────────────
function autoFit() {
  const svgEl = document.querySelector('#diagSvg svg');
  const scroll = document.getElementById('diagScroll');
  if (!svgEl || !scroll) return;
  const ow = parseFloat(svgEl.dataset.ow || 800);
  const avail = scroll.clientWidth - 40;
  scale = Math.min(1, avail / ow);
  applyScale();
}
function zoom(delta) {
  scale = Math.max(0.1, Math.min(5, +(scale + delta).toFixed(2)));
  applyScale();
}
function resetZoom() { autoFit(); }
function applyScale() {
  const svgEl = document.querySelector('#diagSvg svg');
  if (svgEl) {
    const ow = parseFloat(svgEl.dataset.ow || 800);
    const oh = parseFloat(svgEl.dataset.oh || 600);
    svgEl.setAttribute('width',  Math.round(ow * scale));
    svgEl.setAttribute('height', Math.round(oh * scale));
  }
  document.getElementById('zoomLbl').textContent = Math.round(scale * 100) + '%';
}

// ── direction toggle ──────────────────────────────────────────────────────────
function setDir(d) {
  dir = d;
  document.getElementById('btnTD').classList.toggle('on', d === 'TD');
  document.getElementById('btnLR').classList.toggle('on', d === 'LR');
  if (pages[pageIdx]) drawDiagram(pages[pageIdx].mermaid);
}

// ── copy mermaid ──────────────────────────────────────────────────────────────
async function copyMermaid() {
  const pg = pages[pageIdx];
  if (!pg) return;
  const src = pg.mermaid.replace(/^flowchart\s+\w+/m, `flowchart ${dir}`);
  try {
    await navigator.clipboard.writeText(src);
    const btn = document.getElementById('copyMmd');
    btn.textContent = 'Copied!';
    setTimeout(() => btn.textContent = 'Copy .mmd', 1800);
  } catch { toast('Copy failed — check browser permissions'); }
}

// ── exports ───────────────────────────────────────────────────────────────────
let curFmt = 'neutral';
const FMT_LABEL = {
  neutral: {file: 'conversation_flow', tip: 'Vendor-neutral conversation-flow/v1 — typed states, transitions and events. The faithful base; convert onward from here.'},
  dialogflow_cx: {file: 'dialogflow_cx', tip: 'Google Dialogflow CX shape — flows / pages / intents / transition routes. Structural representation, not a turn-key agent zip.'},
  watson_v1: {file: 'watson_v1', tip: 'IBM Watson Assistant v1 workspace — intents, dialog_nodes with jump_to routing, option & connect_to_agent responses.'},
};

function setFmt(fmt) {
  curFmt = fmt;
  document.querySelectorAll('#expBar [data-fmt]').forEach(b =>
    b.classList.toggle('on', b.dataset.fmt === fmt));
  renderExport();
}

function renderExport() {
  const pg = pages[pageIdx];
  if (!pg || !pg.exports) return;
  document.getElementById('expBar').style.display = 'flex';
  const raw = pg.exports[curFmt] || '';

  // surface the _review notes (best-effort conversions that need a human)
  const note = document.getElementById('expNote');
  let review = [];
  try {
    const obj = JSON.parse(raw);
    review = obj._review || (obj.diagnostics ? [] : []);
  } catch {}
  if (curFmt !== 'neutral' && review.length) {
    note.innerHTML = `<b>${review.length} item(s) need review</b> before this will run — ` +
      `mostly branch conditions with no analytics tag in the diagram, plus any broken edges. ` +
      `Synthesized placeholders are marked in <code>_review</code>.`;
    note.classList.add('on');
  } else if (curFmt === 'neutral') {
    note.innerHTML = `Faithful model — broken edges are represented honestly ` +
      `(see <code>diagnostics</code>). Best base for converting onward.`;
    note.classList.add('on');
  } else {
    note.classList.remove('on');
  }
  document.getElementById('expCode').innerHTML = highlightJson(raw);
}

function highlightJson(s) {
  const esc = s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  return esc
    .replace(/("(\\.|[^"\\])*")(\s*:)/g, '<span class="k">$1</span>$3')   // keys
    .replace(/:\s*("(\\.|[^"\\])*")/g, ': <span class="s">$1</span>')      // string values
    .replace(/:\s*(true|false|null|-?\d+\.?\d*)/g, ': <span class="n">$1</span>');
}

async function copyExport() {
  const pg = pages[pageIdx];
  if (!pg || !pg.exports) return;
  try {
    await navigator.clipboard.writeText(pg.exports[curFmt]);
    const b = document.getElementById('copyExp');
    b.textContent = 'Copied!'; setTimeout(() => b.textContent = 'Copy', 1800);
  } catch { toast('Copy failed — check browser permissions'); }
}

function downloadExport() {
  const pg = pages[pageIdx];
  if (!pg || !pg.exports) return;
  const blob = new Blob([pg.exports[curFmt]], {type: 'application/json'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = FMT_LABEL[curFmt].file + '.json';
  a.click();
  URL.revokeObjectURL(a.href);
}

// ── markdown post-processing ─────────────────────────────────────────────────
function postProcess(html) {
  return html
    // ⚠repaired tag
    .replace(/⚠repaired/g,
      '<span class="wt-repaired">⚠ repaired</span>')
    // ⟦event = value⟧ tags (well-formed)
    .replace(/⟦(?!MALFORMED)([^⟧]+?)⟧/g,
      '<span class="wt-tag">⟦$1⟧</span>')
    // ⟦MALFORMED TAG ... malformed tags
    .replace(/⟦MALFORMED TAG[^⟧]*⟧/g,
      m => `<span class="wt-malformed">${m}</span>`)
    // dead end warning
    .replace(/⚠ _dead end[^<_]*_/g,
      m => `<span class="wt-dead">${m.replace(/_/g,'')}</span>`)
    // _(shown above)_
    .replace(/_\(shown above\)_/g,
      '<span class="wt-back">(↩ shown above)</span>')
    // terminal nodes: **#N terminal** text  →  colour the whole
    .replace(/\*\*#\d+ terminal\*\*/g,
      m => `<span class="wt-terminal">${m}</span>`)
    // buttons: [Label]  in flow context
    .replace(/(?<=\*\*#\d+ button\*\* )\[[^\]]+\]/g,
      m => `<span class="wt-btn">${m}</span>`)
    // intent nodes
    .replace(/(`#[^`]+`)/g,
      m => `<span class="wt-intent">${m}</span>`);
}

// ── toast ────────────────────────────────────────────────────────────────────
let toastTimer;
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('on'), 4500);
}
</script>
</body>
</html>"""

# --------------------------------------------------------------------------- routes

@app.route('/')
def index():
    return Response(HTML, mimetype='text/html')


@app.route('/ingest', methods=['POST'])
def ingest():
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400
    f = request.files['file']
    if not f.filename.lower().endswith('.vsdx'):
        return jsonify({'error': 'File must be a .vsdx Visio diagram'}), 400
    try:
        return jsonify(_process(io.BytesIO(f.read()), f.filename))
    except zipfile.BadZipFile:
        return jsonify({'error': 'Cannot read file — is it a valid .vsdx?'}), 400
    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500


def _process(stream, filename):
    """Parse every page and build all renderings + structured exports."""
    out = []
    with zipfile.ZipFile(stream) as zf:
        masters = vfe.load_masters(zf)
        pages = vfe.page_list(zf)
        if not pages:
            raise ValueError('No diagram pages found in this .vsdx')
        for name, path in pages:
            page = vfe.build_page(name, ET.fromstring(zf.read(path)), masters)
            sev = defaultdict(int)
            for iss in page['issues']:
                sev[iss['severity']] += 1
            st = page['endpoint_stats']
            visible = [n for n in page['nodes'].values()
                       if n['type'] not in ('tag', 'marker', 'unlabeled')]
            ex = ft.build_exports(page, filename)
            dump = lambda o: json.dumps(o, indent=2, ensure_ascii=False)
            out.append({
                'name': name,
                'mermaid': vfe.render_mermaid(page),
                'walkthrough': vfe.render_md(page, filename),
                'exports': {
                    'neutral': dump(ex['neutral']),
                    'dialogflow_cx': dump(ex['dialogflow_cx']),
                    'watson_v1': dump(ex['watson_v1']),
                },
                'stats': {
                    'nodes': len(visible),
                    'edges': len(page['edges']),
                    'repaired': st['snapped'],
                    'dangling': st['dangling'],
                    'errors': sev['error'],
                    'warnings': sev['warning'],
                },
            })
    return {'filename': filename, 'pages': out}


@app.route('/demo')
def demo():
    """Parse a sample diagram for a one-click try.

    Looks for a sample at $DEMO_VSDX, else the first ``*.vsdx`` under ``samples/``.
    No sample is bundled by default — point DEMO_VSDX at any .vsdx to use this.
    """
    src = None
    env = os.environ.get('DEMO_VSDX')
    if env and Path(env).exists():
        src = Path(env)
    else:
        src = next(iter(sorted((Path(__file__).parent / 'samples').glob('*.vsdx'))), None)
    if not src or not src.exists():
        return jsonify({'error': 'No sample available. Set DEMO_VSDX to a .vsdx '
                        'path, or just drop a file and click Ingest.'}), 404
    try:
        with open(src, 'rb') as fh:
            return jsonify(_process(io.BytesIO(fh.read()), src.name))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    import threading, time, webbrowser
    def _open():
        time.sleep(1.2)
        webbrowser.open('http://localhost:5001')
    threading.Thread(target=_open, daemon=True).start()
    port = int(os.environ.get('PORT', 5001))
    app.run(host='127.0.0.1', port=port, debug=False)
