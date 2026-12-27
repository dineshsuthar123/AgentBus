"""Keep candidate imports isolated while allowing reviewed checkout-only scripts."""

import argparse
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    import agentbus

    if not sys.flags.isolated or not Path(agentbus.__file__).resolve().is_relative_to(
        Path(sys.prefix).resolve()
    ):
        raise SystemExit("Run with an isolated wheel installation")
    sys.path.append(str(Path(__file__).resolve().parents[2]))
    if sys.argv[1:2] == ["--offline-preflight"]:
        from scripts.qualification.azure_preflight import run
        from scripts.qualification.padding import wheel_origin

        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--offline-preflight", action="store_true")
        parser.add_argument("--dist", type=Path, required=True)
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--private", type=Path, required=True)
        parser.add_argument(
            "--case", choices=["padding", "release-azure-calculator"], default="padding"
        )
        args = parser.parse_args()
        wheel = wheel_origin(args.dist)
        print(
            json.dumps(
                run(
                    args.output.resolve(),
                    args.private.resolve(),
                    wheel=wheel,
                    case=args.case,
                )
            )
        )
    else:
        from scripts.qualification.live import main

        main()
