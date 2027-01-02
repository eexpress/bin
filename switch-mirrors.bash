#!/usr/bin/env bash
# 新系统换源（执行一次即可）
#   dnf：Fedora 官方仓库 + RPM Fusion → 中科大 USTC
#   flatpak：flathub → 上海交大 SJTU
#
# 用法：sudo bash switch-mirrors.bash
#
# 说明
#   - Fedora 45 起发行版仓库文件在 /usr/share/dnf5/repos.d，用户/第三方源在 /etc/yum.repos.d
#   - 中科大没有 fedora-cisco-openh264 和 fedora-updates-testing 的镜像，这两个保持官方不动
#   - 中科大也没有可用的 flathub 入口（/flathub/summary 已 404），所以 flatpak 走交大
#   - fedora-repos / rpmfusion-*-release 包升级会把仓库文件覆盖回官方，重跑本脚本即可

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
	echo "需要 root 权限：sudo bash $0" >&2
	exit 1
fi

USTC_FEDORA="https://mirrors.ustc.edu.cn/fedora"
USTC_RPMFUSION="https://mirrors.ustc.edu.cn/rpmfusion"
SJTU_FLATHUB="https://mirror.sjtu.edu.cn/flathub"
VR=$(rpm -E %fedora)

# ---------- 1. Fedora 官方仓库 ----------
shopt -s nullglob
repos=(/usr/share/dnf5/repos.d/fedora*.repo /etc/yum.repos.d/fedora*.repo)
if (( ${#repos[@]} == 0 )); then
	echo "错误：/usr/share/dnf5/repos.d 和 /etc/yum.repos.d 下都没有 fedora*.repo" >&2
	exit 1
fi

for f in "${repos[@]}"; do
	case "$f" in
		*cisco*)   echo "跳过 $(basename "$f")：中科大无 openh264 镜像"; continue ;;
		*testing*) echo "跳过 $(basename "$f")：中科大无 updates-testing 镜像"; continue ;;
	esac
	# 注释 metalink，逼 dnf 走 baseurl
	sed -i 's|^metalink=|#metalink=|' "$f"
	# 占位/官方 baseurl 统一指到中科大，后面的路径（releases / updates/...）保持不变
	# 用 , 做分隔符：模式里含 | 和 #，没法拿来当分隔
	sed -i -E "s,^#?baseurl=https?://(download\.example/pub/fedora/linux|dl\.fedoraproject\.org/pub/fedora/linux|mirrors\.ustc\.edu\.cn/fedora),baseurl=${USTC_FEDORA}," "$f"
	if ! grep -q '^baseurl=' "$f"; then
		# 认不出的写法：把 metalink 还回去，保证仓库至少能用官方源
		sed -i 's|^#metalink=|metalink=|' "$f"
		echo "警告：$f 里没找到可替换的 baseurl，已回退为官方 metalink" >&2
	fi
	echo "已切换 $(basename "$f")"
done
shopt -u nullglob

# ---------- 2. RPM Fusion ----------
if ! rpm -q "rpmfusion-free-release-${VR}" >/dev/null 2>&1; then
	echo "安装 RPM Fusion release 包（从中科大下载）"
	dnf install -y \
		"${USTC_RPMFUSION}/free/fedora/rpmfusion-free-release-${VR}.noarch.rpm" \
		"${USTC_RPMFUSION}/nonfree/fedora/rpmfusion-nonfree-release-${VR}.noarch.rpm"
else
	echo "RPM Fusion release 已安装，跳过下载"
fi

shopt -s nullglob
rfrepos=(/etc/yum.repos.d/rpmfusion*.repo /usr/share/dnf5/repos.d/rpmfusion*.repo)
if (( ${#rfrepos[@]} == 0 )); then
	echo "错误：没有 rpmfusion*.repo，release 包没装上" >&2
	exit 1
fi
for f in "${rfrepos[@]}"; do
	sed -i 's|^metalink=|#metalink=|' "$f"
	# releases 用 /releases/$releasever/Everything/$basearch/os，updates 用 /updates/$releasever/$basearch
	# 中科大与 download1 的目录结构一致，只换主机名部分即可
	sed -i -E "s|^#?baseurl=https?://download1\.rpmfusion\.org|baseurl=${USTC_RPMFUSION}|" "$f"
	echo "已切换 $(basename "$f")"
done
shopt -u nullglob

# ---------- 3. Flatpak：flathub → 上海交大 ----------
if ! flatpak remotes --columns=name 2>/dev/null | grep -qx flathub; then
	# 首次添加用官方 .flatpakrepo，保留官方 GPG 定义
	flatpak remote-add --if-not-exists --system flathub https://dl.flathub.org/repo/flathub.flatpakrepo
fi
flatpak remote-modify --system flathub --url="$SJTU_FLATHUB"
flatpak remote-modify --system --enable flathub
# 若调用者的普通用户也装过 flathub（--user），一并改掉
if [[ -n "${SUDO_USER:-}" ]] && su - "$SUDO_USER" -c 'flatpak remotes --user --columns=name 2>/dev/null | grep -qx flathub'; then
	su - "$SUDO_USER" -c "flatpak remote-modify --user flathub --url=${SJTU_FLATHUB} && flatpak remote-modify --user --enable flathub"
	echo "已同步修改 ${SUDO_USER} 的用户级 flathub"
fi
echo "flatpak flathub → ${SJTU_FLATHUB}"

# ---------- 4. 刷新元数据并汇总 ----------
echo "===== 刷新 dnf 元数据 ====="
dnf makecache --refresh

echo "===== 结果 ====="
dnf repolist
flatpak remotes --show-details 2>/dev/null | cut -f1-3
