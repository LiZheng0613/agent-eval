"""对称加密与敏感字段掩码。"""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from billing_qa.core.config import settings
from billing_qa.core.logging import get_logger

logger = get_logger(__name__)


def _build_fernet() -> Fernet:
    digest = hashlib.sha256(settings.secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


_fernet = _build_fernet()

#: 新密文统一前缀：带前缀却解密失败必须告警并抛错，严禁把密文当明文发往外部
CIPHERTEXT_PREFIX = "enc:v1:"


class DecryptionError(ValueError):
    """带 ``enc:v1:`` 前缀的密文无法用当前 SECRET_KEY 解密（通常为密钥轮换后未同步）。"""


def encrypt_value(raw: str | None) -> str | None:
    """加密明文；空值原样返回。新密文统一加 ``enc:v1:`` 前缀。"""
    if raw is None or raw == "":
        return raw
    return CIPHERTEXT_PREFIX + _fernet.encrypt(raw.encode("utf-8")).decode("utf-8")


def decrypt_value(token: str | None) -> str | None:
    """解密。

    * ``enc:v1:`` 前缀：必须成功解密，失败抛 :class:`DecryptionError` 并记录告警；
    * 无前缀历史数据：先尝试按旧 Fernet 密文解密，失败则按历史明文兼容原样返回。
    """
    if token is None or token == "":
        return token
    if token.startswith(CIPHERTEXT_PREFIX):
        try:
            return _fernet.decrypt(token[len(CIPHERTEXT_PREFIX) :].encode("utf-8")).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            logger.error(
                "密文解密失败（疑似 SECRET_KEY 轮换未同步），拒绝当作明文使用: %s...: %s",
                token[:16],
                exc,
            )
            raise DecryptionError("密文无法用当前 SECRET_KEY 解密，请检查密钥轮换配置") from exc
    try:
        return _fernet.decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        return token


def mask_value(raw: str | None, keep: int = 4) -> str:
    """掩码展示：保留尾部 keep 位。"""
    if not raw:
        return ""
    text = str(raw)
    if len(text) <= keep:
        return "*" * len(text)
    return "*" * min(8, len(text) - keep) + text[-keep:]
