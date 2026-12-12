"""Install a private ZeroAgent CLI from this checkout or a trusted local wheel."""

import sys
from pathlib import Path

if __name__ == "__main__":
    if not (3, 11) <= sys.version_info[:2] < (3, 14):
        sys.exit("ZeroAgent requires Python 3.11–3.13.")

    # Bootstrap directly from the checkout, never from an ambient installation.
    sys.dont_write_bytecode = True
    source = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(source))
    from zero_agent.utils.upgrade import install

    sys.exit(install(sys.argv[1:], source=source))
