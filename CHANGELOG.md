# Changelog

本项目的版本变更记录。版本号同时维护在仓库根目录 `VERSION` 与 `backend/app/config.py` 的 `app_version`。

## V1.1.0 / 2026-12-11

### 新增

- **统一 AIGC 网关**：`POST /api/v1/gateway/generate`，一个入口支持 `kind=llm|image|video`，
  请求体包含 `model / prompt / negative_prompt / seed / params / project_id`；鉴权、令牌桶限流与
  token 配额完全复用既有 API Key 依赖（`require_api_key`）。
- **生成缓存表 `generation_cache`**：`cache_key = sha256(kind|model|prompt|negative_prompt|seed|canonical_params)`，
  唯一索引；命中缓存直接返回首次结果，`cached=true`、`cost_estimate=0`、`hit_count+1`；
  未命中调用 provider 后写缓存，TTL 默认 24 小时（`GENERATION_CACHE_TTL_SECONDS` 可配置）。
- **成本估算**：`llm` 按 token（默认 0.002 元/千 token）、`image` 0.08 元/张、`video` 0.6 元/秒；
  可通过 `GENERATION_PRICES_JSON` 覆盖价格表，非法 JSON 自动降级为默认价格。
- **可追溯记账**：每次调用写 `usage_record`（who、请求数、token）与 `inference_log`
  （trace_id、prompt 预览、`cached/cost_estimate/cache_key/project_id` 摘要），并输出一行业务日志。
- 新增 `backend/app/services/gateway_service.py`、`backend/app/routers/gateway.py`、
  `backend/tests/test_gateway.py`（5 个用例）。

### 兼容性

- 仅新增表、接口与配置项，不改动既有接口的请求/响应；`VERSION` 与 `/health` 版本号同步为 `1.1.0`。
- 生产缓存默认使用进程内 SQLite/MySQL 表，未引入 Redis 等新依赖，保持“零外部依赖”的可运行性。

### 测试

- 基线 35 个 pytest 用例 → 40 个，全部通过。
