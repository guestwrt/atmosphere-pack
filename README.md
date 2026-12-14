# atmosphere-pack

自动把 [hekate](https://github.com/easyworld/hekate)（汉化）+ [Atmosphère+](https://github.com/borntohonk/Atmosphere) 配对打包成 Switch SD 卡整合包。版本按 **HOS** 对齐，上游发新版才出新包。

## 生成什么

每次运行出两个 release：

| 包 | tag 后缀 | 用途 |
|---|---|---|
| 覆盖升级包 | `-upgrade` | 覆盖到已有的卡，不改你的配置 |
| 首装包 | `-full` | 空卡解压即用 |

每个 release 带 4 个附件：`<tag>.zip`、`SHA256SUMS`、`COMPAT.md`（hekate ↔ HOS ↔ Atmosphère 对应表）、`compat.json`。

包内是 `atmosphere/`、`bootloader/`（启动项、启动 logo、Nyx 图标）、`switch/`、`hbmenu.nro`、`payload.bin`；
首装包另带 `exosphere.ini`、`atmosphere/config/*.ini` 和启动菜单。

## 附带的 payload 工具（构建时抓最新版）

`bootloader/payloads/` 里的 4 个工具不再手工维护，`resolve` 时各自去上游取**最新稳定 Release**：

| 卡上文件 | 上游仓库 | 取法 |
|---|---|---|
| `CommonProblemResolver.bin` | `zdm65477730/CommonProblemResolver` | 资产即 payload |
| `Lockpick_RCM.bin` | `impeeza/Lockpick_RCMDecScots` | 从 `_Hekate.zip` 抽 bin |
| `TegraExplorer.bin` | `suchmememanyskill/TegraExplorer` | 资产即 payload |
| `Warmboot_Extractor.bin` | `sthetix/Warmboot-Extractor` | 从 zip 抽 bin |

版本在 `resolve` 阶段钉进 `plan.json`（含资产 id / 大小 / sha256），`build` 时校验 payload 头
`08 00 4F E2`：对不上就剔除该工具并告警，避免把 `.nro` 之类混进 `payloads/`。
某个工具拿不到稳定版或资产改名，只 `warn` 跳过，不影响出包；
要增删工具改 `scripts/pack.py` 的 `EXTRA_PAYLOADS`（`name` / `assets` / `member`）。