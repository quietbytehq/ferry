"""Password helper for the ssh client (shipped as ferry-askpass.exe on Windows).

ssh runs this when it needs the password; Ferry passes it through the
environment, so it is never written to disk."""

import os
import sys


def main() -> int:
    pw = os.environ.get("FERRY_SSH_PW")
    if pw is None:
        return 1
    sys.stdout.write(pw + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
