import hashlib
import json
from functools import lru_cache

from jinja2 import Environment

TEMPLATE = Environment(autoescape=True).from_string("""<meta charset="utf-8"><style>
@page{margin:2cm}body{font:11pt 'DejaVu Sans',sans-serif;color:#1d2433}h1{margin:0 0 4px}
.sub{color:#5a6478}.meta{margin:20px 0;line-height:1.6}
table{width:100%;border-collapse:collapse;margin:24px 0}
th,td{text-align:left;padding:7px 4px;border-bottom:1px solid #ccd}td+td,th+th{text-align:right}
.total{font-size:14pt}small{color:#5a6478}</style>
<h1>{{organization}}</h1><p class="sub">Proposal, version {{version}}</p>
<p class="meta">Client: {{client}}<br>{{kind}} at {{venue}}<br>Date: {{date}}</p>
<table><tr><th>Service</th><th>Qty</th><th>Unit price</th><th>Amount</th></tr>
{% for i in items %}<tr><td>{{i.description}}</td><td>{{i.quantity}}</td>
<td>{{i.unit_price}} EUR</td><td>{{i.line}} EUR</td></tr>{% endfor %}</table>
<h2 class="total">Total: {{total}} EUR</h2><p style="white-space:pre-wrap">{{terms}}</p>
<small>Quotation only; this is not an invoice. Taxes are not calculated.</small>""")


def etag_for(proposal) -> str:
    raw = json.dumps(proposal.snapshot, sort_keys=True, ensure_ascii=False)
    return '"' + hashlib.sha256(f"{proposal.id}:{proposal.version}:{raw}".encode()).hexdigest()[:32] + '"'


@lru_cache(maxsize=32)
def _render_cached(proposal_id: str, version: int, snapshot_json: str, total: str) -> bytes:
    # Proposal snapshots are immutable, so rendered bytes can be cached safely.
    # Bounded LRU (32 PDFs) keeps memory predictable in a single process.
    from weasyprint import HTML  # system libraries required (see Dockerfile)

    snapshot = json.loads(snapshot_json)
    html = TEMPLATE.render(**snapshot, version=version, total=total)
    return HTML(string=html).write_pdf()


def render(proposal) -> bytes:
    snapshot_json = json.dumps(proposal.snapshot, sort_keys=True, ensure_ascii=False)
    return _render_cached(proposal.id, proposal.version, snapshot_json, f"{proposal.total:.2f}")
