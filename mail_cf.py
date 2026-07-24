"""自建临时邮箱 provider（cloudflare_temp_email / 兼容 API）。

面向 auth_flow.MailProvider 接口：
  - create_mailbox()  创建邮箱并返回地址
  - wait_for_otp()    轮询邮件并返回 OpenAI 6 位邮箱验证码

配置逻辑参考 grokRegister-cpa 的 Cloudflare 邮箱模块，保留本项目旧版
CFTempEmailProvider 的默认行为：
  - 默认创建接口：POST /admin/new_address
  - 默认拉信接口：GET  /admin/mails?address=<email>
  - 默认无 token；如需要可选择 x-admin-auth / x-api-key / bearer 等鉴权

可通过构造参数或环境变量切换到 /api/new_address、/api/mails 等自定义路径。
"""
from __future__ import annotations

import json as _json
import logging
import os
import random
import re
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _gen_local_part(rng: Optional[random.Random] = None, length: int = 10) -> str:
    r = rng or random
    return "".join(r.choices(string.ascii_lowercase + string.digits, k=max(3, length)))


def _normalize_path(path: str, default: str) -> str:
    raw = str(path or default or "").strip() or default
    return raw if raw.startswith("/") else f"/{raw}"


def _split_mail_list(text: str) -> list[str]:
    parts = re.split(r"[,;\s]+", str(text or ""))
    return [x.strip().lower() for x in parts if x.strip()]


def _pick_list_payload(data: Any) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("results", "mails", "messages", "items", "hydra:member"):
            value = data.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
        nested = data.get("data")
        if isinstance(nested, list):
            return [x for x in nested if isinstance(x, dict)]
        if isinstance(nested, dict):
            for key in ("results", "mails", "messages", "items"):
                value = nested.get(key)
                if isinstance(value, list):
                    return [x for x in value if isinstance(x, dict)]
    return []


def _extract_otp(raw: str, code_pattern: Optional[str] = None) -> Optional[str]:
    """从邮件文本提取 OpenAI 6 位验证码，并避开常见误判。"""
    if not raw:
        return None

    for pat in (
        r'<span[^>]*>\s*(\d{6})\s*</span>',
        r'(?:code(?:\s*is)?|verification|one[-\s]*time|verify|验证码|驗證碼|代码)[^\d<>]{0,100}(\d{6})\b',
        r'(?:chatgpt|openai)[^\d<>]{0,100}(\d{6})\b',
    ):
        m = re.search(pat, raw, re.IGNORECASE | re.DOTALL)
        if m:
            return m.group(1)

    body_start = raw.find("\r\n\r\n")
    search_text = raw[body_start:] if body_start != -1 else raw
    search_text = re.sub(r"<[^>]+>", " ", search_text)
    search_text = re.sub(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", "", search_text)
    search_text = re.sub(r"m=\+\d+\.\d+", "", search_text)
    search_text = re.sub(r"\bt=\d+\b", "", search_text)

    pattern = code_pattern or r"(?<!#)(?<!\d)(\d{6})(?!\d)"
    m = re.search(pattern, search_text)
    if m:
        return m.group(1) if m.groups() else m.group(0)
    return None


def _to_bool(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


class CFTempEmailProvider:
    """Cloudflare Worker / 自建临时邮箱 provider。

    auth_mode 支持：
      - x-admin-auth：请求头 x-admin-auth: api_key
      - x-api-key：请求头 X-API-Key: api_key
      - bearer / authorization：请求头 Authorization: Bearer api_key
      - query-key：查询参数 key=api_key
      - none：不附加 api_key
    custom_auth 会写入 x-custom-auth，适配 cloudflare_temp_email 的 PASSWORDS。
    """

    def __init__(
        self,
        api_url: str,
        admin_token: str = "",
        domain: str = "",
        session=None,
        *,
        api_key: str = "",
        auth_mode: str = "x-admin-auth",
        custom_auth: str = "",
        accounts_path: str = "/admin/new_address",
        messages_path: str = "/admin/mails",
        domains_path: str = "/api/domains",
        token_path: str = "/api/token",
        random_subdomain: bool = False,
        code_pattern: str = "",
    ):
        if not api_url:
            raise ValueError("api_url 不能为空")
        if not domain:
            raise ValueError("domain 不能为空")
        self.api_url = api_url.rstrip("/")
        self.admin_token = admin_token or api_key
        self.api_key = api_key or admin_token
        self.auth_mode = (auth_mode or "none").strip().lower()
        self.custom_auth = custom_auth.strip()
        self.domain = domain.strip()
        self._mail_entries = _split_mail_list(self.domain)
        self._mail_index = 0
        self.accounts_path = _normalize_path(accounts_path, "/admin/new_address")
        self.messages_path = _normalize_path(messages_path, "/admin/mails")
        self.domains_path = _normalize_path(domains_path, "/api/domains")
        self.token_path = _normalize_path(token_path, "/api/token")
        self.random_subdomain = bool(random_subdomain)
        self.code_pattern = code_pattern or ""
        self._jwt: str = ""
        self._current_email: str = ""
        self._seen_mail_ids: set[str] = set()
        self._rng = random.Random()

        # 兼容 auth_flow 接口；不要被 Outlook fast-fail 分支识别为 outlook 池。
        self.last_persona = None
        self._outlook_creds = None
        self.outlook_exhausted = False

        if session is not None:
            self._session = session
        else:
            try:
                from curl_cffi.requests import Session as CffiSession
                self._session = CffiSession(impersonate="chrome136")
                self._session.trust_env = False
            except ImportError:
                self._session = None

    @classmethod
    def from_env(cls) -> "CFTempEmailProvider":
        api_url = os.getenv("SELFMAIL_API_URL") or os.getenv("CF_API_URL") or os.getenv("CLOUDFLARE_API_BASE") or ""
        domain = os.getenv("SELFMAIL_MAIL_LIST") or os.getenv("SELFMAIL_DOMAIN") or os.getenv("CF_DOMAIN") or os.getenv("DEFAULT_DOMAINS") or ""
        return cls(
            api_url=api_url,
            admin_token=os.getenv("SELFMAIL_ADMIN_TOKEN") or os.getenv("CF_ADMIN_TOKEN") or os.getenv("CLOUDFLARE_API_KEY") or "",
            domain=domain,
            auth_mode=os.getenv("SELFMAIL_AUTH_MODE") or os.getenv("CF_AUTH_MODE") or "none",
            custom_auth=os.getenv("SELFMAIL_CUSTOM_AUTH") or os.getenv("CF_CUSTOM_AUTH") or "",
            accounts_path=os.getenv("SELFMAIL_PATH_ACCOUNTS") or os.getenv("CF_PATH_ACCOUNTS") or "/admin/new_address",
            messages_path=os.getenv("SELFMAIL_PATH_MESSAGES") or os.getenv("CF_PATH_MESSAGES") or "/admin/mails",
            domains_path=os.getenv("SELFMAIL_PATH_DOMAINS") or os.getenv("CF_PATH_DOMAINS") or "/api/domains",
            token_path=os.getenv("SELFMAIL_PATH_TOKEN") or os.getenv("CF_PATH_TOKEN") or "/api/token",
            random_subdomain=_to_bool(os.getenv("SELFMAIL_RANDOM_SUBDOMAIN") or os.getenv("CF_RANDOM_SUBDOMAIN")),
            code_pattern=os.getenv("SELFMAIL_CODE_PATTERN") or "",
        )

    def _headers(self, *, content_type: bool = False, bearer_token: str = "") -> dict:
        headers = {"accept": "application/json, text/plain, */*"}
        if content_type:
            headers["content-type"] = "application/json"
        mode = self.auth_mode
        key = self.api_key
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"
        elif key:
            if mode == "x-api-key":
                headers["X-API-Key"] = key
            elif mode == "x-admin-auth":
                headers["x-admin-auth"] = key
            elif mode in ("bearer", "authorization"):
                headers["Authorization"] = f"Bearer {key}"
        if self.custom_auth:
            headers["x-custom-auth"] = self.custom_auth
        return headers

    def _auth_params(self, params: Optional[dict] = None) -> dict:
        merged = dict(params or {})
        if self.api_key and self.auth_mode == "query-key":
            merged["key"] = self.api_key
        return merged

    def _request(self, method: str, path: str, **kwargs):
        path = _normalize_path(path, "/")
        url = f"{self.api_url}{path}"
        m = method.upper()
        timeout = kwargs.get("timeout", 15)
        headers = dict(kwargs.get("headers") or self._headers(content_type=kwargs.get("json") is not None))
        json_body = kwargs.get("json")
        params = self._auth_params(kwargs.get("params"))

        if self._session is not None:
            try:
                if m == "GET":
                    return self._session.get(url, headers=headers, params=params, timeout=timeout)
                if json_body is not None:
                    return self._session.post(url, headers=headers, params=params, json=json_body, timeout=timeout)
                return self._session.post(url, headers=headers, params=params, timeout=timeout)
            except Exception as e:
                logger.warning(f"[cf_temp] curl_cffi 请求异常，回退 urllib: {e}")

        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        body = _json.dumps(json_body, separators=(",", ":")).encode() if json_body is not None else None
        req = urllib.request.Request(url, data=body, headers=headers, method=m)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read().decode("utf-8", errors="replace")
                return _UrllibResponse(r.status, text)
        except urllib.error.HTTPError as e:
            try:
                text = e.read().decode("utf-8", errors="replace")
            except Exception:
                text = ""
            return _UrllibResponse(e.code, text)

    @staticmethod
    def _parse_json(resp) -> Any:
        try:
            return resp.json() if callable(getattr(resp, "json", None)) else _json.loads(resp.text)
        except Exception:
            return {}

    def _next_mail_entry(self) -> str:
        if not self._mail_entries:
            raise RuntimeError("邮件列表为空：请填写域名或完整邮箱地址")
        item = self._mail_entries[self._mail_index % len(self._mail_entries)]
        self._mail_index += 1
        return item

    def create_mailbox(self) -> str:
        target = self._next_mail_entry()
        if "@" in target:
            self._jwt = ""
            self._current_email = target
            self._seen_mail_ids = set()
            logger.info(f"[cf_temp] 使用邮件列表账号: {target}")
            return target

        local = _gen_local_part(self._rng, length=10)
        if self.accounts_path.rstrip("/").lower() == "/admin/new_address":
            payload = {"enablePrefix": True, "name": local, "domain": target}
        else:
            payload = {"domain": target}
        if self.random_subdomain:
            payload["enableRandomSubdomain"] = True

        resp = self._request("POST", self.accounts_path, json=payload, timeout=15)
        status = int(getattr(resp, "status_code", 0) or 0)
        text = (getattr(resp, "text", "") or "")[:300]
        logger.info(f"[cf_temp] create path={self.accounts_path} status={status} resp={text}")
        if status < 200 or status >= 300:
            raise RuntimeError(f"自建邮箱 create_mailbox 失败: status={status} body={text}")

        data = self._parse_json(resp)
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            src = data["data"]
        else:
            src = data if isinstance(data, dict) else {}
        email = (src.get("email") or src.get("address") or src.get("mail") or "").strip()
        token = (src.get("token") or src.get("jwt") or src.get("dev_token") or "").strip()
        if not email:
            raise RuntimeError(f"自建邮箱创建响应缺 email/address 字段: {data}")

        self._jwt = token
        self._current_email = email
        self._seen_mail_ids = set()
        logger.info(f"[cf_temp] 创建邮箱: {email} jwt={'len='+str(len(token)) if token else 'NONE'}")
        return email

    def _get_mails(self, email: str) -> list[dict]:
        params = {"limit": 20, "offset": 0}
        headers = None
        if self.messages_path.rstrip("/").lower() == "/admin/mails":
            params["address"] = email
        elif self._jwt:
            headers = self._headers(bearer_token=self._jwt)
        resp = self._request("GET", self.messages_path, params=params, headers=headers, timeout=10)
        status = int(getattr(resp, "status_code", 0) or 0)
        if status < 200 or status >= 300:
            logger.debug(f"[cf_temp] {self.messages_path} 返回 {status}")
            return []
        return _pick_list_payload(self._parse_json(resp))

    def _get_detail(self, msg_id: str) -> dict:
        if not msg_id:
            return {}
        headers = self._headers(bearer_token=self._jwt) if self._jwt else None
        candidates = [f"/api/mail/{msg_id}", f"{self.messages_path.rstrip('/')}/{msg_id}"]
        for path in candidates:
            resp = self._request("GET", path, headers=headers, timeout=10)
            status = int(getattr(resp, "status_code", 0) or 0)
            if 200 <= status < 300:
                data = self._parse_json(resp)
                if isinstance(data, dict) and isinstance(data.get("data"), dict):
                    return data["data"]
                return data if isinstance(data, dict) else {}
        return {}

    @staticmethod
    def _mail_id(mail: dict) -> str:
        for key in ("id", "msgid", "mail_id", "message_id"):
            value = mail.get(key)
            if value is not None and str(value).strip():
                return str(value)
        return ""

    @staticmethod
    def _mail_text(mail: dict) -> tuple[str, str]:
        subject = str(mail.get("subject") or "")
        parts: list[str] = []
        for field in ("raw", "text", "content", "intro", "body", "snippet", "html"):
            value = mail.get(field)
            if isinstance(value, str) and value.strip():
                parts.append(value)
            elif isinstance(value, list):
                parts.extend(str(x) for x in value if str(x).strip())
        return subject, "\n".join(parts)

    def wait_for_otp(self, email_addr: str, timeout: int = 120, issued_after: Optional[float] = None) -> str:
        timeout = max(int(timeout), 60)
        deadline = time.time() + timeout
        logger.info(f"[cf_temp] 等待 OTP -> {email_addr} (timeout={timeout}s path={self.messages_path})")

        try:
            for m in self._get_mails(email_addr):
                mid = self._mail_id(m)
                if mid:
                    self._seen_mail_ids.add(mid)
        except Exception as e:
            logger.warning(f"[cf_temp] 初始邮件列表拉取异常: {e}")

        while time.time() < deadline:
            try:
                mails = self._get_mails(email_addr)
                for mail in reversed(mails):
                    mid = self._mail_id(mail)
                    if mid and mid in self._seen_mail_ids:
                        continue
                    if mid:
                        self._seen_mail_ids.add(mid)
                    subject, text = self._mail_text(mail)
                    if mid:
                        detail = self._get_detail(mid)
                        if detail:
                            d_subject, d_text = self._mail_text(detail)
                            subject = subject or d_subject
                            text = f"{text}\n{d_text}"
                    code = _extract_otp(f"{subject}\n{text}", self.code_pattern or None)
                    if code:
                        logger.info(f"[cf_temp] ✅ OTP={code} from mail id={mid or 'no-id'} subject={subject[:60]!r}")
                        return code
                    logger.debug(f"[cf_temp] mail id={mid or 'no-id'} 未匹配到 OTP subject={subject[:60]!r}")
            except Exception as e:
                logger.warning(f"[cf_temp] poll 异常 (吃掉重试): {e}")
            time.sleep(3)
        raise TimeoutError(f"自建邮箱 OTP timeout {timeout}s for {email_addr}")


class _UrllibResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text

    def json(self):
        return _json.loads(self.text or "{}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    provider = CFTempEmailProvider.from_env()
    email = provider.create_mailbox()
    print(f"创建邮箱: {email}")
    print("开始等待 OTP（120s）...")
    try:
        code = provider.wait_for_otp(email, timeout=120)
        print(f"OTP: {code}")
    except TimeoutError as e:
        print(f"超时: {e}")
        raise SystemExit(1)
