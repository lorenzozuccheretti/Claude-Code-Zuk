"""Digest -> Markdown (archive, chat webhooks) and HTML (email, inline styles for Gmail)."""

from __future__ import annotations

from html import escape

from sf_radar.delivery.digest import Deadline, Digest, DigestItem

URGENCY_ICON = {"ALTO": "🔴", "MEDIO": "🟠", "BASSO": "🟢"}
URGENCY_COLOR = {"ALTO": "#b42318", "MEDIO": "#b54708", "BASSO": "#067647"}
CONFIDENCE_LABEL = {"confirmed": "confermata", "estimated": "stimata", "tbd": "da definire"}


def _flags(item: DigestItem) -> list[str]:
    flags = []
    if item.needs_verification:
        flags.append("basato sul solo titolo: da verificare alla fonte")
    if not item.ai_summary:
        flags.append("sintesi automatica senza AI")
    return flags


def _deadline_when(d: Deadline) -> str:
    if not d.date:
        return "data da definire"
    left = "" if d.days_left is None else (f" (tra {d.days_left} gg)" if d.days_left >= 0 else " (scaduta)")
    return f"{d.date}{left}, {CONFIDENCE_LABEL[d.confidence]}"


def _headline(digest: Digest) -> str:
    parts = [f"{len(digest.items)} novità"]
    for u in ("ALTO", "MEDIO", "BASSO"):
        if digest.count(u):
            parts.append(f"{digest.count(u)} {u.lower()}")
    return " · ".join(parts)


# --- Markdown ---------------------------------------------------------------------
def to_markdown(digest: Digest) -> str:
    title = "Riepilogo settimanale" if digest.mode == "weekly" else "Digest"
    out = [f"# SF Radar: {title} del {digest.day.strftime('%d/%m/%Y')}", "", f"**{_headline(digest)}**", ""]
    if digest.postponements:
        out += ["## ⚠️ Date di dismissione cambiate", *[f"- {p}" for p in digest.postponements], ""]
    for category, items in digest.by_category():
        out += [f"## {items[0].category_label}", ""]
        for it in items:
            out += [
                f"### {URGENCY_ICON[it.urgency]} [{it.category_label}] {it.title}",
                f"**Urgenza/Impatto:** {it.urgency.capitalize()}"
                + (f" · **Prodotti:** {', '.join(it.products)}" if it.products else ""),
                "",
                f"**Executive Summary:** {it.summary}",
                "",
                f"**Action Item:** {it.action}",
                "",
                f"**Fonte & Data:** [{it.source}]({it.url}) · {it.published or 'n.d.'}"
                + "".join(f" · _{f}_" for f in _flags(it)),
                "",
            ]
    if not digest.items:
        out += ["Nessuna nuova notizia rilevante.", ""]
    if digest.mode == "weekly":
        out += ["## 📅 Registro dismissioni", ""]
        if digest.deadlines:
            out += ["| Funzionalità | Area | Data | Stato | Migrazione |", "|---|---|---|---|---|"]
            for d in digest.deadlines:
                name = f"[{d.feature}]({d.url})" if d.url else d.feature
                out.append(f"| {name} | {d.product_area or ''} | {_deadline_when(d)} | {d.status} | {d.migration_path or ''} |")
        else:
            out.append("Nessuna dismissione registrata finora.")
        out += ["", "## 🚀 Calendario release", ""]
        for r in digest.releases:
            out.append(f"- **{r['release_name']}**, {r['scope']}: {r['first_start'][:10]} → {r['last_end'][:10]}")
        if digest.week_highlights:
            out += ["", "## 🗂️ Già inviati questa settimana (i più rilevanti)", ""]
            out += [f"- {URGENCY_ICON[i.urgency]} [{i.title}]({i.url}) ({i.source})" for i in digest.week_highlights]
        out.append("")
    if digest.degraded_sources:
        out += ["---", "**Fonti non raggiungibili da 3+ esecuzioni:** " + "; ".join(digest.degraded_sources), ""]
    return "\n".join(out)


# --- HTML ---------------------------------------------------------------------------
_FONT = "font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif"


def _html_item(it: DigestItem) -> str:
    color = URGENCY_COLOR[it.urgency]
    products = f" · {escape(', '.join(it.products))}" if it.products else ""
    original = f"· <i>{escape(it.original_title)}</i>" if it.original_title.strip() != it.title.strip() else ""
    flags = "".join(
        f'<span style="display:inline-block;margin:6px 6px 0 0;padding:1px 8px;border-radius:10px;'
        f'background:#f2f4f7;color:#475467;font-size:12px">{escape(f)}</span>'
        for f in _flags(it)
    )
    return f"""
<tr><td style="padding:14px 16px;border-left:4px solid {color};background:#ffffff">
  <div style="font-size:12px;color:{color};font-weight:600;letter-spacing:.3px">
    {URGENCY_ICON[it.urgency]} URGENZA {it.urgency} · {escape(it.category_label)}{products}</div>
  <div style="font-size:16px;font-weight:600;color:#101828;margin:4px 0 8px">{escape(it.title)}</div>
  <div style="font-size:14px;color:#344054;line-height:1.5"><b>Executive Summary:</b> {escape(it.summary)}</div>
  <div style="font-size:14px;color:#344054;line-height:1.5;margin-top:6px"><b>Action Item:</b> {escape(it.action)}</div>
  <div style="font-size:12px;color:#667085;margin-top:8px">
    <a href="{escape(it.url, quote=True)}" style="color:#175cd3">{escape(it.source)}</a> · {escape(it.published or 'n.d.')}
    {original}</div>
  {flags}
</td></tr><tr><td style="height:10px"></td></tr>"""


def _section(title: str) -> str:
    return (
        f'<tr><td style="padding:18px 0 8px;font-size:13px;font-weight:700;color:#475467;'
        f'text-transform:uppercase;letter-spacing:.6px">{escape(title)}</td></tr>'
    )


def to_html(digest: Digest) -> str:
    title = "Riepilogo settimanale" if digest.mode == "weekly" else "Digest"
    rows: list[str] = []
    if digest.postponements:
        rows.append(_section("⚠️ Date di dismissione cambiate"))
        rows += [f'<tr><td style="font-size:14px;color:#b42318;padding:2px 0">{escape(p)}</td></tr>' for p in digest.postponements]
    for _, items in digest.by_category():
        rows.append(_section(items[0].category_label))
        rows += [_html_item(it) for it in items]
    if not digest.items:
        rows.append('<tr><td style="font-size:14px;color:#475467;padding:8px 0">Nessuna nuova notizia rilevante.</td></tr>')

    if digest.mode == "weekly":
        rows.append(_section("📅 Registro dismissioni"))
        if digest.deadlines:
            cells = "".join(
                f'<tr><td style="padding:6px;border-bottom:1px solid #eaecf0">'
                + (f'<a href="{escape(d.url, quote=True)}" style="color:#175cd3">{escape(d.feature)}</a>' if d.url else escape(d.feature))
                + f'</td><td style="padding:6px;border-bottom:1px solid #eaecf0">{escape(_deadline_when(d))}</td>'
                f'<td style="padding:6px;border-bottom:1px solid #eaecf0">{escape(d.migration_path or "")}</td></tr>'
                for d in digest.deadlines
            )
            rows.append(
                '<tr><td><table width="100%" cellpadding="0" cellspacing="0" style="font-size:13px;color:#344054;background:#fff">'
                '<tr style="background:#f9fafb;font-weight:600"><td style="padding:6px">Funzionalità</td>'
                f'<td style="padding:6px">Data</td><td style="padding:6px">Migrazione</td></tr>{cells}</table></td></tr>'
            )
        else:
            rows.append('<tr><td style="font-size:14px;color:#475467">Nessuna dismissione registrata finora.</td></tr>')
        rows.append(_section("🚀 Calendario release"))
        rows += [
            f'<tr><td style="font-size:14px;color:#344054;padding:2px 0"><b>{escape(r["release_name"])}</b>, '
            f'{escape(r["scope"])}: {r["first_start"][:10]} → {r["last_end"][:10]}</td></tr>'
            for r in digest.releases
        ]
        if digest.week_highlights:
            rows.append(_section("🗂️ Già inviati questa settimana"))
            rows += [
                f'<tr><td style="font-size:14px;padding:2px 0">{URGENCY_ICON[i.urgency]} '
                f'<a href="{escape(i.url, quote=True)}" style="color:#175cd3">{escape(i.title)}</a> '
                f'<span style="color:#667085">({escape(i.source)})</span></td></tr>'
                for i in digest.week_highlights
            ]
    if digest.degraded_sources:
        rows.append(
            '<tr><td style="padding-top:18px;font-size:12px;color:#b54708">Fonti non raggiungibili da 3+ esecuzioni: '
            + escape("; ".join(digest.degraded_sources)) + "</td></tr>"
        )
    body = "\n".join(rows)
    return f"""<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{escape(digest.subject)}</title></head>
<body style="margin:0;padding:0;background:#f2f4f7;{_FONT}">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#f2f4f7"><tr><td align="center" style="padding:20px 10px">
<table width="100%" cellpadding="0" cellspacing="0" style="max-width:680px">
<tr><td style="padding:0 0 6px;font-size:22px;font-weight:700;color:#101828">SF Radar · {title}</td></tr>
<tr><td style="padding:0 0 4px;font-size:14px;color:#475467">{digest.day.strftime('%d/%m/%Y')} · {escape(_headline(digest))}</td></tr>
{body}
<tr><td style="padding:24px 0 0;font-size:11px;color:#98a2b3">Generato automaticamente da fonti pubbliche Salesforce e community.
Le sintesi possono contenere errori: verifica sempre alla fonte prima di comunicare ai clienti.</td></tr>
</table></td></tr></table></body></html>"""
