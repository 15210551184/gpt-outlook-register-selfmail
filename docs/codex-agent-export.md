# Codex Agent auth.json 留存与导出

注册流程拿到 Agent Identity 凭证后，会自动在本地留存一份 Codex CLI 可用的 `auth.json` 内容。

## 保存位置

- WebUI 和命令行注册都会写入：`data/codex_auth/<email>.auth.json`
- 同一邮箱再次注册会覆盖同名文件。
- 注册结果库的 `extra_json` 会同步保存 `codex_auth_json` 和 `codex_auth_path`，便于后续查看和导出。

## WebUI 导出

进入“注册结果”后点击账号的“查看凭证”，如果该账号有 Agent Identity 信息，会显示“导出 auth.json”按钮。
点击后会下载 `auth.json`，同时复制同样内容到剪贴板。

## 面板导出

SUB2API 导出检测到 Agent Identity 后，会优先使用已留存的 `codex_auth_json`，再走 `import/codex-session` 导入。

点击“测试 SUB2API 连通性”或开始注册时，会先自动保存当前自动导出配置，避免表单已填写但后台仍读取旧配置。
