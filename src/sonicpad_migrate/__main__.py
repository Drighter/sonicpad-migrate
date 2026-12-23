"""Allow running via ``python -m sonicpad_migrate``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
