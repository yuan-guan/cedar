"""本地插件管理。运行 python -m backend.plugins --help 查看用法。"""
import argparse
import json
from pathlib import Path

from backend import config
from backend.tools.custom_factory import manage_plugin, read_installed, registry_dir


def main():
    parser = argparse.ArgumentParser(description="管理指定账号、项目的插件")
    parser.add_argument("--account", type=int, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("action", choices=["list", "enable", "disable", "remove", "import-legacy"])
    parser.add_argument("name", nargs="?")
    args = parser.parse_args()
    if args.account < 1 or not args.workspace.is_dir():
        parser.error("需要有效的本地账号 ID 和工作目录")
    if (args.action == "list") != (args.name is None):
        parser.error("仅 list 不需要插件名")
    with config.workspace_scope(args.workspace.resolve(), args.account):
        try:
            if args.action != "list":
                manage_plugin(args.action, args.name)
            for path in sorted(registry_dir().glob("*.json")):
                data = read_installed(path.stem)
                print(json.dumps({k: data[k] for k in ("name", "version", "enabled", "permissions")},
                                 ensure_ascii=False))
        except (OSError, ValueError, TypeError) as exc:
            parser.error(str(exc))


if __name__ == "__main__":
    main()
