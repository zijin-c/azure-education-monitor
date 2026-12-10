# Azure Education 软件目录监测

在服务器上定期记录 Azure Education 门户里的产品名称、数量和增删。后台按纯 Server、带单组件两类组织账号，各账号保留自己的历史快照。配置 Telegram 后，目录增删和扫描失败都会发送通知，包括总数不变的产品替换。首次成功扫描为该账号建立基线。

## 一键部署

在 Ubuntu 或 Debian 服务器上运行：

```bash
git clone https://github.com/zijin-c/azure-education-monitor.git && cd azure-education-monitor && bash deploy.sh
```

脚本安装缺少的 Docker / Compose，构建含 Chromium 的镜像，并在首次运行时提示设置管理员密码。首次部署会选两个随机端口，分别用于免登录状态页和管理员后台，后续更新沿用。后台默认每 30 分钟扫描一次，可在登录后调整。完整步骤见 [服务器部署说明](部署到服务器.md)。

管理员添加 Azure 账号时填写密码，保存后由服务器的无头 Chromium 发起微软登录。若微软要求验证，按后台提示完成。密码和一次性验证码仅用于当次登录。每个账号的浏览器、登录会话和目录快照各自独立。管理员也可导入已有会话。运行数据在 `runtime/`。

## 扫描结果

免登录状态页按账号显示状态、最近一次成功扫描的产品清单，以及每次发现产品新增或移除的时间和明细。管理员后台还可查看账号邮箱和具体错误。每轮报告保存在 `runtime/results/`，快照保存在 `runtime/data/inventory/snapshots/`。目录不完整或授权失效时，保留上次成功的快照。账号类型是管理员配置的分组，采集始终以该账号可见的完整目录为准。
