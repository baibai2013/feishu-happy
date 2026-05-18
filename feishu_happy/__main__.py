"""Allow `python -m feishu_happy` to invoke the CLI."""
import sys
from feishu_happy.cli import main

if __name__ == "__main__":
    sys.exit(main())
