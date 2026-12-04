"""对称加密与敏感字段掩码。"""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from billing_qa.core.config import settings
from billing_qa.core.logging import get_logger

logger = get_logger(__name__)


def _build_fernet() -> Fernet:
    digest = hashlib.sha256(settings.secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _build_previous_fernets(raw: str | None) -> list[Fernet]:
    """按 ``SECRET_KEY_PREVIOUS``（逗号分隔）构造历史密钥列表；无效项告警并忽略。"""
    fernets: list[Fernet] = []
    for item in (raw or "").split(","):
        key = item.strip()
        if not key:
            continue
        try:
            fernets.append(Fernet(key.encode("ascii")))
        except Exception as exc:  # noqa: BLE001 - 配置错误不应让进程崩溃，但必须可见
            logger.error("SECRET_KEY_PREVIOUS 含无效 Fernet 密钥，已忽略: %s... (%s)", key[:6], exc)
    return fernets


def _build_multi_fernet(primary: Fernet, previous: list[Fernet]) -> MultiFernet:
    # MultiFernet.encrypt / rotate_token 永远使用列表首位（主密钥）；decrypt 按顺序尝试。
    return MultiFernet([primary, *previous])


_fernet = _build_fernet()
_multi_fernet = _build_multi_fernet(_fernet, _build_previous_fernets(settings.secret_key_previous))


def _reload_fernets() -> None:
    """按当前 settings 重建密钥环（配置变更 / 测试用）。"""
    global _fernet, _multi_fernet
    _fernet = _build_fernet()
    _multi_fernet = _build_multi_fernet(_fernet, _build_previous_fernets(settings.secret_key_previous))


#: 新密文统一前缀：带前缀却解密失败必须告警并抛错，严禁把密文当明文发往外部
CIPHERTEXT_PREFIX = "enc:v1:"


class DecryptionError(ValueError):
    """带 ``enc:v1:`` 前缀的密文无法用当前密钥环解密（通常为密钥轮换未同步）。"""


def encrypt_value(raw: str | None) -> str | None:
    """加密明文；空值原样返回。新密文统一加 ``enc:v1:`` 前缀，且永远使用主密钥。"""
    if raw is None or raw == "":
        return raw
    return CIPHERTEXT_PREFIX + _fernet.encrypt(raw.encode("utf-8")).decode("utf-8")


def decrypt_value(token: str | None) -> str | None:
    """解密。

    * ``enc:v1:`` 前缀：必须成功解密（主密钥 → ``SECRET_KEY_PREVIOUS`` 旧密钥依次尝试），
      全部失败抛 :class:`DecryptionError` 并记录告警；
    * 无前缀历史数据：先尝试按旧 Fernet 密文解密，失败则按历史明文兼容原样返回。
    """
    if token is None or token == "":
        return token
    if token.startswith(CIPHERTEXT_PREFIX):
        try:
            return _multi_fernet.decrypt(token[len(CIPHERTEXT_PREFIX) :].encode("utf-8")).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            logger.error(
                "密文解密失败（疑似 SECRET_KEY 轮换未同步），拒绝当作明文使用: %s...: %s",
                token[:16],
                exc,
            )
            raise DecryptionError("密文无法用当前 SECRET_KEY 解密，请检查密钥轮换配置") from exc
    try:
        return _multi_fernet.decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        return token


def is_encrypted_by_primary_key(token: str | None) -> bool:
    """密文是否已由当前主密钥加密（无前缀历史数据视为需要轮换）。"""
    if not token or not token.startswith(CIPHERTEXT_PREFIX):
        return False
    try:
        _fernet.decrypt(token[len(CIPHERTEXT_PREFIX) :].encode("utf-8"))
        return True
    except (InvalidToken, ValueError):
        return False


def rotate_encrypted_value(token: str | None) -> str | None:
    """用当前主密钥重新加密密文，用于密钥轮换后的平滑重加密。

    * 空值原样返回；
    * 已是主密钥加密的 ``enc:v1:`` 密文原样返回（幂等）；
    * 旧密钥密文：解密后以主密钥重新加密并加 ``enc:v1:`` 前缀；
    * 无前缀历史数据：沿用 :func:`decrypt_value` 语义（旧 Fernet 密文解密、否则按明文），
      统一以主密钥加密落库；
    * 带前缀却无法用当前密钥环解密：抛 :class:`DecryptionError`，调用方应跳过该条并告警。
    """
    if token is None or token == "":
        return token
    if is_encrypted_by_primary_key(token):
        return token
    if token.startswith(CIPHERTEXT_PREFIX):
        try:
            _multi_fernet.decrypt(token[len(CIPHERTEXT_PREFIX) :].encode("utf-8"))
        except (InvalidToken, ValueError) as exc:
            raise DecryptionError("密文无法用当前密钥环解密，无法轮换重加密") from exc
    return encrypt_value(decrypt_value(token))


def mask_value(raw: str | None, keep: int = 4) -> str:
    """掩码展示：保留尾部 keep 位。"""
    if not raw:
        return ""
    text = str(raw)
    if len(text) <= keep:
        return "*" * len(text)
    return "*" * min(8, len(text) - keep) + text[-keep:]
