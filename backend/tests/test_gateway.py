"""AIGC 统一网关（V1.1）测试。

覆盖：
1. 未命中：返回 cost>0，并把结果写入 generation_cache；
2. 重复请求：命中缓存，cached=true、cost=0、hit_count 递增；
3. cache_key 对 seed / params 变化敏感；
4. 非法 kind 返回 422；
5. llm 按 token 计费（成本 > 0，且 usage 可追溯）。
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

GENERATE_URL = "/api/v1/gateway/generate"


def _headers(api_key: dict) -> dict:
    return {"Authorization": f"Bearer {api_key['plain_key']}"}


def _image_payload(**overrides) -> dict:
    payload = {
        "kind": "image",
        "model": "sd-mock",
        "prompt": f"pytest 网关用例 {time.time_ns()} 一只在月光下看书的猫",
        "negative_prompt": "低质量",
        "seed": 7,
        "params": {"count": 2, "size": "1024x1024"},
        "project_id": "pytest",
    }
    payload.update(overrides)
    return payload


def _post(client: TestClient, api_key: dict, payload: dict) -> dict:
    resp = client.post(GENERATE_URL, headers=_headers(api_key), json=payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 0
    return body["data"]


def test_gateway_miss_caches_and_returns_cost(client: TestClient, api_key: dict) -> None:
    """未命中：cost>0、cached=false，且结果已写入缓存（第二次请求命中）。"""
    payload = _image_payload()
    first = _post(client, api_key, payload)

    assert first["cached"] is False
    assert first["kind"] == "image"
    assert first["model"] == "sd-mock"
    assert first["provider"] == "mock"
    assert first["cost_estimate"] == pytest.approx(0.16)  # 0.08 元/张 × 2 张
    assert first["latency_ms"] >= 0
    assert len(first["result"]["urls"]) == 2
    assert len(first["cache_key"]) == 64

    second = _post(client, api_key, payload)
    assert second["cached"] is True
    assert second["cache_key"] == first["cache_key"]
    assert second["hit_count"] == 1
    assert second["result"] == first["result"]


def test_gateway_repeat_hits_cache_with_zero_cost(client: TestClient, api_key: dict) -> None:
    """重复请求：cached=true、cost=0，返回内容与首次一致。"""
    payload = _image_payload(prompt=f"pytest 命中缓存 {time.time_ns()}", seed=42)

    first = _post(client, api_key, payload)
    second = _post(client, api_key, payload)

    assert first["cached"] is False
    assert first["cost_estimate"] > 0
    assert second["cached"] is True
    assert second["cost_estimate"] == 0
    assert second["provider"] == first["provider"]
    assert second["result"] == first["result"]
    assert second["cache_key"] == first["cache_key"]


def test_gateway_cache_key_sensitive_to_seed_and_params(client: TestClient, api_key: dict) -> None:
    """cache_key 对 seed / params 变化敏感：任一变化都视为新的生成请求。"""
    prompt = f"pytest cache_key 敏感性 {time.time_ns()}"
    base = {"kind": "video", "model": "video-mock", "prompt": prompt, "seed": 1, "params": {"duration_seconds": 2}}

    key_seed_1 = _post(client, api_key, base)["cache_key"]
    key_seed_2 = _post(client, api_key, {**base, "seed": 2})["cache_key"]
    key_params_duration = _post(
        client, api_key, {**base, "params": {"duration_seconds": 3}}
    )["cache_key"]
    key_params_extra = _post(
        client, api_key, {**base, "params": {"duration_seconds": 2, "fps": 24}}
    )["cache_key"]

    assert len({key_seed_1, key_seed_2, key_params_duration, key_params_extra}) == 4

    # 原始参数再次请求仍然命中第一次的缓存
    hit = _post(client, api_key, base)
    assert hit["cached"] is True
    assert hit["cost_estimate"] == 0
    assert hit["cache_key"] == key_seed_1


def test_gateway_invalid_kind_returns_422(client: TestClient, api_key: dict) -> None:
    """非法 kind 由请求模型拦截，返回 422（统一校验错误码 42200）。"""
    payload = _image_payload(kind="audio")
    resp = client.post(GENERATE_URL, headers=_headers(api_key), json=payload)

    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == 42200
    assert any("kind" in item["loc"] for item in body["details"])


def test_gateway_llm_cost_uses_tokens(client: TestClient, api_key: dict) -> None:
    """llm 按 token 计价：成本>0；命中后成本归零。"""
    payload = {
        "kind": "llm",
        "model": "llm-mock",
        "prompt": f"pytest 统一网关 LLM 用例 {time.time_ns()}，请用一句话介绍 ModelOps。",
        "params": {"temperature": 0.2},
    }

    first = _post(client, api_key, payload)
    assert first["cached"] is False
    assert first["cost_estimate"] > 0
    assert "mock-llm:llm-mock" in first["result"]["text"]

    hit = _post(client, api_key, payload)
    assert hit["cached"] is True
    assert hit["cost_estimate"] == 0
    assert hit["result"] == first["result"]
