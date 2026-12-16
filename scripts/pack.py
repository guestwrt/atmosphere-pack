#!/usr/bin/env python3
"""hekate + Atmosphère(+) SD 卡整合包构建器。

子命令:
  resolve   查询三个上游仓库的最新 Release，按 HOS 版本配对，输出 plan.json
  compat    生成 hekate ↔ HOS ↔ Atmosphère 版本对应表（compat.json + COMPAT.md）
  fetch     下载资产（优先 gh，缺 gh 时回退 GitHub 资产 API）
  checksum  校验已下载资产的 sha256（防上游静默重传）
  build     解包合并、补齐缺件、内嵌对应表、自检、打包 zip，输出 meta.json / notes.md
  show      打印某个变体的 release tag

环境变量:
  GH_TOKEN  可选，GitHub API 令牌（CI 里用 secrets.GITHUB_TOKEN），提高限流额度
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone

API = "https://api.github.com"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

HEKATE_REPO = "CTCaer/hekate"
HEKATE_I18N_REPO = "easyworld/hekate"
ATMO_REPO = "borntohonk/Atmosphere"

# 只出简体中文：hekate/Nyx 一律用 easyworld 的汉化包，拿不到就整轮跳过（不拿英文包顶替）
VARIANT = "sc"

# 附带 payload 工具：resolve 时各取上游最新稳定 Release，随包发布到 bootloader/payloads/。
#   name    卡上的目标文件名（bootloader/payloads/<name>）
#   assets  资产名匹配式（小写比较），按顺序取第一个命中的
#   member  资产是压缩包时，包内成员名的匹配式；None 表示资产本身就是 payload
# 上游只发 zip 的项目（Lockpick / Warmboot）在 build 阶段按 member 把 bin 抽出来。
EXTRA_PAYLOADS = [
    {
        "name": "CommonProblemResolver.bin",
        "repo": "zdm65477730/CommonProblemResolver",
        "assets": ["commonproblemresolver.bin"],
        "member": None,
    },
    {
        "name": "Lockpick_RCM.bin",
        "repo": "impeeza/Lockpick_RCMDecScots",
        # 只发 zip：_Hekate 那份是给 hekate 的目录结构，优先取它
        "assets": ["lockpick_rcm-*_hekate.zip", "lockpick_rcm*.zip"],
        "member": "lockpick_rcm.bin",
    },
    {
        "name": "TegraExplorer.bin",
        "repo": "suchmememanyskill/TegraExplorer",
        "assets": ["tegraexplorer.bin"],
        "member": None,
    },
    {
        "name": "Warmboot_Extractor.bin",
        "repo": "sthetix/Warmboot-Extractor",
        "assets": ["warmboot_extractor*.zip", "*.bin"],
        "member": "*.bin",
    },
]

# payload 头部固定是 08 00 4F E2（ARM 分支指令），用来兜住"把 .nro 之类塞进 payloads/"这类事故
PAYLOAD_MAGIC = b"\x08\x00\x4f\xe2"

RE_HEKATE_TAG = re.compile(r"^v?(\d+\.\d+\.\d+)$")
RE_HOS_HEKATE = re.compile(r"Latest HOS supported:\s*(\d+(?:\.\d+)*)", re.I)
RE_HOS_ATMO = re.compile(r"supports HOS version:\s*(\d+(?:\.\d+)*)", re.I)
RE_ATMO_TAG = re.compile(r"^(\d+\.\d+\.\d+)")
RE_BUILD = re.compile(r"master-([0-9a-f]{7,40})")
RE_NYX = re.compile(r"Nyx v([\d.]+)")
RE_FLAVOUR = re.compile(r"\+(hbmenu|sphaira)-([\d.]+)", re.I)
RE_HOS_DASH = re.compile(r"-\s*(\d+\.\d+\.\d+)\b")

# 两种模式都必须做的两件事：根 fusee.bin 挪进 payloads/、hekate bin 改名 payload.bin。
# 原件一律挡在解压外，产物用 extract_member 从压缩包里直接写出来。
MOVE_ONLY = [
    "fusee.bin",
    "hekate_ctcaer_*.bin",
]

# 两种模式都不进包的文件：Nyx 的默认 payload 图标，留给用户自己放（首装包也不要）。
ALWAYS_SKIP = [
    "bootloader/res/icon_payload.bmp",
]

# 覆盖升级包（overlay）：凡是"卡上应该由用户自己维护"的**目录**整棵不进包，
# 连目录条目本身都不写：解压这些目录没有意义（包里它们本来只剩空壳），
# 而写目录条目等于告诉用户"这个目录由包管理"，覆盖升级不该这么做。
# atmosphere/ 下只更新根上的核心二进制（package3 / stratosphere.romfs / hbl.nsp / reboot_payload.bin）。
# switch/ 对两种菜单一律不进包（sphaira 也不留 switch/hbmenu.nro）。
UPGRADE_SKIP_DIRS = [
    "switch",
    "bootloader/ini",
    "bootloader/res",
    "atmosphere/config",
    "atmosphere/config_templates",
    "atmosphere/flags",
    "atmosphere/fatal_errors",
    "atmosphere/kip_patches",
    "atmosphere/hbl_html",
]

# 覆盖升级包（overlay）：文件级白名单——卡上已有的自制程序不覆盖
UPGRADE_SKIP = MOVE_ONLY + ALWAYS_SKIP + [
    # 说明文件不往卡上写
    "VERSIONS.txt",
    "COMPAT.md",
    # 用户自己的启动项配置
    "bootloader/hekate_ipl.ini",
    # 卡上已有的自制程序
    "switch/daybreak.nro",
    "switch/haze.nro",
    "switch/reboot_to_payload.nro",
    # 用户自己的配置（根目录那份）
    "exosphere.ini",
]


def overlay_skip(flavour: str) -> list:
    """覆盖升级包的完整 skip 规则：文件级白名单 + 整目录排除。

    目录规则里 fnmatch 的 * 会跨 '/' 匹配，所以 "atmosphere/hbl_html/*" 能一路盖到
    "atmosphere/hbl_html/accessible-urls/accessible-urls.txt"。
    """
    return UPGRADE_SKIP + [pat for d in UPGRADE_SKIP_DIRS for pat in (d, d + "/*")]

# 首装包（full）：把本仓库 templates/ 整棵覆盖到卡根（目录结构就是卡上的路径）
TPL = "templates"

# 自检清单：缺任何一个都不发布
REQUIRED_FILES = [
    "atmosphere/package3",
    "atmosphere/stratosphere.romfs",
    "atmosphere/hbl.nsp",
    "bootloader/sys/nyx.bin",
    "bootloader/sys/emummc.kipm",
    "bootloader/update.bin",
    "bootloader/payloads/fusee.bin",
    "payload.bin",
    "hbmenu.nro",
]
# 首装包额外要求：启动菜单 + 三个生效配置（+ 根目录 exosphere.ini）+ 图标，
# 缺一个就不是"解压进卡就能跑"。
# 注意 exosphere.ini 在**根目录**，另外三个在 atmosphere/config/ —— 官方文档明确如此，
# 写进 config_templates/ 是不生效的（那只是模板）。
ICONS = [
    "bootloader/res/sysnand.bmp",
    "bootloader/res/emunand.bmp",
    "bootloader/res/fusee.bmp",
    "bootloader/res/icon_switch.bmp",
    "bootloader/bootlogo.bmp",
]
FULL_REQUIRED_FILES = REQUIRED_FILES + [
    "bootloader/hekate_ipl.ini",
    "bootloader/res/icon_switch.bmp",
    "exosphere.ini",
    "atmosphere/config/stratosphere.ini",
    "atmosphere/config/system_settings.ini",
    "atmosphere/config/override_config.ini",
] + ICONS
# package3 每次发版大小都会变几千字节，所以只做区间判断，不认死一个值：
# 低于下限说明包被截断/抓错了文件，高于上限说明抓到的根本不是 package3（历史上一直在 7–9 MiB 附近）。
PACKAGE3_MIN_SIZE = 6 * 1024 * 1024
PACKAGE3_MAX_SIZE = 12 * 1024 * 1024
# 打 zip 时需要保留的空目录
EMPTY_DIRS = [
    "atmosphere/config",
    "atmosphere/flags",
    "atmosphere/fatal_errors",
    "atmosphere/kip_patches",
    "atmosphere/hbl_html",
    "atmosphere/hbl_html/accessible-urls",
    "bootloader/ini",
]


def die(msg: str) -> None:
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def info(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"::warning::{msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- API

def api_get(path: str, fatal: bool = True):
    import urllib.request

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "sd-pack-builder",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(API + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except Exception as exc:  # noqa: BLE001
        if not fatal:
            warn(f"GitHub API 失败 {path}: {exc}")
            return None
        die(f"GitHub API 失败 {path}: {exc}")


def stable_releases(repo: str, pages: int = 2, fatal: bool = True):
    out = []
    for page in range(1, pages + 1):
        batch = api_get(f"/repos/{repo}/releases?per_page=100&page={page}", fatal=fatal)
        if batch is None:
            return []
        if not batch:
            break
        out.extend(r for r in batch if not r.get("draft") and not r.get("prerelease"))
    out.sort(key=lambda r: r.get("published_at") or "", reverse=True)
    return out


def asset_entry(rel: dict, asset: dict) -> dict:
    return {
        "repo": rel["repo_full_name"],
        "tag": rel["tag_name"],
        "id": asset["id"],
        "name": asset["name"],
        "size": asset["size"],
        "sha256": (asset.get("digest") or "").removeprefix("sha256:"),
    }


def vkey(text: str):
    """'1.1.0' -> (1,1,0)，用于版本比较。"""
    return tuple(int(x) for x in re.findall(r"\d+", text))


def atmo_flavours(rel: dict) -> dict:
    """同一 flavour 在同一 Release 里可能有多个版本（1.12.2 的 sphaira 就有 1.0.9 与 1.1.0），取最高。"""
    out = {}
    for a in rel["assets"]:
        if not a["name"].startswith("atmosphere-"):
            continue
        m = RE_FLAVOUR.search(a["name"])
        if not m:
            continue
        flavour, ver = m.group(1).lower(), m.group(2)
        if flavour not in out or vkey(ver) > vkey(out[flavour]["app"]):
            out[flavour] = {"asset": a, "app": ver, "commit": asset_commit(a["name"])}
    return out


def asset_commit(name: str) -> str:
    m = RE_BUILD.search(name)
    return m.group(1) if m else "unknown"


def rel_hos(rel: dict):
    """Atmosphère 的 HOS 有三种写法：标题里 'supports HOS version: X'、
    正文里同样的句子、或老版本标题尾巴上的 ' - 22.1.0'。"""
    name = rel.get("name") or ""
    body = rel.get("body") or ""
    for m in (RE_HOS_ATMO.search(name), RE_HOS_ATMO.search(body), RE_HOS_DASH.search(name)):
        if m:
            return m.group(1)
    return None


# ---------------------------------------------------------------------- resolve

def pick_hekate() -> dict:
    """只取版本号与支持的 HOS —— 实际用的是 easyworld 汉化 zip，官方包不下载。"""
    rels = [r for r in stable_releases(HEKATE_REPO) if RE_HEKATE_TAG.match(r["tag_name"])]
    if not rels:
        die("CTCaer/hekate 没有找到稳定版本")
    rel = rels[0]
    m = RE_HOS_HEKATE.search(rel.get("body") or "")
    if not m:
        die(f"hekate {rel['tag_name']} 的说明里抓不到 'Latest HOS supported'")
    return {
        "tag": rel["tag_name"],
        "version": RE_HEKATE_TAG.match(rel["tag_name"]).group(1),
        "hos": m.group(1),
    }


def pick_i18n(tag: str):
    """easyworld 用与上游完全相同的 tag；只认简体中文包（_sc.zip）。

    拿不到就返回 None —— 调用方直接跳过本轮，**不**拿官方英文包顶替。
    """
    want = tag.lstrip("v")
    for rel in stable_releases(HEKATE_I18N_REPO):
        if rel["tag_name"].lstrip("v") != want:
            continue
        hit = next((a for a in rel["assets"] if a["name"].lower().endswith("_sc.zip")), None)
        if not hit:
            return None
        return {"tag": rel["tag_name"],
                "asset": dict(hit, repo_full_name=HEKATE_I18N_REPO, tag_name=rel["tag_name"])}
    return None


def pick_atmo(hos: str) -> dict:
    for rel in stable_releases(ATMO_REPO):
        name = rel.get("name") or ""
        m_hos = rel_hos(rel)
        if not m_hos or m_hos != hos:
            continue
        flavours = atmo_flavours(rel)
        if not flavours:
            continue
        assets = {}
        for flavour, hit in flavours.items():
            assets[flavour] = {
                **asset_entry({"repo_full_name": ATMO_REPO, "tag_name": rel["tag_name"]}, hit["asset"]),
                "app": hit["app"],
                "commit": hit["commit"],
            }
        fusee = next((a for a in rel["assets"] if a["name"] == "fusee.bin"), None)
        if not fusee:
            die(f"Atmosphère {rel['tag_name']} 缺 fusee.bin 资产")
        version = None
        for cand in (rel["tag_name"].lstrip("+"), name.replace("Atmosphère+ ", "")):
            m2 = RE_ATMO_TAG.match(cand.strip())
            if m2:
                version = m2.group(1)
                break
        if not version:
            die(f"Atmosphère {rel['tag_name']} 解析不出版本号")
        return {
            "tag": rel["tag_name"],
            "version": version,
            "hos": m_hos,
            "assets": assets,
            "fusee": asset_entry({"repo_full_name": ATMO_REPO, "tag_name": rel["tag_name"]}, fusee),
        }
    return {}


def pick_payload_tools() -> list:
    """每个工具取各自仓库的最新稳定 Release。

    工具是"锦上添花"，抓不到不该拖垮整轮：拿不到稳定版或资产不匹配时 warn + 跳过，
    其余照常出包（自检不要求这几个文件）。
    """
    out = []
    for spec in EXTRA_PAYLOADS:
        rels = stable_releases(spec["repo"], pages=1, fatal=False)
        if not rels:
            warn(f"{spec['repo']} 拿不到稳定 Release，跳过 {spec['name']}")
            continue
        rel = rels[0]
        asset = None
        for pat in spec["assets"]:
            asset = next((a for a in rel["assets"]
                          if fnmatch.fnmatch(a["name"].lower(), pat.lower())), None)
            if asset:
                break
        if not asset:
            have = ", ".join(a["name"] for a in rel["assets"]) or "（空）"
            warn(f"{spec['repo']} {rel['tag_name']} 没有匹配 {spec['assets']} 的资产，"
                 f"跳过 {spec['name']}（现有：{have}）")
            continue
        out.append({
            "name": spec["name"],
            "repo": spec["repo"],
            "tag": rel["tag_name"],
            "member": spec.get("member"),
            "asset": asset_entry({"repo_full_name": spec["repo"], "tag_name": rel["tag_name"]},
                                 asset),
        })
    return out


def emit_skip(args, msg: str) -> None:
    """本轮没有可出的组合：写 found=false 正常退出，不把定时任务刷红。"""
    warn(f"{msg}，本轮跳过")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write("found=false\n")


def release_exists(tag: str):
    """该 tag 的 release 是否已存在。返回 True/False；无法判断（缺 gh 或无仓库名）返回 None。"""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        return None
    try:
        subprocess.run(["gh", "release", "view", tag, "--repo", repo],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except FileNotFoundError:
        return None
    except subprocess.CalledProcessError:
        return False


def plan_jobs(plan: dict) -> list:
    """plan 里每个 flavour 一个 job —— 一个 flavour 对应一个 release（两个包）。"""
    return [{"flavour": f, "tag": tag_for(plan, f)} for f in plan["flavours"]]


def filter_existing(jobs: list, force: bool = False):
    """把 release 已存在的组合剔掉。返回 (pending, unknown)。

    force=True 时不做判断，全部保留（否则"强制重建"永远没机会执行）。
    unknown=True 表示判断不了（缺 gh 或无 GITHUB_REPOSITORY），此时保守地全部保留。
    """
    pending, unknown = [], False
    for job in jobs:
        exists = None if force else release_exists(job["tag"])
        if exists:
            info(f"已存在  {job['tag']}")
            continue
        if exists is None and not force:
            unknown = True
        info(f"待构建  {job['tag']}")
        pending.append(job)
    return pending, unknown


def cmd_resolve(args) -> None:
    hk = pick_hekate()
    atmo = pick_atmo(hk["hos"])
    if not atmo:
        # 上游节奏不一致是常态：hekate 先支持新 HOS，Atmosphère 还没跟上。
        emit_skip(args, f"找不到支持 HOS {hk['hos']} 的 Atmosphère（hekate 已更新，Atmosphère 还没跟上）")
        return
    i18n = pick_i18n(hk["tag"])
    if not i18n:
        # 只做简体中文：easyworld 还没跟上就等下一轮，绝不拿官方英文包顶替
        emit_skip(args, f"easyworld 还没有 {hk['tag']} 的简体汉化包（上游 {hk['tag']} 已发布）")
        return
    hekate_asset = asset_entry({"repo_full_name": HEKATE_I18N_REPO, "tag_name": i18n["tag"]},
                               i18n["asset"])

    flavours = []
    for f in (x.strip().lower() for x in args.flavours.split(",") if x.strip()):
        if f not in atmo["assets"]:
            warn(f"Atmosphère {atmo['tag']} 没有 {f} 变体，跳过")
            continue
        if f not in flavours:
            flavours.append(f)
    if not flavours:
        die(f"Atmosphère {atmo['tag']} 没有任何请求的 flavour（{args.flavours}）")

    modes = []
    for m in (x.strip().lower() for x in args.modes.split(",") if x.strip()):
        if m not in ("overlay", "full"):
            warn(f"未知 mode {m}（只支持 overlay / full），忽略")
            continue
        if m not in modes:
            modes.append(m)
    if not modes:
        die(f"没有任何有效的 mode（{args.modes}）")

    payload_tools = pick_payload_tools()

    plan = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hekate": {
            "repo": HEKATE_REPO,
            "tag": hk["tag"],
            "version": hk["version"],
            "hos": hk["hos"],
            "i18n_tag": i18n["tag"],
            "assets": {"sc": hekate_asset},
        },
        "atmosphere": {
            "repo": ATMO_REPO,
            "tag": atmo["tag"],
            "version": atmo["version"],
            "hos": atmo["hos"],
            # 每个 flavour 各自带 commit：1.12.1+ 的 hbmenu 与 sphaira 就是两个不同 commit
            "assets": {f: atmo["assets"][f] for f in flavours},
            "fusee": atmo["fusee"],
        },
        "variant": VARIANT,
        "flavours": flavours,
        "modes": modes,
        # 附带的 payload 工具（各仓库最新稳定版），build 时落到 bootloader/payloads/
        "payloads": payload_tools,
    }

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, ensure_ascii=False, indent=2)

    info(f"hekate {plan['hekate']['tag']} (HOS {plan['hekate']['hos']})  "
         f"atmosphere {plan['atmosphere']['tag']} (HOS {plan['atmosphere']['hos']})")
    info(f"{' × '.join(flavours)} → {' + '.join(modes)}，payload 工具 {len(payload_tools)} 个")

    # ---- 预检：把每个 flavour 的 tag 算出来，看 release 是否已存在
    jobs = plan_jobs(plan)
    force = args.force or os.environ.get("FORCE", "").lower() == "true"
    pending, unknown = filter_existing(jobs, force)

    if force:
        warn("force=true：跳过 release 预检，全部重建")
    elif unknown:
        warn("无法判断 release 是否存在（缺 gh 或 GITHUB_REPOSITORY），本轮不做预检，全部重建")
    if not pending:
        warn(f"{len(jobs)} 个 tag 的 release 都已存在，本轮跳过")
        if args.github_output:
            with open(args.github_output, "a", encoding="utf-8") as fh:
                fh.write("found=false\n")
        return

    # 只把待构建的组合交给矩阵
    if len(pending) != len(jobs):
        plan["jobs"] = pending
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(plan, fh, ensure_ascii=False, indent=2)
        info(f"预检裁掉 {len(jobs) - len(pending)} 个已存在的组合")

    lines = [
        "found=true",
        f"count={len(pending)}",
        "jobs=" + json.dumps([{"flavour": j["flavour"]} for j in pending],
                             separators=(",", ":")),
        f"flavours={json.dumps(flavours, separators=(',', ':'))}",
        f"modes={json.dumps(modes, separators=(',', ':'))}",
        "plan=" + json.dumps(plan, ensure_ascii=False, separators=(",", ":")),
    ]
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


# --------------------------------------------------------------------- checksum

def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def wanted_assets(plan: dict, flavour: str) -> list:
    items = [plan["hekate"]["assets"][VARIANT], plan["atmosphere"]["assets"][flavour],
             plan["atmosphere"]["fusee"]]
    items += [p["asset"] for p in plan.get("payloads", [])]
    return items


def cmd_checksum(args) -> None:
    plan = json.load(open(args.plan, encoding="utf-8"))
    for item in wanted_assets(plan, args.flavour):
        path = os.path.join(args.dir, item["name"])
        if not os.path.isfile(path):
            die(f"缺少资产 {path}")
        size = os.path.getsize(path)
        if size != item["size"]:
            die(f"{item['name']} 大小不符：{size} != {item['size']}")
        if item["sha256"]:
            got = sha256_file(path)
            if got != item["sha256"]:
                die(f"{item['name']} sha256 不符（上游可能已静默重传，请重跑）：\n"
                    f"  期望 {item['sha256']}\n  实际 {got}")
            info(f"OK  {item['name']}  {item['sha256'][:16]}…")
        else:
            info(f"OK  {item['name']}  ({size} B，上游未提供 digest)")


# ------------------------------------------------------------------------- fetch

def api_download(item: dict, dest: str) -> None:
    """资产名含 '+' 或没有扩展名时，手拼 releases/download 链接会 404 / 拿不到；
    资产 API + Accept: application/octet-stream 才是稳的。"""
    import urllib.request

    headers = {"Accept": "application/octet-stream", "User-Agent": "sd-pack-builder"}
    token = os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{API}/repos/{item['repo']}/releases/assets/{item['id']}"
    if not item.get("id"):
        die(f"{item['name']} 的 plan 里没有资产 id，无法走 API 下载；请重跑 resolve")
    tmp = dest + ".part"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as resp, \
            open(tmp, "wb") as fh:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
    os.replace(tmp, dest)


def cmd_fetch(args) -> None:
    """用 gh 拉取资产；没有 gh（或 gh 失败）时回退资产 API。"""
    plan = json.load(open(args.plan, encoding="utf-8"))
    os.makedirs(args.dir, exist_ok=True)
    for item in wanted_assets(plan, args.flavour):
        dest = os.path.join(args.dir, item["name"])
        if os.path.isfile(dest) and os.path.getsize(dest) == item["size"]:
            info(f"已存在 {item['name']}")
            continue
        info(f"下载 {item['repo']}@{item['tag']} :: {item['name']}")
        try:
            subprocess.run(
                ["gh", "release", "download", item["tag"], "--repo", item["repo"],
                 "--pattern", item["name"], "--dir", args.dir, "--clobber"],
                check=True,
            )
        except FileNotFoundError:
            warn("找不到 gh 命令，回退资产 API")
            api_download(item, dest)
        except subprocess.CalledProcessError as exc:
            warn(f"gh release download 失败（{exc.returncode}），回退资产 API")
            api_download(item, dest)
        if not os.path.isfile(dest) or os.path.getsize(dest) != item["size"]:
            die(f"{item['name']} 下载后大小不符（{os.path.getsize(dest) if os.path.isfile(dest) else 'missing'}"
                f" != {item['size']}）")


# ------------------------------------------------------------------------ build

def extract(zip_path: str, dest: str, skip=()) -> None:
    dest_real = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            target = os.path.realpath(os.path.join(dest, name))
            if target != dest_real and not target.startswith(dest_real + os.sep):
                die(f"压缩包内含非法路径: {name}")
            if skip and any(fnmatch.fnmatch(name.rstrip("/"), pat) for pat in skip):
                continue
            zf.extract(info, dest)


def extract_member(zip_path: str, member: str, dest: str) -> bool:
    """按名字从压缩包里直取一个文件（用于 hekate bin → payload.bin，不进中间目录）。"""
    with zipfile.ZipFile(zip_path) as zf:
        try:
            with zf.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            return True
        except KeyError:
            return False


def is_zip_file(path: str) -> bool:
    with open(path, "rb") as fh:
        return fh.read(2) == b"PK"


def extract_named_member(zip_path: str, pattern: str, dest: str):
    """按（basename 的）匹配式从压缩包里取一个文件，返回实际成员名；找不到返回 None。

    上游只发 zip 的项目（Lockpick / Warmboot）靠这个把 payload bin 抽出来。
    找不到 pattern 时退一步找 *.bin（例如上游把 payload 改了名）。
    工具是"锦上添花"，抓不到就返回 None 让调用方跳过，不 die 掉整包。
    """
    with zipfile.ZipFile(zip_path) as zf:
        members = [n for n in zf.namelist() if not n.endswith("/")]

        def hits(pat: str):
            return [n for n in members
                    if fnmatch.fnmatch(os.path.basename(n).lower(), pat.lower())]

        found = hits(pattern)
        if not found and pattern != "*.bin":
            warn(f"{os.path.basename(zip_path)} 里没有 {pattern}，退而取第一个 *.bin")
            found = hits("*.bin")
        if not found:
            listing = ", ".join(os.path.basename(n) for n in members[:10]) or "（空）"
            warn(f"{os.path.basename(zip_path)} 里找不到 {pattern}"
                 f"（现有前 10 个：{listing}），本包不含这个工具")
            return None
        found.sort(key=lambda n: (n.count("/"), len(n)))
        with zf.open(found[0]) as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
        return found[0]


def check_payload_magic(path: str, label: str) -> bool:
    """payload 头部固定是 08 00 4F E2；对不上说明抓到的不是 payload。

    工具属于"锦上添花"，所以这里只把该文件从**临时构建目录**里剔掉并告警，
    不让一个抓错的工具挡住整包发布（真机上更怕的是把 .nro 之类塞进 payloads/）。
    """
    with open(path, "rb") as fh:
        head = fh.read(4)
    if head == PAYLOAD_MAGIC:
        return True
    warn(f"{label} 不像 payload（头部 {head.hex() or '空'}，应为 {PAYLOAD_MAGIC.hex()}），"
         f"本包不含它；检查 plan.json 里该工具的来源资产")
    os.remove(path)
    return False


def tag_for(plan: dict, flavour: str) -> str:
    """一个 flavour 一个 tag：两个包挂在同一个 release 下，靠 zip 名区分。

    只有简体中文，所以 tag 里不再带语言段（hk6.5.6-atm1.12.3-0dc720d5-hos23.6.0-hbmenu）。
    """
    at = plan["atmosphere"]["assets"][flavour]
    return "hk{}-atm{}-{}-hos{}-{}".format(
        plan["hekate"]["version"],
        plan["atmosphere"]["version"],
        at["commit"],
        plan["hekate"]["hos"],
        flavour,
    )


def verify(sd: str, flavour: str, mode: str) -> None:
    problems = []
    required = FULL_REQUIRED_FILES if mode == "full" else REQUIRED_FILES
    for rel in required:
        if not os.path.isfile(os.path.join(sd, rel)):
            problems.append(f"缺文件 {rel}")
    p3 = os.path.join(sd, "atmosphere/package3")
    if os.path.isfile(p3):
        p3_size = os.path.getsize(p3)
        if not PACKAGE3_MIN_SIZE <= p3_size <= PACKAGE3_MAX_SIZE:
            problems.append(f"package3 大小异常 {p3_size}"
                            f"（应在 {PACKAGE3_MIN_SIZE}–{PACKAGE3_MAX_SIZE} 之间）")

    # 不该出现的文件出现了，就等于会覆盖用户配置（overlay）/ 应被移位的原件没移干净（full）
    present = []
    for base, _dirs, files in os.walk(sd):
        rel_base = os.path.relpath(base, sd).replace(os.sep, "/")
        rel_base = "" if rel_base == "." else rel_base + "/"
        present.extend(rel_base + f for f in files)
    forbidden = (MOVE_ONLY if mode == "full" else UPGRADE_SKIP) + ALWAYS_SKIP
    for pat in forbidden:
        hits = sorted(n for n in present if fnmatch.fnmatch(n, pat))
        if hits:
            problems.append(f"包内不该包含 {pat}：{', '.join(hits)}")

    # 覆盖升级包不该重建这些目录（连空壳都不要）：skip 规则漏一条就在这里兜住
    if mode != "full":
        for d in UPGRADE_SKIP_DIRS:
            if os.path.isdir(os.path.join(sd, d)):
                problems.append(f"包内不该包含目录 {d}/")

    # flavour 自检：sphaira 包把根目录的 hbmenu.nro 换成了 sphaira，真 hbmenu 在 switch/。
    # 覆盖升级包不打包 switch/，所以这条只在首装包（full）上成立。
    root_hb = os.path.join(sd, "hbmenu.nro")
    if not os.path.isfile(root_hb):
        problems.append("缺根目录 hbmenu.nro")
    if flavour == "sphaira" and mode == "full":
        sw_hb = os.path.join(sd, "switch/hbmenu.nro")
        if not os.path.isfile(sw_hb):
            problems.append("sphaira 首装包缺 switch/hbmenu.nro（真正的 hbmenu）")
        elif os.path.isfile(root_hb) and os.path.getsize(root_hb) <= os.path.getsize(sw_hb):
            problems.append("sphaira 首装包根目录 hbmenu.nro 未见替换（应大于 switch/hbmenu.nro）")
    if problems:
        die("自检失败:\n  - " + "\n  - ".join(problems))
    info(f"自检通过（{mode} / {flavour}）：{len(present)} 个文件")


def copy_tree(src: str, dst: str) -> None:
    """把 src 整棵按相对路径覆盖到 dst（templates/ 里就是卡上的真实路径）。"""
    for base, _dirs, files in os.walk(src):
        rel = os.path.relpath(base, src)
        target = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(target, exist_ok=True)
        for f in sorted(files):
            shutil.copy2(os.path.join(base, f), os.path.join(target, f))


def make_zip(sd: str, out_zip: str) -> None:
    names = []
    for base, dirs, files in os.walk(sd):
        dirs.sort()
        rel_base = os.path.relpath(base, sd).replace(os.sep, "/")
        rel_base = "" if rel_base == "." else rel_base + "/"
        for d in dirs:
            names.append(rel_base + d + "/")
        for f in sorted(files):
            names.append(rel_base + f)
    names.sort()
    stamp = (2026, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name in names:
            src = os.path.join(sd, name.rstrip("/"))
            zi = zipfile.ZipInfo(name, date_time=stamp)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (0o40755 if name.endswith("/") else 0o100644) << 16
            if name.endswith("/"):
                zf.writestr(zi, b"")
            else:
                with open(src, "rb") as fh:
                    zf.writestr(zi, fh.read())


def build_one(plan: dict, flavour: str, mode: str, dl: str, dist: str) -> dict:
    """构建单个包（overlay / full）到 dist/，返回 meta；临时目录用完即删。"""
    hk = plan["hekate"]["assets"][VARIANT]
    at = plan["atmosphere"]["assets"][flavour]

    work = tempfile.mkdtemp(prefix="sdpack-")
    sd = os.path.join(work, "sd")
    os.makedirs(sd)

    hk_zip = os.path.join(dl, hk["name"])
    at_zip = os.path.join(dl, at["name"])
    skip = overlay_skip(flavour) if mode == "overlay" else MOVE_ONLY + ALWAYS_SKIP
    extract(hk_zip, sd, skip)                  # 先 hekate
    extract(at_zip, sd, skip)                  # 再 Atmosphère

    # 1) 根目录 fusee.bin -> bootloader/payloads/fusee.bin（移动，根目录不留）
    with zipfile.ZipFile(at_zip) as zf:
        members = [n for n in zf.namelist() if not n.endswith("/")]
    fusee_member = "fusee.bin" if "fusee.bin" in members else next(
        (n for n in members if n.rsplit("/", 1)[-1] == "fusee.bin"), None)
    if not fusee_member:
        die(f"Atmosphère 包里找不到 fusee.bin：{at_zip}")
    os.makedirs(os.path.join(sd, "bootloader/payloads"), exist_ok=True)
    extract_member(at_zip, fusee_member, os.path.join(sd, "bootloader/payloads/fusee.bin"))

    # 2) hekate bin -> 根目录 payload.bin（硬破芯片引导 / RCM 注入都用它），不保留原文件名。
    #    原文件被 MOVE_ONLY 挡在解压外，所以直接从压缩包里取。
    payload_bin = os.path.join(sd, "payload.bin")
    hk_bin_name = f"hekate_ctcaer_{plan['hekate']['version']}.bin"
    if not extract_member(hk_zip, hk_bin_name, payload_bin):
        with zipfile.ZipFile(hk_zip) as zf:
            cands = [n for n in zf.namelist() if fnmatch.fnmatch(n, "hekate_ctcaer_*.bin")]
        if not cands:
            die(f"hekate 包里找不到 hekate_ctcaer_*.bin：{hk_zip}")
        extract_member(hk_zip, cands[0], payload_bin)

    # 3) 首装包：把 templates/ 整棵覆盖上去（目录结构 = 卡上的实际路径）
    if mode == "full":
        tpl_dir = os.path.join(ROOT, TPL)
        if not os.path.isdir(tpl_dir):
            die(f"缺少首装包模板目录：{tpl_dir}")
        copy_tree(tpl_dir, sd)

    # 3.5) 附带 payload 工具：用 resolve 固定的版本覆盖 bootloader/payloads/ 里的同名文件
    #      （templates/ 里那份只作离线兜底，版本旧了会被这里顶掉）
    pdir = os.path.join(sd, "bootloader/payloads")
    os.makedirs(pdir, exist_ok=True)
    kept_payloads = []
    for item in plan.get("payloads", []):
        src = os.path.join(dl, item["asset"]["name"])
        if not os.path.isfile(src):
            die(f"缺少 payload 资产 {src}（plan 里要求 {item['name']}，先跑 fetch）")
        dest = os.path.join(pdir, item["name"])
        if item.get("member") and is_zip_file(src):
            if extract_named_member(src, item["member"], dest) is None:
                continue                      # 工具缺失只跳过，不拖垮整包
        else:
            if item.get("member"):
                # member 配了但资产本身不是 zip：说明上游改了发布形式，直接当裸 payload 用
                warn(f"{item['name']}：{item['asset']['name']} 不是 zip，忽略 member 配置")
            shutil.copy2(src, dest)
        if check_payload_magic(dest, item["name"]):
            kept_payloads.append(item)

    # 4) 补齐空目录（只给首装包；覆盖升级包不进这些目录，见 UPGRADE_SKIP_DIRS）
    if mode == "full":
        for rel in EMPTY_DIRS:
            os.makedirs(os.path.join(sd, rel), exist_ok=True)

    verify(sd, flavour, mode)

    os.makedirs(dist, exist_ok=True)
    tag = tag_for(plan, flavour)
    suffix = "full" if mode == "full" else "upgrade"
    zip_name = f"{tag}-{suffix}.zip"
    zip_path = os.path.join(dist, zip_name)
    make_zip(sd, zip_path)
    digest = sha256_file(zip_path)
    size = os.path.getsize(zip_path)
    shutil.rmtree(work, ignore_errors=True)
    return {"mode": mode, "zip": zip_name, "sha256": digest, "size": size,
            "payloads": [p["name"] for p in kept_payloads]}


MODE_CN = {"overlay": "覆盖升级", "full": "首装（空卡）"}


def render_notes(plan: dict, flavour: str, metas: list) -> str:
    at = plan["atmosphere"]["assets"][flavour]
    rows = "\n".join(
        f"| `{m['zip']}` | {MODE_CN[m['mode']]} | {m['size'] / 1048576:.1f} MB | `{m['sha256']}` |"
        for m in metas)
    tail = ""
    if flavour == "sphaira":
        tail += "- sphaira 变体：根目录 `hbmenu.nro` 是 sphaira（上游打包方式），覆盖包不带 `switch/`\n"
    payloads = metas[0]["payloads"] if metas else []
    if payloads:
        tail += "- `bootloader/payloads/` 附带：" + "、".join(f"`{n}`" for n in payloads) + "\n"
    return f"""## 组件

| 组件 | 版本 |
| --- | --- |
| hekate / Nyx | `{plan['hekate']['tag']}`（简体中文） |
| Atmosphère+ | `{plan['atmosphere']['tag']}` · `{at['commit']}` |
| 自制菜单 | `{flavour}` {at['app']} |

## 下载

| 文件 | 用法 | 大小 | SHA256 |
| --- | --- | --- | --- |
{rows}

- **覆盖升级**：备份卡上 `atmosphere/`、`bootloader/` 后，解压覆盖到根目录。包内不含 `hekate_ipl.ini`、
  `switch/`、`bootloader/{{ini,res}}/`、`atmosphere/*/`，不会冲掉你自己的配置与自制程序。
- **首装**：TF 卡格 FAT32（32 GB 以上建议 64 KB 簇）或 exFAT，全部解压到根目录，进 hekate 选「真实系统」。

## 注意

- 不含 sys-patch / exefs_patches：补丁已编进 loader 与 mesosphere
- `bootloader/sys/emummc.kipm` 与 HOS 绑定，换 HOS 连包一起换
- 硬破读根目录 `payload.bin`；软破 RCM 注入同一个文件
{tail}"""


def cmd_build(args) -> None:
    plan = json.load(open(args.plan, encoding="utf-8"))
    flavour = args.flavour
    modes = [m.strip() for m in (args.modes or ",".join(plan["modes"])).split(",") if m.strip()]
    bad = [m for m in modes if m not in ("overlay", "full")]
    if not modes:
        die("没有任何要构建的 mode（plan.json 的 modes 为空，且没传 --modes）")
    if bad:
        die(f"未知 mode：{','.join(bad)}（只支持 overlay / full）")

    metas = [build_one(plan, flavour, m, args.dl, args.dist) for m in modes]
    tag = tag_for(plan, flavour)
    at = plan["atmosphere"]["assets"][flavour]
    title = (f"hekate {plan['hekate']['version']} + Atmosphère {plan['atmosphere']['version']}"
             f" · HOS {plan['hekate']['hos']} · {flavour} {at['app']}")

    with open(os.path.join(args.dist, "notes.md"), "w", encoding="utf-8") as fh:
        fh.write(render_notes(plan, flavour, metas))
    with open(os.path.join(args.dist, "SHA256SUMS"), "w", encoding="utf-8") as fh:
        fh.write("".join(f"{m['sha256']}  {m['zip']}\n" for m in metas))
    with open(os.path.join(args.dist, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump({"tag": tag, "title": title, "packages": metas}, fh, ensure_ascii=False, indent=2)

    info(f"{tag}  " + "  ".join(f"{m['zip']} {m['size'] / 1048576:.1f} MB" for m in metas))
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"tag={tag}\ntitle={title}\n"
                     f"zips={','.join(m['zip'] for m in metas)}\n")


def cmd_show(args) -> None:
    plan = json.load(open(args.plan, encoding="utf-8"))
    print(tag_for(plan, args.flavour))


# ----------------------------------------------------------------------- prune

def series_key(tag: str) -> str:
    """"系列"键就是 flavour（只有简体中文，变体段是常量）：hk6.5.6-atm…-sc-hbmenu → hbmenu。

    旧版 tag 末尾还带 -upgrade/-full（两个包各一个 release），先剥掉再取，
    让新旧 tag 落进同一组，免得只有旧 release 残留时永远删不掉。
    """
    for suffix in ("-upgrade", "-full"):
        if tag.endswith(suffix):
            tag = tag[: -len(suffix)]
            break
    return tag.rsplit("-", 1)[-1]


def select_victims(releases: list, keep: int = 1, group_by: str = "series") -> list:
    """从 gh release list 的结果里挑出要删的（纯函数，方便脱网测）。

    group_by=series：每个 flavour 各保留最新 keep 个（默认：hbmenu 就 1 个 release，含两个包）
    group_by=all   ：全局只保留最新 keep 个
    """
    groups: dict = {}
    for rel in releases:
        key = series_key(rel["tagName"]) if group_by == "series" else "all"
        groups.setdefault(key, []).append(rel)

    victims = []
    for items in groups.values():
        items.sort(key=lambda r: r.get("createdAt") or r.get("publishedAt") or "", reverse=True)
        victims.extend(items[keep:])
    victims.sort(key=lambda r: r.get("createdAt") or "", reverse=True)
    return victims


def gh_json(args_list: list):
    out = subprocess.run(["gh"] + args_list, check=True,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return json.loads(out.stdout) if out.stdout.strip() else []


def cmd_prune(args) -> None:
    repo = args.repo or os.environ.get("GITHUB_REPOSITORY") or die("缺少 --repo 或 GITHUB_REPOSITORY")
    releases = gh_json(["release", "list", "--repo", repo, "--limit", str(args.limit),
                        "--json", "tagName,createdAt,publishedAt"])
    if not releases:
        info("没有 release，无需清理")
        return

    victims = select_victims(releases, args.keep, args.group_by)
    if not victims:
        info(f"{len(releases)} 个 release，按 {args.group_by} 保留 {args.keep} 个/组，无需删除")
        return

    for rel in victims:
        tag = rel["tagName"]
        if not args.apply:
            info(f"[dry-run] 将删除 {tag}（含 tag）")
            continue
        info(f"删除 {tag}")
        subprocess.run(["gh", "release", "delete", tag, "--repo", repo, "--yes", "--cleanup-tag"],
                       check=True)
    info(f"共 {'删除' if args.apply else '待删除'} {len(victims)} 个，保留 {len(releases) - len(victims)} 个")


# -------------------------------------------------------------------- templates
# 说明文档统一由 render_notes() 现拼（一个 release 两个包）。


# ------------------------------------------------------------------------ compat

COMPAT_TITLE = """# hekate ↔ HOS ↔ Atmosphère 版本对应表

> 由 `pack.py compat` 自动生成（{generated}）。配对主键是 **HOS 版本**：hekate 决定能否引导该 HOS，
> Atmosphère 决定该 HOS 上能否跑 CFW，`bootloader/sys/emummc.kipm` 与 HOS 绑定。
> **错配的典型症状是 emuMMC 黑屏，不会给任何报错。**

| HOS | hekate / Nyx | easyworld 简中 | Atmosphère+ · build | 可出包 |
| --- | --- | --- | --- | --- |
{rows}

只出简体中文：`✅` 可出包；`✗` 缺 hekate / Atmosphère / 汉化，不出包。
easyworld 通常比上游晚几小时到两天，缺位就等下一轮（不拿英文包顶替）。
"""


def collect_hekate(pages: int) -> list:
    rows = []
    for rel in stable_releases(HEKATE_REPO, pages):
        m_tag = RE_HEKATE_TAG.match(rel["tag_name"])
        if not m_tag:
            continue
        m_hos = RE_HOS_HEKATE.search(rel.get("body") or "")
        m_nyx = RE_NYX.search(rel.get("name") or "")
        rows.append({
            "tag": rel["tag_name"],
            "version": m_tag.group(1),
            "nyx": m_nyx.group(1) if m_nyx else None,
            "hos": m_hos.group(1) if m_hos else None,
            "published_at": rel.get("published_at"),
        })
    return rows


def collect_i18n(pages: int) -> dict:
    """只认简体汉化包（_sc.zip），返回 {版本号: 发布信息}。"""
    out = {}
    for rel in stable_releases(HEKATE_I18N_REPO, pages):
        if any(a["name"].lower().endswith("_sc.zip") for a in rel["assets"]):
            out[rel["tag_name"].lstrip("v")] = {
                "tag": rel["tag_name"],
                "published_at": rel.get("published_at"),
            }
    return out


def collect_atmo(pages: int) -> list:
    rows = []
    for rel in stable_releases(ATMO_REPO, pages):
        name = rel.get("name") or ""
        flav = atmo_flavours(rel)
        version = None
        for cand in (rel["tag_name"].lstrip("+"), name.replace("Atmosphère+ ", "")):
            m2 = RE_ATMO_TAG.match(cand.strip())
            if m2:
                version = m2.group(1)
                break
        rows.append({
            "tag": rel["tag_name"],
            "version": version,
            "hos": rel_hos(rel),
            "published_at": rel.get("published_at"),
            "flavours": {f: {"app": hit["app"], "commit": hit["commit"], "name": hit["asset"]["name"]}
                         for f, hit in flav.items()},
        })
    return rows


def build_compat(hk: list, i18n: dict, atm: list) -> list:
    table: dict = {}

    def row(hos: str) -> dict:
        return table.setdefault(hos, {"hos": hos, "hekate": [], "atmosphere": []})

    for r in hk:
        if r["hos"]:
            row(r["hos"])["hekate"].append(r)
    for r in atm:
        if r["hos"]:
            row(r["hos"])["atmosphere"].append(r)

    rows = []
    for hos in sorted(table, key=vkey, reverse=True):
        item = table[hos]
        item["hekate"].sort(key=lambda r: vkey(r["version"]), reverse=True)
        item["atmosphere"].sort(key=lambda r: vkey(r["version"] or "0"), reverse=True)
        for h in item["hekate"]:
            h["i18n"] = i18n.get(h["version"])
        item["packable"] = bool(item["hekate"] and item["atmosphere"]
                                and any(h["i18n"] for h in item["hekate"]))
        rows.append(item)

    # 只保留该分支覆盖范围内的 HOS：有 Atmosphère 的行，以及 hekate 已先行支持、Atmosphère 还没跟上的更新 HOS。
    # 更老的 HOS 行（hekate 有、这个 fork 根本还没发布）全部丢掉，否则表里 90% 是噪声。
    atmo_hos = [vkey(item["hos"]) for item in rows if item["atmosphere"]]
    if atmo_hos:
        oldest = min(atmo_hos)
        rows = [item for item in rows
                if item["atmosphere"] or (item["hekate"] and vkey(item["hos"]) > oldest)]
    return rows


def render_compat(rows: list, generated: str) -> str:
    lines = []
    for item in rows:
        hk_cell = "<br>".join(
            f"{h['version']}" + (f" / {h['nyx']}" if h["nyx"] else "")
            for h in item["hekate"]) or "—"
        i18n_cell = "✅" if any(h["i18n"] for h in item["hekate"]) else "—"
        at_lines = []
        for a in item["atmosphere"]:
            by_commit: dict = {}
            for f, meta in a["flavours"].items():
                by_commit.setdefault(meta["commit"], set()).add(f)
            parts = [c if "hbmenu" in fl else c + "*" for c, fl in by_commit.items()]
            at_lines.append(f"{a['version'] or '?'}·" + " / ".join(parts))
        at_cell = "<br>".join(at_lines) or "—"
        status = "✅ 可出包" if item["packable"] else "✗ 不出包"
        lines.append(f"| {item['hos']} | {hk_cell} | {i18n_cell} | {at_cell} | {status} |")
    if any("*" in ln for ln in lines):
        lines.append("")
        lines.append("`*` = 该 build 属于 sphaira 变体（1.12.1+ 的 hbmenu 与 sphaira 是两个不同 build）。")
    return COMPAT_TITLE.format(generated=generated, rows="\n".join(lines))


def cmd_compat(args) -> None:
    hk = collect_hekate(args.pages)
    i18n = collect_i18n(args.pages)
    atm = collect_atmo(args.pages)
    if not hk or not atm:
        die("抓不到足够的上游 Release，无法生成对应表")
    rows = build_compat(hk, i18n, atm)
    generated = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")

    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "key": "HOS 版本",
        "sources": {"hekate": HEKATE_REPO, "hekate_i18n": HEKATE_I18N_REPO, "atmosphere": ATMO_REPO},
        "rows": rows,
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    md = render_compat(rows, generated)
    with open(args.md, "w", encoding="utf-8") as fh:
        fh.write(md)

    info(f"对应表 {len(rows)} 行（最新 HOS {rows[0]['hos']}）-> {args.out} / {args.md}")


# ------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="hekate + Atmosphère SD 整合包构建器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("resolve", help="解析最新匹配版本并写出 plan.json")
    p.add_argument("--flavours", default="hbmenu",
                   help="逗号分隔：hbmenu,sphaira（默认只出 hbmenu）")
    p.add_argument("--modes", default="overlay",
                   help="逗号分隔：overlay（覆盖升级）/ full（首装包）；默认只出 overlay")
    p.add_argument("--force", action="store_true",
                   help="跳过 release 预检（强制重建）；也可用环境变量 FORCE=true")
    p.add_argument("--out", default="plan.json")
    p.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("compat", help="生成 hekate ↔ HOS ↔ Atmosphère 对应表")
    p.add_argument("--out", default="compat.json")
    p.add_argument("--md", default="COMPAT.md")
    p.add_argument("--pages", type=int, default=2, help="每个仓库回溯的 Release 页数（每页 100）")
    p.set_defaults(func=cmd_compat)

    p = sub.add_parser("fetch", help="用 gh 下载资产到目录")
    p.add_argument("--plan", default="plan.json")
    p.add_argument("--flavour", default="hbmenu")
    p.add_argument("--dir", required=True)
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("checksum", help="校验资产 sha256")
    p.add_argument("--plan", default="plan.json")
    p.add_argument("--flavour", default="hbmenu")
    p.add_argument("--dir", required=True)
    p.set_defaults(func=cmd_checksum)

    p = sub.add_parser("build", help="合并、自检、打包（一个 flavour 出 overlay + full）")
    p.add_argument("--plan", default="plan.json")
    p.add_argument("--flavour", default="hbmenu")
    p.add_argument("--modes", default="",
                   help="逗号分隔：overlay / full；默认取 plan.json 里的 modes")
    p.add_argument("--dl", required=True)
    p.add_argument("--dist", default="dist")
    p.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("show", help="打印 release tag")
    p.add_argument("--plan", default="plan.json")
    p.add_argument("--flavour", default="hbmenu")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("prune", help="清理旧 release（默认 dry-run，需 --apply 才真删）")
    p.add_argument("--repo", default="", help="owner/repo；默认取 GITHUB_REPOSITORY")
    p.add_argument("--keep", type=int, default=1, help="每组保留几个（默认 1）")
    p.add_argument("--group-by", default="series", choices=["series", "all"],
                   help="series=按 flavour 分组各留 N 个；all=全局只留 N 个")
    p.add_argument("--limit", type=int, default=100, help="最多检查多少个 release")
    p.add_argument("--apply", action="store_true", help="真的删除（默认只打印）")
    p.set_defaults(func=cmd_prune)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
