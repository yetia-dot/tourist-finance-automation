"""Presentation layer for the accountant review UI: CSS, inline JS and HTML fragments.

Stdlib only; no external fonts, scripts or images (local-first, works offline).
`app/web.py` owns routing, auth and data access and calls into this module to render.
"""
from __future__ import annotations

import html
from typing import Mapping

e = html.escape

# Receipts whose extracted fields a reviewer may edit/save (PENDING = not extracted yet).
EDITABLE_STATUSES = frozenset({"NEEDS_REVIEW", "MISMATCH_CHECK", "DUPLICATE_WARNING"})

CSS = """
:root{
  --font-ui:system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans Ethiopic","Nyala",sans-serif;
  /* Mixed Ethiopic (U+1200-U+137F) + Latin text. */
  --font-note:"Noto Sans Ethiopic","Nyala","Abyssinica SIL",system-ui,-apple-system,sans-serif;
  --note-fs:1rem; --note-lh:1.75;
  --lh:calc(var(--note-fs) * var(--note-lh));   /* one ruled line == one text line */
  --paper:#fffdf6; --rule:#c8d6ea; --border:#b9c0cc; --ink:#1d2430; --muted:#5b6575;
  --accent:#1f5fbf; --ok:#17733a; --danger:#b3261e; --warn:#8a5a00;
}
*{box-sizing:border-box}
body{font-family:var(--font-ui);color:var(--ink);margin:1.25rem auto;padding:0 1rem;max-width:1400px;line-height:1.5}
nav{margin-bottom:.5rem}nav a{margin-right:.4rem}
h1{margin:.3rem 0 .6rem}
table{border-collapse:collapse;margin:.5rem 0}
td,th{border:1px solid #ccc;padding:4px 8px;text-align:left;vertical-align:top}
.ok,.err{padding:.6rem .8rem;border-radius:6px;position:sticky;top:0;z-index:20;margin:.4rem 0}
.ok{background:#e6f6e6;border:1px solid #b6e0bd}.err{background:#fde8e8;border:1px solid #f1b5b0}
form.inline{display:inline}label{margin-right:.8rem}input[type=text]{width:9rem}
img{max-width:260px;max-height:260px}

/* ---------- review card: split view ---------- */
.card{border:1px solid var(--border);border-radius:10px;margin:1rem 0;background:#fff;scroll-margin-top:4rem}
.card-head{display:flex;flex-wrap:wrap;gap:.5rem .9rem;align-items:center;padding:.6rem .9rem;border-bottom:1px solid #e3e7ee}
.card-head h3{margin:0;font-size:1.05rem}
.meta{color:var(--muted);font-size:.9rem}
.badge{font-size:.78rem;font-weight:600;padding:.15rem .55rem;border-radius:999px;border:1px solid currentColor}
.st-NEEDS_REVIEW{color:var(--warn)}.st-MISMATCH_CHECK,.st-DUPLICATE_WARNING{color:var(--danger)}.st-PENDING{color:var(--muted)}
.review-grid{display:grid;grid-template-columns:1fr 1fr;gap:1rem;padding:.9rem;align-items:start}
.pane{min-width:0}
.pane.preview{position:sticky;top:.75rem;max-height:calc(100vh - 1.5rem);overflow:auto;
  border:1px solid #e3e7ee;border-radius:8px;padding:.6rem;background:#fafbfd}
@media (max-width:900px){
  .review-grid{grid-template-columns:1fr}
  .pane.preview{position:static;max-height:none;overflow:visible}
}

/* ---------- receipt viewer (zoom / open full size / safe fallbacks) ---------- */
.viewer{--z:1}
.viewer-bar{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;margin-bottom:.4rem}
.viewer-bar button,.viewer-bar a{font:inherit;font-size:.85rem;padding:.2rem .6rem;border:1px solid var(--border);
  border-radius:6px;background:#fff;color:var(--accent);cursor:pointer;text-decoration:none}
.viewer-scroll{max-height:65vh;overflow:auto;border:1px solid #e3e7ee;border-radius:6px;background:#eef1f6}
.viewer-scroll img{display:block;width:calc(var(--z) * 100%);max-width:none;max-height:none;height:auto}
.fallback{padding:1rem;border:1px dashed var(--border);border-radius:8px;background:#fff;color:var(--muted)}
.fallback strong{color:var(--ink)}
details.ocr{margin-top:.7rem}
details.ocr summary{cursor:pointer;font-weight:600}
pre.ocr{margin:.4rem 0 0;padding:.6rem;max-height:22rem;overflow:auto;background:#fff;border:1px solid #e3e7ee;
  border-radius:6px;white-space:pre-wrap;overflow-wrap:anywhere;font-family:var(--font-note);
  font-size:.9rem;line-height:1.6;unicode-bidi:plaintext}

/* ---------- verification form ---------- */
.fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.6rem .9rem}
@media (max-width:560px){.fields{grid-template-columns:1fr}}
.field{display:flex;flex-direction:column;gap:.2rem;margin:0;min-width:0}
.field>span{font-size:.82rem;font-weight:600;color:var(--muted)}
.field input[type=text]{width:100%;font-family:var(--font-note);font-size:1rem;line-height:1.7;
  min-height:2.5rem;padding:.25rem .55rem;border:1px solid var(--border);border-radius:6px;unicode-bidi:plaintext}
.field input:disabled,.field textarea:disabled{background:#f1f3f7;color:var(--muted)}
.hint{font-size:.8rem;color:var(--muted);font-family:var(--font-note);line-height:1.6;unicode-bidi:plaintext}
.note-label{display:block;margin:.8rem 0 .25rem;font-size:.82rem;font-weight:600;color:var(--muted)}

/* ---------- lined notebook notes (mixed Amharic / English) ----------
   Rules: line-height (unitless, x font-size) and background-size (length) are derived from the
   same two variables, so each ruled line is exactly one text line. Vertical padding is 0 so the
   first rule starts at the first line box; the rule sits at the bottom of each line box, i.e. in
   the descender gap, never through the glyphs. */
.lined{
  font-family:var(--font-note);font-size:var(--note-fs);line-height:var(--note-lh);
  unicode-bidi:plaintext;text-align:start;
  display:block;width:100%;margin:0;padding:0 .75rem;
  border:1px solid var(--border);border-radius:6px;color:var(--ink);
  background-color:var(--paper);
  background-image:linear-gradient(to bottom,transparent calc(var(--lh) - 1px),var(--rule) calc(var(--lh) - 1px));
  background-size:100% var(--lh);
  background-attachment:local;           /* rules scroll with the text */
  white-space:pre-wrap;overflow-wrap:anywhere;
  font-kerning:normal;
}
textarea.lined{resize:vertical;overflow:auto}
div.lined{min-height:calc(var(--lh) * 2 + 2px);max-height:calc(var(--lh) * 8 + 2px);overflow:auto}
.lined:focus{outline:2px solid var(--accent);outline-offset:1px}
.lined.empty{color:var(--muted)}

/* ---------- actions ---------- */
.actions{display:flex;flex-wrap:wrap;gap:.5rem;margin-top:1rem}
.actions button{font:inherit;padding:.45rem 1.1rem;border-radius:6px;border:1px solid var(--border);background:#fff;cursor:pointer}
.actions button:disabled{opacity:.5;cursor:not-allowed}
.btn-approve{order:1;background:var(--ok)!important;border-color:var(--ok)!important;color:#fff}
.btn-reject{order:2;color:var(--danger);border-color:var(--danger)!important}
.btn-save{order:3}   /* first in DOM so Enter in a text field Saves (never approves/rejects) */
.check{display:flex;gap:.4rem;align-items:center;margin-top:.6rem}
"""

# Zoom buttons + remember the reviewer name between cards (localStorage, best effort).
JS = """
document.addEventListener('click',function(ev){
  var b=ev.target.closest('[data-zoom]'); if(!b) return;
  var v=b.closest('.viewer'); if(!v) return;
  var z=parseFloat(v.style.getPropertyValue('--z'))||1, d=b.getAttribute('data-zoom');
  z=(d==='reset')?1:Math.min(4,Math.max(1,z+parseFloat(d)));
  v.style.setProperty('--z',z);
});
document.addEventListener('DOMContentLoaded',function(){
  var k='bf_reviewer',saved='';
  try{saved=localStorage.getItem(k)||''}catch(_){}
  document.querySelectorAll('input[name=reviewer]').forEach(function(i){
    if(!i.value) i.value=saved;
    i.addEventListener('change',function(){try{localStorage.setItem(k,i.value)}catch(_){}});
  });
});
"""


def page(title: str, body: str, msg: str = "", kind: str = "ok") -> str:
    banner = f'<div class="{"err" if kind == "err" else "ok"}" role="status">{e(msg)}</div>' if msg else ""
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{e(title)}</title><style>{CSS}</style></head><body>"
        "<nav><a href='/'>Review queue</a> | <a href='/balances'>Balances &amp; exports</a></nav>"
        f"<h1>{e(title)}</h1>{banner}{body}<script>{JS}</script></body></html>"
    )


def fmt_amount(v) -> str:
    """REAL -> editable text: 1000.0 -> '1000', 1250.5 -> '1250.50', None -> ''."""
    if v is None or v == "":
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else f"{f:.2f}"


def lined_view(text: str | None, empty: str = "—") -> str:
    """Read-only lined note (captions, linked Telegram text)."""
    t = (text or "").strip()
    if not t:
        return f'<div class="lined empty" dir="auto">{e(empty)}</div>'
    return f'<div class="lined" dir="auto">{e(t)}</div>'


def lined_textarea(name: str, ident: str, value: str | None, *, rows: int = 4,
                   placeholder: str = "", disabled: bool = False) -> str:
    # Leading newline: the HTML parser drops the first newline after <textarea>, so a stored
    # value that starts with one would otherwise silently lose it on every save.
    return (f'<textarea class="lined" dir="auto" id="{e(ident)}" name="{e(name)}" rows="{rows}" '
            f'placeholder="{e(placeholder)}" spellcheck="false"{" disabled" if disabled else ""}>'
            f'\n{e(value or "")}</textarea>')


def _field(label: str, ident: str, name: str, value: str, *, hint: str = "", disabled: bool = False,
           placeholder: str = "", inputmode: str = "") -> str:
    im = f' inputmode="{inputmode}"' if inputmode else ""
    hint_html = f'<small class="hint" dir="auto">{e(hint)}</small>' if hint else ""
    return (f'<div class="field"><label for="{e(ident)}" style="margin:0"><span>{e(label)}</span></label>'
            f'<input type="text" id="{e(ident)}" name="{e(name)}" value="{e(value)}" dir="auto" '
            f'placeholder="{e(placeholder)}" autocomplete="off"{im}{" disabled" if disabled else ""}>'
            f"{hint_html}</div>")


def preview_pane(rid: int, kind: str, file_name: str, ocr_text: str | None) -> str:
    """kind: image | pdf | other | missing  (decided server-side, after the path-safety check)."""
    link = f"/receipts/{rid}/file"
    if kind == "image":
        viewer = (
            '<div class="viewer" style="--z:1"><div class="viewer-bar">'
            '<button type="button" data-zoom="-0.5" aria-label="Zoom out">&minus;</button>'
            '<button type="button" data-zoom="reset">Fit</button>'
            '<button type="button" data-zoom="0.5" aria-label="Zoom in">+</button>'
            f'<a href="{link}" target="_blank" rel="noopener">Open full size &#8599;</a></div>'
            f'<div class="viewer-scroll"><img src="{link}" alt="Receipt {rid}" loading="lazy"></div></div>'
        )
    elif kind == "pdf":
        viewer = (f'<div class="fallback"><strong>PDF receipt.</strong> Inline preview is disabled '
                  f'(pages are not framed). <a href="{link}" target="_blank" rel="noopener">Open PDF &#8599;</a>'
                  f'<br><small dir="auto">{e(file_name)}</small></div>')
    elif kind == "other":
        viewer = (f'<div class="fallback"><strong>No inline preview for this file type.</strong> '
                  f'<a href="{link}" download>Download file</a><br><small dir="auto">{e(file_name)}</small></div>')
    else:
        viewer = (f'<div class="fallback"><strong>Receipt file not found.</strong> '
                  f'It is missing from the receipts folder or outside it.'
                  f'<br><small dir="auto">{e(file_name or "(no file recorded)")}</small></div>')
    text = (ocr_text or "").strip()
    ocr = (f'<details class="ocr"><summary>Raw OCR text ({len(text)} chars)</summary>'
           f'<pre class="ocr" dir="auto">{e(text)}</pre></details>'
           if text else '<details class="ocr"><summary>Raw OCR text</summary>'
                        '<p class="hint">No OCR text yet (run the extractor).</p></details>')
    return f'<aside class="pane preview" aria-label="Receipt preview">{viewer}{ocr}</aside>'


def receipt_card(r: Mapping, *, preview_kind: str, tenant: str, default_year: str,
                 default_month: str) -> str:
    rid = r["id"]
    status = str(r.get("status") or "")
    editable = status in EDITABLE_STATUSES
    lock = not editable  # PENDING: extractor has not run; fields/Save/Approve disabled
    val = lambda k: str(r.get(k) if r.get(k) is not None else "")  # noqa: E731
    p = f"r{rid}-"

    sender = val("sender_name")
    head = (f'<header class="card-head"><h3>Receipt #{rid}</h3>'
            f'<span class="badge st-{e(status)}">{e(status)}</span>'
            f'<span class="meta" dir="auto">{("from " + e(sender) + " · ") if sender else ""}'
            f'sent ET {e(val("telegram_sent_et_date") or "?")}</span></header>')

    fields = "".join((
        _field("Unit", p + "unit", "unit_no", val("unit_no"), disabled=lock,
               hint=f"Resident: {tenant}" if tenant else ""),
        _field("Amount (ETB)", p + "amount", "amount", fmt_amount(r.get("amount")), disabled=lock,
               inputmode="decimal"),
        _field("Transaction reference", p + "txn", "transaction_id", val("transaction_id"), disabled=lock),
        _field("Payment date (ET)", p + "paid", "paid_et_date", val("paid_et_date"), disabled=lock,
               placeholder="YYYY-MM-DD"),
        _field("Receiving account", p + "acct", "receiver_account", val("receiver_account"), disabled=lock),
        _field("Receiver / bank name", p + "rname", "receiver_name", val("receiver_name"), disabled=lock),
        _field("Billing ET year", p + "year", "et_year", default_year, disabled=lock, inputmode="numeric"),
        _field("Billing ET month", p + "month", "et_month", default_month, disabled=lock, inputmode="numeric"),
        _field("Reviewer", p + "rev", "reviewer", ""),
    ))

    caption = (r.get("caption") or "").strip()
    linked = (r.get("linked_text") or "").strip()
    context = ""
    if caption:
        context += f'<span class="note-label">Telegram caption</span>{lined_view(caption)}'
    if linked:
        context += f'<span class="note-label">Linked messages (same sender, ±5 min)</span>{lined_view(linked)}'

    override = (f'<label class="check"><input type="checkbox" name="override_duplicate" value="1"> '
                f'Override duplicate warning</label>' if status == "DUPLICATE_WARNING" else "")

    form = (
        f'<form class="pane verify" method="post" action="/receipts/{rid}/save" aria-label="Verification form">'
        f'<div class="fields">{fields}</div>'
        f'{context}'
        f'<label class="note-label" for="{p}notes">Flag reasons &amp; reviewer notes</label>'
        f'{lined_textarea("review_notes", p + "notes", r.get("review_notes"), rows=5, disabled=lock)}'
        f'<label class="note-label" for="{p}note">Approval note (optional)</label>'
        f'{lined_textarea("note", p + "note", "", rows=2, disabled=lock)}'
        f'<label class="note-label" for="{p}reason">Rejection reason (required to reject)</label>'
        f'{lined_textarea("reason", p + "reason", "", rows=2)}'
        f'{override}'
        '<div class="actions">'
        f'<button type="submit" class="btn-save"{" disabled" if lock else ""}>Save changes</button>'
        f'<button type="submit" class="btn-approve" formaction="/receipts/{rid}/confirm"'
        f'{" disabled" if lock else ""}>Approve</button>'
        f'<button type="submit" class="btn-reject" formaction="/receipts/{rid}/reject">Reject</button>'
        "</div>"
        + ('<p class="hint">Not extracted yet: run the extractor, or reject as spam.</p>' if lock else "")
        + "</form>"
    )

    preview = preview_pane(rid, preview_kind, str(r.get("file_path") or ""), r.get("extracted_text"))
    return (f'<section class="card review" id="receipt-{rid}" data-status="{e(status)}">{head}'
            f'<div class="review-grid">{preview}{form}</div></section>')
