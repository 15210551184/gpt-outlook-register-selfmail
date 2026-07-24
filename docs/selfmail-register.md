# Inbucket 自建邮箱注册版使用说明

## 入口

项目目录：`D:\work_project\AI_work\临时测试项目聚合\gpt-outlook-register-selfmail`

WebUI：

```powershell
cd "D:\work_project\AI_work\临时测试项目聚合\gpt-outlook-register-selfmail"
python start_webui.py
```

访问：`http://127.0.0.1:8765/`

## WebUI 配置

进入「邮箱配置」Tab：

1. 邮箱来源选择 `Inbucket 自建域名邮箱`
2. `Inbucket 地址` 填你的 Inbucket Web/API 地址，例如 `http://127.0.0.1:9000`
3. `邮件列表 / 域名列表` 支持两种：
   - 完整邮箱：`a@example.com`，注册时直接使用这个邮箱
   - 域名：`example.com`，注册时自动生成随机邮箱，如 `x7ab9k@example.com`
4. `Mailbox 命名` 默认选 `local`。只有 Inbucket 服务端改了 `INBUCKET_MAILBOXNAMING` 时才需要改成 `full` 或 `domain`。

## 命令行入口

```powershell
cd "D:\work_project\AI_work\临时测试项目聚合\gpt-outlook-register-selfmail"
$env:INBUCKET_API_BASE="http://127.0.0.1:9000"
$env:INBUCKET_MAIL_LIST="a@example.com,b@example.com"
$env:INBUCKET_MAILBOX_NAMING="local"
$env:PROXY="socks5://user:pass@host:port"
python register_selfmail.py
```

## API 逻辑

使用 Inbucket REST API：

- 列表：`GET /api/v1/mailbox/{mailbox}`
- 详情：`GET /api/v1/mailbox/{mailbox}/{id}`

默认 `mailbox=邮箱 @ 前面的 local-part`，例如 `a@example.com` 对应 `/api/v1/mailbox/a`。

## 测试

只测 Inbucket 连接：

```powershell
python mail_inbucket.py
```

完整注册：

```powershell
python register_selfmail.py
```
## 自动跑号池

邮箱来源选择 `Inbucket 自建域名邮箱` 后，自动跑号池不会再等待 Outlook 号池；每个 worker 会直接用 Inbucket 配置生成/选择邮箱并进入注册流程。
