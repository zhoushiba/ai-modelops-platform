"""AIGC 统一网关服务（V1.1）：缓存 key、价格表、生成缓存与 mock provider。

设计约束（增量实现，不引入新依赖）：

* provider 使用**确定性 mock**：llm 返回带模型名的文本，image/video 返回
  ``mock://`` 占位地址；真实接入时只需替换 ``mock_generate``。
* 缓存按 ``kind|model|prompt|negative_prompt|seed|canonical_params`` 精确匹配，
  因此相同参数重复请求不会再次调用 provider，成本记为 0。
* 成本只取决于价格表与用量：llm 按 token、image 按张数、video 按秒数；
  价格可用 ``GENERATION_PRICES_JSON`` 覆盖（见 ``app.config.Settings``）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.crud import keys as key_crud
from app.models import ApiKey, GenerationCache, utcnow
from app.services.inference_service import estimate_tokens

logger = logging.getLogger(__name__)

GATEWAY_KINDS: tuple[str, ...] = ("llm", "image", "video")
ENDPOINT = "/gateway/generate"

# 默认价格表：llm 元/千 token；image 元/张；video 元/秒
DEFAULT_PRICES: dict[str, dict[str, Any]] = {
    "llm": {"unit": "1k_token", "price": 0.002},
    "image": {"unit": "image", "price": 0.08},
    "video": {"unit": "second", "price": 0.6},
}

MAX_IMAGE_COUNT = 8
MIN_VIDEO_SECONDS = 1
MAX_VIDEO_SECONDS = 60
DEFAULT_VIDEO_SECONDS = 5


# --------------------------------------------------------------------------
# 缓存 key / 价格表
# --------------------------------------------------------------------------
def canonical_json(value: Any) -> str:
    """稳定的 JSON 序列化：键排序、无多余空格，保证同参数字节级一致。"""
    return json.dumps(value or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def hash_prompt(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def build_cache_key(
    kind: str,
    model: str,
    prompt: str,
    negative_prompt: str = "",
    seed: int | None = None,
    params: dict[str, Any] | None = None,
) -> str:
    """``sha256(kind|model|prompt|negative_prompt|seed|canonical_json(params))``。"""
    raw = "|".join(
        [
            kind,
            model,
            prompt,
            negative_prompt or "",
            "" if seed is None else str(seed),
            canonical_json(params),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_prices() -> dict[str, dict[str, Any]]:
    """合并默认价格与 ``GENERATION_PRICES_JSON`` 覆盖值（非法输入降级为默认）。"""
    prices = {kind: dict(entry) for kind, entry in DEFAULT_PRICES.items()}
    raw = (settings.generation_prices_json or "").strip()
    if not raw:
        return prices

    try:
        custom = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("GENERATION_PRICES_JSON 不是合法 JSON，已使用默认价格表")
        return prices
    if not isinstance(custom, dict):
        logger.warning("GENERATION_PRICES_JSON 必须是 JSON 对象，已使用默认价格表")
        return prices

    for kind in GATEWAY_KINDS:
        override = custom.get(kind)
        if override is None:
            continue
        if isinstance(override, (int, float)) and not isinstance(override, bool):
            prices[kind]["price"] = max(float(override), 0.0)
            continue
        if isinstance(override, dict) and override.get("price") is not None:
            try:
                price = float(override["price"])
            except (TypeError, ValueError):
                logger.warning("GENERATION_PRICES_JSON[%s].price 非法，已使用默认价格", kind)
                continue
            prices[kind]["price"] = max(price, 0.0)
            unit = override.get("unit")
            if isinstance(unit, str) and unit:
                prices[kind]["unit"] = unit
            continue
        logger.warning("GENERATION_PRICES_JSON[%s] 格式非法，已使用默认价格", kind)
    return prices


def get_price(kind: str) -> dict[str, Any]:
    return parse_prices()[kind]


def _int_param(params: dict[str, Any], key: str, default: int) -> int:
    value = params.get(key)
    if value is None and key == "duration_seconds":
        value = params.get("duration")
    try:
        return int(float(value)) if value is not None else default
    except (TypeError, ValueError):
        return default


def _unit_usage(kind: str, usage: dict[str, Any]) -> float:
    if kind == "llm":
        return float(usage.get("total_tokens") or 0) / 1000.0
    if kind == "image":
        return float(usage.get("count") or 0)
    return float(usage.get("duration_seconds") or 0)


def estimate_cost(kind: str, usage: dict[str, Any]) -> float:
    """按价格表计算成本（元），保留 6 位小数避免浮点噪声。"""
    unit_price = float(get_price(kind).get("price") or 0.0)
    return round(max(unit_price * _unit_usage(kind, usage), 0.0), 6)


# --------------------------------------------------------------------------
# mock provider
# --------------------------------------------------------------------------
def _mock_digest(model: str, prompt: str, negative_prompt: str, seed: int) -> str:
    raw = f"{model}|{prompt}|{negative_prompt}|{seed}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def mock_generate(
    kind: str,
    model: str,
    prompt: str,
    negative_prompt: str = "",
    seed: int | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """确定性 mock provider，返回 ``{provider, result, usage}``。

    真实接入时把一个 ``adapter.generate(...)`` 放进这里即可，缓存/计费逻辑不变。
    """
    params = params or {}
    seed = 0 if seed is None else seed

    if kind == "llm":
        suffix = f"（排除：{negative_prompt}）" if negative_prompt else ""
        text = f"[mock-llm:{model}] {prompt[:400]}{suffix}"
        prompt_tokens = estimate_tokens(prompt) + estimate_tokens(negative_prompt)
        completion_tokens = max(1, estimate_tokens(text))
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        result: dict[str, Any] = {"text": text, "finish_reason": "stop"}
    elif kind == "image":
        count = max(1, min(MAX_IMAGE_COUNT, _int_param(params, "count", 1)))
        size = str(params.get("size") or "1024x1024")
        digest = _mock_digest(model, prompt, negative_prompt, seed)
        result = {
            "urls": [f"mock://generated/images/{digest}-{index}.png" for index in range(count)],
            "count": count,
            "size": size,
            "seed": seed,
        }
        usage = {"count": count}
    else:  # video
        duration = _int_param(params, "duration_seconds", DEFAULT_VIDEO_SECONDS)
        duration = max(MIN_VIDEO_SECONDS, min(MAX_VIDEO_SECONDS, duration))
        digest = _mock_digest(model, prompt, negative_prompt, seed)
        result = {
            "url": f"mock://generated/videos/{digest}.mp4",
            "duration_seconds": duration,
            "seed": seed,
        }
        usage = {"duration_seconds": duration}

    return {"provider": "mock", "result": result, "usage": usage}


# --------------------------------------------------------------------------
# 生成缓存
# --------------------------------------------------------------------------
def get_cache_row(db: Session, cache_key: str) -> GenerationCache | None:
    return db.scalars(select(GenerationCache).where(GenerationCache.cache_key == cache_key)).first()


def cache_is_fresh(row: GenerationCache | None) -> bool:
    return row is not None and row.expires_at is not None and row.expires_at > utcnow()


def _ttl_seconds() -> int:
    return max(1, int(settings.generation_cache_ttl_seconds or 86_400))


def save_cache(
    db: Session,
    *,
    row: GenerationCache | None,
    cache_key: str,
    kind: str,
    model: str,
    prompt_hash: str,
    payload: dict[str, Any],
    cost_estimate: float,
) -> GenerationCache:
    """写入/刷新一条缓存；并发下唯一键冲突时回退为更新已有行。"""
    now = utcnow()
    if row is None:
        row = GenerationCache(cache_key=cache_key, created_at=now, hit_count=0)
        db.add(row)
    row.kind = kind
    row.model = model
    row.prompt_hash = prompt_hash
    row.result_json = payload
    row.cost_estimate = float(cost_estimate)
    row.expires_at = now + timedelta(seconds=_ttl_seconds())
    try:
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        existing = get_cache_row(db, cache_key)
        if existing is None:
            raise
        existing.kind = kind
        existing.model = model
        existing.prompt_hash = prompt_hash
        existing.result_json = payload
        existing.cost_estimate = float(cost_estimate)
        existing.expires_at = now + timedelta(seconds=_ttl_seconds())
        db.commit()
        db.refresh(existing)
        return existing


def record_hit(db: Session, row: GenerationCache) -> None:
    row.hit_count = (row.hit_count or 0) + 1
    db.commit()


# --------------------------------------------------------------------------
# 记账与日志（who / cost / cache 可追溯）
# --------------------------------------------------------------------------
def _record_business(
    db: Session,
    *,
    trace_id: str,
    key: ApiKey,
    kind: str,
    model: str,
    prompt: str,
    project_id: str,
    cached: bool,
    cost_estimate: float,
    latency_ms: float,
    provider: str,
    cache_key: str,
    usage: dict[str, Any],
) -> None:
    # 缓存命中没有真实模型调用，不消耗 token 配额（成本同样为 0）。
    prompt_tokens = 0 if cached else int(usage.get("prompt_tokens") or 0)
    completion_tokens = 0 if cached else int(usage.get("completion_tokens") or 0)
    latency = round(float(latency_ms), 2)
    key_prefix = getattr(key, "prefix", "") or "-"

    logger.info(
        "AIGC 网关 trace_id=%s key=%s kind=%s model=%s cached=%s cost=%.6f latency_ms=%.2f project_id=%s",
        trace_id,
        key_prefix,
        kind,
        model,
        cached,
        cost_estimate,
        latency,
        project_id or "-",
    )

    preview = json.dumps(
        {
            "cached": cached,
            "cost_estimate": round(cost_estimate, 6),
            "provider": provider,
            "cache_key": cache_key,
            "project_id": project_id,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    key_crud.record_usage(
        db,
        key=key,
        deployment_id=None,
        endpoint=ENDPOINT,
        model_name=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        status_code=200,
        latency_ms=latency,
    )
    key_crud.write_inference_log(
        db,
        trace_id=trace_id,
        key=key,
        deployment_id=None,
        endpoint=ENDPOINT,
        model_name=model,
        status_code=200,
        latency_ms=latency,
        prompt_preview=prompt,
        response_preview=preview,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


# --------------------------------------------------------------------------
# 对主入口
# --------------------------------------------------------------------------
def generate(
    db: Session,
    payload: Any,
    *,
    key: ApiKey,
    trace_id: str,
) -> dict[str, Any]:
    """统一生成入口：缓存命中直接返回（cost=0），未命中调用 provider 后写缓存。"""
    kind = payload.kind
    if kind not in GATEWAY_KINDS:
        raise ValueError(f"不支持的生成类型: {kind}")

    started = time.perf_counter()
    cache_key = build_cache_key(
        kind=kind,
        model=payload.model,
        prompt=payload.prompt,
        negative_prompt=payload.negative_prompt,
        seed=payload.seed,
        params=payload.params,
    )
    row = get_cache_row(db, cache_key)

    if cache_is_fresh(row):
        record_hit(db, row)
        envelope_payload = row.result_json or {}
        provider = str(envelope_payload.get("provider") or "mock")
        result = envelope_payload.get("result") or {}
        usage = envelope_payload.get("usage") or {}
        cached = True
        cost_estimate = 0.0
        hit_count = row.hit_count or 0
    else:
        envelope_payload = mock_generate(
            kind=kind,
            model=payload.model,
            prompt=payload.prompt,
            negative_prompt=payload.negative_prompt,
            seed=payload.seed,
            params=payload.params,
        )
        usage = envelope_payload["usage"]
        provider = str(envelope_payload["provider"])
        result = envelope_payload["result"]
        cost_estimate = estimate_cost(kind, usage)
        row = save_cache(
            db,
            row=row,
            cache_key=cache_key,
            kind=kind,
            model=payload.model,
            prompt_hash=hash_prompt(payload.prompt),
            payload=envelope_payload,
            cost_estimate=cost_estimate,
        )
        cached = False
        hit_count = row.hit_count or 0

    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    _record_business(
        db,
        trace_id=trace_id,
        key=key,
        kind=kind,
        model=payload.model,
        prompt=payload.prompt,
        project_id=payload.project_id,
        cached=cached,
        cost_estimate=cost_estimate,
        latency_ms=latency_ms,
        provider=provider,
        cache_key=cache_key,
        usage=usage,
    )

    return {
        "kind": kind,
        "model": payload.model,
        "cached": cached,
        "result": result,
        "cost_estimate": cost_estimate,
        "latency_ms": latency_ms,
        "provider": provider,
        "cache_key": cache_key,
        "hit_count": hit_count,
    }
