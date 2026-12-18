from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable

from turbo_engine import REPEAT_SCROLL_PHRASES, strip_leading_spoken_filler

_CLAUSE_DELIM_RE = re.compile(r"[，,。！？!?;；]+")
_CONNECTOR_WITH_VERB_RE = re.compile(
    r"(?:然后|紧接着|接着|随后|并且|顺便|然后再|(?<!^)(?=[并再](?:打开|搜索|搜一下|搜|查找|查一下|查|点击|点一下|点开|点|播放|放一首|输入|写进|写入|写|发送|把|帮我|往|翻)))"
)
_CONNECTOR_SPLIT_RE = re.compile(
    r"(?:[，,。！？!?;；]+|\s*(?:然后再|紧接着|然后|接着|随后|并且|顺便)\s*|\s*并(?=(?:打开|搜索|搜一下|搜|查找|查一下|查|点击|点一下|点开|点|播放|放一首|输入|写进|写入|写|发送|把|帮我|往|翻))|\s*再(?=(?:打开|搜索|搜一下|搜|查找|查一下|查|点击|点一下|点开|点|播放|放一首|输入|写进|写入|写|发送|把|帮我|往|翻)))"
)

_TRAILING_DANGLING_CONNECTOR_RE = re.compile(
    r"(?:[，,。！？!?;；、\s]+|(?:然后再|紧接着|然后|接着|随后|并且|顺便|并|(?<![不一重])再))$"
)

_OPEN_PARAM_BOUNDED_EXACT = frozenset({
    "暂停播放", "继续播放", "恢复播放", "播放暂停",
    "页内查找", "页面查找", "网页查找",
    "再滑一点", "再滚一点", "再往下一点", "再往上一点", "继续滑", "继续滚", "再来一次",
})

_OPEN_PARAM_CLAUSE_RE = re.compile(
    r"^(?:请|帮我|给我|帮|麻烦你|麻烦|去|到|再|并)?\s*"
    r"(?:在.+?(?:里|上|中|\s+)\s*)?"
    r"(?:搜索|搜一下|搜一搜|搜个|搜|查找|查一下|查询|百度一下|输入|打字|写进|写入|写一下|写个|写一段|写到|帮我写|写|发送|发给|点播|播放|放一首|听)"
    r"(.*)$",
    re.IGNORECASE,
)

_LEADING_CONNECTOR_STRIP_RE = re.compile(
    r"^(?:[，,。！？!?;；、\s]+|(?:然后再|紧接着|然后|接着|随后|并且|顺便|并)\s*)+"
)
_LEADING_ZAI_VERB_RE = re.compile(
    r"^再(?=(?:打开|开启|启动|搜索|搜一下|搜|查找|查一下|查|点击|点一下|点开|点|播放|放一首|输入|打字|写|发送|把|帮我|给我|切到|切换))"
)

_INTERRUPT_PREFIX_RE = re.compile(
    r"(?:^|(?:^|[，,\s]))(?:停|别|不对|不是|错了|算了|取消|不要|不用|改成|改为|换成|等一下|等等|重来|重新|stop|cancel|never mind|scratch)",
    re.IGNORECASE,
)

_TERMINAL_END_CHARS = frozenset("。！？!?")


def _strip_leading_greeting_and_filler(text: str) -> str:
    cur = strip_leading_spoken_filler(text)
    cur = re.sub(r"^(?:哈喽|哈罗|hello|你好|嗨|喂)[，,\s]*", "", cur, flags=re.IGNORECASE).strip()
    return cur


def _split_clauses_internal(text: str) -> tuple[list[str], bool]:
    cleaned = _strip_leading_greeting_and_filler(text)
    if not cleaned:
        return [], False

    norm_exact = cleaned.rstrip("。！! ").strip().lower()
    if norm_exact in REPEAT_SCROLL_PHRASES or norm_exact in _OPEN_PARAM_BOUNDED_EXACT:
        return [cleaned.rstrip("。！! ").strip()], False

    has_trailing_delim = bool(_TRAILING_DANGLING_CONNECTOR_RE.search(cleaned))

    # Protect REPEAT_SCROLL_PHRASES from being split on leading "再..."
    parts = _CONNECTOR_SPLIT_RE.split(cleaned)
    clauses: list[str] = []
    for part in parts:
        p = part.strip(" ，,。！？!?;；、\t\n")
        if p:
            clauses.append(p)
    return clauses, has_trailing_delim


def split_spoken_clauses(text: str) -> list[str]:
    """Split a spoken instruction into sequential clauses while preserving bounded phrases."""
    clauses, has_trailing_delim = _split_clauses_internal(text)
    if has_trailing_delim and clauses:
        return clauses + [""]
    return clauses


def has_open_parameter_tail(text: str) -> bool:
    """Return True when the trailing clause has an open-ended query/text payload that may still grow."""
    raw = text.strip()
    if not raw or raw[-1] in _TERMINAL_END_CHARS:
        return False

    clauses, has_trailing_delim = _split_clauses_internal(raw)
    if has_trailing_delim or not clauses:
        return False

    last_clause = clauses[-1].strip()
    if not last_clause:
        return False
    if last_clause.lower() in _OPEN_PARAM_BOUNDED_EXACT:
        return False

    m = _OPEN_PARAM_CLAUSE_RE.match(last_clause)
    if not m:
        return False
    tail = m.group(1).strip()
    # Episode selection like "播放第205集" is bounded once the unit is spoken.
    if re.match(r"^第\s*\d+\s*[集话首部章期]$", tail):
        return False
    return True


def extract_closed_executable_prefix(
    text: str,
    installed_apps: list[str],
    *,
    in_speech: bool,
    is_final: bool,
    stable_ms: float,
    classify_regime_fn: Callable[[str, bool], str],
) -> tuple[str | None, bool]:
    """Extract an immediately executable prefix or full instruction from live ASR text."""
    _ = installed_apps
    if not in_speech and not is_final:
        return None, False
    if not in_speech and is_final:
        return None, False

    raw = text.strip()
    if not raw:
        return None, False

    clauses_raw = split_spoken_clauses(raw)
    if not clauses_raw:
        return None, False

    trailing_empty = clauses_raw[-1] == ""
    non_empty = [c for c in clauses_raw if c]
    if not non_empty:
        return None, False

    if len(non_empty) >= 2 or (len(non_empty) == 1 and trailing_empty):
        closed_clauses = non_empty if trailing_empty else non_empty[:-1]
        last_clause = "" if trailing_empty else non_empty[-1]
        if not trailing_empty and last_clause:
            last_regime = classify_regime_fn(last_clause, is_final)
            if last_regime != "incomplete":
                last_ready = (
                    is_final
                    or (last_regime == "complete" and not has_open_parameter_tail(last_clause))
                    or (has_open_parameter_tail(last_clause) and stable_ms >= 380.0)
                    or (last_regime == "neutral" and stable_ms >= 220.0)
                )
                if last_ready:
                    return raw.strip(), False
        prefix = "，".join(closed_clauses).strip()
        if prefix and classify_regime_fn(prefix, False) != "incomplete":
            return prefix, True
        return None, False

    # Single clause while in_speech=True
    single = non_empty[0]
    regime = classify_regime_fn(raw, is_final)
    if regime == "incomplete":
        return None, False

    core = re.sub(r"\s+", "", single).strip("，,。！？!?")
    if (
        not is_final
        and (
            len(core) < 4
            or bool(re.match(r"^(?:请|帮我)*(?:打开|启动|切到|切换到)(.{0,1})$", core))
        )
        and stable_ms < 600.0
    ):
        return None, False

    if has_open_parameter_tail(single) and not is_final:
        if stable_ms >= 380.0:
            return raw.strip(), False
        return None, False

    if is_final or (regime == "complete" and stable_ms >= 200.0) or stable_ms >= 350.0:
        return raw.strip(), False
    return None, False


def _strip_leading_fillers_and_connectors(text: str) -> str:
    cur = text.strip()
    while cur:
        prev = cur
        cur = _strip_leading_greeting_and_filler(cur)
        cur = _LEADING_CONNECTOR_STRIP_RE.sub("", cur).strip()
        if cur.lower() not in REPEAT_SCROLL_PHRASES:
            cur = _LEADING_ZAI_VERB_RE.sub("", cur).strip()
        if cur == prev:
            break
    return cur


def _is_ignored_norm_char(ch: str) -> bool:
    if ch.isspace():
        return True
    cat = unicodedata.category(ch)
    return cat.startswith("P") or cat.startswith("S")


def _strip_normalized_prefix_chars(prefix: str, target: str) -> str | None:
    norm_prefix = "".join(ch.lower() for ch in prefix if not _is_ignored_norm_char(ch))
    if not norm_prefix:
        return target.strip()

    matched = 0
    idx = 0
    n = len(target)
    while idx < n and matched < len(norm_prefix):
        ch = target[idx]
        if _is_ignored_norm_char(ch):
            idx += 1
            continue
        if ch.lower() == norm_prefix[matched]:
            matched += 1
            idx += 1
        else:
            return None

    if matched < len(norm_prefix):
        return None
    return target[idx:].strip()


def compute_unexecuted_delta(full_instruction: str, executed_prefix: str) -> str:
    """Compute the remaining unexecuted suffix after removing an already-executed prefix."""
    full_clean = full_instruction.strip()
    if not full_clean:
        return ""
    exec_clean = executed_prefix.strip()
    if not exec_clean:
        return full_clean

    full_candidates = [full_clean, _strip_leading_greeting_and_filler(full_clean)]
    exec_candidates = [exec_clean, _strip_leading_greeting_and_filler(exec_clean)]

    for fc in full_candidates:
        for ec in exec_candidates:
            if not fc or not ec:
                continue
            rem = _strip_normalized_prefix_chars(ec, fc)
            if rem is not None:
                return _strip_leading_fillers_and_connectors(rem)

    # Fallback: if earlier phrasing changed slightly, try matching the last closed clause of executed_prefix.
    exec_clauses = [c for c in split_spoken_clauses(exec_clean) if c]
    if exec_clauses:
        last_clause = exec_clauses[-1]
        norm_last = "".join(ch.lower() for ch in last_clause if not _is_ignored_norm_char(ch))
        if norm_last:
            indexed: list[tuple[int, str]] = []
            for i, ch in enumerate(full_clean):
                if not _is_ignored_norm_char(ch):
                    indexed.append((i, ch.lower()))
            norm_full = "".join(ch for _, ch in indexed)
            pos = norm_full.find(norm_last)
            if pos != -1:
                end_norm_idx = pos + len(norm_last)
                if end_norm_idx >= len(indexed):
                    return ""
                cut_raw_idx = indexed[end_norm_idx - 1][0] + 1
                return _strip_leading_fillers_and_connectors(full_clean[cut_raw_idx:])

    return full_clean


def classify_action_stream_safety(
    action_obj: dict[str, Any],
    ui_elements: list[dict[str, Any]],
    instruction: str,
    *,
    is_high_risk: bool = False,
    is_commit_action: bool = False,
) -> str:
    """Grade an action as 'immediate', 'stabilize', or 'commit_gate' during live speech."""
    _ = ui_elements
    if is_high_risk or is_commit_action:
        return "commit_gate"

    act = str(action_obj.get("action") or "")
    if act == "type_text":
        return "stabilize"

    if act == "open_url":
        low_url = str(action_obj.get("url") or "").lower()
        is_search_url = ("search" in low_url) or ("?q=" in low_url) or ("keyword=" in low_url)
        if is_search_url and has_open_parameter_tail(instruction):
            return "stabilize"
        return "immediate"

    if act == "hotkey":
        keys = [str(k).strip().lower() for k in (action_obj.get("keys") or [])]
        if any(k in ("enter", "return", "kp_enter") for k in keys):
            return "stabilize"
        if "cmd" in keys and any(k in ("w", "q") for k in keys):
            return "commit_gate"
        return "immediate"

    return "immediate"


def is_possible_interrupt_prefix(text: str) -> bool:
    """Return True when live ASR text looks like a stop, abandon, or steering phrase."""
    cleaned = _strip_leading_greeting_and_filler(text)
    if not cleaned:
        return False
    return bool(_INTERRUPT_PREFIX_RE.search(cleaned))


def merge_session_instruction(turns: list[str], live_tail: str, steer_notes: list[str]) -> str:
    """Merge finalized turns, active live ASR tail, and live steering notes into one session goal."""
    parts: list[str] = []
    for t in turns:
        s = t.strip()
        if s and (not parts or parts[-1] != s):
            parts.append(s)

    tail = live_tail.strip()
    if tail:
        if not parts or (parts[-1] != tail and not parts[-1].endswith(tail)):
            parts.append(tail)

    base = "，".join(parts).strip()
    if steer_notes:
        notes = "；".join(n.strip() for n in steer_notes if n.strip())
        if notes:
            return f"{base}（实时纠偏：{notes}）" if base else f"实时纠偏：{notes}"
    return base
