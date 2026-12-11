"""执行错误分类：区分可重试异常与业务失败。

可重试异常（异常重试开启时）包括：

- ``ENV``：被测服务/网关相关的瞬时问题，如连接拒绝、超时、HTTP 429/5xx、
  SSE 空响应、空响应体 / 无模型返回结果（final_answer 为空）、网关 HTML 错误页、
  鉴权服务不可达等；
- ``LLM``：模拟器、裁判或追问自检的模型调用/结构化输出异常。模型客户端内部
  已经重试过，这里作为任务层兜底再次拉起用例。

业务失败（BUSINESS）指用例内容、规则校验、裁判结论或平台配置问题：
规则不通过、裁判低分、轮次超限、复读熔断、模板变量缺失、非法用例类型等。
这类问题重跑也不会变好，不自动重试。
"""

from __future__ import annotations

from agent_eval.core.exceptions import TargetApiError
from agent_eval.services.llm.client import LLMError

ERROR_KIND_ENV = "ENV"
ERROR_KIND_LLM = "LLM"
ERROR_KIND_BUSINESS = "BUSINESS"
# P0-05：裁判 / 语义模型异常导致全部 Must 事实无法验证，结果不可信，可重试
ERROR_KIND_GRADING_UNVERIFIED = "GRADING_UNVERIFIED"
# P0-05：用例契约自身配置问题（全 text 无 keywords 且未配裁判），重跑无意义
ERROR_KIND_CONTRACT_UNVERIFIED = "CONTRACT_UNVERIFIED"
# P1-08：多裁判部分失败导致裁决不完整，可重试
ERROR_KIND_JUDGE_UNAVAILABLE = "JUDGE_UNAVAILABLE"
RETRYABLE_ERROR_KINDS = frozenset(
    {
        ERROR_KIND_ENV,
        ERROR_KIND_LLM,
        ERROR_KIND_GRADING_UNVERIFIED,
        ERROR_KIND_JUDGE_UNAVAILABLE,
    }
)
RETRY_MAX_DELAY_SECONDS = 60.0


def classify_exception(exc: BaseException) -> str:
    """把执行期异常归类为 ENV / LLM / BUSINESS。

    R2 FINAL-16：``LLMError.retryable=False``（400/401/403/404/422 鉴权或参数错、
    模型配置非法）重跑也不会变好，归类为 BUSINESS，禁止白白触发任务级重跑。
    """
    if isinstance(exc, TargetApiError) and exc.retryable:
        return ERROR_KIND_ENV
    if isinstance(exc, LLMError):
        return ERROR_KIND_LLM if exc.retryable else ERROR_KIND_BUSINESS
    return ERROR_KIND_BUSINESS


def is_env_error(exc: BaseException) -> bool:
    return classify_exception(exc) == ERROR_KIND_ENV


def retry_delay(failed_attempts: int, base_seconds: float) -> float:
    """计算第 failed_attempts 次失败后的退避时长（指数递增，封顶 60 秒）。

    failed_attempts=1 表示首次失败，等待 base_seconds；之后按 2 倍递增。
    """
    exponent = max(0, int(failed_attempts) - 1)
    delay = max(0.0, float(base_seconds)) * (2**exponent)
    return min(delay, RETRY_MAX_DELAY_SECONDS)
