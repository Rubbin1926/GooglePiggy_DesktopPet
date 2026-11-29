支持 **Ubuntu 22.04 / 24.04 LTS Desktop、x86_64、GNOME Xorg**。
安装脚本用系统 Python 创建项目虚拟环境 `.venv`。Ubuntu 22.04 使用 **Python 3.10**，24.04 使用 **Python 3.12**。

**需要 Xorg 会话。** 桌面终端运行 `echo "$XDG_SESSION_TYPE"` 应输出 `x11`；若为 `wayland`，请注销，在登录齿轮菜单选择 **Ubuntu on Xorg**。Wayland 暂不支持。

修复更新后 GNOME 应用列表中小猪图标丢失的问题。
修复任务列表误显示 Codex 后台辅助线程的问题。
改善拖动时的流畅度，并修正 Linux 测试版和同版本安装包的更新检查。
任务列表对齐标题与未读蓝点，支持右键标记单条结果已读，并清理因中断子任务残留的已读条目。
新增实验性物理属性，默认关闭，可在右键菜单启用并调节。支持拖甩、碰撞压缩反弹和双击摆正，开启后仍可正常偷吃、入睡和唤醒。

## 安装

下载附件中的压缩包与 `SHA256SUMS.txt`，在下载目录执行：

```sh
sha256sum -c SHA256SUMS.txt
mkdir -p GooglePiggy
tar -xzf GooglePiggy-0.6.0-linux-x86_64.tar.gz -C GooglePiggy
cd GooglePiggy
./setup-linux.sh
./start-linux.sh
```

首次安装需要联网。脚本通过 APT 补齐桌面库、中文字体和 `python3-venv`，这一步需要 sudo 权限。Python 依赖从 PyPI 安装到 `.venv`。

## 菜单、自启动与 Codex

- `./install-linux.sh --no-hooks`：登记应用菜单和自启动。
- `./install-linux.sh`：先安装 Codex，再登记联动；在 Codex 设置 → Hooks 或 CLI `/hooks` 中审核十二项 GooglePiggy Linux。
- `--no-autostart`：跳过自启动登记。移动程序目录后需重新登记。
- `./uninstall-linux.sh`：移除本项目入口、自启动和 Hook，保留用户状态与备份。

## 使用要点

- **小猪习性…** 新增偷吃概率滑块。忙完或被叫醒后，自动休息到点时默认有 50% 的机会偷吃完再睡。拖动滑块后点击 **保存** 应用。
- **审批方式**只决定人工审批出现在哪里：小猪允许/拒绝，或 Codex 原生审批加跳转提示。
  “帮我批准”和完全访问权限不额外弹小猪审批；`.toml` 遵循 Codex 最终规则，需要人工时按上述方式分流，拒绝结果保留。
- **任务列表**在悬停时显示实时任务状态，采用连续柔粉渐变。多任务以细标记和字重区分当前项。列表过滤 Codex 自动审批生成的 Guardian review 会话。
- **外观…**：对话框和任务框可分别一键恢复小猪色，保留各自的大小和间距。
- **拖到四边隐藏**，点击完整尾巴或周围区域唤回；位置适配实际工作区、Dock 和面板。
- 保留多聊天、子代理、拖拽、压缩上下文动画、完成提醒和外观设置。

## 更新、源码与许可

系统 Python 版通过 Releases 或 Git 手动更新；测试版不触发自动升级。更新前退出桌宠并备份旧目录，新目录运行 `./setup-linux.sh` 和 `./install-linux.sh`，用户状态保留。
源码使用同一安装步骤；`./build-linux.sh` 可重新打包，无需额外解释器。

代码遵循原仓库 MIT License，素材和依赖许可随包说明。
详细安装、依赖与验收范围见 [README-LINUX.md](https://github.com/Rubbin1926/GooglePiggy_DesktopPet/blob/linux-port/README-LINUX.md)。
