"""把 pluginmaster.json 里各插件的 DownloadCount 换成真实下载量（GitHub Actions 定时跑，也可以本地跑）。

- 只处理下载地址是 GitHub Release 资源的插件（https://github.com/<owner>/<repo>/releases/latest/download/<文件> 或
  .../releases/download/<标签>/<文件>）：把这个仓库所有 Release 里同名文件的 download_count 加起来
  （Dalamud 每次安装、更新都会下载一次，所以是安装 + 更新的总次数）；LastUpdate 换成最新一个带这个文件的 Release 的发布时间。
- raw.githubusercontent.com 之类的原始文件链接 GitHub 不统计下载，这类插件保持原样。
- MIRRORED 里的插件由别人的仓库发布：对方最新 Release 的版本号更高时，跟着改 AssemblyVersion、API 等级和 Changelog。
- FOLLOWED 里的插件有自己的库链，新版本由对方自动发布：对方版本更高时，把版本号、API 等级和带版本号的下载地址一起换掉。
  下载地址和版本号总是同一版，不会出现“下载到的版本和库链写的对不上”而装不上。
- 只按文本替换这几个字段，不重新排版整个文件（其他插件、缩进、换行都不动）；写之前校验 JSON。

用法：python update_download_counts.py [pluginmaster.json] [--dry-run] [--follow-only]
--follow-only：只看 FOLLOWED 有没有新版本，不更新下载量（每小时跑一次，没有新版本就不产生提交）。
环境变量 GITHUB_TOKEN（可选）：带上可以避开匿名访问每小时 60 次的限制。
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from datetime import datetime

# 插件换过发布仓库时，旧仓库里累计的下载量（已不再增长）作为固定基数加上去。
LEGACY_DOWNLOADS = {
    "Umbra": 118,   # extrant/umbra-perf，2026-12-16 改为在 fork 库 extrant/umbra 发布
}

# 直接用别人仓库发布的插件：InternalName -> 对方 Release 里插件清单（manifest）的文件名。
MIRRORED = {
    "Umbra": "Umbra.json",   # QianChangUwU/umbra
}

# 有自己库链、自动发版的插件：InternalName -> 对方的库链。
FOLLOWED = {
    "GrabbySlappy": "https://raw.githubusercontent.com/extrant/SlappyGrabby/cn/repo.json",
}

RELEASE_LINK = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/releases/(?:latest/download|download/[^/]+)/([^/?#]+)$")


def api(url: str):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "pluginmaster-download-counts"})
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def release_stats(owner: str, repo: str, asset: str) -> tuple[int, int] | None:
    """所有 Release 里名为 asset 的文件下载次数之和，和最新一个带它的 Release 的发布时间（Unix 秒）。没有这个文件时 None。"""
    total, latest, found = 0, 0, False
    page = 1
    while True:
        releases = api(f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=100&page={page}")
        for rel in releases:
            for a in rel.get("assets", []):
                if a["name"] == asset:
                    found = True
                    total += int(a["download_count"])
                    if rel.get("published_at"):
                        ts = int(datetime.fromisoformat(rel["published_at"].replace("Z", "+00:00")).timestamp())
                        latest = max(latest, ts)
        if len(releases) < 100:
            break
        page += 1
    return (total, latest) if found else None


def object_spans(text: str) -> list[tuple[int, int]]:
    """顶层数组里每个对象在文本里的起止位置（跳过字符串里的括号）。"""
    spans, depth, start, in_str, esc = [], 0, -1, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
            if depth == 1:
                start = i
        elif ch == "}":
            depth -= 1
            if depth == 0:
                spans.append((start, i + 1))
    return spans


def set_number(block: str, key: str, value: int) -> str:
    pattern = re.compile(r'("' + key + r'"\s*:\s*)(?:"?-?\d+"?)')
    if not pattern.search(block):
        return block
    return pattern.sub(lambda m: m.group(1) + str(value), block, count=1)


def set_string(block: str, key: str, value: str) -> str:
    pattern = re.compile(r'("' + key + r'"\s*:\s*)"(?:[^"\\]|\\.)*"')
    return pattern.sub(lambda m: m.group(1) + json.dumps(value, ensure_ascii=False), block, count=1)


def parse_version(text: str) -> tuple[int, ...]:
    return tuple(int(x) for x in text.split("."))


def release_changes(body: str) -> list[str]:
    """Release 说明里 “Changes in this release” 一节的条目，去掉末尾的提交号。"""
    section = re.search(r"^#+\s*Changes in this release\s*$(.*?)(?=^#|\Z)", body or "", re.S | re.M)
    if not section:
        return []
    items = re.findall(r"^\s*[-*]\s+(.+?)\s*$", section.group(1), re.M)
    return [re.sub(r"\s*\([0-9a-f]{7,40}\)$", "", x) for x in items]


def sync_version(block: str, plugin: dict, owner: str, repo: str, manifest_name: str) -> str:
    """对方最新 Release 的版本更高时，把版本号、API 等级、更新日志同步过来；读不到就保持原样，不影响其他插件。"""
    name, current = plugin.get("InternalName"), plugin["AssemblyVersion"]
    try:
        rel = api(f"https://api.github.com/repos/{owner}/{repo}/releases/latest")
        asset = next(a for a in rel["assets"] if a["name"] == manifest_name)
        with urllib.request.urlopen(asset["browser_download_url"], timeout=30) as resp:
            manifest = json.loads(resp.read().decode("utf-8-sig"))
        if manifest["InternalName"] != name:
            raise ValueError(f"清单的 InternalName 是 {manifest['InternalName']}")
        version, api_level = manifest["AssemblyVersion"], int(manifest["DalamudApiLevel"])
        newer = parse_version(version) > parse_version(current)
    except (OSError, StopIteration, KeyError, ValueError) as e:
        print(f"{name}: 版本同步跳过（{type(e).__name__}: {e}）")
        return block
    if not newer:
        print(f"{name}: 版本 {current} 已是最新")
        return block
    print(f"{name}: 版本 {current} -> {version}")
    changes = "\n".join(f"· {x}" for x in release_changes(rel.get("body")))
    block = set_string(block, "AssemblyVersion", version)
    block = set_number(block, "DalamudApiLevel", api_level)
    block = set_number(block, "TestingDalamudApiLevel", api_level)
    return set_string(block, "Changelog", f"{version}（同步自 {owner}/{repo}）" + (f"：\n{changes}" if changes else ""))


def follow_repo(block: str, plugin: dict, url: str) -> str:
    """对方库链里的版本更高时，版本号、API 等级、下载地址一起换；读不到或看着不对就保持原样，不影响其他插件。"""
    name, current = plugin.get("InternalName"), plugin["AssemblyVersion"]
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "pluginmaster-download-counts"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            theirs = next(p for p in json.loads(resp.read().decode("utf-8-sig")) if p["InternalName"] == name)
        version, api_level, link = theirs["AssemblyVersion"], int(theirs["DalamudApiLevel"]), theirs["DownloadLinkInstall"]
        ours, their = RELEASE_LINK.match(plugin["DownloadLinkInstall"]), RELEASE_LINK.match(link)
        if not ours or not their or ours.groups() != their.groups() or f"/v{version}/" not in link:
            raise ValueError(f"下载地址不对：{link}")
        newer = parse_version(version) > parse_version(current)
    except (OSError, StopIteration, KeyError, TypeError, ValueError) as e:
        print(f"{name}: 版本同步跳过（{type(e).__name__}: {e}）")
        return block
    if not newer:
        print(f"{name}: 版本 {current} 已是最新")
        return block
    print(f"{name}: 版本 {current} -> {version}")
    block = set_string(block, "AssemblyVersion", version)
    block = set_number(block, "DalamudApiLevel", api_level)
    block = set_number(block, "TestingDalamudApiLevel", api_level)
    block = set_number(block, "LastUpdate", int(theirs.get("LastUpdate") or plugin.get("LastUpdate") or 0))
    block = set_string(block, "DownloadLinkInstall", link)
    block = set_string(block, "DownloadLinkUpdate", link)
    upstream = ".".join(version.split(".")[:3])
    return set_string(block, "Changelog", theirs.get("Changelog") or f"{version}：跟随上游 {upstream} 的国服汉化版。")


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    follow_only = "--follow-only" in sys.argv
    path = args[0] if args else "pluginmaster.json"
    raw = open(path, encoding="utf-8", newline="").read()
    plugins = json.loads(raw)
    spans = object_spans(raw)
    assert len(spans) == len(plugins), f"对象个数对不上：{len(spans)} != {len(plugins)}"

    out, pos, changed = [], 0, False
    for (start, end), plugin in zip(spans, plugins):
        block = raw[start:end]
        if plugin.get("InternalName") in FOLLOWED:
            new = follow_repo(block, plugin, FOLLOWED[plugin["InternalName"]])
            changed |= new != block
            block = new
        if follow_only:
            out.append(raw[pos:start])
            out.append(block)
            pos = end
            continue
        m = RELEASE_LINK.match(plugin.get("DownloadLinkInstall") or "")
        stats = release_stats(*m.groups()) if m else None
        name = plugin.get("InternalName")
        if stats is None:
            print(f"{name}: 跳过（{'不是 GitHub Release 链接' if not m else 'Release 里找不到这个文件'}）")
        else:
            count, updated = stats
            count += LEGACY_DOWNLOADS.get(name, 0)
            print(f"{name}: DownloadCount {plugin.get('DownloadCount')} -> {count}, LastUpdate {plugin.get('LastUpdate')} -> {updated}")
            new = set_number(block, "DownloadCount", count)
            if updated:
                new = set_number(new, "LastUpdate", updated)
            if name in MIRRORED:
                new = sync_version(new, plugin, m.group(1), m.group(2), MIRRORED[name])
            changed |= new != block
            block = new
        out.append(raw[pos:start])
        out.append(block)
        pos = end
    out.append(raw[pos:])
    text = "".join(out)
    json.loads(text)   # 校验：坏了就不写
    if changed and not dry:
        open(path, "w", encoding="utf-8", newline="").write(text)
    print("已更新" if changed and not dry else ("（试跑，没写文件）" if dry else "没有变化"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
