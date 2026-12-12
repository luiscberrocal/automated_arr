"""Console entry point: applies --stack-dir before the rest of the package loads.

Every module binds its paths from ``constants.STACK_DIR`` when it is imported, so
``--stack-dir`` must become ``ARR_STACK_DIR`` before ``arr_installer.cli`` is imported.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from arr_installer.paths import STACK_DIR_ENV_VAR, validate_stack_dir


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--stack-dir", default=None)
    known, _ = pre.parse_known_args(args)
    if known.stack_dir is not None:
        try:
            os.environ[STACK_DIR_ENV_VAR] = str(
                validate_stack_dir(known.stack_dir, base=Path.cwd())
            )
        except ValueError as exc:
            print(f"arr-installer: error: --stack-dir: {exc}", file=sys.stderr)
            return 2

    from arr_installer import cli

    return cli.main(args)


if __name__ == "__main__":
    sys.exit(main())
