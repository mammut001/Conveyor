"""Allow `python -m runner ...` to invoke runner.cli.main."""
from runner.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
