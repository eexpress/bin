#!/usr/bin/env python3
# 两个文件/一段 diff -> 并排 HTML（基于 difflib，修掉了三个毛病）
#   1. 不再把 '\n' '\t' 变成怪字符：原样 strip 掉换行，制表符按 4 列展开成真空格
#   2. 底部 Legends 图例整块去掉（_legend 置空）
#   3. 去掉 f / n / t 那三条跳转链接列，行内只剩「行号 + 代码」
# 用法:
#   python3 difflib2html.py a.js b.js        # 对比两个文件
#   git diff | python3 difflib2html.py       # 吃现成 diff 文本（解析成左右两侧）
#   -n 10   上下文行数，默认 5
#   --dark  深色主题
# 输出 /tmp/diff.html 并自动开浏览器

import sys, re, os, html, difflib, webbrowser, subprocess

OUT = "/tmp/diff.html"

LIGHT = """
body { margin:0; padding:10px 14px; background:#fff; color:#222; overflow-x:auto;
       font:13px/1.45 Menlo,Consolas,"DejaVu Sans Mono","Noto Sans Mono CJK SC",monospace; }
table.diff { border-collapse:collapse; }
td { padding:0 6px; vertical-align:top; white-space:pre; }
td.diff_header { text-align:right; color:#9a9a9a; background:#f4f4f4; padding:0 8px;
                 user-select:none; border-right:1px solid #e6e6e6; }
th.diff_header { background:#ececec; color:#333; text-align:left; padding:5px 8px;
                 border-bottom:1px solid #d8d8d8; font-weight:600; }
.diff_add { background:#d9f2d9; }
.diff_chg { background:#fdf1a4; }
.diff_sub { background:#fadada; }
"""

DARK = """
body { margin:0; padding:10px 14px; background:#1b1b1b; color:#c8c8c8; overflow-x:auto;
       font:13px/1.45 Menlo,Consolas,"DejaVu Sans Mono","Noto Sans Mono CJK SC",monospace; }
table.diff { border-collapse:collapse; }
td { padding:0 6px; vertical-align:top; white-space:pre; }
td.diff_header { text-align:right; color:#5f5f5f; background:#232323; padding:0 8px;
                 user-select:none; border-right:1px solid #2e2e2e; }
th.diff_header { background:#262626; color:#e0c080; text-align:left; padding:5px 8px;
                 border-bottom:1px solid #333; font-weight:600; }
.diff_add { background:#17351a; color:#8ee08e; }
.diff_chg { background:#3a3416; color:#f0d97a; }
.diff_sub { background:#3a1a1a; color:#f09a9a; }
"""


def load(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return [l.rstrip("\r\n").expandtabs(4) for l in f]


def from_diff_text(text):
    """把一段 unified diff 还原成左右两个文件的行列表（够用即可）"""
    fa = fb = ("a", "b")
    old, new = [], []
    for line in text.splitlines():
        if line.startswith("--- "):
            fa = line[4:].strip(); continue
        if line.startswith("+++ "):
            fb = line[4:].strip(); continue
        if line.startswith("@@"):
            try:
                seg = line.split("@@")[1].split()
                old.append(None); new.append(None)   # 占位，交给 difflib 断点
            except Exception:
                pass
            continue
        if line.startswith("+++") or line.startswith("index ") or line.startswith("diff --git"):
            continue
        if line.startswith("-"):
            old.append(line[1:])
        elif line.startswith("+"):
            new.append(line[1:])
        elif line.startswith(" "):
            old.append(line[1:]); new.append(line[1:])
    return [x for x in old if x is not None], [x for x in new if x is not None], fa, fb


def build(a, b, fa, fb, ctx, dark):
    d = difflib.HtmlDiff(tabsize=4)
    d._legend = ""                      # 干掉 Legends
    doc = d.make_file(a, b, fromdesc=fa, todesc=fb, context=True, numlines=ctx)

    # 干掉 f / n / t 跳转列
    doc = re.sub(r'<td class="diff_next"[^>]*>.*?</td>', "", doc, flags=re.S)
    doc = doc.replace('<th class="diff_next"><br /></th>', "")

    # 换成自己的样式
    css = DARK if dark else LIGHT
    doc = re.sub(r'<style type="text/css">.*?</style>',
                 "<style>%s</style>" % css, doc, flags=re.S)
    return doc


def main():
    argv, ctx, dark, files = sys.argv[1:], 5, False, []
    i = 0
    while i < len(argv):
        if argv[i] == "-n" and i + 1 < len(argv):
            ctx = int(argv[i + 1]); i += 2
        elif argv[i] == "--dark":
            dark = True; i += 1
        else:
            files.append(argv[i]); i += 1

    if len(files) == 2:
        a, b, fa, fb = load(files[0]), load(files[1]), files[0], files[1]
    elif not sys.stdin.isatty():
        a, b, fa, fb = from_diff_text(sys.stdin.read())
    else:
        raise SystemExit(__doc__ or "用法: python3 difflib2html.py old new")

    with open(OUT, "w", encoding="utf-8") as f:
        f.write(build(a, b, fa, fb, ctx, dark))
    print(OUT)
    webbrowser.open("file://" + OUT)


if __name__ == "__main__":
    main()