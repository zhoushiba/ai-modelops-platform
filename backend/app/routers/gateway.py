"""AIGC 统一网关：``POST /api/v1/gateway/generate``（V1.1）。

鉴权、限流与 token 配额完全复用 OpenAI 兼容推理接口的依赖
（``require_api_key``），因此与既有调用共享同一套 API Key 规则；
生成结果按参数组合缓存，命中后不再调用 provider、成本为 0。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_trace_id, require_api_key
from app.errors import envelope
from app.models import ApiKey
from app.schemas import GatewayGenerateRequest
from app.services import gateway_service

router = APIRouter(prefix="/v1/gateway", tags=["AIGC 统一网关（V1.1）"])


@router.post(
    "/generate",
    summary="统一 AIGC 生成（llm / image / video，命中缓存不计费）",
)
def generate(
    payload: GatewayGenerateRequest,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
    trace_id: str = Depends(get_trace_id),
) -> dict:
    """统一 AIGC 生成入口。

    - ``kind=llm``：文本生成，按 token 计价
    - ``kind=image``：图片生成，按张计价（默认 0.08 元/张）
    - ``kind=video``：视频生成，按秒计价（默认 0.6 元/秒）

    相同 ``kind/model/prompt/negative_prompt/seed/params`` 的重复请求命中缓存，
    返回 ``cached=true`` 且 ``cost_estimate=0``。
    """
    data = gateway_service.generate(db, payload, key=key, trace_id=trace_id)
    return envelope(data)
