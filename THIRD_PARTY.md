# 第三方依赖及数据来源

- **altium-monkey 2026.9.15**：读写 Altium 原理图库和 PCB 封装库二进制文件及矢量 SVG 渲染。发行包标注为 **AGPL-3.0-or-later**，许可证原文随发行目录提供，见 `LICENSES/altium-monkey-LICENSE.txt`。[项目及对应源码](https://github.com/wavenumber-eng/altium_monkey)
- **cadquery-ocp-novtk 7.9.3.1.1**：提供 OpenCASCADE STEP 解析与三角网格计算。Python 发行包标注为 Apache-2.0，底层 OpenCASCADE 与附属组件的许可信息随各自发行包提供。[发行包](https://pypi.org/project/cadquery-ocp-novtk/) · [构建项目](https://github.com/CadQuery/ocp-build-system)
- **pywebview 6.2.1**（及 `pythonnet`、`clr_loader`、`bottle`、`proxy_tools`、`cffi`）：提供 Windows 原生 Edge WebView2 桌面容器与本地前端桥接。pywebview 采用 BSD-3-Clause 许可，其余依赖分别遵守各自的开源许可（MIT 等），元数据随运行库归集。[pywebview 项目](https://pywebview.flowrl.com/)
- **PyInstaller**：用于构建 Windows `--onedir` 便携分发包。冻结程序同时包含 `altium-monkey` 的运行依赖（Pillow、geometer、lxml、freetype-py、uharfbuzz、msgspec、lz4、jsonschema-rs），各自元数据随打包运行库提供。[PyInstaller 项目](https://pyinstaller.org/)

器件检索、符号、封装和 3D STEP 数据来自嘉立创 / EasyEDA 公开器件接口（[立创 EDA](https://lceda.cn/) / [EasyEDA](https://easyeda.com/)）。离线测试夹具仅保留用于回归测试的原始 JSON 快照。分发器件数据、生成的库或二进制工具时，请遵守对应数据来源条款与第三方开源许可。
