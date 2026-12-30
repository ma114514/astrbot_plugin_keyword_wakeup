"""按插件元数据生成内容可复现的 WebUI 安装包。"""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import yaml

ROOT = Path(__file__).resolve().parent
FILES = (
    "main.py",
    "settings.py",
    "_conf_schema.json",
    "metadata.yaml",
    "README.md",
    "LICENSE",
    "docs/DEVELOPMENT.md",
)


def build_package(output_dir: Path = ROOT.parent) -> Path:
    files = {name: (ROOT / name).read_bytes() for name in FILES}
    meta = yaml.safe_load(files["metadata.yaml"])
    plugin = meta["name"]
    destination = output_dir / f"{plugin}_v{meta['version']}.zip"
    with ZipFile(destination, "w") as archive:
        for name, content in files.items():
            info = ZipInfo(f"{plugin}/{name}")
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compress_type=ZIP_DEFLATED)
    return destination


if __name__ == "__main__":
    print(build_package())
