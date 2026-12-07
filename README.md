# CampusGuard — 校园网掉认证无缝重连 · 桌面网速与代理延迟悬浮窗

一款轻量、安全、跨平台（**Windows / 华为电脑 / macOS**）的校园网桌面守护工具，实测闲置 CPU 占用 `~0.0%`、内存占用约 `60MB`（不到浏览器单个标签页）。

## 核心功能

| 模块 | 核心能力 | 亮点 |
| --- | --- | --- |
| **校园网掉认证无缝重连** | 每 3 秒静默检测外网连通性，掉认证自动重连（内置 2 次防抖避免误判） | 自动过滤 Clash/Meta TUN、VMware 等虚拟网卡，精准获取物理网卡 IP；自动抓取 Captive Portal 重定向；内置 **中南大学 Dr.COM（自动映射 `@cmccn`/`@telecomn`/`@unicomn` + 无 `n` 兜底）/ 通用 Dr.COM / 锐捷 ePortal / 深澜 Srun / 自定义 HTTP**；不锁定 Wi-Fi，切换手机热点/家用 Wi-Fi 完全不受影响 |
| **桌面网速与代理延迟悬浮窗** | 实时显示上/下行网速 + 代理节点端到端真实延迟（ms） | 自动防 TUN/VPN 双倍计数；延迟绿/黄/红分级显示；支持**靠边自动隐藏（鼠标悬停滑出）**、**双击切换极简单行迷你条**、**一键取消置顶**，完全不遮挡桌面与游戏 |

---

## 安全与隐私设计

- **源码零明文密码**：账号、密码绝不写入代码或明文 JSON 配置文件。
- **系统级原生加密**：
  - **Windows / 华为电脑**：使用原生 **Windows DPAPI** 加密存储于 `%LOCALAPPDATA%\CampusGuard\secrets.enc`（绑定当前系统账户，拷贝文件到其他电脑无法解密）。
  - **macOS**：使用原生 **macOS 钥匙串（Keychain）**。
- **日志自动脱敏**：运行日志自动遮蔽 `password`、`upass`、`token` 等敏感字段。

---

## 中南大学同学 30 秒开箱教程

1. **安装依赖（Python 3.9+）**：
   ```bash
   git clone https://github.com/yhsx0705-Youth/CampusGuard.git
   cd CampusGuard
   pip install -r requirements.txt
   ```
2. **双击启动**：
   - **Windows / 华为电脑**：直接双击 [`start_windows.vbs`](start_windows.vbs)（无黑框静默启动，屏幕右上角即刻出现迷你悬浮窗）。
   - **macOS**：执行 `chmod +x start_macos.command && open start_macos.command`。
3. **只填 3 个信息**：点悬浮窗右上角 **`⚙`**（或右键 → **打开设置中心**）：
   - 填入你的 **学号、校园网密码、选择运营商**（`cmcc` 移动 / `telecom` 电信 / `unicom` 联通 / `campus` 校园网）。
   - **「认证网关地址」保持默认即可**（对应浏览器登录页 `https://portal.csu.edu.cn/a79.htm` 的后台认证接口；即使粘贴 `a79.htm` 也会自动识别映射）。
   - 点 **「保存并生效」**，完成！

---

## 常用命令行操作

```bash
# 交互式安全配置校园网账号密码（输入不回显）
python main.py --setup

# 立即测试一次校园网认证
python main.py --login-now

# 纯后台无悬浮窗模式
python main.py --headless

# 一键设置 / 取消开机静默自启（Windows / macOS）
python main.py --install-autostart
python main.py --uninstall-autostart

# 运行单元测试验证环境
python -m unittest discover -s tests -v
```

---

## 悬浮窗防遮挡与快捷操作

- **自动贴边隐藏**：将悬浮窗拖到屏幕 **上边缘 / 左边缘 / 右边缘**，鼠标移开 1 秒后自动缩进边缘，鼠标移上去立刻滑出。
- **极简单行迷你条**：**双击悬浮窗**（或右键菜单）一键切换为超薄单行网速条。
- **不遮挡窗口**：右键 → **切换始终置顶 / 不遮挡窗口**，看视频或全屏打游戏零干扰。
- **快捷测速**：直接单击悬浮窗上的 **`代理 XXms`** 即可立即重新探测代理延迟。

## 常见问题（FAQ）

- **Q：换连手机热点或家里 Wi-Fi 会被拉回校园网吗？**
  - A：不会。本工具从不修改或锁定系统 Wi-Fi；连上可正常上网的热点或家庭 Wi-Fi 后自动安静待机，只显示实时网速。
- **Q：开着 Clash / Meta TUN 代理时，为什么悬浮窗延迟比 VPN 客户端显示的高？**
  - A：VPN 客户端通常只测到国内中转入口的 TCP 延迟，而本工具测的是访问 `gstatic.com/generate_204` 的真实端到端全链路延迟，更能反映打开海外网页的真实流畅度。建议在代理规则中将 `portal.csu.edu.cn` 设为直连（`DIRECT`），确保开代理掉认证也能秒连。

## License

[MIT License](LICENSE)
