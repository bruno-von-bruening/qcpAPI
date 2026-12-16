"""Support running qcpAPI through the active Python interpreter."""

from .cli import main


if __name__ == "__main__":
    raise SystemExit(main())
