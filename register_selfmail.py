#!/usr/bin/env python3
"""纯协议 ChatGPT 注册（自建邮箱版）。

邮箱由自建临时邮箱 API 创建并收取 OpenAI 邮箱 OTP。默认适配
cloudflare_temp_email：
  POST /admin/new_address
  GET  /admin/mails?address=<email>

最小环境变量：
  SELFMAIL_API_URL       Worker/API 地址，例如 https://mail.example.com
  INBUCKET_MAIL_LIST    邮件列表/域名列表，例如 a@example.com,b@example.com
  SELFMAIL_DOMAIN        兼容旧变量，可填邮件列表/域名列表
  PROXY                  OpenAI 注册出口代理，可选

兼容 grokRegister-cpa 风格变量：
  SELFMAIL_AUTH_MODE        x-admin-auth / x-api-key / bearer / query-key / none
  SELFMAIL_CUSTOM_AUTH      写入 x-custom-auth，适配 PASSWORDS
  SELFMAIL_PATH_ACCOUNTS    默认 /admin/new_address，可设 /api/new_address
  SELFMAIL_PATH_MESSAGES    默认 /admin/mails，可设 /api/mails
  SELFMAIL_RANDOM_SUBDOMAIN 1/0
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config import Config  # noqa: E402
from mail_inbucket import InbucketMailProvider  # noqa: E402
from auth_flow import AuthFlow  # noqa: E402
from codex_agent import save_auth_json_copy  # noqa: E402

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)


def main():
    cfg = Config()
    cfg.proxy = os.environ.get("PROXY") or None

    mail = InbucketMailProvider.from_env()
    flow = AuthFlow(cfg)
    logger.info("[auth_flow] run_register 启动 (纯协议 + Inbucket 自建邮箱) ...")

    partial = False
    try:
        result = flow.run_register(mail)
        d = result.to_dict()
    except RuntimeError as e:
        d = flow.result.to_dict()
        if d.get("access_token") or d.get("refresh_token") or d.get("session_token"):
            partial = True
            logger.warning(f"[register_selfmail] 流程异常: {e}")
            logger.warning("[register_selfmail] 但已拿到部分凭证，继续保存")
        else:
            raise

    logger.info(
        f"[register_selfmail] 完成 email={d.get('email')} "
        f"access_token=len{len(d.get('access_token') or '')} "
        f"refresh_token=len{len(d.get('refresh_token') or '')} "
        f"session_token=len{len(d.get('session_token') or '')}"
    )
    out = ROOT / f"account_{d.get('email')}.json"
    out.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(f"[register_selfmail] 已保存: {out}")
    try:
        copied = save_auth_json_copy(d)
        logger.info(f"[register_selfmail] Codex auth json 已复制: {copied}")
    except Exception as e:
        logger.warning(f"[register_selfmail] 复制 Codex auth json 失败: {e}")
    if partial:
        sys.exit(10)


if __name__ == "__main__":
    main()
