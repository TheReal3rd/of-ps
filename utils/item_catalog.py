"""Item ID ↔ display-name catalog.

Primary names come from official ``String_English`` (extracted from the client
YooAsset bundle). Falls back to ``String_Simplified`` when EN is empty.
``/find``, ``/search`` and ``/give`` accept English or Chinese names (and numeric IDs).
"""
from __future__ import annotations

import difflib
from functools import lru_cache
from typing import Iterable, List, Optional, Sequence, Tuple

from utils.res_loader import res

# Mirror EBagItemTag names for readable output (tag int → short label).
TAG_LABELS = {
    0: "None",
    1: "Gift",
    2: "Weapon",
    3: "Armor",
    4: "Fragment",
    5: "Poster",
    6: "Collection",
    7: "Card",
    8: "Material",
    9: "Currency",
    10: "Food",
    11: "SpellCard",
    12: "Item",
    13: "Fish",
    14: "Recipe",
    15: "Baitbox",
    16: "Quest",
    17: "Inscription",
    18: "StrengthStone",
    19: "ExpBook",
    20: "Head",
    21: "Fashion",
    22: "UnlockItem",
    23: "AbilityItem",
    24: "UnlockAbilityItem",
    25: "CharacterBadge",
    26: "DyeStuff",
    27: "PlayerExp",
    28: "WorldLevel",
    29: "Agentia",
    30: "MoonStone",
    31: "Umbrella",
    32: "Vitality",
    33: "Badge",
    34: "Furniture",
    35: "Energy",
    36: "ShowWeapon",
    37: "ShowArmor",
    38: "TeleportKey",
    39: "WallPaper",
}


def tag_label(tag: int) -> str:
    return TAG_LABELS.get(int(tag or 0), f"Tag{tag}")


def _text_map(table_key: str) -> dict:
    block = res.get(table_key) or {}
    section = block.get("string_item_text") or {}
    datas = section.get("datas") or ()
    return {row["i_d"]: row for row in datas}


def _row_name_desc(row) -> Tuple[str, str]:
    labels = row.get("text") if row else None
    name = ""
    desc = ""
    if isinstance(labels, (list, tuple)) and labels:
        if isinstance(labels[0], str):
            name = labels[0].strip()
        if len(labels) > 1 and isinstance(labels[1], str):
            desc = labels[1].strip()
    return name, desc


@lru_cache(maxsize=1)
def _catalog() -> Tuple[Tuple[int, str, str, int, str], ...]:
    """Frozen list of (item_id, name_en, name_cn, tag, desc_en)."""
    en_texts = _text_map("String_English")
    cn_texts = _text_map("String_Simplified")
    # If English dump missing, still allow CN-only operation.
    out: List[Tuple[int, str, str, int, str]] = []
    for row in res["Item"]["item"]["datas"]:
        item_id = int(row["i_d"])
        tid = row.get("text_i_d")
        name_en, desc_en = _row_name_desc(en_texts.get(tid))
        name_cn, _desc_cn = _row_name_desc(cn_texts.get(tid))
        tag = int(row.get("new_bag_item_tag") or 0)
        out.append((item_id, name_en, name_cn, tag, desc_en))
    return tuple(out)


@lru_cache(maxsize=1)
def by_id() -> dict:
    """item_id → (display_name, tag, desc, name_en, name_cn)."""
    mapping = {}
    for item_id, name_en, name_cn, tag, desc in _catalog():
        display = name_en or name_cn or ""
        mapping[item_id] = (display, tag, desc, name_en, name_cn)
    return mapping


@lru_cache(maxsize=1)
def by_name_exact() -> dict:
    """casefold(name) → list of item_ids (EN + CN keys)."""
    mapping: dict = {}
    for item_id, name_en, name_cn, _tag, _desc in _catalog():
        for name in (name_en, name_cn):
            if not name:
                continue
            key = name.casefold()
            ids = mapping.setdefault(key, [])
            if item_id not in ids:
                ids.append(item_id)
    return mapping


def name_of(item_id: int) -> str:
    row = by_id().get(int(item_id))
    return row[0] if row else ""


def format_entry(item_id: int, name: str = "", tag: int = 0) -> str:
    info = by_id().get(int(item_id))
    if info:
        display, tag_i, _desc, name_en, name_cn = info
        tag = tag_i
        if name_en and name_cn and name_en.casefold() != name_cn.casefold():
            label = f"{name_en} / {name_cn}"
        else:
            label = name_en or name_cn or name or "?"
    else:
        label = name or "?"
    return f"{item_id}={label}[{tag_label(tag)}]"


def search(query: str, limit: int = 25) -> List[Tuple[int, str, int, str]]:
    """Substring search on EN/CN display names (and id if query is digits).

    Returns tuples compatible with callers: (item_id, display_name, tag, desc).
    Falls back to closest-spelling matches when nothing substring-matches.
    """
    q = (query or "").strip()
    if not q:
        return []
    results: List[Tuple[int, str, int, str]] = []
    if q.lstrip("+-").isdigit():
        iid = int(q)
        info = by_id().get(iid)
        if info:
            display, tag, desc, _en, _cn = info
            return [(iid, display, tag, desc)]
        # Unknown id → still try fuzzy on the digit string as a name.
    qf = q.casefold()
    exact: List[Tuple[int, str, int, str]] = []
    prefix: List[Tuple[int, str, int, str]] = []
    substr: List[Tuple[int, str, int, str]] = []
    seen = set()
    for item_id, name_en, name_cn, tag, desc in _catalog():
        display = name_en or name_cn or ""
        names = [n for n in (name_en, name_cn) if n]
        if not names:
            continue
        matched = None
        for n in names:
            nf = n.casefold()
            if nf == qf:
                matched = "exact"
                break
            if nf.startswith(qf):
                matched = matched or "prefix"
            elif qf in nf:
                matched = matched or "substr"
        if not matched or item_id in seen:
            continue
        seen.add(item_id)
        row = (item_id, display, tag, desc)
        if matched == "exact":
            exact.append(row)
        elif matched == "prefix":
            prefix.append(row)
        else:
            substr.append(row)
    for bucket in (exact, prefix, substr):
        for row in bucket:
            results.append(row)
            if len(results) >= limit:
                return results
    if results:
        return results
    return search_closest(q, limit=limit)


def search_closest(
    query: str, limit: int = 5
) -> List[Tuple[int, str, int, str]]:
    """Rank items by closest spelling (EN/CN) and return the top matches.

    Uses ``difflib.SequenceMatcher`` ratio against each display name; also
    compares individual words so short typos still score well.
    """
    q = (query or "").strip()
    if not q:
        return []
    if q.lstrip("+-").isdigit():
        iid = int(q)
        info = by_id().get(iid)
        if info:
            display, tag, desc, _en, _cn = info
            return [(iid, display, tag, desc)]

    qf = q.casefold()
    q_tokens = [t for t in qf.replace("-", " ").replace("_", " ").split() if t]
    scored: List[Tuple[float, int, str, int, str]] = []
    for item_id, name_en, name_cn, tag, desc in _catalog():
        display = name_en or name_cn or ""
        names = [n for n in (name_en, name_cn) if n]
        if not names:
            continue
        best = 0.0
        for n in names:
            nf = n.casefold()
            # Full-string similarity (typos like "starston" → "starstones").
            best = max(best, difflib.SequenceMatcher(None, qf, nf).ratio())
            n_tokens = [
                t for t in nf.replace("-", " ").replace("_", " ").split() if t
            ]
            if q_tokens and n_tokens:
                # Average best per-query-token match against name tokens.
                per = []
                for qt in q_tokens:
                    per.append(
                        max(
                            difflib.SequenceMatcher(None, qt, nt).ratio()
                            for nt in n_tokens
                        )
                    )
                token_score = sum(per) / len(per)
                # Bonus when every query word is represented in the name.
                if all(p >= 0.7 for p in per):
                    token_score = min(1.0, token_score + 0.15)
                best = max(best, token_score)
            for tok in n_tokens:
                best = max(best, difflib.SequenceMatcher(None, qf, tok).ratio() * 0.85)
        if best <= 0:
            continue
        scored.append((best, item_id, display, tag, desc))
    scored.sort(key=lambda r: (-r[0], r[1]))
    out: List[Tuple[int, str, int, str]] = []
    seen = set()
    for ratio, item_id, display, tag, desc in scored:
        if item_id in seen:
            continue
        # Drop completely unrelated noise (ratio floor).
        if ratio < 0.35 and len(out) >= 1:
            break
        seen.add(item_id)
        out.append((item_id, display, tag, desc))
        if len(out) >= limit:
            break
    return out


def resolve(token: str) -> Tuple[Optional[int], str]:
    """
    Resolve an item token to a single item_id.

    Returns (item_id, message). On failure item_id is None and message explains why.
    Accepts numeric IDs or EN/CN display names.
    """
    raw = (token or "").strip()
    if not raw:
        return None, "Empty item token."
    if raw.lower() == "all":
        return None, "all"

    if raw.lstrip("+-").isdigit():
        iid = int(raw)
        if iid in by_id():
            return iid, format_entry(iid)
        return None, f"Unknown item id: {iid}"

    name = raw.replace("_", " ").strip()
    ids = by_name_exact().get(name.casefold(), [])
    if len(ids) == 1:
        return ids[0], format_entry(ids[0])
    if len(ids) > 1:
        shown = ", ".join(format_entry(i) for i in ids[:12])
        more = f" (+{len(ids) - 12} more)" if len(ids) > 12 else ""
        return None, f"Ambiguous name {name!r}: {shown}{more}. Use an id."

    hits = search(name, limit=8)
    if len(hits) == 1:
        iid, n, tag, _ = hits[0]
        return iid, format_entry(iid, n, tag)
    if hits:
        shown = ", ".join(format_entry(i, n, t) for i, n, t, _ in hits)
        return None, f"No exact match for {name!r}. Candidates: {shown}"
    return None, f"No item named {name!r}. Try /find {name}"


def parse_item_and_qty(tokens: Sequence[str]) -> Tuple[Optional[str], Optional[int], str]:
    """
    From give args after the player selector, parse item token(s) and optional qty.

    Examples:
      ["101"] -> ("101", 1, "")
      ["101", "50"] -> ("101", 50, "")
      ["gold", "100"] -> ("gold", 100, "")
      ["Harvest", "Gloves", "5"] -> ("Harvest Gloves", 5, "")
    """
    if not tokens:
        return None, None, "Missing item id/name."
    if len(tokens) == 1:
        return tokens[0], 1, ""
    last = tokens[-1]
    if last.lstrip("+-").isdigit():
        qty = int(last)
        if qty < 0:
            return None, None, "Quantity must be >= 0."
        item_tok = " ".join(tokens[:-1])
        return item_tok, qty, ""
    return " ".join(tokens), 1, ""


def export_tsv_lines() -> Iterable[str]:
    yield "item_id\tname_en\tname_cn\ttag\ttag_label\tdesc_en"
    for item_id, name_en, name_cn, tag, desc in _catalog():
        safe_en = name_en.replace("\t", " ").replace("\n", " ")
        safe_cn = name_cn.replace("\t", " ").replace("\n", " ")
        safe_desc = desc.replace("\t", " ").replace("\n", " ")
        yield f"{item_id}\t{safe_en}\t{safe_cn}\t{tag}\t{tag_label(tag)}\t{safe_desc}"
