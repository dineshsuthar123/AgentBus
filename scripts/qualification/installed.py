"""Keep candidate imports isolated while allowing reviewed checkout-only scripts."""

import sys
from pathlib import Path

if __name__ == "__main__":
    import agentbus

    if not sys.flags.isolated or not Path(agentbus.__file__).resolve().is_relative_to(
        Path(sys.prefix).resolve()
    ):
        raise SystemExit("Run with an isolated wheel installation")
    sys.path.append(str(Path(__file__).resolve().parents[2]))
    from scripts.qualification.live import main

    main()
