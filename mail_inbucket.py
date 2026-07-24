"""Inbucket 自建域名邮箱 provider。

适配 Inbucket REST API：
  GET /api/v1/mailbox/{mailbox}
  GET /api/v1/mailbox/{mailbox}/{id}

本 provider 符合 auth_flow.MailProvider 最小接口：
  - create_mailbox() -> email
  - wait_for_otp(email, timeout, issued_after) -> 6位验证码

邮箱列表支持两种写法：
  - 完整邮箱：user@example.com，直接使用该邮箱，mailbox 默认取 user
  - 域名：example.com，自动生成 random@example.com，mailbox 默认取 random
"""
from __future__ import annotations

import json as _json
import logging
import os
import random
import re
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _split_entries(text: str) -> list[str]:
    return [x.strip().lower() for x in re.split(r"[,，;；\s]+", str(text or "")) if x.strip()]


def _gen_local(length: int = 10) -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=max(3, length)))


def _extract_otp(text: str) -> Optional[str]:
    if not text:
        return None
    for pat in (
        r'<span[^>]*>\s*(\d{6})\s*</span>',
        r'(?:code(?:\s*is)?|verification|one[-\s]*time|verify|验证码|驗證碼|代码)[^\d<>]{0,100}(\d{6})\b',
        r'(?:chatgpt|openai)[^\d<>]{0,100}(\d{6})\b',
    ):
        m = re.search(pat, text, re.IGNORECASE | re.DOTALL)
        if m:
            return m.group(1)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", "", text)
    text = re.sub(r"m=\+\d+\.\d+", "", text)
    text = re.sub(r"\bt=\d+\b", "", text)
    m = re.search(r"(?<!#)(?<!\d)(\d{6})(?!\d)", text)
    return m.group(1) if m else None


def _pick_list(data: Any) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("messages", "items", "results", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
    return []


def _message_text(message: dict) -> str:
    parts: list[str] = []
    for key in ("subject", "text", "body", "source", "intro", "snippet", "html"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value)
        elif isinstance(value, dict):
            for nested_key in ("text", "html", "plain"):
                nested = value.get(nested_key)
                if isinstance(nested, str) and nested.strip():
                    parts.append(nested)
    return "\n".join(parts)


def _message_ts(message: dict) -> float:
    value = message.get("posix-millis") or message.get("posixMillis")
    try:
        if value:
            return float(value) / 1000.0
    except Exception:
        pass
    return 0.0


class InbucketMailProvider:
    _entry_lock = threading.Lock()
    _entry_index = 0

    def __init__(self, api_base: str, mail_list: str, mailbox_naming: str = "local"):
        if not api_base:
            raise ValueError("Inbucket API 地址不能为空")
        self.api_base = api_base.rstrip("/")
        self.entries = _split_entries(mail_list)
        if not self.entries:
            raise ValueError("Inbucket 邮件列表不能为空")
        naming = (mailbox_naming or "local").strip().lower()
        self.mailbox_naming = naming if naming in ("local", "full", "domain") else "local"
        self._idx = 0
        self._current_mailbox = ""
        self._seen_ids: set[str] = set()
        self.last_persona = None
        self._outlook_creds = None
        self.outlook_exhausted = False

    @classmethod
    def from_env(cls) -> "InbucketMailProvider":
        return cls(
            api_base=os.getenv("INBUCKET_API_BASE") or os.getenv("SELFMAIL_API_URL") or "",
            mail_list=os.getenv("INBUCKET_MAIL_LIST") or os.getenv("SELFMAIL_MAIL_LIST") or os.getenv("SELFMAIL_DOMAIN") or "",
            mailbox_naming=os.getenv("INBUCKET_MAILBOX_NAMING") or "local",
        )

    def _next_email(self) -> str:
        # 多 worker / 多 run 会各自新建 provider；用类级游标分散到不同域名，
        # 避免全部从第一个域名开始打，触发集中限流。
        with self._entry_lock:
            item = self.entries[self.__class__._entry_index % len(self.entries)]
            self.__class__._entry_index += 1
        if "@" in item:
            return item
        return f"{_gen_local()}@{item}"

    def _mailbox_name(self, email_addr: str) -> str:
        email_addr = str(email_addr or "").lower()
        local, _, domain = email_addr.partition("@")
        if self.mailbox_naming == "full":
            return email_addr
        if self.mailbox_naming == "domain":
            return domain
        return local

    def _get_json(self, path: str) -> Any:
        url = f"{self.api_base}{path}"
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                text = r.read().decode("utf-8", errors="replace")
                return _json.loads(text or "{}")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Inbucket HTTP {e.code}: {text[:200]}") from e

    def _list_messages(self, mailbox: str) -> list[dict]:
        box = urllib.parse.quote(mailbox, safe="")
        return _pick_list(self._get_json(f"/api/v1/mailbox/{box}"))

    def _message_detail(self, mailbox: str, msg_id: str) -> dict:
        box = urllib.parse.quote(mailbox, safe="")
        mid = urllib.parse.quote(str(msg_id), safe="")
        data = self._get_json(f"/api/v1/mailbox/{box}/{mid}")
        return data if isinstance(data, dict) else {}

    def create_mailbox(self) -> str:
        email_addr = self._next_email()
        self._current_mailbox = self._mailbox_name(email_addr)
        self._seen_ids = set()
        logger.info(
            f"[inbucket] 使用邮箱: {email_addr} mailbox={self._current_mailbox} "
            f"naming={self.mailbox_naming}"
        )
        return email_addr

    def wait_for_otp(self, email_addr: str, timeout: int = 120, issued_after: Optional[float] = None) -> str:
        timeout = max(int(timeout), 60)
        mailbox = self._current_mailbox or self._mailbox_name(email_addr)
        deadline = time.time() + timeout
        logger.info(f"[inbucket] 等待 OTP -> {email_addr} mailbox={mailbox} timeout={timeout}s")

        # 只有没有 issued_after 时才预先跳过已有邮件；有 issued_after 时，
        # OpenAI 邮件可能已经在 send_otp 和 wait_for_otp 之间到达，不能先标 seen。
        if not issued_after:
            try:
                for msg in self._list_messages(mailbox):
                    mid = str(msg.get("id") or "")
                    if mid:
                        self._seen_ids.add(mid)
            except Exception as e:
                logger.warning(f"[inbucket] 初始邮件列表拉取异常: {e}")

        min_ts = (float(issued_after) - 5.0) if issued_after else 0.0
        seen_attempts: dict[str, int] = {}
        while time.time() < deadline:
            try:
                messages = self._list_messages(mailbox)
                logger.debug(f"[inbucket] 本轮邮件数量: {len(messages)}")
                for msg in messages:
                    mid = str(msg.get("id") or "")
                    if not mid:
                        continue
                    if mid in self._seen_ids:
                        continue
                    msg_ts = _message_ts(msg)
                    if min_ts and msg_ts and msg_ts < min_ts:
                        self._seen_ids.add(mid)
                        continue
                    attempt = seen_attempts.get(mid, 0)
                    if attempt >= 5:
                        continue
                    seen_attempts[mid] = attempt + 1
                    subject = str(msg.get("subject") or "")
                    combined = _message_text(msg)
                    try:
                        detail = self._message_detail(mailbox, mid)
                        combined += "\n" + _message_text(detail)
                        subject = subject or str(detail.get("subject") or "")
                    except Exception as e:
                        logger.debug(f"[inbucket] detail 失败，改用列表内容: {e}")
                    code = _extract_otp(f"{subject}\n{combined}")
                    if code:
                        logger.info(f"[inbucket] ✅ OTP={code} from mail id={mid} subject={subject[:60]!r}")
                        return code
                    logger.debug(f"[inbucket] 邮件未匹配 OTP id={mid} subject={subject[:60]!r}")
                    self._seen_ids.add(mid)
            except Exception as e:
                logger.warning(f"[inbucket] 拉取邮件异常，继续重试: {e}")
            time.sleep(3)
        raise TimeoutError(f"Inbucket OTP timeout {timeout}s for {email_addr}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = InbucketMailProvider.from_env()
    email = p.create_mailbox()
    print(f"邮箱: {email}")
    print(f"mailbox: {p._current_mailbox}")
    print("开始等待 OTP（120s）...")
    print(p.wait_for_otp(email, timeout=120))
