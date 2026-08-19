from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Sequence

from acceptance.runner import (
    accept,
    http_core_technical,
    inventory_report,
    owner_accept,
    self_test,
    staged_wire_contract_test,
    watch,
    wire_contract_test,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Default-deny offline synthetic acceptance runner"
    )
    subparsers = parser.add_subparsers(dest="operation", required=True)
    subparsers.add_parser("inventory", help="metadata-only delivery discovery")
    subparsers.add_parser("self-test", help="run only group 06 framework tests")
    subparsers.add_parser("accept", help="run only when every delivery gate is ready")
    subparsers.add_parser(
        "wire-test", help="run only the authorized 03/04 JSON wire contract suite"
    )
    owner_parser = subparsers.add_parser(
        "owner-accept", help="run one READY owner delivery from a 06-local stage"
    )
    owner_parser.add_argument("--group", choices=("01", "03", "04"), required=True)
    subparsers.add_parser(
        "staged-wire-test",
        help="run the 03/04 JSON bridge only from READY manifest copies",
    )
    subparsers.add_parser(
        "http-core-technical",
        help="run the authorized 07 whitelist without claiming release assembly",
    )
    watch_parser = subparsers.add_parser(
        "watch", help="bounded polling for a later supervised acceptance run"
    )
    watch_parser.add_argument("--max-cycles", type=int, required=True)
    watch_parser.add_argument("--interval-seconds", type=int, default=30)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict")
    arguments = _parser().parse_args(argv)
    try:
        if arguments.operation == "inventory":
            report, code = inventory_report()
        elif arguments.operation == "self-test":
            report, code = self_test()
        elif arguments.operation == "accept":
            report, code = accept()
        elif arguments.operation == "wire-test":
            report, code = wire_contract_test()
        elif arguments.operation == "owner-accept":
            report, code = owner_accept(arguments.group)
        elif arguments.operation == "staged-wire-test":
            report, code = staged_wire_contract_test()
        elif arguments.operation == "http-core-technical":
            report, code = http_core_technical()
        else:
            report, code = watch(arguments.max_cycles, arguments.interval_seconds)
    except (OSError, ValueError) as exc:
        report = {
            "operation": arguments.operation,
            "status": "BLOCKED",
            "release_decision": "NO-GO",
            "detail": f"runner rejected input: {type(exc).__name__}",
        }
        code = 3
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
