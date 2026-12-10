# Azure Education 软件目录监测

在服务器上定期记录 Azure Education 门户里的产品名称、数量和增删。后台按纯 Server、带单组件两类组织账号，各账号保留自己的历史快照。任何目录增删都能触发 Telegram 通知，包括总数不变的替换。首次成功扫描为该账号建立基线。

## 一键部署

在 Ubuntu 或 Debian 服务器上运行：

```bash
git clone https://github.com/zijin-c/azure-education-monitor.git && cd azure-education-monitor && bash deploy.sh
```

脚本安装缺少的 Docker / Compose，构建含 Chromium 的镜像，并在首次运行时提示设置管理员密码。首次部署会选一个随机后台端口，后续更新沿用。后台默认每 30 分钟扫描一次，可在登录后调整。完整步骤见 [服务器部署说明](部署到服务器.md)。

管理员在本机正常登录 Azure，再从后台导入 Playwright 会话。扫描直接复用该会话，部署源码不含真实账号、密码、会话、管理员密钥或 Telegram Token。运行数据在 `runtime/`。

## 扫描结果

后台显示最新目录和最后一轮账号状态。每轮报告保存在 `runtime/results/`，快照保存在 `runtime/data/inventory/snapshots/`。目录不完整或授权失效时，保留上次成功的快照。账号类型是管理员配置的分组，采集始终以该账号可见的完整目录为准。
