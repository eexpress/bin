#!/usr/bin/env bash
# Fedora 45 新装初始化（执行一次）
set -uo pipefail

# ---------- 1. 主机名 ----------
# 本地活跃 admin 会话下 polkit 免密
hostnamectl set-hostname eexpss-fedora

# ---------- 2. 先用官方源卸载不需要的软件 ----------
# 放在改源之前：官方源此时速度最好，且卸载不依赖 rpmfusion
sudo dnf remove -y 'libreoffice*' ffmpeg-free

# ---------- 3. Fedora 官方源 → 中科大（F45 格式） ----------
# F45 起发行版仓库配置搬到 /usr/share/dnf5/repos.d，/etc/yum.repos.d 只剩用户自己的
# nullglob：通配符没匹配到就展开为空，避免把带 * 的字面量传给 sed
shopt -s nullglob
repos=(/usr/share/dnf5/repos.d/fedora*.repo /etc/yum.repos.d/fedora*.repo)
if (( ${#repos[@]} == 0 )); then
  echo "错误：两个目录下都没有 fedora*.repo，退出"
  exit 1
fi
for f in "${repos[@]}"; do
  # 跳过 cisco 仓库，中科大没有镜像
  case "$f" in *cisco*) continue ;; esac
  # 注释 metalink，逼迫 dnf 用 baseurl（改仓库文件必须 root）
  sudo sed -i 's|^metalink=|#metalink=|g' "$f"
  # 放开 download.example 占位行并指向中科大
  # 必须用 -E：BRE 里 https? 是字面量，不会匹配；-E 下 ? 才表示"可选 s"
  sudo sed -i -E 's|^#baseurl=https?://download\.example/pub/fedora/linux|baseurl=https://mirrors.ustc.edu.cn/fedora|g' "$f"
done
shopt -u nullglob

# ---------- 4. RPM Fusion（走中科大） ----------
VR=$(rpm -E %fedora)   # 系统大版本号，如 45
# release 包直接从中科大镜像下载安装
sudo dnf install -y "https://mirrors.ustc.edu.cn/rpmfusion/free/fedora/rpmfusion-free-release-${VR}.noarch.rpm"
sudo dnf install -y "https://mirrors.ustc.edu.cn/rpmfusion/nonfree/fedora/rpmfusion-nonfree-release-${VR}.noarch.rpm"

# rpmfusion 是第三方包，落到 /etc 还是 /usr 不确定，两处都扫
shopt -s nullglob
rfrepos=(/etc/yum.repos.d/rpmfusion*.repo /usr/share/dnf5/repos.d/rpmfusion*.repo)
if (( ${#rfrepos[@]} == 0 )); then
  echo "错误：没有 rpmfusion*.repo，release 包没装上，退出"
  exit 1
fi
for f in "${rfrepos[@]}"; do
  # 注释 metalink
  sudo sed -i 's|^metalink=|#metalink=|g' "$f"
  # 注释行和已生效的 baseurl 一并换成中科大（#? 覆盖两种状态）
  sudo sed -i -E 's|^#?baseurl=https?://download1\.rpmfusion\.org|baseurl=https://mirrors.ustc.edu.cn/rpmfusion|g' "$f"
done
shopt -u nullglob

# 改完源强制刷新元数据
sudo dnf makecache --refresh

# ---------- 5. 解码与工具 ----------
# RPM Fusion 的 GStreamer 解码器，覆盖 H.264/H.265
sudo dnf install -y --skip-unavailable gstreamer1-plugins-ugly gstreamer1-plugins-bad-free-extras
sudo dnf install -y --skip-unavailable --allowerasing ffmpeg gnome-tweaks perl-File-Find micro gnome-extensions-app gitg

# ---------- 6. Flatpak：flathub 走中科大缓存 ----------
# 没有 flathub 就先加，用官方 .flatpakrepo 定义（GPG 校验照旧）
if ! flatpak remotes --columns=name 2>/dev/null | grep -qx flathub; then
  sudo flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
fi
# 域名是 mirrors（带 s），mirror.ustc.edu.cn 不存在
sudo flatpak remote-modify flathub --url=https://mirrors.ustc.edu.cn/flathub
# 万一是被 --disable 过的状态，恢复启用；正常情况无副作用
sudo flatpak remote-modify --enable flathub

# ---------- 7. GNOME 标题栏与快捷键 ----------
# 窗口置底
gsettings set org.gnome.desktop.wm.preferences action-right-click-titlebar 'lower'
gsettings set org.gnome.desktop.wm.keybindings lower "['<Super>Page_Down']"
# GTK 主选区中键粘贴
gsettings set org.gnome.desktop.interface gtk-enable-primary-paste true

# ---------- 8. 字体与光标 ----------
# ~/.local/share/fonts 和 icons 是指向 ~/bin/config 的软链接，才说明字体/图标是按自己方式挂的
if [ -L "$HOME/.local/share/fonts" ] && [ -L "$HOME/.local/share/icons" ]; then
	gsettings set org.gnome.desktop.interface monospace-font-name 'Fira Mono 11'
	gsettings set org.gnome.desktop.interface font-name '霞鹜文楷 Bold 11'
	gsettings set org.gnome.desktop.interface cursor-themes 'Bibata-Modern-Amber'
fi
