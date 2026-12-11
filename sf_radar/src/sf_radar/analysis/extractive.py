"""No-LLM fallback: deterministic classification and an extractive summary.

Used when no API key is configured or the free quota runs out, so the digest
always goes out. Quality is lower, and the email says which items got it.
"""

from __future__ import annotations

import re

from sf_radar.analysis.schemas import ItemAnalysis

MODEL_NAME = "extractive"

_RETIRE = re.compile(r"\b(retir\w*|deprecat\w*|end[- ]of[- ](life|support|sale)|eol|enforc\w*|sunset\w*)\b", re.I)
_LICENSING = re.compile(r"\b(pric(e|es|ing)|licens\w*|edition\w*|sku|packag\w*|credits?|agentforce|data cloud|einstein|mcp)\b", re.I)
_SECURITY = re.compile(r"\b(security|vulnerab\w*|cve-\d{4}|mfa|suspend\w*|suspicious|breach|phishing)\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")

_ACTIONS = {
    "DISMISSIONE_EOL": "Verificare quali clienti usano la funzionalità e pianificare la migrazione prima della scadenza.",
    "LICENSING_AI": "Valutare l'impatto su offerte e rinnovi dei clienti e allineare il team commerciale.",
    "SECURITY": "Verificare con i clienti se usano le app o le funzionalità coinvolte e applicare le azioni indicate.",
    "NOVITA": "Valutare l'utilità per i progetti in corso e condividere con il team se pertinente.",
}


def _summary(title: str, body: str | None) -> tuple[str, bool]:
    if body:
        sentences = [s.strip() for s in _SENTENCE.split(body.replace("\n", " ")) if len(s.strip()) > 30]
        if sentences:
            text = " ".join(sentences[:2])
            return (text[:600].rsplit(" ", 1)[0] + "…") if len(text) > 600 else text, False
    return f"Disponibile solo il titolo: «{title}». Da approfondire alla fonte.", True


def analyse(item_id: int, title: str, body: str | None, prefilter_score: int) -> ItemAnalysis:
    text = f"{title}\n{body or ''}"
    if _RETIRE.search(title) or _RETIRE.search((body or "")[:1500]):
        category, urgency, action = "DISMISSIONE_EOL", "ALTO", _ACTIONS["DISMISSIONE_EOL"]
    elif _SECURITY.search(title):
        category, urgency, action = "NOVITA", "ALTO", _ACTIONS["SECURITY"]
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
