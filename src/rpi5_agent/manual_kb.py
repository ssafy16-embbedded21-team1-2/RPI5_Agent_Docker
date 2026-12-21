"""Deterministic structured board-manual lookup for finding-grounded guidance."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from rpi5_agent.models import Finding, ManualReference

_DEFAULT_KB_PATH = Path(__file__).resolve().parent / "board_manuals" / "aide_ecu_v1.json"


@lru_cache(maxsize=1)
def load_manual_cards() -> tuple[dict[str, Any], ...]:
    """Load and cache structured board-manual cards shipped with the package."""
    raw = json.loads(_DEFAULT_KB_PATH.read_text(encoding="utf-8"))
    cards = raw.get("cards", [])
    if not isinstance(cards, list):
        return ()
    return tuple(card for card in cards if isinstance(card, dict))


@lru_cache(maxsize=1)
def _code_index() -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for card in load_manual_cards():
        for code in card.get("codes", ()):
            if isinstance(code, str) and code not in index:
                index[code] = card
    return index


def lookup_manual_references(
    findings: list[Finding], *, max_items: int = 3
) -> list[ManualReference]:
    """Return deduplicated manual reference cards matching warning/error findings."""
    if max_items <= 0:
        return []
    index = _code_index()
    selected: dict[str, dict[str, Any]] = {}
    matched_by_card: dict[str, list[str]] = {}

    for item in findings:
        if item.severity not in {"warning", "error"}:
            continue
        card = index.get(item.code)
        if card is None:
            continue
        card_id = str(card["card_id"])
        if card_id not in selected:
            if len(selected) >= max_items:
                continue
            selected[card_id] = card
            matched_by_card[card_id] = []
        if item.code not in matched_by_card[card_id]:
            matched_by_card[card_id].append(item.code)

    return [
        ManualReference(
            card_id=card_id,
            board=str(card["board"]),
            pins=[str(pin) for pin in card.get("pins", ())],
            expected=str(card["expected"]),
            check_steps=[str(step) for step in card.get("check_steps", ())],
            source=str(card["source"]),
            matched_codes=matched_by_card[card_id],
        )
        for card_id, card in selected.items()
    ]


def build_manual_hints(
    findings: list[Finding], *, max_items: int = 3, max_bytes: int = 1400
) -> list[dict[str, Any]]:
    """Build compact manual hint dicts for LLM grounding within a UTF-8 byte budget."""
    refs = lookup_manual_references(findings, max_items=max_items)
    hints: list[dict[str, Any]] = []
    for ref in refs:
        entry = ref.model_dump(
            include={"board", "pins", "expected", "check_steps", "source", "matched_codes"}
        )
        candidate = [*hints, entry]
        if (
            len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode())
            > max_bytes
        ):
            break
        hints.append(entry)
    return hints
