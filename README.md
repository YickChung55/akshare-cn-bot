# akshare-cn-bot

基于 **AKShare** 的 A 股与港股核心指数、场内 ETF 及可选 A 股自选个股监控与 Telegram 主动推送机器人，支持跌幅阈值告警及群内 `@Bot` / 指令实时查询快照。

---

## 一、 已测试跑通的功能

1. **多标的快照拉取**：
* **A 股指数**：上证指数（`000001`）、深证成指（`399001`）、科创50（`000688`）
* **港股指数**：恒生科技指数（`HSTECH`）
* **场内 ETF**：上证指数ETF富国（`510210`）、南方深证成份ETF（`159903`）、华夏科创50ETF（`588000`）、华夏恒生科技ETF（`513180`）
* **A 股个股扩展位**：预留 `A_SHARE_STOCKS` 列表，填入 6 位代码即可纳入拉取与预警


2. **数据源兼容性与容错处理（针对 AKShare 新版与东财网关抖动调优）**：
* 适配 AKShare `1.20.44+` 接口变更（如 `index_zh_spot_em`、`index_hk_spot_em`、`index_zh_daily_sina`）
* 默认优先走新浪行情/历史日线计算涨跌幅（`ENABLE_EM=0`），规避东方财富 `push2` 接口限流与 `502 Bad Gateway`，并在代码层面保留回退与 `ENABLE_EM=1` 开关


3. **Telegram 推送与交互**：
* 支持 `--once --test-tg` 连通性测试与单次快照推送
* 周期轮询检测跌幅阈值并推送告警（默认冷却 3600 秒防刷屏）：上证指数 `< -2.0%`、深证成指 `< -3.0%`、恒生科技 `< -3.0%`、科创50 `< -5.0%`（ETF 关联对应指数阈值）
* 独立监听线程响应群聊 `@Bot` 或 `/now`、`/status`、`行情` 等指令，即时返回最新行情快照


4. **`systemd` 守护托管**：
* 由 `systemd` 管理后台常驻、异常自动重启与开机自启



---

## 二、 VPS 环境配置记录

* **主机与系统**：Ubuntu VPS ，Python 3.14 环境（PEP 668 `externally-managed-environment` 受管）
* **虚拟环境**：
```bash
sudo apt update && sudo apt install -y python3-venv python3-full
python3 -m venv ~/akshare-venv
~/akshare-venv/bin/pip install --upgrade pip
~/akshare-venv/bin/pip install akshare pandas requests

```


* **BotFather 设置**：
* 关闭目标机器人的 **Group Privacy**（`Bot Settings -> Group Privacy -> Turn off`），并将机器人重新拉入群组或设为群管理员，确保群内普通 `@` 消息可送达
* 为不同机器人配置独立 Token 与群内区分标识（名称/头像/消息前缀）



---

## 三、 创建与修改的文件清单

| 路径 | 类型 | 说明 |
| --- | --- | --- |
| `~/akshare_alert_monitor.py` | 核心脚本 | 行情拉取、阈值判断、Telegram 主动告警及 `getUpdates` 指令监听线程 |
| `~/akshare_monitor.env` | 环境变量文件 | 存放 `TG_BOT_TOKEN`、`TG_CHAT_ID`、`POLL_INTERVAL_SECONDS`、`ALERT_COOLDOWN_SECONDS`、`ENABLE_EM` |
| `/etc/systemd/system/akshare-monitor.service` | 系统服务单元 | 配置 `User=ubuntu`、虚拟环境解释器路径、`EnvironmentFile` 与 `Restart=always` |
| `~/akshare-venv/` | Python 虚拟环境 | 隔离安装的 `akshare`、`pandas`、`requests` 及依赖包 |

---

## 四、 快速部署与运维命令

### 1. 准备配置与依赖

```bash
python3 -m venv ~/akshare-venv
~/akshare-venv/bin/pip install -r requirements.txt

```

创建环境变量文件 `~/akshare_monitor.env`：

```ini
TG_BOT_TOKEN=你的BotToken
TG_CHAT_ID=你的群组或会话ChatID
POLL_INTERVAL_SECONDS=60
ALERT_COOLDOWN_SECONDS=3600
ENABLE_EM=0

```

### 2. 单次测试与推送验证

```bash
set -a && source ~/akshare_monitor.env && set +a
~/akshare-venv/bin/python3 ~/akshare_alert_monitor.py --once --test-tg

```

### 3. 启用 `systemd` 后台服务

```bash
sudo tee /etc/systemd/system/akshare-monitor.service > /dev/null <<'EOF'
[Unit]
Description=AKShare A-Share & HK Index/ETF Alert Monitor
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu
EnvironmentFile=/home/ubuntu/akshare_monitor.env
ExecStart=/home/ubuntu/akshare-venv/bin/python3 /home/ubuntu/akshare_alert_monitor.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now akshare-monitor

```

### 4. 常用查看与重启命令

```bash
# 查看服务状态
sudo systemctl status akshare-monitor

# 查看完整实时日志（含中文）
journalctl -u akshare-monitor -a -f

# 修改脚本或自选股列表后重启
sudo systemctl restart akshare-monitor

```

---
