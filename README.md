# Oracle Cloud 零信任纯监控抢机套件（多用户隔离 + 一键部署向导）

这是一套**彻底消除多账号同 IP 关联风控**的 Oracle Cloud 自动抢机方案：

- **Bot 控制端（`bot.py`）**：100% **纯监控 + 生成部署命令 + Telegram 通知中转**。
  - **不安装 `oci` SDK、不保存任何 OCI 私钥、0 次调用任何 Oracle API**；
  - 跳板机不需要持有 Telegram Bot Token（抢机成功时的 SSH 私钥/随机强密码经 Bot 内存直转给对应用户私聊，**不落盘**）。
- **跳板机端（`setup_wizard.py` + `deploy/quick_setup.sh`）**：
  - 用户自己在 OCI 开一台最低配 AMD 机，SSH 进去粘贴 **1 条命令**；
  - 中文交互向导自动完成：粘贴 `[DEFAULT]` 与 `.pem` → 校验指纹与 API 连通性 → 校验赠金 / 30 天试用期 → **自动建 VCN / 公网子网 / `0.0.0.0/0 -> IGW` 路由 / IPv4 全流量放行** → 选 Always Free 预设与登录方式 → 启动 `systemd`。
- **实时查询 + 低打扰通知策略**：
  - 每轮抢机（约 75~115 秒）向 Bot **静默同步**最新次数到缓存（**不发 Telegram 消息**），`/status` 主动查询即得实时进度，并驱动 75 分钟失联告警；
  - 每 **24 小时** 发送 **1 次** Telegram 运行汇报；
  - **抢机成功 / 429 长退避 / 致命错误 / 节点失联** 立即通知。

---

## 一、部署纯监控 Bot 服务器（支持自动 HTTPS 域名或公网 IP）

```bash
cd ~
git clone https://github.com/yueyingzxq/oci-autolaunch.git
cd ~/oci-autolaunch
chmod +x deploy/install_bot.sh

# 方式 A：交互式运行（输入已解析到本机的域名自动装 Caddy 配 HTTPS；直接回车走 IP 模式）
./deploy/install_bot.sh

# 方式 B：非交互指定域名
./deploy/install_bot.sh --domain oci.example.com

# 编辑填入 telegram.bot_token 和 admin_user_ids
nano bot_config.yaml && chmod 600 bot_config.yaml

# 启动服务并验证
sudo systemctl enable --now oci-bot
curl https://oci.example.com/health   # 或 http://<IP>:18765/health

# 日常一键拉取更新并自动重启 Bot 服务
bash ~/oci-autolaunch/deploy/update_bot.sh
```

> 启用 Caddy HTTPS 域名模式请放行 TCP `80` / `443`；IP 直连模式请放行 TCP `18765`。Bot 启动时会自动向 Telegram 注册按角色区分的 `/` 命令补全菜单（普通用户与管理员看到的命令列表不同）。

### Bot 常用命令（仅限私聊）
- `/myid` — 所有人可用，查看自己的 Telegram User ID
- `/grant <UserID> [备注]` / `/revoke <UserID>` / `/users` — *(仅管理员)* 动态授权/撤销好友
- `/new_node` — 新建抢机节点，获取专属一键部署命令（带 SHA-256 校验的 `agent_token`）
- `/status [节点名]` — 查看全部/单个节点进度、累计次数、429 次数、已完成（含规格+IP）与未完成目标
- `/nodes` — 查看节点、重置 Token/命令、移除节点并立即吊销旧 Token

---

## 二、用户自助部署跳板机（3 步）

1. 私聊 Bot 点 **`➕ 新建抢机节点`**，输入节点别名，复制返回的一键部署命令。
2. 在自己的 OCI 控制台开一台最低配 AMD Ubuntu 实例（如 `E4.Flex 1C1G` / `50G` 盘），SSH 进去粘贴执行该命令。
3. 按中文交互向导粘贴 `[DEFAULT]` 配置和 `.pem` 私钥、按数字选预设与登录方式，完成后即可关闭 SSH。

### 内置 Always Free 预设

| 预设 key | 说明 | 总配额 |
|----------|------|--------|
| `arm_amd_default` | `1×ARM(4C24G 150G) + 1×AMD(1C1G 50G)`（默认推荐） | 2 台 / 200 GB |
| `arm_only` | `1×ARM(4C24G 200G)` | 1 台 / 200 GB |
| `two_arm` | `2×ARM(2C12G 100G ×2)` | 2 台 / 200 GB |
| `two_amd` | `2×AMD Micro(1C1G 50G ×2)` | 2 台 / 100 GB |

*(也可以不经过 Bot，单独在服务器上运行 `oci_launcher.py` 直连你自己的 Telegram Bot Token。)*

---

## 三、本地单元测试

```bash
python -m pytest tests/ -v
```
