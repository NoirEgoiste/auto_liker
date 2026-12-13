"""Запуск приложения из терминала, PyCharm или VS Code."""

from pathlib import Path
import sys


def main() -> int:
    source = str(Path(__file__).resolve().parent / "src")
    sys.path.insert(0, source)
    from auto_liker.cli import main as run_cli

    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
