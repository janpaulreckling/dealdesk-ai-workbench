"""Build the static, self-contained dashboard preview (Meilenstein 2).

Writes the same recorded results as app.py into two identical files:
  reports/dashboard.html  (working copy)
  docs/index.html         (GitHub Pages source, served from docs/)

The page has no network access and no external assets. It shows synthetic demo data and says so.
Run:  python3 src/build_dashboard.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from src import workbench_view as wv  # noqa: E402

OUTPUTS = [REPO / "reports" / "dashboard.html", REPO / "docs" / "index.html"]

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DealDesk AI Workbench: static demo preview</title>
<style>
 body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:0;color:#1d1d1f;background:#f5f5f7}
 header{background:#1d1d1f;color:#fff;padding:16px 24px}
 header h1{margin:0;font-size:20px} header p{margin:4px 0 0;font-size:13px;opacity:.85}
 .notice{background:#fff4d6;border-bottom:1px solid #e8d48a;padding:10px 24px;font-size:14px}
 .wrap{display:grid;grid-template-columns:320px 1fr;gap:16px;padding:16px 24px}
 .card{background:#fff;border-radius:10px;padding:14px 16px;box-shadow:0 1px 2px rgba(0,0,0,.06)}
 table{border-collapse:collapse;width:100%;font-size:13px}
 td,th{text-align:left;padding:5px 6px;border-bottom:1px solid #eee;vertical-align:top}
 th{color:#555;font-weight:600}
 .deal{display:block;width:100%;text-align:left;border:1px solid #ddd;background:#fff;border-radius:8px;padding:8px 10px;margin-bottom:6px;cursor:pointer;font-size:13px}
 .deal.sel{border-color:#0a84ff;box-shadow:0 0 0 2px rgba(10,132,255,.2)}
 .tabs button{border:0;background:none;padding:8px 10px;cursor:pointer;border-bottom:2px solid transparent;font-size:14px}
 .tabs button.on{border-bottom-color:#0a84ff;color:#0a84ff;font-weight:600}
 .pane{display:none;margin-top:12px}.pane.on{display:block}
 .pill{display:inline-block;padding:2px 8px;border-radius:999px;background:#eef;font-size:12px;margin-right:4px}
 .warn{background:#fff1f0;border:1px solid #ffb3ad;border-radius:8px;padding:8px 10px;font-size:13px;margin:8px 0}
 .ok{background:#eefbf0;border:1px solid #b6e7c0;border-radius:8px;padding:8px 10px;font-size:13px;margin:8px 0}
 code{font-size:12px;word-break:break-all}
 @media(max-width:860px){.wrap{grid-template-columns:1fr}}
</style>
</head>
<body>
<header>
 <h1>DealDesk AI Workbench: operator view (static preview)</h1>
 <p>Recorded results of the deterministic mock pipeline. Read-only. Not a live system.</p>
</header>
<div class="notice" id="notice"></div>
<div class="wrap">
 <div class="card"><h3 style="margin-top:0">Deal queue</h3><div id="queue"></div>
  <h4>Audit chain</h4><div id="audit"></div></div>
 <div class="card" id="detail"></div>
</div>
<script id="data" type="application/json">__DATA__</script>
<script>
const D = JSON.parse(document.getElementById('data').textContent);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const table = (rows, cols) => rows.length ? '<table><tr>' + cols.map(c => '<th>' + esc(c[1]) + '</th>').join('') + '</tr>' +
  rows.map(r => '<tr>' + cols.map(c => '<td>' + esc(r[c[0]]) + '</td>').join('') + '</tr>').join('') + '</table>' : '<p>none</p>';
document.getElementById('notice').textContent = D.notice;
document.getElementById('audit').innerHTML = D.audit.ok
  ? '<div class="ok">Chain verified: ' + D.audit.event_count + ' events.</div><code>' + esc(D.audit.last_hash) + '</code>'
  : '<div class="warn">Chain broken at seq ' + esc(D.audit.first_bad_seq) + ': ' + esc(D.audit.reason) + '</div>';

let current = D.queue[0].deal_id;
function renderQueue() {
  document.getElementById('queue').innerHTML = D.queue.map(q =>
    '<button class="deal' + (q.deal_id === current ? ' sel' : '') + '" data-id="' + esc(q.deal_id) + '">' +
    '<b>' + esc(q.deal_id) + '</b><br>' + esc(q.account) + '<br><span class="pill">' + esc(q.status) + '</span>' +
    '<span class="pill">' + esc(q.tier || '-') + '</span></button>').join('');
  document.querySelectorAll('.deal').forEach(b => b.onclick = () => { current = b.dataset.id; renderQueue(); renderDetail(); });
}
const TABS = ['Terms diff', 'Waterfall A-F', 'Counter-offers', 'Approval gate', 'Version history', 'CRM sync'];
function renderDetail() {
  const d = D.deals[current];
  const warn = [...d.blocking, ...d.missing, ...d.mismatches];
  const body = [
    '<div>' + (warn.length ? '<div class="warn">Blocked: ' + esc(warn.join('; ')) + '</div>' : '') + '</div>' +
    table(d.records, [['field','Field'],['value','Extracted'],['excerpt','Verbatim source line'],['source','Document']]) +
    '<h4>Commercial terms used by the engine</h4>' + (Object.keys(d.terms).length
      ? table(Object.entries(d.terms).map(([k,v]) => ({term:k, value:String(v)})), [['term','Term'],['value','Value']])
      : '<p>No commercial terms: intake is blocked.</p>') +
      (d.notes.length ? '<p><small>Intake notes (assumptions and prototype defaults): ' + esc(d.notes.join(' | ')) + '</small></p>' : '') +
      '<h4>CRM</h4>' + table([d.crm], Object.keys(d.crm).map(k => [k, k])),
    table(Object.entries(d.layers).map(([k,v]) => ({layer:k, value:v})), [['layer','Layer'],['value','Value']]) +
    '<p>Routing triggers: ' + Object.entries(d.triggers).map(([k,v]) => '<span class="pill">' + esc(k) + ': ' + esc(v) + '</span>').join('') + '</p>',
    '<p>Search status: <code>' + esc(d.offers.status) + '</code></p>' +
      d.offers.items.map(o => '<h4>' + esc(o.id) + ': headline ' + esc(o.headline_pct) + '%, ' + o.free_months + ' free month(s), route ' + esc(o.approval_roles.join(', ')) + '</h4>' +
        table(Object.entries(o.deltas).map(([k,v]) => ({change:k, delta:v})), [['change','Change'],['delta','Before -> after']])).join('') +
      '<p><small>Not searched: ' + esc(d.offers.not_modeled.join(' | ')) + '</small></p>',
    '<p>Required financial tier: <b>' + esc(d.approval_gate.financial_track.required_tier) + '</b>. Eligible approvers: ' +
      esc((d.approval_gate.financial_track.eligible_approvers || []).join(', ') || 'none') + '</p>' +
      (d.approval_gate.financial_track.reapproval_required ? '<div class="warn">Re-approval required after amendment.</div>' : '') +
      '<p>Legal track (independent): <b>' + esc(d.approval_gate.legal_track.status) + '</b>. ' + esc(d.approval_gate.legal_track.note) + '</p>',
    table(d.history, [['seq','Seq'],['ts','Timestamp'],['event','Event'],['actor','Actor']]),
    d.sync ? table([d.sync], [['external_id','External id'],['idempotency_key','Idempotency key'],['payload_hash','Payload hash']]) : '<p>No sandbox record for this deal.</p>'
  ];
  document.getElementById('detail').innerHTML =
    '<h3 style="margin-top:0">' + esc(d.deal_id) + ' <span class="pill">' + esc(d.status) + '</span></h3>' +
    '<p><small>version_hash: <code>' + esc(d.version_hash || 'n/a') + '</code></small></p>' +
    '<div class="tabs">' + TABS.map((t,i) => '<button data-i="' + i + '"' + (i===0?' class="on"':'') + '>' + t + '</button>').join('') + '</div>' +
    body.map((b,i) => '<div class="pane' + (i===0?' on':'') + '">' + b + '</div>').join('');
  document.querySelectorAll('.tabs button').forEach(b => b.onclick = () => {
    document.querySelectorAll('.tabs button').forEach(x => x.classList.remove('on'));
    document.querySelectorAll('.pane').forEach(x => x.classList.remove('on'));
    b.classList.add('on'); document.querySelectorAll('.pane')[+b.dataset.i].classList.add('on');
  });
}
renderQueue(); renderDetail();
</script>
</body>
</html>
"""


def build_payload() -> dict:
    scenario_data = wv.build(REPO / "output" / "dashboard_intake.db", "intake", REPO)
    return scenario_data


def render(payload: dict) -> str:
    # Escape "<" so embedded data can never close the script tag.
    data = json.dumps(payload, ensure_ascii=False, indent=1).replace("<", "\\u003c")
    return PAGE.replace("__DATA__", data)


def main() -> int:
    page = render(build_payload())
    for path in OUTPUTS:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(page, encoding="utf-8")
        print(f"wrote {path.relative_to(REPO)} ({len(page)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
