# Oracle Cloud 低风控自动抢机服务 & 方案 B 多用户隔离 Telegram 控制 Bot

这是一个用于 Oracle Cloud Infrastructure (OCI) 的完整自动抢机套件，现已支持：

1. **单机 / 多目标串行队列抢机**（低频随机抖动、禁用 SDK 隐式重试、429 指数退避、抢完自停）。
2. **Always Free 额度预设与硬性护栏**：实时校验免费实例总数 `≤ 2`、ARM `≤ 4C24G`、AMD Micro `≤ 2`、总启动卷存储 `≤ 200 GB`。
3. **自动网络检查与 IPv4 全流量放行**：抢机前自动检查并在缺失时幂等补齐 VCN、公网子网、Internet Gateway、`0.0.0.0/0 -> IGW` 默认路由及安全列表 **IPv4 全部入站/出站放行规则**（保留已有规则）。
4. **灵活登录信息交付**：默认通过 Telegram `sendDocument` 回传目标机专属 SSH 私钥文件，可选 `cloud-init` 注入随机强密码（Telegram spoiler 折叠显示，明文密码不落盘）。
5. **自包含单层 gzip Cloud-Init 打包**：将运行时脚本压缩内嵌（低于 OCI `32 KB` 限制），带 `ERR` 异常捕获推送 Telegram。
6. **方案 B 多用户隔离 Telegram 控制 Bot (`bot.py`)**：
   - 按 Telegram User ID 彻底隔离存储（`bot_data/users/<user_id>/accounts/<账号别名>/`）；
   - **强制仅限私聊操作**，上传配置与 `.pem` 后尝试自动撤回敏感消息；
   - 管理员可在 Telegram 内用 `/grant`、`/revoke`、`/users` 动态授权朋友自助使用。

---

## 内置 Always Free 预设方案

| 预设 key | 说明 | 总配额 |
|----------|------|--------|
| `arm_amd_default` | `1×ARM(4C24G 150G) + 1×AMD(1C1G 50G)`（默认推荐） | 2 台 / 200 GB |
| `arm_only` | `1×ARM(4C24G 200G)` | 1 台 / 200 GB |
| `two_arm` | `2×ARM(2C12G 100G ×2)` | 2 台 / 200 GB |
| `two_amd` | `2×AMD Micro(1C1G 50G ×2)` | 2 台 / 100 GB |

---

## 方式一：单机直接部署（CLI）

```bash
cd ~/oci-auto-launcher
chmod +x deploy/install.sh
./deploy/install.sh

# 一键检查并补齐 VCN / 公网子网 / 0.0.0.0/0 路由 / IPv4 全流量放行
./.venv/bin/python oci_launcher.py --init-network

# 生成单机配置或套用 Always Free 多目标预设
./.venv/bin/python oci_launcher.py --discover --preset arm_amd_default --write-config config.yaml --force

# 填入 Telegram 配置后自检并启动
./.venv/bin/python oci_launcher.py -c config.yaml --test-tg
./.venv/bin/python oci_launcher.py -c config.yaml --check
sudo systemctl enable --now oci-launcher
sudo journalctl -u oci-launcher -f
```

---

## 方式二：部署方案 B 多用户隔离 Telegram 控制 Bot（`bot.py`）

将项目上传到你的常驻控制服务器后执行：

```bash
cd ~/oci-auto-launcher
chmod +x deploy/install_bot.sh
./deploy/install_bot.sh

# 编辑 bot_config.yaml，填入 telegram.bot_token 和你的 admin_user_ids
nano bot_config.yaml
chmod 600 bot_config.yaml

# 启动 Bot
sudo systemctl enable --now oci-bot
sudo journalctl -u oci-bot -f
```

### 使用者先决条件（自助准备 2 样东西）
1. 在 OCI 控制台 `My Profile -> Tokens and keys -> API keys -> Add API key -> Generate API key pair` 下载私钥 `.pem` 文件。
2. 复制弹窗给出的 `[DEFAULT]` 配置文本（含 `user` / `fingerprint` / `tenancy` / `region`）。
*(无需手动配 VCN/子网/防火墙，Bot 会在抢机前自动检查并配置好。)*

### Bot 常用指令

- `/myid` — 查看自己的 Telegram User ID（**所有人可用**，方便朋友发给管理员授权）
- `/grant <UserID> [备注]` — *(仅管理员)* 动态授权朋友自助使用
- `/revoke <UserID>` — *(仅管理员)* 撤销好友授权
- `/users` — *(仅管理员)* 查看管理员及已授权用户列表
- `/start` — 打开主菜单按钮与先决条件指引
- `/add_account` — 私聊添加个人隔离 OCI 账号（上传后尝试自动删除聊天中的敏感消息）
- `/accounts` — 管理个人账号、手动检查/初始化网络、查看实例或删除账号
- `/snipe` — 选账号 → 选预设 → 选登录方式 → 实时额度与网络预检 → 确认自动配网并拉起赠金 AMD 跳板机（结果、私钥、密码仅发回本人私聊）
- `/status [账号]` — **零 OCI 调用读取跳板机主动推送的本地缓存**，支持一键查询全部在抢账号或指定账号（详情页保留「手动查一次 OCI」按钮供老跳板机兜底）
- `/runners` — 查看并两步确认终结自己的临时跳板机（同步删除 50 GB 启动卷）
- `/instances [账号]` — 查看指定账号下的活动实例

### 启用零关联主动推送（推荐）
在 `bot_config.yaml` 添加以下配置，并在 Bot 服务器防火墙/安全组放行 `18765` 端口（或反代 HTTPS 域名）：
```yaml
report_server:
  enabled: true
  listen_host: "0.0.0.0"
  listen_port: 18765
  public_url: "http://<你的Bot服务器IP>:18765/report"
```
每台新拉起的跳板机都会分配专属随机 Token（服务端仅存 SHA-256 哈希，销毁跳板机时自动吊销），抢机过程中主动把次数、进度与已开好的免费机列表推回 Bot，**`/status` 对 OCI API 保持 0 请求**。

---

## 本地单元测试

```bash
python -m pytest tests/ -v
```
