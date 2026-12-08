# jlc2ad

[![Latest Release](https://img.shields.io/github/v/release/ZHUOZHUOO/jlc2ad?label=Release&color=2563eb)](https://github.com/ZHUOZHUOO/jlc2ad/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-0ea5e9)](https://github.com/ZHUOZHUOO/jlc2ad/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776ab)](#从源码运行与开发)

**jlc2ad** 是一款面向 Altium Designer 的嘉立创（LCSC / EasyEDA）元器件联网搜索、在线高保真预览与原生库入库工具。支持在现代三栏桌面工作台中实时浏览原理图、分层 PCB 封装与 3D 模型，直接无损合并到已有 `.SchLib` / `.PcbLib`（自动嵌入原始高精度 STEP），并支持无需启动 Altium Designer 直接将 `.LibPkg` 原生编译为 `.IntLib` 集成库，同时提供完整的命令行（CLI）接口供脚本与 AI 操控，**全程零缓存、零中间文件残留**。

> **免安装直接下载**：前往 **[GitHub Releases 最新版本](https://github.com/ZHUOZHUOO/jlc2ad/releases/latest)**，或直接下载当前便携版 **[jlc2ad-v1.3.2-win64.zip](https://github.com/ZHUOZHUOO/jlc2ad/releases/download/v1.3.2/jlc2ad-v1.3.2-win64.zip)**（Windows 10/11 64 位，无需安装 Python 或 Altium Designer）。

---

## 界面预览

![jlc2ad 3D 模型与封装叠加预览](docs/images/04-3d-footprint-overlay.png)

| 联网搜索与原理图预览 | PCB 封装按层开关预览 |
| :---: | :---: |
| ![联网搜索与原理图预览](docs/images/01-workbench-search.png) | ![PCB 分层封装预览](docs/images/03-pcb-footprint-layers.png) |

| 多单元原理图（Part A / Part B） | 批量队列入库与目标库清单 |
| :---: | :---: |
| ![多单元原理图预览](docs/images/02-schematic-multipart.png) | ![批量入库与目标库清单](docs/images/05-import-and-inventory.png) |

---

## 快速上手（便携绿色版）

### 第一步：下载与解压
1. 从 [Releases 页面](https://github.com/ZHUOZHUOO/jlc2ad/releases/latest) 下载 `jlc2ad-v1.3.2-win64.zip`。
2. **解压整个 `jlc2ad/` 文件夹**到任意本地路径（例如 `D:\Tools\jlc2ad\`）。
   > 请保留目录内同级的 `_internal/` 文件夹，不要只单独拷贝 `.exe` 文件。
3. 系统要求：**Windows 10 / 11（64 位）**，桌面端直接复用系统内置的 **Microsoft Edge WebView2 Runtime**（Win11 及常规更新后的 Win10 均已自带），全本地资源运行、零外部 CDN。

### 第二步：桌面工作台使用引导（`jlc2ad-gui.exe`）
双击 **`jlc2ad-gui.exe`** 即可启动（在资源管理器中直接双击 `jlc2ad.exe` 也会自动拉起桌面工作台）：

1. **联网搜索器件**：在顶部搜索栏输入型号（如 `BMI088`、`STM32F103C8T6`）、立创 C 编号（如 `C55223571`）、封装或中文关键词（如 `XT30`、`0603 100nF`），按回车检索并支持翻页。
2. **在线高保真预览与预检**：点击左侧任意搜索卡片，中栏会渐进加载：
   - **原理图（Schematic）**：所见即所得的 Altium 原生矢量图，支持滚轮缩放、拖拽平移、网格开关；多单元器件自动提供 `Part A / Part B / ...` 切换。
   - **PCB 封装（Footprint）**：按图层分组渲染，可独立开关顶/底层铜皮、丝印、阻焊、钢网、钻孔、机械层，实时检查焊盘与定位孔。
   - **3D 模型（WebGL）**：自动加载彩色可旋转 3D 模型并支持 **「封装叠加」**（Z=0 焊盘轮廓 + 丝印同屏对照）、顶/正/侧/等轴测视角切换与外形尺寸 HUD（双节点竞速 + 立创轻量网格高速预览，正式入库仍嵌入原始高精度 STEP）。
   - **底部预检条**：实时显示是否可无损转换、阻断原因或提示，以及直达数据手册（Datasheet）链接。
3. **加入待入库队列**：点击卡片上的 **`+ 加入`**，或切换到左侧「入库队列」标签页批量粘贴多个 C 编号（支持空格、换行及中英文逗号/分号分隔），也可直接导入 `.txt` / `.json` 清单文件。
4. **选择目标库并导入**：
   - 在右栏选择 **「导入指定库」**（指定现有或新建 `.SchLib` / `.PcbLib`，可附加独立 `.step` 导出目录）或 **「导出到目录」**（合并一对库或按器件拆分）。
   - 按需调整重名冲突策略（默认跳过已有符号、智能复用同名封装）、3D 嵌入、备份与样式选项。
   - 点击 **「开始导入 / 导出」**，底部可折叠抽屉会实时显示执行日志，并可随时切到「目标库清单」核对库中已有的符号、封装与 3D 数量。
5. **一键编译上层集成库（`.LibPkg` → `.IntLib`）**：
   - 在 **「导入指定库」** 模式下，若所选 `.SchLib` / `.PcbLib` 位于某个 Altium 集成库工程（`.LibPkg`）之下，右侧会自动识别并显示 **「上层集成库 (.LibPkg)」** 卡片，实时展示编译状态（`未编译` / `需重新编译` / `已是最新`）与目标 `.IntLib` 文件名（若存在多个匹配的 `.LibPkg` 可下拉切换）。
   - 入库完成后状态会自动更新为 `需重新编译`。点击 **「重新编译集成库 (.IntLib)」** 即可原生编译并回读校验，遵循「生成 `.bak` 备份」与「兼容重复字段」选项。
   - 卡片默认勾选 **「被 AD 占用时自动委托 AD25/26 热重编并刷新」**。当 `.LibPkg` 的默认 `.IntLib` 已添加到 Altium 的「已安装库（Installed Libraries）」并被运行中的 AD25/26 占用时，工作台会直接通过 `IProject.DM_Compile` 委托 AD 原地重编并在线刷新 Components 面板（自动关闭并重新加载已打开且未修改的 `.SchLib` / `.PcbLib`，并完整保留/还原当前正在编辑的其他工程与激活文档标签页，无需重启 AD）；若检测到源库存在未保存修改、文件为只读属性、UAC 权限不匹配，或 `.IntLib` 处于非已安装库/工程库/关闭工程后的残留僵尸句柄状态，会立即安全中止并给出清晰中文指引，绝不触发 AD 阻塞弹窗。

### 第三步：在 Altium Designer 中使用
- 若是新建的库文件，在 Altium Designer 中直接打开或添加到工程（`Project -> Add Existing to Project`）即可放置器件。
- 若是向已有工程库追加器件，在 Altium 中关闭重开该库文件（或重新加载库面板）即可看到新入库的符号、封装与嵌入 3D Body。通过 `.IntLib` 使用时，热重编会自动刷新库面板，原生编译后也可在 Altium 库面板手动重新加载。
- 仍建议在生产打板前于 Altium 中快速复核关键器件的引脚电气类型、焊盘尺寸与 3D 装配方向。

---

## 命令行接口（CLI / 脚本 / AI 自动化）

`jlc2ad.exe` 是纯控制台程序，终端或脚本中调用不会弹窗，支持 `--json` 机器可读输出与规范退出码（`0` 成功 / `1` 部分器件失败或阻断 / `2` 参数或致命错误）。

*(可选：将解压后的 `jlc2ad\` 目录加入系统环境变量 `PATH`，之后可在任意终端直接使用 `jlc2ad`。)*

```powershell
# 1. 联网搜索立创器件（支持多关键词、分页与 JSON 输出）
jlc2ad search BMI088 --json
jlc2ad search 0603 100nF --page 1 --limit 10

# 2. 只读预检（检查型号、封装、引脚、3D 模型与转换状态，不写任何文件）
jlc2ad inspect C14663 C527477 C55223571
jlc2ad inspect --list parts.json --no-3d --json

# 3. 导入/追加到指定工程库（目标库存在则无损合并，不存在自动新建）
jlc2ad import C14663 C55223571 --schlib .\Parts.SchLib --pcblib .\Parts.PcbLib --backup

# 3b. 入库后自动检测并重新编译上层 .LibPkg -> .IntLib
jlc2ad import C14663 C55223571 --schlib .\Parts.SchLib --pcblib .\Parts.PcbLib --compile-intlib --backup

# 4. 独立原生编译 Altium .LibPkg -> .IntLib（无需安装或打开 Altium Designer）
jlc2ad compile --libpkg .\MyParts.LibPkg --backup
jlc2ad compile --schlib .\Parts.SchLib --pcblib .\Parts.PcbLib --output .\Out\MyParts.IntLib --json

# 5. 从清单文件批量导出到目录，并另存独立 STEP
jlc2ad import --list parts.txt --out-dir .\altium-parts --step-dir .\models
jlc2ad import C14663 C6186 --out-dir .\individual --per-part
jlc2ad import C14663 --step-dir .\models --require-3d

# 6. 查看已有库中的符号、封装与嵌入 3D 统计
jlc2ad list --schlib .\Parts.SchLib --pcblib .\Parts.PcbLib --json
```

`compile` 和 `import --compile-intlib` 默认启用 `--altium-reload`。当运行中的 AD25/26 在「已安装库（Installed Libraries）」中占用默认 `.IntLib` 且 `.LibPkg` 源库路径有效时，工具会自动委托 AD 原地热重编并刷新已安装库（不干扰其他打开工程与未保存文档，自动重载未修改的已打开 `.SchLib` / `.PcbLib`；若源库存在未保存修改、文件只读、权限不匹配或非已安装库僵尸句柄则会快速安全中止）。使用 `--no-altium-reload` 可关闭委托。成功使用热重编时，文本输出会显示 `[Altium live reload]`，JSON 会报告 `compile_backend` 和 `reloaded_in_altium`。

<details>
<summary>查看详细参数说明与核心转换规则</summary>

- **编号清单格式**：`.txt` 支持空白、中英文逗号/分号分隔与 `#` 行内注释；`.json` 支持 `["C14663", "C6186"]` 或 `{"parts": ["C14663", "C6186"]}`（`--list` 兼容别名 `--parts-file`）。
- **输出目标**：`--schlib`、`--pcblib` 可单独或成对使用；`--out-dir` 默认生成 `jlc2ad.SchLib` / `jlc2ad.PcbLib`，加 `--per-part` 按 C 编号拆分；`--out-dir` 与指定库路径互斥；`--step-dir` 可独立或组合使用。
- **3D 与封装几何精度**：
  - 正式入库默认下载并嵌入原始高精度 STEP 到 `Mechanical 1`（`--no-3d` 关闭，`--require-3d` 强制缺失即失败）；省略 EasyEDA `ComponentShapeLayer`（原 `Mechanical 13`）实心投影。
  - 原生支持多单元符号（`subparts` / `Part A, B, ...`）、`PAD`（含斜角焊盘自校验、槽孔相对旋转与自定义多边形焊盘）、`VIA`、`RECT`、`HOLE`（按半径 `× 20 mil` 精确换算非金属化定位孔全直径）。
  - 带曲线的实心区域（`SOLIDREGION`）坚持**精确无损优先**（支持 SVG 隐式重复命令、双弧实心丝印标记以及任意方向/起点的圆头胶囊、L 形/U 形原生 `Track`）；无法精确映射的**非铜层**实心曲线自动回退至 `≤ 0.01 mm` 高精度多边形逼近（支持多子路径及内孔）并输出提示；**电气铜层曲线及 `npth`/常规 `cutout` 严格阻断**。
- **冲突与原子写入安全**：
  - `--on-conflict skip`（默认）跳过已有符号、自动复用同名封装并链接新符号；`overwrite` 覆盖替换冲突项且保持其余符号、封装与嵌入 3D 字节无损；`error` 拦截冲突项。
  - **历史 `.PcbLib` OLE 原始流级无损合并**：向已有 `.PcbLib` 追加或覆盖封装时，直接逐字节原样透传所有未改动历史封装的 OLE 子流、历史 3D 模型记录（含 Altium 中文文件名 `UNICODE=EXISTS` / GBK 记录）、GBK 中文封装名以及库级附加流（`EmbeddedFonts`、`PadViaLibrary`、`Textures`、`LayerKindMapping`、`FileVersionInfo` 等），绝不重序列化未改动老封装，并对所有保留流做逐字节 SHA-256 回读校验。
  - **已有 `.SchLib` 重复字段兼容（默认开启）**：`import`、`list` 与 `compile` 均支持 `--allow-dup-fields` / `--no-allow-dup-fields`（桌面端右侧默认勾选），遇到老库记录中的重复字段（如 `LOCATION.Y_FRAC`）或非标准大小写变体时，在临时副本上按 Altium 原生规则（保留最后值）安全去重并输出日志告警，关闭后回到严格报错模式。
  - **原生 `.LibPkg` → `.IntLib` 编译**：支持通过 `jlc2ad compile`（`--libpkg` 或 `--schlib`/`--pcblib` 自动向上发现，支持 `--output`、`--backup`、`--json`）、`jlc2ad import --compile-intlib` 以及桌面工作台一键按钮直接生成原生 OLE v3 `.IntLib`（零 CLSID、`%UTF8%` 中文封装名支持、完整 `LibCrossRef.Txt` 与 `Parameters   .bin` 索引、逐流 SHA-256 与大文件 FAT 链回读校验、原子替换与 Windows 文件占用检测）。
  - 原生库写入在系统临时目录完成二进制回读校验后原子替换。原生写入与 AD 热重编均可通过 `--backup` 保留 `.bak`，并会清理临时文件。
- **内置零配置样式**：符号 `Design Item ID` / `Lib Reference` 使用厂家型号，可见 `Comment`/`Value` 自动去除 `_C编号` 后缀；默认应用 `Times New Roman`、引脚 `10 pt`、仅将蓝字 `#0000FF` / `#000080` 替换为 `#880000`（可用 `--no-restyle` 关闭，或通过 `--style-config <json>` 自定义）。

</details>

---

## 从源码运行与开发

环境要求：Windows + **Python 3.12+**。

```powershell
git clone https://github.com/ZHUOZHUOO/jlc2ad.git
cd jlc2ad
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .

# 启动桌面工作台
.\.venv\Scripts\python.exe -m jlc2ad.gui

# 运行命令行工具
.\.venv\Scripts\python.exe -m jlc2ad --help
```

### 本地离线测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m jlc2ad.gui --self-test
```

测试套件包含 171 项离线回归与集成用例，基于 12 颗真实器件快照并通过 OpenCASCADE 在系统临时目录生成测试 STEP，完整覆盖搜索、预览、精确无损与非铜层曲面逼近、双节点竞速、封装叠加、历史 `.PcbLib` OLE 无损合并、已有 `.SchLib` 重复字段兼容开关、原生 `.LibPkg` 发现与 `.IntLib` 编译、AD 热重编的模拟调用、合并事务、CLI 与 WebView2 抽屉布局。

### 自行构建 Windows 便携 EXE

```powershell
.\.venv\Scripts\python.exe -m pip install '.[exe]'
.\packaging\build_exe.ps1
.\dist\jlc2ad\jlc2ad.exe --version
Start-Process -FilePath .\dist\jlc2ad\jlc2ad-gui.exe -ArgumentList '--self-test' -WindowStyle Hidden -Wait
```

打包输出位于 `dist\jlc2ad\`（CLI 与 GUI 共享 `_internal\` 运行库，构建脚本会自动清理临时 `build/` 目录）。

---

## 开源许可与声明

- 元器件原始数据来自嘉立创 / EasyEDA 公开接口。
- 第三方依赖许可详情见 [THIRD_PARTY.md](THIRD_PARTY.md) 与 [LICENSES/altium-monkey-LICENSE.txt](LICENSES/altium-monkey-LICENSE.txt)（`altium-monkey` 使用 AGPL-3.0 协议，OpenCASCADE / `cadquery-ocp-novtk` 使用 LGPL-2.1 协议，分发二进制时请随附许可文件）。
