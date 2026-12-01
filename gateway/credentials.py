"""交付凭据：HMAC 签名，按用途、受领人与材料绑定。"""
from __future__ import annotations

import hashlib
import hmac
import json

from .model import Material, Range, Receipt, Reason


class CredentialService:
    """凭据签发与核验。密钥只在现场/支持端本地保存，不进入对外材料。"""

    def __init__(self, secret: bytes) -> None:
        self._secret = secret

    @staticmethod
    def payload_hash(payload: dict) -> str:
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(body).hexdigest()

    def issue(self, material: Material, issued_at: int,
              session_provenance: list[dict]) -> Receipt:
        if material.payload is None:
            raise ValueError("材料尚未生成载荷，不能签发凭据")
        digest = self.payload_hash(material.payload)
        message = self._signing_message(
            material.material_id, material.request_id, material.use,
            material.recipient, material.span, digest,
        )
        signature = hmac.new(self._secret, message, hashlib.sha256).hexdigest()
        receipt = Receipt(
            receipt_id=f"rcpt-{material.material_id}",
            material_id=material.material_id,
            request_id=material.request_id,
            use=material.use,
            recipient=material.recipient,
            span=material.span,
            signature=signature,
            issued_at=issued_at,
            payload_hash=digest,
            session_provenance=session_provenance,
        )
        material.receipt_id = receipt.receipt_id
        return receipt

    def verify(self, receipt: Receipt, material: Material) -> tuple[bool, Reason | None]:
        """核验签名，并强制用途、对象、工单与区间一致。"""
        if receipt.use != material.use or receipt.recipient != material.recipient:
            return False, Reason.CREDENTIAL_PURPOSE_MISMATCH
        if receipt.request_id != material.request_id:
            return False, Reason.CREDENTIAL_PURPOSE_MISMATCH
        if receipt.span != material.span:
            return False, Reason.CREDENTIAL_PURPOSE_MISMATCH
        if material.payload is None:
            return False, Reason.CREDENTIAL_PURPOSE_MISMATCH
        digest = self.payload_hash(material.payload)
        message = self._signing_message(
            material.material_id, material.request_id, material.use,
            material.recipient, material.span, digest,
        )
        expected = hmac.new(self._secret, message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, receipt.signature):
            return False, Reason.CREDENTIAL_PURPOSE_MISMATCH
        return True, None

    @staticmethod
    def _signing_message(material_id: str, request_id: str, use: str,
                         recipient: str, span: Range, digest: str) -> bytes:
        fields = [material_id, request_id, use, recipient,
                  f"{span.start}:{span.end}", digest]
        return "|".join(fields).encode("utf-8")
