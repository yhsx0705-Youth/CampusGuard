# CampusGuard — 校园网无缝重连 · 宿舍定时自动打卡 · 桌面网速悬浮窗

一款轻量、安全、跨平台（**Windows / 华为电脑 / macOS**）的校园桌面守护工具，实测闲置 CPU 占用 `~0.0%`、内存占用约 `60MB`（不到浏览器单个标签页）。

## 核心功能

| 模块 | 核心能力 | 亮点 |
| --- | --- | --- |
| **校园网无缝重连** | 每 3 秒静默检测外网，断网自动重连 | 自动过滤 Clash/Meta TUN、VMware 等虚拟网卡，精准获取物理网卡 IP；自动抓取 Captive Portal 重定向；内置 **中南大学 Dr.COM / 通用 Dr.COM / 锐捷 ePortal / 深澜 Srun / 自定义 HTTP** 适配器 |
| **宿舍定时自动打卡** | 每晚 `20:00–23:30`（可改）自动执行，每日防重复 | 支持 **微信 PC 端纯自动 RPA**（适配 `#小程序://...` 短链）、**HTTP API 静默自动打卡**（免开微信）、**网页自动打开** 三种模式，链接随时可换 |
| **桌面网速与代理悬浮窗** | 实时显示上/下行网速 + 代理节点延迟（ms） | 自动防 TUN/VPN 双倍计数；延迟绿/黄/红分级显示；半透明置顶、自由拖拽并记忆位置 |

---

## 安全与隐私设计

- **源码零明文密码**：账号、密码、打卡 Token 绝不写入代码或明文 JSON 配置文件。
- **系统级原生加密**：
  - **Windows / 华为电脑**：使用原生 **Windows DPAPI** 加密存储于 `%LOCALAPPDATA%\CampusGuard\secrets.enc`（绑定当前系统账户，拷贝文件到其他电脑无法解密）。
  - **macOS**：使用原生 **macOS 钥匙串（Keychain）**。
- **日志自动脱敏**：运行日志自动遮蔽 `password`、`upass`、`token` 等敏感字段。

---

## 快速开始

### 1. 环境准备（Python 3.9+）
```bash
git clone https://github.com/yhsx0705-Youth/CampusGuard.git
cd CampusGuard
pip install -r requirements.txt

# Windows 强烈建议安装，用于微信 RPA 按按钮文字精准点击
pip install uiautomation
```

### 2. 首次配置账号密码与打卡链接
方式 A（命令行安全向导，密码输入不回显）：
```bash
python main.py --setup
```
方式 B（图形化界面）：直接启动软件后，点击悬浮窗右上角 **`⚙`**（或右键 → **打开设置中心**）填写并保存。

### 3. 启动运行
- **Windows / 华为电脑（推荐）**：直接双击 [`start_windows.vbs`](start_windows.vbs)（无黑框静默启动，桌面右下角即刻出现悬浮窗）。
- **macOS**：
  ```bash
  chmod +x start_macos.command
  open start_macos.command
  ```
- **终端启动 / 纯后台无界面模式**：
  ```bash
  python main.py             # 带桌面悬浮窗
  python main.py --headless  # 纯后台无悬浮窗
  ```

### 4. 设置开机静默自启
```bash
# 开启开机自启（Windows 写入启动目录 VBS；macOS 写入 LaunchAgents plist）
python main.py --install-autostart

# 取消开机自启
python main.py --uninstall-autostart
```

---

## 使用与测试指南

### 一、校园网无缝重连
1. 在设置中心「校园网自动重连」页填入账号、密码、运营商（配置项选 `cmcc` 移动 / `telecom` 电信 / `unicom` 联通 / `campus` 校园网，中南大学协议底层会自动映射为 `@cmccn` / `@telecomn` / `@unicomn`，并支持无 `n` 后缀自动兜底）。
2. 默认协议选择 `auto` 即可自动识别中南大学 Dr.COM、通用 Dr.COM、锐捷 ePortal、深澜 Srun；若学校网关特殊，可切换为 `custom_http` 填入抓包模板。
3. 立即测试一次认证：
   ```bash
   python main.py --login-now
   ```

### 二、宿舍每晚定时自动打卡（20:00–23:30）

#### 模式 A：微信小程序 PC 端纯自动 RPA（默认，适合 `#小程序://...` 短链）
- **前提条件**：电脑端微信保持**已登录**状态，且打卡时电脑**未锁屏**。
- **立即测试**：
  ```bash
  python main.py --checkin-now
  ```
  运行后请松开鼠标，脚本会自动唤起微信 → 搜索「文件传输助手」→ 发送小程序短链 → 点击打开小程序 → 自动识别并点击「平安打卡 / 立即打卡 / 提交」按钮 → 关闭小程序窗口。
- **坐标微调**：如果小程序使用自定义画布未暴露文字控件导致点击偏移，可在数据目录的 `config.local.json` 中调整 `checkin.wechat_rpa.relative_clicks`（窗口相对比例 `0.0 ~ 1.0`）。
- **macOS 权限提示**：首次运行需在「系统设置 → 隐私与安全性 → 辅助功能」中勾选允许终端/Python。

#### 模式 B：HTTP API 静默自动打卡（推荐用于强制 GPS 定位校验的小程序）
- 若学校打卡小程序在电脑端提示「定位失败 / 不在打卡范围内」，可通过抓包获取一次打卡接口 URL、请求头 Token 与宿舍经纬度 JSON Body，填入设置中心的「HTTP接口」与「接口Token（加密存储）」。
- 配置完成后，软件会在每晚 `20:00–23:30` 内随机时间点后台静默提交，**无需打开微信、锁屏也可运行**。

### 三、桌面网速与代理延迟悬浮窗
- **拖动**：左键按住悬浮窗任意位置拖动，松手自动记住坐标。
- **单点快捷操作**：
  - 点击 **`代理 XXms`**：立即重新探测代理节点延迟。
  - 点击 **`打卡 20:00` / `✓ 已打卡`**：查看今日状态或立即触发打卡。
  - 点击 **`⚙`** 或 **右键悬浮窗**：打开完整设置中心、手动重连校园网、标记今日已打卡或退出程序。

---

## 常见问题（FAQ）

- **Q：开着 Clash / Mihomo TUN 代理时，校园网重连或网速会受影响吗？**
  - A：不会。网速默认选择 `auto` 模式自动过滤虚拟 TUN 网卡防止双倍计数；校园网认证默认强制直连并提取真实物理网卡 IP。
- **Q：如何运行自动化测试验证安装是否正常？**
  - A：在项目根目录执行 `python -m unittest discover -s tests -v`（全部 16 项测试通过即代表环境完好）。

## License

[MIT License](LICENSE)
