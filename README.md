# jlc2ad

jlc2ad 是一款独立的嘉立创（LCSC / EasyEDA）元器件联网搜索、在线预览与 Altium Designer 库转换入库工具。支持在现代三栏桌面工作台中联网搜器件、在线交互预览原理图/分层封装/3D 模型，并直接无损合并到指定的 `.SchLib` / `.PcbLib`（同时支持完整 CLI 命令与 JSON 输出，全程零中间文件残留）。

## 直接使用（打包版 EXE）

打开 `dist\jlc2ad\` 目录即可直接使用，无需安装 Python（复用 Windows 10/11 内置 Edge WebView2，全本地打包、零外部 CDN）：

- **桌面工作台**：直接双击 `dist\jlc2ad\jlc2ad-gui.exe`（无黑框窗口）；在资源管理器直接双击 `dist\jlc2ad\jlc2ad.exe` 也会自动拉起桌面工作台。
  - **顶部联网搜索**：支持型号、C 编号、封装、中文描述关键词搜索（回车检索、支持翻页），支持深色/浅色主题切换。
  - **左栏（选型与队列）**：搜索卡片一键「+ 加入」入库队列，也支持在「入库队列」中批量粘贴 C 编号或导入 `.txt` / `.json`。
  - **中栏（高保真在线预览）**：点击任意器件实时渐进加载所见即所得的 **Altium 原理图矢量 SVG**（滚轮缩放/拖拽平移/网格，多单元器件支持 `Part A / B / ...` 切换）、**PCB 分层封装矢量 SVG**（支持按铜皮/丝印/阻焊/钢网/钻孔/机械层一键开关）、以及 **WebGL 3D 彩色可旋转预览**（并行轻量网格加速加载，支持 360° 拖拽旋转、顶视/正视/侧视/等轴测切换与 Z=0 焊盘叠加），同时显示预检阻断/提示与数据手册链接。
  - **右栏与底部抽屉**：自由选择「导入指定 `.SchLib`/`.PcbLib`」或「导出到目录（合并/按器件拆分）」、可选 STEP 目录、冲突策略与 3D/样式/备份开关；底部可折叠抽屉实时展示执行日志与目标库清单。
- **命令行 / 脚本操控**：在终端或脚本中调用 `dist\jlc2ad\jlc2ad.exe`（可将 `dist\jlc2ad` 加入系统 `PATH` 后直接运行 `jlc2ad`）。终端无参数运行会输出帮助并返回退出码 `2`，不会误弹窗口。

## 从源码安装与启动

在 Windows PowerShell 中使用 Python 3.12（已有 `.venv` 时可直接复用）：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\jlc2ad-gui.exe
```

在源码目录也可以直接运行 `.\.venv\Scripts\python.exe -m jlc2ad.gui` 或 `.\.venv\Scripts\python.exe -m jlc2ad ...`。

## 命令行接口（CLI）

```powershell
# 联网搜索立创器件（支持多关键词、分页与 JSON 输出）
jlc2ad search BMI088 --json
jlc2ad search 0603 100nF --page 1 --limit 10

# 只读预检（检查型号、封装、引脚、3D 模型与无损转换状态，不写文件）
jlc2ad inspect C14663 C527477 C55223571
jlc2ad inspect --list parts.json --no-3d --json

# 导入/追加到指定工程库（存在则无损合并，不存在自动新建）
jlc2ad import C14663 C55223571 --schlib .\Parts.SchLib --pcblib .\Parts.PcbLib --backup

# 批量清单导出到目录，并另存独立 STEP
jlc2ad import --list parts.txt --out-dir .\altium-parts --step-dir .\models
jlc2ad import C14663 C6186 --out-dir .\individual --per-part
jlc2ad import C14663 --step-dir .\models --require-3d

# 查看已有库中的符号、封装与嵌入 3D 统计
jlc2ad list --schlib .\Parts.SchLib --pcblib .\Parts.PcbLib --json
```

### 核心行为与规则边界
- **编号清单格式**：`.txt` 支持空白、中英文逗号/分号分隔与 `#` 行内注释；`.json` 支持 `["C14663", "C6186"]` 或 `{"parts": ["C14663", "C6186"]}`（`--list` 兼容别名 `--parts-file`）。
- **输出目标**：`--schlib`、`--pcblib` 可单独或成对使用；`--out-dir` 默认生成 `jlc2ad.SchLib` / `jlc2ad.PcbLib`，加 `--per-part` 后按 C 编号拆分；`--out-dir` 与指定库路径互斥；`--step-dir` 可独立或组合使用。
- **3D 与封装几何精度**：正式入库默认下载并嵌入原始高精度 STEP 到 `Mechanical 1`（`--no-3d` 关闭，`--require-3d` 强制缺失即失败；在线预览则优先拉取立创轻量 3D 网格加速显示，正式导入仍使用原始 STEP）；省略 EasyEDA `ComponentShapeLayer`（原 Mechanical 13）实心投影；原生支持多单元符号（`subparts` / `Part A, B, ...`）、`PAD`（含斜角焊盘与相对槽孔旋转校验、自定义焊盘）、`VIA`、`RECT`、`HOLE`（按半径 `× 20 mil` 精确换算非金属化定位孔直径）；带曲线的实心区域坚持**精确无损优先**（支持 SVG 隐式重复命令、双弧实心丝印标记以及任意方向/起点的圆头胶囊、L 形/U 形原生 `Track`），无法精确映射的**非铜层**实心曲线自动回退至 `≤ 0.01 mm` 高精度多边形逼近（支持多子路径及内孔）并输出提示，**电气铜层曲线及 `npth`/常规 `cutout` 仍严格阻断**。
- **冲突与原子安全**：`--on-conflict skip`（默认）跳过已有符号、自动复用同名封装并链接新符号；`overwrite` 覆盖替换冲突项并保持其余符号、封装与嵌入 3D 字节无损；`error` 拦截冲突项。所有库修改均在系统临时目录完成二进制回读校验后原子替换，默认不留 `.bak`（传 `--backup` 按需生成），且绝不残留任何缓存或中间文件。
- **内置零配置样式**：符号 `Design Item ID` / `Lib Reference` 使用厂家型号，可见 `Comment`/`Value` 自动去除 `_C编号` 后缀；默认应用 `Times New Roman`、引脚 `10 pt`、仅将蓝字 `#0000FF` / `#000080` 替换为 `#880000`（可用 `--no-restyle` 关闭，或通过 `--style-config` 传入自定义 JSON）。
- **退出码**：`0` 成功（含按策略跳过），`1` 部分器件失败/阻断，`2` 参数错误或致命异常。

源数据来自 EasyEDA / 嘉立创公开器件接口。生成后的库仍建议在 Altium Designer 中复核引脚电气类型、焊盘尺寸与 3D 装配方向。

## Windows 打包

```powershell
.\.venv\Scripts\python.exe -m pip install '.[exe]'
.\packaging\build_exe.ps1
.\dist\jlc2ad\jlc2ad.exe --version
Start-Process -FilePath .\dist\jlc2ad\jlc2ad-gui.exe -ArgumentList '--self-test' -WindowStyle Hidden -Wait
```

分发时保留整个 `dist\jlc2ad` 目录。CLI 和桌面工作台共用 `_internal` 运行库，打包脚本会自动清理临时 `build/` 目录。

## 离线验证

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m jlc2ad --help
.\.venv\Scripts\python.exe -m jlc2ad.gui --self-test
```

测试使用 12 个真实器件（含 `C55223571` 定位孔、`C527477` 散热过孔、`C54110342` 矩形轮廓等）的紧凑 JSON 快照，并通过 OpenCASCADE 在系统临时目录生成测试 STEP，完整覆盖搜索、预览、转换、合并、CLI 与 WebView2 自检。
