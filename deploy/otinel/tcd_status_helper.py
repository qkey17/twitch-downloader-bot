"""One fixed status request. No input, arguments or maintenance token output."""
import asyncio
import json
import sys
from pathlib import Path

# Python -I excludes the script directory. Only this root-owned installation
# directory is used; the service never imports from the TCD user's checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from checks import result, tcd_status


def main():
    if len(sys.argv) != 1:
        return 2
    try:
        value = asyncio.run(asyncio.wait_for(tcd_status(), 7))
    except Exception:
        value = result('unknown', 'unknown', 'check_failed')
    sys.stdout.write(json.dumps(value, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    return 0


if __name__ == '__main__':
    sys.exit(main())
