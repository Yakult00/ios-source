#!/usr/bin/env python3
"""从上游 GitHub Release 刷新 apps.json。

用法：
    python3 tools/update.py

配置在 repos.json 里：每加一个项目就加一行 {"repo": "owner/name"}，
再跑一遍这个脚本，apps.json 就会自动跟到最新版。
脚本会下载 IPA 读出包名 / 版本 / 最低系统版本，所以不用手填。
如果 IPA 里的版本号不是应用版本（比如 LÖVE 移植的 IPA 写的是引擎版本），
在该行加 "version_from_tag": true，版本号就取 Release 的 tag。
单个 App 的最新 Release 没有符合条件的 .ipa（或下载失败）时跳过该 App、
保留旧 apps.json 里的旧版，只打警告，不让整轮失败。
"""
import json
import os
import plistlib
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPOS_FILE = ROOT / "repos.json"
OUT_FILE = ROOT / "apps.json"


def gh(path):
    # 用 GITHUB_TOKEN（工作流里自动提供）做认证请求，避免未认证的
    # 60 次/小时共享限额导致 403 rate limit exceeded。
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ios-source-updater"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request("https://api.github.com" + path, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def ipa_info(url):
    """下载 IPA，读出 Info.plist 里的关键字段。"""
    with tempfile.NamedTemporaryFile(suffix=".ipa", delete=False) as f:
        with urllib.request.urlopen(url, timeout=120) as r:
            f.write(r.read())
        tmp = f.name
    with zipfile.ZipFile(tmp) as z:
        candidates = [n for n in z.namelist()
                      if n.startswith("Payload/") and n.count("/") == 2
                      and n.endswith(".app/Info.plist")]
        if not candidates:
            raise RuntimeError("IPA 里找不到 Info.plist")
        pl = plistlib.loads(z.read(candidates[0]))
    return {
        "bundleIdentifier": pl["CFBundleIdentifier"],
        "version": pl.get("CFBundleShortVersionString", ""),
        "buildVersion": pl.get("CFBundleVersion", ""),
        "name": pl.get("CFBundleDisplayName") or pl.get("CFBundleName", ""),
        "minOSVersion": pl.get("MinimumOSVersion", ""),
    }


def build_app(cfg):
    owner_repo = cfg["repo"]
    print(f"== {owner_repo}")
    rel = gh(f"/repos/{owner_repo}/releases/latest")
    ipa_assets = [a for a in rel.get("assets", [])
                  if a["name"].lower().endswith(".ipa")]
    include = cfg.get("asset_include", "")
    exclude = cfg.get("asset_exclude", "")
    if include:
        ipa_assets = [a for a in ipa_assets if include in a["name"]]
    if exclude:
        ipa_assets = [a for a in ipa_assets if exclude not in a["name"]]
    if not ipa_assets:
        raise RuntimeError(f"{owner_repo} 的最新 Release 里没有符合条件的 .ipa")
    asset = ipa_assets[0]
    print(f"   最新版 {rel['tag_name']}，{asset['name']} ({asset['size']} bytes)")
    info = ipa_info(asset["browser_download_url"])
    desc = (rel.get("body") or "").strip()
    # 有的应用 IPA 里的版本号不是应用版本（比如 LÖVE 移植的 IPA 写的是
    # 引擎版本 11.5），这时用 Release 的 tag 做版本号更准。
    if cfg.get("version_from_tag"):
        info["version"] = rel["tag_name"].lstrip("v")
        info["buildVersion"] = rel["tag_name"].lstrip("v")
    version_entry = {
        "version": info["version"] or rel["tag_name"].lstrip("v"),
        "date": rel["published_at"][:10],
        "publishedAt": rel["published_at"],
        "buildVersion": info["buildVersion"],
        "downloadURL": asset["browser_download_url"],
        "size": asset["size"],
        "minOSVersion": info["minOSVersion"],
        "localizedDescription": desc[:2000],
    }
    app = {
        "name": cfg.get("name") or info["name"],
        "bundleIdentifier": info["bundleIdentifier"],
        "developerName": cfg.get("developerName") or owner_repo.split("/")[0],
        "subtitle": cfg.get("subtitle", ""),
        "localizedDescription": cfg.get("description", desc[:2000]),
        "iconURL": cfg.get("iconURL", ""),
        "tintColor": cfg.get("tintColor", "#0A84FF"),
        "category": cfg.get("category", "utilities"),
        "appPermissions": {"entitlements": [], "privacy": {}},
        "version": version_entry["version"],
        "versionDate": version_entry["date"],
        "versionDescription": desc[:2000],
        "downloadURL": version_entry["downloadURL"],
        "size": version_entry["size"],
        "minOSVersion": version_entry["minOSVersion"],
        "versions": [version_entry],
        "releaseChannels": [{"track": "stable", "releases": [version_entry]}],
    }
    # 图标：没填就用 jsDelivr 读仓库里的 AppIcon（有就用，没有就留空）
    if not app["iconURL"]:
        app["iconURL"] = ""
    return app


def find_old_app(old_apps, cfg):
    """在旧 apps.json 里找 cfg 对应的条目：优先按 repos.json 写的 name，
    否则按 repo owner（developerName）匹配，唯一才算。找不到返回 None。"""
    if cfg.get("name"):
        for a in old_apps:
            if a.get("name") == cfg["name"]:
                return a
    owner = cfg["repo"].split("/")[0]
    cands = [a for a in old_apps if a.get("developerName") == owner]
    return cands[0] if len(cands) == 1 else None


def main():
    repos = json.loads(REPOS_FILE.read_text())
    existing = {}
    if OUT_FILE.exists():
        existing = json.loads(OUT_FILE.read_text())
    old_apps = existing.get("apps", [])
    apps = []
    for cfg in repos:
        try:
            apps.append(build_app(cfg))
        except Exception as e:
            # 单个 App 出问题不拖垮整轮：保留旧版、只打警告
            print(f"   ⚠ 跳过 {cfg['repo']}：{e}")
            old = find_old_app(old_apps, cfg)
            if old is None:
                print(f"   ⚠ 旧 apps.json 里没有 {cfg['repo']}，直接跳过")
                continue
            print(f"   保留旧版 {old.get('name')} {old.get('version')}")
            apps.append(old)
    apps.sort(key=lambda a: a["name"].lower())
    source = {
        "name": existing.get("name", "养乐多的源"),
        "identifier": existing.get("identifier", "dev.yakult00.source"),
        "subtitle": existing.get("subtitle", "自己收录的 iOS 应用"),
        "description": existing.get(
            "description",
            "自用的 AltStore / SideStore / LiveContainer 软件源，收录需要的开源 iOS 应用，跟随上游 GitHub Release 更新。"),
        "iconURL": existing.get("iconURL", "https://github.com/Yakult00.png"),
        "website": existing.get("website", "https://github.com/Yakult00/ios-source"),
        "apps": apps,
    }
    OUT_FILE.write_text(json.dumps(source, ensure_ascii=False, indent=2) + "\n")
    print(f"\n已写入 {OUT_FILE}，共 {len(apps)} 个应用")
    # 注意：不要在这里清 jsDelivr 缓存——此时新 apps.json 还没 push，
    # 清了反而会让 jsDelivr 重新缓存旧版。清缓存由工作流在 push 之后做。


if __name__ == "__main__":
    sys.exit(main())
