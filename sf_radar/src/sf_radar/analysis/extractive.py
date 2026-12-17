"""No-LLM fallback: deterministic classification and an extractive summary.

Used when no API key is configured or the free quota runs out, so the digest
always goes out. Quality is lower, and the email says which items got it.
"""

from __future__ import annotations

import re
from datetime import date

from sf_radar.analysis.schemas import ItemAnalysis

MODEL_NAME = "extractive"

_RETIRE = re.compile(r"\b(retir\w*|deprecat\w*|end[- ]of[- ](life|support|sale)|eol|enforc\w*|sunset\w*)\b", re.I)
_LICENSING = re.compile(r"\b(pric(e|es|ing)|licens\w*|edition\w*|sku|packag\w*|credits?|agentforce|data cloud|einstein|mcp)\b", re.I)
_SECURITY = re.compile(r"\b(security|vulnerab\w*|cve-\d{4}|mfa|suspend\w*|suspicious|breach|phishing)\b", re.I)
_SECURITY_URGENT = re.compile(r"\b(security advisory|vulnerab\w*|cve-\d{4}|suspend\w*|disabl\w*|suspicious|breach)\b", re.I)
_MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december"
_DATE_IN_TEXT = re.compile(rf"\b({_MONTHS})\s+(?:(\d{{1,2}}),?\s+)?(20\d{{2}})\b", re.I)
_MONTH_NUM = {m: i for i, m in enumerate(_MONTHS.split("|"), start=1)}
URGENT_WITHIN_DAYS = 183
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
# Press-release dateline: "SAN FRANCISCO, Dec. 9, 2026 — Today, ..." -> "Today, ..."
_DATELINE = re.compile(r"^[^\n]{0,60}?\b20\d{2}\s*[—–-]{1,2}\s*")

_ACTIONS = {
    "DISMISSIONE_EOL": "Verificare quali clienti usano la funzionalità e pianificare la migrazione prima della scadenza.",
    "LICENSING_AI": "Valutare l'impatto su offerte e rinnovi dei clienti e allineare il team commerciale.",
    "SECURITY": "Verificare con i clienti se usano le app o le funzionalità coinvolte e applicare le azioni indicate.",
    "NOVITA": "Valutare l'utilità per i progetti in corso e condividere con il team se pertinente.",
}


def _summary(title: str, body: str | None) -> tuple[str, bool]:
    if body:
        if body.startswith("Status: "):
            body = body.split("\n", 1)[1] if "\n" in body else ""
        body = _DATELINE.sub("", body.replace("\n", " ").strip())
        sentences = [s.strip() for s in _SENTENCE.split(body) if len(s.strip()) > 30]
        if sentences:
            text = " ".join(sentences[:2])
            return (text[:600].rsplit(" ", 1)[0] + "…") if len(text) > 600 else text, False
    return f"Disponibile solo il titolo: «{title}». Da approfondire alla fonte.", True


def first_date(text: str) -> date | None:
    """'by February 20, 2027' -> 2027-02-20; 'in March 2027' -> 2027-03-01."""
    m = _DATE_IN_TEXT.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(3)), _MONTH_NUM[m.group(1).lower()], int(m.group(2) or 1))
    except ValueError:
        return None


def analyse(item_id: int, title: str, body: str | None, prefilter_score: int, today: date | None = None) -> ItemAnalysis:
    today = today or date.today()
    text = f"{title}\n{body or ''}"
    if _RETIRE.search(title) or _RETIRE.search((body or "")[:1500]):
        due = first_date(title) or first_date((body or "")[:1500])
        soon = due is not None and 0 <= (due - today).days <= URGENT_WITHIN_DAYS
        category, urgency, action = "DISMISSIONE_EOL", "ALTO" if soon else "MEDIO", _ACTIONS["DISMISSIONE_EOL"]
    elif _SECURITY.search(title):
        resolved = (body or "").startswith("Status: Resolved")
        urgency = "ALTO" if _SECURITY_URGENT.search(title) and not resolved else "MEDIO"
        category, action = "NOVITA", _ACTIONS["SECURITY"]
    elif _LICENSING.search(text):
        category, urgency, action = "LICENSING_AI", "MEDIO", _ACTIONS["LICENSING_AI"]
    else:
        category, urgency, action = "NOVITA", "BASSO", _ACTIONS["NOVITA"]
    summary, title_only = _summary(title, body)
    return ItemAnalysis(
        id=item_id,
        relevant=True,
        category=category,
        urgency=urgency,
        relevance_score=max(0, min(100, 30 + prefilter_score * 5)),
        title_it=title[:200],
        executive_summary=summary,
        action_item=action,
        needs_verification=title_only,
    )
