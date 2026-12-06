"""Command-line entry point for Known-at SQL."""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

import duckdb

from .engine import Indeterminate, Unsupported, audit


EXIT = {"unchanged": 0, "changed": 1, "indeterminate": 2, "unsupported": 3}
MAX_REPORT_BYTES = 16 * 1024 * 1024


class AuditParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT["unsupported"], f"{self.prog}: error: {message}\n")


def bounded_read(path, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise Unsupported(f"{path.name} exceeds the {limit}-byte input limit")
    return data


def reject_duplicate_fields(pairs):
    mapped = {}
    for key, value in pairs:
        if key in mapped:
            raise Unsupported("JSON contains a duplicate field")
        mapped[key] = value
    return mapped


def read_json(path):
    data = bounded_read(path, 4 * 1024 * 1024)
    try:
        return json.loads(data, object_pairs_hook=reject_duplicate_fields)
    except RecursionError:
        raise Unsupported("JSON nesting is too deep") from None


def write_report(path, report):
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, encoding="utf-8", newline="\n", delete=False, mode="w",
        ) as stream:
            staged = Path(stream.name)
            size = 1
            for chunk in json.JSONEncoder(indent=2, ensure_ascii=True, allow_nan=False).iterencode(report):
                size += len(chunk)
                if size > MAX_REPORT_BYTES:
                    raise Unsupported(f"Report exceeds the {MAX_REPORT_BYTES}-byte limit")
                stream.write(chunk)
            stream.write("\n")
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def main(argv=None):
    parser = AuditParser(prog="known-at-sql", description="Compare DuckDB feature SQL across two availability snapshots.")
    command = parser.add_subparsers(dest="command", required=True).add_parser("audit")
    for option in ("db", "manifest", "sql", "out"):
        command.add_argument(f"--{option}", required=True, type=Path)
    command.add_argument("--reference", type=Path)
    command.add_argument("--cutoff", required=True)
    command.add_argument("--as-of", required=True)
    command.add_argument("--group-budget", type=int, default=0,
                         help="Maximum group trials (0-64, default 0 disables group search).")
    command.add_argument("--group-max-size", type=int, default=3,
                         help="Maximum size of a group trial (2-4, default 3).")
    command.add_argument("--trust-local-inputs", action="store_true",
                         help="Confirm all supplied SQL and data files are trusted.")
    args = parser.parse_args(argv)
    if not args.trust_local_inputs:
        print("unsupported: --trust-local-inputs is required", file=sys.stderr)
        return EXIT["unsupported"]
    inputs = [args.db, args.manifest, args.sql]
    if args.reference is not None:
        inputs.append(args.reference)
    try:
        if any(args.out.resolve() == path.resolve() or
               (args.out.exists() and path.exists() and args.out.samefile(path)) for path in inputs):
            raise Unsupported("--out must differ from input paths")
    except (OSError, ValueError) as exc:
        print(f"unsupported: {exc}", file=sys.stderr)
        return EXIT["unsupported"]
    try:
        reference = read_json(args.reference) if args.reference is not None else None
        if args.reference is not None and reference is None:
            raise Unsupported("Reference JSON cannot be null")
        report = audit(args.db, read_json(args.manifest), bounded_read(args.sql, 256 * 1024),
                       args.cutoff, args.as_of, reference,
                       group_budget=args.group_budget, group_max_size=args.group_max_size)
    except Indeterminate as exc:
        report = {"format_version": 1, "status": "indeterminate", "reason": str(exc)}
    except (OSError, OverflowError, ValueError, duckdb.Error) as exc:
        report = {"format_version": 1, "status": "unsupported", "reason": str(exc)}
    try:
        try:
            write_report(args.out, report)
        except Unsupported as exc:
            report = {"format_version": 1, "status": "unsupported", "reason": str(exc)}
            write_report(args.out, report)
    except OSError as exc:
        print(f"unsupported: could not write report: {exc}", file=sys.stderr)
        return EXIT["unsupported"]
    summary = report["status"]
    if "reason" in report:
        summary += ": " + report["reason"]
    print(summary)
    return EXIT[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
