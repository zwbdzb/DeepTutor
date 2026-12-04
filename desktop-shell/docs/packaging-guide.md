# ThinkBuddy 打包指南：从源码到安装包

> 面向团队成员的打包机制科普 + 操作手册。读完你只需要记住**一条命令**和**四步自检**。
>
> - 一条命令：`powershell -ExecutionPolicy Bypass -File build\build.ps1`（Windows）
> - macOS：见 §9（无 Inno 安装包环节，产物为 `.app`）
> - 四步自检：见 §6
>
> 相关决策记录：ADR-004（标题栏账号区）、ADR-005（运行时解析顺序）、ADR-003（登录门禁）。

## 1. 总览：三层源码，一条流水线

DeepTutor 仓库里住着三个**可以独立变化**的部分，打包就是把它们组合成两个 exe：

```
┌─────────────┐   ┌──────────────────┐   ┌──────────────────┐
│  web 前端    │   │  deeptutor 后端   │   │ desktop-shell 壳  │
│  (Next.js)  │   │ (Python 包 + CLI) │   │   (pywebview)    │
└──────┬──────┘   └────────┬─────────┘   └────────┬─────────┘
       │                   │                      │
       ▼ ①                 ▼ ②                    ▼ ③
  npm run build      build_runtime.py         PyInstaller
  + prepare_web_     (组装 staging 运行时      (打壳 → dist\
   package.py         + 版本门禁 + rebrand)     ThinkBuddyDesktop.exe)
       │                   │                      │
       └─► deeptutor_web 随 pip 装入 staging       │
                           │                      │
                           ▼ ④                    │
                     Inno Setup (ISCC) ───────────┘
                     dist\ThinkBuddySetup.exe
                     (壳 exe + staging 完整运行时树)
```

① → ④ 由 `build\build.ps1` 一条命令串起来；安装包版本号在 ④ 自动读自 `deeptutor/__version__.py`。

## 2. 三个概念

### 2.1 runtime（离线运行时）——"给用户机器发的整套环境"

用户是普通 Windows 用户：机器上没有 Python、没有 Node.js，也可能没网。但 deeptutor
后端是 Python 程序、前端需要 Node 跑服务。所以要把"能跑 deeptutor 的一切"随身带上：

```
runtime/
  python/   # python.org 官方 embeddable 版 Python 3.12（免安装、可移动）
            #   └─ Lib/site-packages 里用 pip 装进了【本地源码】的 deeptutor
  node/     # 便携版 Node.js 22 LTS（node.exe + npm，免安装）
```

三个关键机制（都在 `tools/build_runtime.py` 里）：

| 机制 | 函数 | 作用 |
|---|---|---|
| 本地源安装 | `install_deeptutor()` | `pip install --target ... D:\studio\DeepTutor`——**装的是硬盘上的源码，不是 PyPI**。PyPI 版本滞后且不含自研修复（历史事故：打出 1.6.7 而仓库已 1.6.8） |
| 版本门禁 | `version_gate()` | 装完真实执行一遍 staging 里的 python，读出 `deeptutor.__version__` 与源码版本**逐字对比**，不一致直接构建失败。防"1.6.9 冒充 1.6.10"的闸门 |
| 指纹增量 | `source_fingerprint()` | 对 `deeptutor/`、`deeptutor_cli/`、`deeptutor_web/`、`pyproject.toml` 全部文件算 SHA256。源码没变 → 跳过重装只跑门禁（十几秒）；变了 → 自动重装 |

- **staging 目录** `desktop-shell/runtime-build/staging/` 是"组装车间"：运行时在这里拼装、过门禁。
- 之后两个去向：打成 `dist/runtime.zip`（`-MakeZip` 时，给 onefile 壳内嵌、首启自解压到
  `%LOCALAPPDATA%\ThinkBuddy\runtime` 托管缓存），或被 Inno Setup **原样拷进安装包**（默认路径）。
- 下载缓存：python/node 安装 zip 存在 `runtime-build/cache/`，只有首次需要联网下载。

### 2.2 PyInstaller——"把壳变成一个 exe"

**壳（shell）**指 `desktop-shell/desktop/` 下的 Python 程序：pywebview 窗口（ThinkBuddy
窗口、标题栏、账号区）+ 启动后端、寻找运行时的逻辑。它本身很小。

PyInstaller 把 `desktop/main.py` 连同依赖的 Python 库（pywebview 等）编译成**单个 exe**：
`dist/ThinkBuddyDesktop.exe`（约 13–14MB）。

最容易误解的点：**这个 exe 里没有 deeptutor 本体**。看它的配方 `build/ThinkBuddyDesktop.spec`：

```python
datas = [
    (assets/icon.ico, "assets"),   # 桌面/快捷方式图标
    (assets/icon.png, "assets"),   # 托盘图标 / macOS .icns 源
    (assets/icon_owl.png, "assets"),  # 登录页无外框猫头鹰
]
runtime_zip = DIST / "runtime.zip"
if runtime_zip.exists():            # 只有 zip 存在才内嵌
    datas.append((runtime_zip, "."))
```

`.spec` 就是 PyInstaller 的"菜谱"：入口 py、`hiddenimports`（`webview.platforms.winforms`
等动态导入的模块必须显式列出）、`console=False`（双击不出黑框）。

### 2.3 Inno Setup——"把 exe + runtime 缝成双击安装包"

`build/installer.iss` 是 Inno Setup 脚本，干三件事：

1. 把 `dist/ThinkBuddyDesktop.exe` 和 **staging 运行时树原样拷贝**
   （`Source: "..\runtime-build\staging\*"; DestDir: "{app}\runtime"`）压成 `ThinkBuddySetup.exe`；
2. **版本号自动注入**：build.ps1 编译前读 `deeptutor/__version__.py`，经
   `/DMyAppVersion=0.2.0+dt1.6.10` 传给 iss——安装包属性里的版本永远跟随后端，不用手改。
   裸跑 ISCC 会得到占位版本 `0.2.0+dtSET-BY-build.ps1`（故意难看，便于识别无效包）；
3. **升级清扫**：`[InstallDelete]` 装新版时自动删 `%LOCALAPPDATA%\ThinkBuddy\runtime`
   旧托管缓存（ADR-005 遮蔽事故的修复）。

## 3. 流水线逐步（build.ps1 在做什么）

| 阶段 | 日志 | 脚本 | 输入 → 输出 | 增量行为 |
|---|---|---|---|---|
| ① 前端构建 | `[0/3]` | `web/` 下 `npm run build` + `scripts/prepare_web_package.py --skip-build` | 前端源码 → `deeptutor_web/`（server.js 就绪） | npm 自身缓存 |
| ② 运行时组装 | `[1/3]` | `tools/build_runtime.py --no-zip` | 本地源码 + cache 里的 python/node zip → `runtime-build/staging/` | 版本一致且指纹未变 → 只跑冒烟+门禁（十几秒）；否则自动重装 |
| 2b 改品牌 | `[1b]` | `tools/rebrand.py` | staging → staging | 幂等，秒级 |
| ③ 壳编译 | `[2/3]` | `python -m PyInstaller --noconfirm --clean build\ThinkBuddyDesktop.spec` | desktop/ → `dist/ThinkBuddyDesktop.exe` | 每次全量重打 |
| 2b 便携包 | `[2b]` | `tools/make_portable.py`（仅 `-MakePortable`） | staging → `dist/ThinkBuddyPortable.zip` | 慢：~500MB / 2.1 万文件 / 约 8 分钟 |
| ④ 安装包 | `[3/3]` | `ISCC /DMyAppVersion=... build\installer.iss` | 壳 exe + staging → `dist/ThinkBuddySetup.exe` | 每次全量重编（lzma2 压缩耗时主要在这） |

前置条件（一次性）：

```powershell
# desktop-shell/.venv：壳的构建环境（PyInstaller 在这里）
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -U pip pywebview pystray pillow pyinstaller
# Inno Setup 7：https://jrsoftware.org/isdl.php（默认安装路径即可被自动找到）
# Node + npm：前端构建用
```

## 4. 安装位置：装完之后东西都在哪

双击 `ThinkBuddySetup.exe`（`PrivilegesRequired=lowest`，按用户装、不弹 UAC）后：

| 位置 | 内容 | 生命周期 |
|---|---|---|
| `%LOCALAPPDATA%\Programs\ThinkBuddy\`（iss 里的 `{app}`） | `ThinkBuddyDesktop.exe` + `assets\` + `runtime\`（完整运行时树） | 随安装/卸载增删 |
| `%LOCALAPPDATA%\ThinkBuddy\`（其余部分） | 壳日志 `logs\app.log`、更新下载缓存 `updates\` | 升级清扫清 runtime；卸载时清 updates |
| `%USERPROFILE%\ThinkBuddy\` | 学习数据/工作区：知识库、对话、记忆 | **卸载也保留**，与程序分离 |
| 开始菜单 + 桌面（可选勾选） | 快捷方式 → `{app}\ThinkBuddyDesktop.exe` | 随安装/卸载增删 |

要点：**程序和数据分离**。重装/升级只动前两行；用户数据在第三行，永不丢。
（可用环境变量 `DEEPTUTOR_DESKTOP_ROOT` / `DEEPTUTOR_DESKTOP_HOME` 重定向，便携场景用。）

壳运行时选哪棵运行时树，由 `desktop/runtime.py` 的 `select_runtime_base()` 统一裁决：
exe 旁自带 > 解包目录 > `%LOCALAPPDATA%` 托管缓存，且**版本严格更高才允许缓存越位**
（ADR-005）——所以"跑起来的版本"和"关于页显示的版本"永远同源。

## 5. 怎么打包

### 5.1 一条命令（日常答案）

无论改了什么，都是同一条命令——`build.ps1` 内部有增量机制，没变的部分自动秒过：

```powershell
cd D:\studio\DeepTutor\desktop-shell
powershell -ExecutionPolicy Bypass -File build\build.ps1
```

### 5.2 改动范围 → 耗时感受

| 你改了什么 | ① 前端 | ② 运行时 | ③ 壳 | ④ 安装包 | 整体感受 |
|---|---|---|---|---|---|
| deeptutor 后端 `.py` | 重跑 | **自动重装** + 门禁 | 重打 | 重编 | 十几分钟 |
| web 前端 | 重跑 | 指纹变了 → 自动重装 | 重打 | 重编 | 十几分钟 |
| 只改壳（`desktop/` 下） | 很快 | **秒过**（版本同+指纹未变） | 重打 | 重编 | 2~3 分钟 |
| 升版本发布 | — | 重装 | 重打 | 重编 | 先改 `deeptutor/__version__.py` |

### 5.3 开关

```powershell
build\build.ps1 -SkipInstaller   # 只要 ThinkBuddyDesktop.exe，不编安装包（调试壳最快）
build\build.ps1 -MakePortable    # 额外做 ThinkBuddyPortable.zip（~8 分钟，默认不做）
build\build.ps1 -MakeZip         # 额外产 dist/runtime.zip（onefile 分发路径用）
build\build.ps1 -ZstdArchive     # 运行时归档用 .tar.zst 而非 .tar.xz（CI 默认启用）
```

> **`-ZstdArchive`（CI 已默认启用，本地默认关闭）**：把 `[2c]` 的 `runtime.tar.xz` 换成
> `runtime.tar.zst`，installer 侧通过 `{#RuntimeArchive}` 自动跟随，仍是单趟
> `tar -xf` 解压（bsdtar ≥ 3.3 原生支持 zstd）。
> 本机实测（8,000 文件子集）：zstd-19 比 xz-3 **体积小 5.3%**、解压 **快 28.6%**。
> 需要 `zstd.exe`（PATH 或 `tools\bin\zstd.exe`），或 Python 3.14+ 的
> `compression.zstd` 作回退；都没有会直接报错，不静默降级。
> 找到 `zstd.exe` 时 build.ps1 会把它复制到 `build\` 并随包投递到 `{app}\tools`
> ——老系统（bsdtar < 3.3）解压失败时由它 + tar 管道兜底。
> 决策记录：`docs/packaging-optimization.md` §12。
> 决策数据与启用前置条件见 [`packaging-optimization.md`](packaging-optimization.md) §6。

> `-SkipRuntime` 参数仅为兼容保留：**版本门禁现在永远执行，无法跳过**（曾因跳过
> 把 1.6.9 旧运行时打进新包，见 ADR-005）。日常不需要传它。

### 5.4 手动分步（理解流水线的最好方式）

`build.ps1` 逐行做的事，等价于：

```powershell
cd D:\studio\DeepTutor\desktop-shell

# ① 前端构建（产出 deeptutor_web 需要的 .next/standalone）
cd D:\studio\DeepTutor\web ; npm run build
cd D:\studio\DeepTutor
.venv 对应的 python scripts\prepare_web_package.py --skip-build

# ② 运行时组装 + 版本门禁（staging 已就绪且源码未变时只跑门禁，十几秒）
cd D:\studio\DeepTutor\desktop-shell
.\.venv\Scripts\python tools\build_runtime.py --no-zip
.\.venv\Scripts\python tools\rebrand.py          # 2b：staging 里 DeepTutor → ThinkBuddy

# ③ 壳编译
.\.venv\Scripts\python -m PyInstaller --noconfirm --clean build\ThinkBuddyDesktop.spec

# ④ 安装包（版本号手动传；build.ps1 跑时自动读）
& "C:\Program Files\Inno Setup 7\ISCC.exe" /DMyAppVersion=0.2.0+dt1.6.10 build\installer.iss
```

## 6. 交付前自检清单（打完 ≠ 完成）

1. **看门禁日志**：构建输出必须有
   `VERSION GATE OK: deeptutor <版本> == source <版本>`。
   出现 `VERSION GATE FAILED: staging has deeptutor X but source is Y` → staging 有残留，
   用 `tools\build_runtime.py --force-deeptutor`（顽固时 `--clean`）重装；
2. **看产物时间戳**：`dir dist\*.exe`，两个 exe 的修改时间应该是刚刚；
3. **查安装包版本**：右键 `ThinkBuddySetup.exe` → 属性 → 详细信息 → ProductVersion 应为
   `0.2.0+dt<源码版本>`。看到 `dtSET-BY-build.ps1` = 绕过 build.ps1 裸跑的 ISCC，无效包；
4. **装机验证**：安装后侧边栏徽章/关于页应显示新版本（壳读的运行时与显示版本同源，ADR-005）。

### 6.1 运行时构成审计（`tools\audit_staging.py`，只读）

「安装慢」要先看 staging 到底有多少文件、都是什么，而不是先换压缩算法：
同一台机器上 bsdtar 解小文件约 **0.39 ms/个**，Inno 逐文件写入约 **6.21 ms/个**
（见 `build/installer.iss` 注释里的历史实测），所以文件数才是主变量。

```powershell
cd desktop-shell
.venv\Scripts\python.exe tools\audit_staging.py --top 20 --json "$env:TEMP\audit-staging.json"
```

- **只读**：不删不改 staging，唯一副作用是 `--json` 落一份报告文件；
- **输出**：总体 / 按扩展名 / 按子树 / 按叶子目录（TopN）+ `.py`/`.pyc` 配对
  + 裁剪信号（`node/npm`、`node/include`、`*.map`、`.dist-info`、`test*/` 目录内文件数）；
- **只给数据、不给结论**：任何裁剪规则都必须先看这里的分布再定；**禁止**用 `**/tests`
  这类跨树通配（会误伤 setuptools/urllib3 等包内被 `__init__` 引用的 tests 子包）；
- `.pyc`-only 分发已被否决（traceback 丢失 + `pkgutil.iter_modules` 动态插件发现失效），
  审计里只做量化，不做建议；
- CI 的 build job 已内置同一只读步骤，报告以 `staging-audit` artifact 上传，
  便于两次构建之间对比回归。

## 7. 已知坑

- **直接 `.\build.ps1` 报"在此系统上禁止运行脚本"**：Windows PowerShell 默认执行策略
  是 `Restricted`。推荐按 §5.1 的标准姿势跑（`powershell -ExecutionPolicy Bypass -File
  build\build.ps1`，只对当次进程生效、零系统改动）；想永久 `.\build.ps1` 可执行一次
  `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`（本地脚本放行、下载脚本仍需签名）；
- **打包前关掉正在运行的 ThinkBuddy**：staging 里的 python.exe 被占用时，清理旧文件会
  显式报错退出（故意设计：宁可构建失败，不打包混合运行时——曾产出"1.6.10 版本号 +
  1.6.9 前端 chunk"的混合体并通过门禁）。杀毒软件扫描占用也会触发，重试即可；
- **别在 WorkBuddy 等智能体沙箱里跑重活**（npm build / PyInstaller / ISCC）：
  沙箱限流 + 批量删除守卫会干扰。在普通 PowerShell 窗口跑；
- **别手动改 `installer.iss` 里的版本号**：由 build.ps1 自动注入，手改会在下次构建被覆盖；
- **`pip install --target` 不卸旧版本**（会叠加 dist-info）：build_runtime.py 已在重装前
  先清旧 `deeptutor*`，且清理失败会显式报错，不要绕过；
- **[1/3] 阶段 pip 报 `SSL: UNEXPECTED_EOF_WHILE_READING` / "Could not find a version
  ... PyYAML"**：国内直连 pypi.org 被掐（实测 curl 12s 无响应），不是代码问题。
  2026-09-24 起 `build_runtime.py` 的 pip 默认走清华镜像（`DEFAULT_PIP_INDEX_URL`）；
  想换源/走代理，在跑 build.ps1 前设置环境变量 `PIP_INDEX_URL`（脚本 setdefault，
  用户设置优先）。注意 `-SkipRuntime` 救不了这个——它只是兼容保留，运行时构建与
  版本门禁无条件执行。

## 8. 参考

| 文件 | 角色 |
|---|---|
| `build/build.ps1` | 一键流水线（本指南 §3 的编排者，Windows） |
| `tools/build_runtime.py` | 运行时组装 + 版本门禁 + 指纹增量 |
| `tools/rebrand.py` | staging 品牌改写（幂等） |
| `tools/inject_version.py` | 壳版本注入 `<引擎版本>.<MMDDHHmm>`（§9；打包前注入、打包后 `--restore`） |
| `build/ThinkBuddyDesktop.spec` | PyInstaller 配方（壳 exe，Windows） |
| `build/ThinkBuddyDesktop-mac.spec` | PyInstaller 配方（壳 `.app`，macOS） |
| `build/installer.iss` | Inno Setup 脚本（安装包 + 升级清扫） |
| `desktop/runtime.py` | 运行时解析顺序（exe 旁 > 解包 > 缓存，版本择优） |
| `docs/adr/ADR-004` | 标题栏账号区（登录入口迁移 + macOS 实现） |
| `docs/adr/ADR-005` | 运行时解析顺序事故与修复 |

## 9. macOS 打包（2026-10-16 起）

mac 没有 Inno Setup 安装包环节，产物是 `dist/ThinkBuddy.app`
（+ 手动 zip/dmg 分发）。运行时组装、版本门禁、rebrand 与 Windows 完全
共用同一套脚本。

### 9.1 前置条件（一次性）

```bash
cd desktop-shell
python3 -m venv .venv
.venv/bin/pip install -U pip pywebview pillow pyinstaller
# Node + npm：前端构建用
```

### 9.2 流水线（等价于 build.ps1 的 mac 分步）

```bash
cd /path/to/DeepTutor

# ⓪ 生成图标（mac spec 引用 assets/icon.icns，仓库无现成文件时才需要）
ICONSET=/tmp/icon.iconset; SRC=desktop-shell/assets/icon.png; mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$SRC" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  d=$((s*2)); sips -z $d $d "$SRC" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
sips -z 1024 1024 "$SRC" --out "$ICONSET/icon_512x512@2x.png" >/dev/null
iconutil -c icns "$ICONSET" -o desktop-shell/assets/icon.icns

# ① 前端构建 + 刷新 deeptutor_web 包
cd web && npm ci --legacy-peer-deps && npm run build && cd ..
python3 scripts/prepare_web_package.py --skip-build

# ② 运行时组装 + 版本门禁 + rebrand（mac 必须内嵌 runtime.zip，不加 --no-zip）
cd desktop-shell
export BUILD_PY=$(which python3.12)
# build_runtime 在打 runtime.zip 之前会内置执行 rebrand + 安全自检
# （2026-10-19 修复：此前 rebrand 在 zip 之后才跑，dmg 里品牌未换）。
# 之后的 rebrand.py 幂等重刷，主要覆盖 staging 磁盘目录（便携 zip 流程用）。
.venv/bin/python tools/build_runtime.py --arch $(uname -m)
.venv/bin/python tools/rebrand.py

# ③ 壳版本注入（对齐 Windows：__version__ = 引擎版本.MMDDHHmm）
.venv/bin/python tools/inject_version.py

# ④ 壳编译
.venv/bin/python -m PyInstaller --noconfirm build/ThinkBuddyDesktop-mac.spec

# ⑤ 还原源码开发态版本号
.venv/bin/python tools/inject_version.py --restore
```

产物：`desktop-shell/dist/ThinkBuddy.app`。分发打包（dmg/zip 文件名保留，仅内部 .app 叫 ThinkBuddy.app）：

```bash
cd dist
ditto -c -k --keepParent ThinkBuddy.app ThinkBuddyDesktop-mac-x86_64.zip
# 或
hdiutil create -volname "ThinkBuddy" -srcfolder ThinkBuddy.app \
  -ov -format UDZO ThinkBuddyDesktop-mac-x86_64.dmg
```

### 9.3 mac 与 Windows 的差异

| 环节 | Windows | macOS |
|---|---|---|
| 安装包 | Inno Setup `ThinkBuddySetup.exe` | 无（`.app` 直接分发）；更新只提示到官网下载 |
| 壳版本号 | build.ps1 注入 | `tools/inject_version.py` 注入（同格式） |
| runtime 托管 | `%LOCALAPPDATA%\ThinkBuddy\runtime` | `~/Library/Application Support/ThinkBuddy/runtime`（首启自解压 10–30s） |
| 弹窗 | ctypes MessageBoxW | osascript（**禁用 tkinter**——会在 pywebview 进程里再起 NSApplication，SIGILL 崩溃，见 ADR-004） |
| 更新检查 SSL | WinHTTP 系统信任库 | `updater._system_ssl_context()`：导出系统钥匙串证书灌入 SSL context（代理自签根证书场景） |
| 账号区 | WinForms 自绘 chip | `NSTitlebarAccessoryViewController` + `NSButton` + `NSMenu`（ADR-004 mac 节） |
| 应用菜单 | 菜单栏由 winforms 渲染 | 顶部系统菜单栏；pywebview 英文应用菜单由 `menubar.localize_app_menu()` 重建为中文 |
| 未签名行为 | 无影响 | 首次打开需右键 → 打开 绕过 Gatekeeper |

### 9.4 mac 自检清单

1. `VERSION GATE OK` 门禁日志（与 Windows 同一关）；
2. `dist/ThinkBuddy.app` 存在且时间戳是刚刚；
3. 启动后日志 `=== ThinkBuddy v<引擎版本>.<时间戳> starting ===`（例
   `v1.6.15.10161557`）——引擎版本取自 `deeptutor/__version__.py`，时间戳为
   构建时刻；版本号只有裸引擎版本、没带时间戳 = 忘了跑 `inject_version.py`；
4. 顶部应用菜单为中文、账号 chip 点击有下拉、关于/检查更新可用。
