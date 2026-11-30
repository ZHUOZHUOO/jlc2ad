from pathlib import Path
from shutil import copy2

from PyInstaller.utils.hooks import collect_all, collect_delvewheel_libs_directory, copy_metadata

spec_dir = Path(SPECPATH).resolve()
root = spec_dir.parent
data_files, binary_files, hidden_imports = [], [], []


def runtime_module(name):
    if name.startswith("OCP."):
        # Keep the generated package wrappers and the extension itself.
        return name.count(".") == 1
    return not {"tests", "__pyinstaller"}.intersection(name.split("."))


for module in (
    "altium_monkey", "OCP", "geometer", "PIL", "jsonschema_rs",
    "lxml", "uharfbuzz", "freetype", "msgspec", "lz4",
    "webview", "pythonnet", "clr_loader", "bottle", "proxy_tools", "cffi",
):
    data, binaries, imports = collect_all(module, include_py_files=False, filter_submodules=runtime_module)
    data_files.extend(data)
    binary_files.extend(binaries)
    hidden_imports.extend(imports)

# Bundle local WebView frontend assets (100% offline, zero CDN).
web_dir = root / "jlc2ad" / "web"
for asset in sorted(web_dir.iterdir()):
    if asset.is_file():
        data_files.append((str(asset), "jlc2ad/web"))

# OCP's Windows wheel keeps its OpenCASCADE DLLs beside the OCP package.
collect_delvewheel_libs_directory(
    "OCP", libdir_name="cadquery_ocp_novtk.libs", datas=data_files, binaries=binary_files
)
for distribution in ("altium-monkey", "cadquery-ocp-novtk", "pywebview"):
    data_files.extend(copy_metadata(distribution, recursive=True))

analysis = Analysis(
    [str(spec_dir / "cli_entry.py"), str(spec_dir / "gui_entry.py")],
    pathex=[str(root)],
    binaries=binary_files,
    datas=data_files,
    hiddenimports=hidden_imports,
)
archive = PYZ(analysis.pure)
cli = EXE(
    archive, [script for script in analysis.scripts if script[0] != "gui_entry"],
    exclude_binaries=True, name="jlc2ad", console=True, upx=False,
)
gui = EXE(
    archive, [script for script in analysis.scripts if script[0] != "cli_entry"],
    exclude_binaries=True, name="jlc2ad-gui", console=False, upx=False,
)
bundle = COLLECT(cli, gui, analysis.binaries, analysis.datas, name="jlc2ad", upx=False)

destination = Path(DISTPATH) / "jlc2ad"
for relative in ("THIRD_PARTY.md", "LICENSES/altium-monkey-LICENSE.txt"):
    path = destination / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    copy2(root / relative, path)
