"""Select the service transport before loading its platform dependencies."""

import sys


def main(argv: list[str] | None = None) -> int | None:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--http"]:
        from .web.http import main as start_web

        return start_web(["serve"])

    from .server import main as start_stdio

    return start_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
