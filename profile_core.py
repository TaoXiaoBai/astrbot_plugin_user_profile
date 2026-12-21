import hashlib
import json
import math
import re
from typing import Any

try:
    from .risk_dimensions import sanitize_events, sanitize_concerns
    from .tag_catalog import LLM_TAGS, MAX_LLM_TAGS, select_profile_tags
    from .tag_quality import consolidate_tags, safe_tag_refs
except ImportError:
    from risk_dimensions import sanitize_events, sanitize_concerns
    from tag_catalog import LLM_TAGS, MAX_LLM_TAGS, select_profile_tags
    from tag_quality import consolidate_tags, safe_tag_refs


LLM_SCHEMA_VERSION = 5  # 缓存隐私/可见性兼容版本
LLM_PROMPT_VERSION = 14  # 只触发刷新，不让旧成功画像在升级后消失


def quote_scene(item: dict) -> str:
    scene = item.get("scene")
    if scene in ("group", "private", "unknown"):
        return scene
    src = str(item.get("src") or "")
    if src.startswith("群 ") or src.startswith("[群 "):
        return "group"
    if src == "私聊":
        return "private"
    return "unknown"


def normalize_quote(item: dict) -> dict:
    result = dict(item)
    result["scene"] = quote_scene(item)
    if result["scene"] == "group":
        match = re.search(r"群\s+(\d+)", str(item.get("src") or ""))
        result["group_id"] = str(item.get("group_id") or (match.group(1) if match else ""))
    else:
        result["group_id"] = ""
    result["t"] = _bounded_int(item.get("t"), 0, 0, 2**63 - 1)
    return result


def quota_quotes(items: list, keep: int) -> list:
    normalized = [normalize_quote(item) for item in items if isinstance(item, dict)]
    counts = {}
    result = []
    for item in reversed(normalized):
        scene = "private" if item["scene"] == "private" else "group"
        counts[scene] = counts.get(scene, 0) + 1
        if counts[scene] <= keep:
            result.append(item)
    return list(reversed(result))


_DEFAULTS = {
    "allow_self_query": True,
    "allow_other_query": False,
    "enable_self_shortcuts": True,
    "enable_llm_tool": True,
    "profile_ranking_enabled": True,
    "profile_ranking_page_size": 10,
    "profile_ranking_min_score": 0,
    "llm_context_inject": True,
    "llm_context_max_chars": 2000,
    "llm_context_include_management": True,
    "llm_context_include_social": True,
    "yellow_badge_enabled": True,
    "yellow_badge_min_confidence": 0.6,
    "yellow_badge_review_tool": True,
    "yellow_badge_major_message": "",
    "yellow_badge_minor_message": "",
    "yellow_badge_auto_ban_enabled": False,
    "yellow_badge_auto_ban_min_events": 3,
    "yellow_badge_auto_ban_sustain_seconds": 86400,
    "yellow_badge_auto_ban_window_days": 7,
    "yellow_badge_auto_ban_duration_seconds": 86400,
    "behavior_tracking_enabled": True,
    "behavior_history_days": 90,
    "account_link_tracking_enabled": True,
    "account_link_window_days": 7,
    "banned_memory_cleanup_enabled": True,
    "banned_memory_retention_days": 30,
    "banned_memory_cleanup_interval": 3600,
    "friend_reconcile_enabled": True,
    "friend_reconcile_interval": 21600,
    "card_show_tags": True,
    "card_show_stats": True,
    "card_show_impression": True,
    "card_show_traits": True,
    "card_show_social": True,
    "card_show_criminal": True,
    "store_quotes": True,
    "store_private_quotes": True,
    "llm_include_private_quotes": True,
    "cross_scene_link_enabled": True,
    "group_chat_use_linked_impression": True,
    "quote_retention_days": 0,
    "quote_keep": 10,
    "quote_show": 5,
    "max_tracked_users": 5000,
    "mute_event_keep": 100,
    "flush_interval": 60,
    "history_scan_pages": 3,
    "history_scan_page_size": 10,
    "platform_history_scan_limit": 700,
    "history_scan_cooldown": 3600,
    "history_rescan_interval": 86400,
    "history_scan_batch_limit": 200,
    "history_scan_concurrency": 4,
    "silent_for_banned": True,
    "llm_tag_cache_ttl": 86400,
    "llm_failure_cache_ttl": 300,
    "llm_refresh_interval": 3600,
    "active_refresh_enabled": True,
    "active_refresh_messages": 6,
    "active_refresh_interval": 900,
    "llm_timeout_seconds": 45,
    "llm_max_concurrency": 3,
    "llm_material_max_chars": 6000,
    "llm_long_term_memory": True,
    "llm_long_term_min_confidence": 0.75,
    "age_protection_enabled": True,
    "age_protection_use_qq_age": True,
    "age_protection_qq_age_weight": 85,
    "age_protection_provider_id": "",
    "age_protection_max_chars": 24000,
    "age_protection_cache_ttl": 300,
    "age_protection_timeout_seconds": 180,
    "age_protection_retry_count": 2,
    "age_protection_retry_delay": 2,
    "risk_dimension_mode": True,
    "tag_active_high_threshold": 100,
    "tag_active_med_threshold": 20,
    "tag_newcomer_days": 7,
    "tag_multi_group_threshold": 3,
    "tag_image_threshold": 0.5,
    "tag_link_threshold": 0.3,
    "tag_mention_threshold": 0.3,
    "tag_verbose_threshold": 80,
    "tag_night_threshold": 0.3,
    "tag_behavior_min_samples": 10,
    "tag_qr_min_count": 2,
    "risk_review_level": "中等",
    "risk_semantic_cap": 60,
    "risk_behavior_cap": 15,
    "management_resolution_decay_days": 30,
    "management_appeal_clear_history": True,
    "risk_level_low": 30,
    "risk_level_high": 60,
    "risk_level_extreme": 80,
    "tease_guard_enabled": True,
    "tease_guard_window_seconds": 600,
    "tease_guard_min_queries": 3,
    "tease_guard_min_confidence": 0.6,
    "tease_guard_message": "",
}

_INT_RULES = {
    "profile_ranking_page_size": (1, 50),
    "profile_ranking_min_score": (0, 100),
    "quote_retention_days": (0, 3650),
    "quote_keep": (1, 100),
    "quote_show": (1, 50),
    "max_tracked_users": (100, 100000),
    "mute_event_keep": (1, 500),
    "llm_context_max_chars": (500, 8000),
    "friend_reconcile_interval": (300, 2592000),
    "flush_interval": (10, 3600),
    "history_scan_pages": (1, 100),
    "history_scan_page_size": (1, 100),
    "platform_history_scan_limit": (50, 5000),
    "history_scan_cooldown": (0, 86400),
    "history_rescan_interval": (0, 2592000),
    "history_scan_batch_limit": (1, 1000),
    "history_scan_concurrency": (1, 20),
    "llm_tag_cache_ttl": (0, 2592000),
    "llm_failure_cache_ttl": (0, 86400),
    "llm_refresh_interval": (0, 2592000),
    "active_refresh_messages": (2, 100),
    "active_refresh_interval": (60, 86400),
    "llm_timeout_seconds": (1, 300),
    "llm_max_concurrency": (1, 20),
    "llm_material_max_chars": (500, 20000),
    "age_protection_qq_age_weight": (0, 100),
    "age_protection_max_chars": (500, 64000),
    "age_protection_cache_ttl": (5, 3600),
    "age_protection_timeout_seconds": (1, 600),
    "age_protection_retry_count": (0, 4),
    "age_protection_retry_delay": (0, 30),
    "tag_active_high_threshold": (1, 1000000),
    "tag_active_med_threshold": (1, 1000000),
    "tag_newcomer_days": (0, 3650),
    "tag_multi_group_threshold": (1, 10000),
    "tag_verbose_threshold": (1, 100000),
    "tag_behavior_min_samples": (1, 10000),
    "tag_qr_min_count": (1, 1000),
    "risk_semantic_cap": (0, 100),
    "risk_behavior_cap": (0, 100),
    "management_resolution_decay_days": (0, 3650),
    "risk_level_low": (0, 100),
    "risk_level_high": (0, 100),
    "risk_level_extreme": (0, 100),
    "tease_guard_window_seconds": (60, 86400),
    "tease_guard_min_queries": (2, 50),
    "yellow_badge_auto_ban_min_events": (2, 20),
    "yellow_badge_auto_ban_sustain_seconds": (0, 30 * 86400),
    "yellow_badge_auto_ban_window_days": (1, 30),
    "yellow_badge_auto_ban_duration_seconds": (60, 7 * 86400),
    "behavior_history_days": (7, 365),
    "account_link_window_days": (1, 30),
    "banned_memory_retention_days": (1, 3650),
    "banned_memory_cleanup_interval": (60, 86400),
}

_FLOAT_RULES = {
    "tag_image_threshold": (0.0, 1.0),
    "tag_link_threshold": (0.0, 1.0),
    "tag_mention_threshold": (0.0, 1.0),
    "tag_night_threshold": (0.0, 1.0),
    "tease_guard_min_confidence": (0.0, 1.0),
    "yellow_badge_min_confidence": (0.0, 1.0),
    "llm_long_term_min_confidence": (0.0, 1.0),
}


def _finite_number(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    number = int(_finite_number(value, default))
    return max(low, min(high, number))


def safe_timestamp(value: Any, now: Any = 0) -> int:
    """把缓存时间规范为非负有限时间戳；明显未来时间按无效处理。"""
    stamp = _bounded_int(value, 0, 0, 2**63 - 1)
    current = _bounded_int(now, 0, 0, 2**63 - 1)
    if current and stamp > current + 300:
        return 0
    return stamp


def normalize_config(config: dict | None) -> dict:
    source = config or {}
    flattened = dict(source)
    for values in source.values():
        if isinstance(values, dict):
            for key, value in values.items():
                flattened.setdefault(key, value)

    if "allow_self_query" not in flattened:
        flattened["allow_self_query"] = bool(flattened.get("enable_self_command", True))
    if "allow_other_query" not in flattened:
        if bool(flattened.get("self_query_only", False)):
            flattened["allow_other_query"] = False
        else:
            flattened["allow_other_query"] = bool(flattened.get("public_query", False))
    if "enable_self_shortcuts" not in flattened:
        flattened["enable_self_shortcuts"] = bool(flattened.get("enable_self_command", True))

    for key, default in _DEFAULTS.items():
        flattened.setdefault(key, default)
    for key, (low, high) in _INT_RULES.items():
        flattened[key] = _bounded_int(flattened.get(key), _DEFAULTS[key], low, high)
    for key, (low, high) in _FLOAT_RULES.items():
        value = _finite_number(flattened.get(key), _DEFAULTS[key])
        flattened[key] = max(low, min(high, value))

    if flattened.get("risk_review_level") not in ("低敏感", "中等", "高敏感"):
        flattened["risk_review_level"] = "中等"
    medium = flattened["tag_active_med_threshold"]
    flattened["tag_active_high_threshold"] = max(
        medium, flattened["tag_active_high_threshold"]
    )
    levels = sorted((
        flattened["risk_level_low"],
        flattened["risk_level_high"],
        flattened["risk_level_extreme"],
    ))
    flattened["risk_level_low"], flattened["risk_level_high"], flattened["risk_level_extreme"] = levels
    return flattened


def clean_text(value: Any, limit: int) -> str:
    text = str(value or "")
    text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
    text = re.sub(r"[\r\n\t ]+", " ", text).strip()
    return text[:limit]


def sanitize_llm_tags(raw: Any) -> list[dict]:
    if isinstance(raw, dict):
        raw = raw.get("tags")
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        tag = clean_text(item.get("tag"), 64).lower()
        if tag not in LLM_TAGS or isinstance(item.get("confidence"), bool):
            continue
        confidence = _finite_number(item.get("confidence"), -1)
        if confidence < 0:
            continue
        result.append({
            "tag": tag,
            "confidence": round(max(0.0, min(1.0, confidence)), 2),
            "source": "llm",
            "evidence": clean_text(item.get("reason", item.get("evidence")), 160),
        })
        evidence_refs = safe_tag_refs(item.get("evidence_refs"))
        if evidence_refs:
            result[-1]["evidence_refs"] = evidence_refs
        if item.get("support_kind") in ("explicit_preference", "observed_behavior"):
            result[-1]["support_kind"] = item["support_kind"]
        if tag == "nsfw_tendency":
            severity = item.get("severity")
            result[-1]["severity"] = severity if severity in ("mild", "clear", "severe") else "clear"
    return select_profile_tags(consolidate_tags(result))


def sanitize_long_term_traits(raw: Any) -> list[dict]:
    if isinstance(raw, dict):
        raw = raw.get("long_term_traits")
    if not isinstance(raw, list):
        return []
    result = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        trait = clean_text(item.get("trait", item.get("name")), 48)
        key = trait.casefold()
        confidence = _finite_number(item.get("confidence"), -1)
        sensitive = trait + clean_text(item.get("reason", item.get("evidence")), 160)
        if re.search(r"性经历|性行为|性侵|强奸|自慰|色情|私密|创伤|自杀|自残|未成年|年龄|生日|出生|疾病|病史|诊断|抑郁|性取向|性癖|受虐|受害", sensitive):
            continue
        if not trait or key in seen or confidence < 0:
            continue
        seen.add(key)
        raw_days = item.get("evidence_days")
        raw_days = raw_days if isinstance(raw_days, (list, tuple)) else []
        raw_scenes = item.get("scenes")
        raw_scenes = raw_scenes if isinstance(raw_scenes, (list, tuple)) else []
        memory_kind = item.get("memory_kind")
        entry = {
            "trait": trait,
            "memory_kind": memory_kind if memory_kind in ("preference", "interest", "communication", "behavior") else "behavior",
            "confidence": round(max(0.0, min(1.0, confidence)), 2),
            "reason": clean_text(item.get("reason", item.get("evidence")), 160),
            "first_seen": _bounded_int(item.get("first_seen"), 0, 0, 2**63 - 1),
            "last_confirmed": _bounded_int(item.get("last_confirmed"), 0, 0, 2**63 - 1),
            "evidence_refs": safe_tag_refs(item.get("evidence_refs"), 16),
            "evidence_days": sorted({
                _bounded_int(value, 0, 0, 2**31 - 1)
                for value in raw_days
                if isinstance(value, int) and not isinstance(value, bool)
            })[-30:],
            "scenes": list(dict.fromkeys(
                value for value in raw_scenes if value in ("group", "private")
            )),
            "support_count": _bounded_int(item.get("support_count"), 0, 0, 1000000),
            "first_evidence_at": _bounded_int(item.get("first_evidence_at"), 0, 0, 2**63 - 1),
            "last_evidence_at": _bounded_int(item.get("last_evidence_at"), 0, 0, 2**63 - 1),
            "stability": item.get("stability") if item.get("stability") in ("tentative", "established") else "tentative",
        }
        result.append(entry)
        if len(result) >= 5:
            break
    return result


def merge_long_term_traits(previous: Any, current: Any, now: int) -> list[dict]:
    old = {
        item["trait"].casefold(): item
        for item in sanitize_long_term_traits(previous)
    }
    result = []
    for item in sanitize_long_term_traits(current):
        before = old.get(item["trait"].casefold(), {})
        item["first_seen"] = before.get("first_seen") or now
        item["last_confirmed"] = now
        result.append(item)
    return result


def sanitize_llm_analysis(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {
            "tags": sanitize_llm_tags(raw), "impression": "", "traits": [],
            "long_term_traits": [],
        }
    impression = clean_text(raw.get("impression", raw.get("summary")), 240)
    traits_raw = raw.get("traits")
    traits = []
    seen = set()
    if isinstance(traits_raw, list):
        for value in traits_raw:
            if isinstance(value, dict):
                value = value.get("trait", value.get("name", ""))
            trait = clean_text(value, 48)
            key = trait.casefold()
            if not trait or key in seen:
                continue
            seen.add(key)
            traits.append(trait)
            if len(traits) >= 5:
                break
    return {
        "tags": sanitize_llm_tags(raw.get("tags")),
        "impression": impression,
        "traits": traits,
        "long_term_traits": sanitize_long_term_traits(raw.get("long_term_traits")),
        **({"risk_events": sanitize_events(raw.get("risk_events"))} if "risk_events" in raw else {}),
        **({"safety_concerns": sanitize_concerns(raw.get("safety_concerns"))} if "safety_concerns" in raw else {}),
    }


def build_material_fingerprint(
    quotes: list[dict],
    provider: str,
    schema: int,
    stats: dict | None = None,
    base_tags: list[dict] | None = None,
) -> str:
    stats = stats if isinstance(stats, dict) else {}
    signal_keys = (
        "g_count", "p_count", "platform_history_count", "images", "links",
        "qrs", "mentions", "total_chars", "night_count",
    )
    signals = {
        key: _bounded_int(stats.get(key), 0, 0, 2**63 - 1)
        for key in signal_keys
    }
    normalized_tags = []
    for item in base_tags if isinstance(base_tags, list) else []:
        if not isinstance(item, dict):
            continue
        normalized_tags.append({
            "tag": clean_text(item.get("tag"), 64),
            "confidence": _finite_number(item.get("confidence"), 0.0),
            "source": clean_text(item.get("source"), 32),
        })
        if len(normalized_tags) >= 8:
            break
    material = {
        "provider": str(provider or ""),
        "schema": int(schema),
        "quotes": [
            {
                "src": str(item.get("src") or ""),
                "text": str(item.get("text") or ""),
                "scene": quote_scene(item),
                "group_id": str(item.get("group_id") or ""),
                "t": str(item.get("t") or "0"),
                "external_context": item.get("external_context", [])
                if item.get("external_observation")
                else [],
            }
            for item in quotes
            if isinstance(item, dict)
        ],
        "signals": signals,
        "base_tags": normalized_tags,
    }
    encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def speaker_lines(text: str, qq: str) -> list[str]:
    pattern = re.compile(
        r"^\s*(?:\[[^\]]*\]\s*)?[^\n]*?\(ID:\s*" + re.escape(str(qq)) + r"\s*\)\s*[:：]\s*(.*)$"
    )
    result = []
    for raw_line in str(text or "").splitlines():
        match = pattern.match(raw_line)
        if match:
            line = clean_text(re.sub(r"^\s*\[At:[^\]]*\]\s*", "", match.group(1)), 200)
            if len(line) >= 2:
                result.append(line)
    return result
