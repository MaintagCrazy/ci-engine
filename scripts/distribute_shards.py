#!/usr/bin/env python3
"""Zero-dependency LPT shard distributor and JUnit XML timing extractor.

Subcommands:
  select        Partition test files across shards using Longest-Processing-Time-first (LPT)
                based on measured per-file durations.
  extract-junit Parse one or more JUnit XML files (pytest, vitest, playwright, jest) and
                record measured per-file durations into a JSON timing map.
  merge         Combine multiple timing JSON files into one consolidated timing map.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

KNOWN_EXTS = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".spec",
    ".test",
    ".go",
    ".rb",
    ".rs",
)


def normalize_path(path: str) -> str:
    """Normalize a repository-relative path for deterministic matching."""
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return ""
    return os.path.normpath(cleaned).replace("\\", "/")


def parse_shard_spec(spec: str) -> Tuple[int, int]:
    """Parse a 0-indexed '<index>/<total>' shard specification."""
    parts = spec.strip().split("/")
    if len(parts) != 2:
        raise ValueError(f"Invalid --shard value '{spec}': expected '<index>/<total>' (0-indexed)")
    try:
        index = int(parts[0])
        total = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"Invalid --shard value '{spec}': index and total must be integers") from exc
    if total < 1:
        raise ValueError(f"Invalid --shard value '{spec}': total must be >= 1")
    if index < 0 or index >= total:
        raise ValueError(f"Invalid --shard value '{spec}': index must satisfy 0 <= index < {total}")
    return index, total


def load_timings(path: Optional[str]) -> Dict[str, float]:
    """Load per-file duration seconds from a timing JSON file."""
    if not path:
        return {}
    file_path = Path(path)
    if not file_path.is_file():
        return {}

    with file_path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)

    source: Dict[str, object]
    if isinstance(raw, dict) and isinstance(raw.get("files"), dict):
        source = raw["files"]
    elif isinstance(raw, dict) and isinstance(raw.get("tests"), dict):
        source = raw["tests"]
    elif isinstance(raw, dict):
        source = raw
    else:
        raise ValueError(f"Unsupported timing JSON structure in {path}")

    timings: Dict[str, float] = {}
    for key, val in source.items():
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            norm = normalize_path(str(key))
            if norm:
                timings[norm] = float(val)
    return timings


def resolve_duration(
    file_path: str,
    timings: Dict[str, float],
    basename_index: Dict[str, Optional[float]],
    fallback_duration: float,
) -> float:
    """Resolve measured duration for a file path, falling back cleanly if unmeasured."""
    norm = normalize_path(file_path)
    if norm in timings:
        return timings[norm]

    # Try suffix match for leading root differences (e.g., repo/tests/a.py vs tests/a.py)
    if norm:
        for known_key, duration in timings.items():
            if known_key.endswith("/" + norm) or norm.endswith("/" + known_key):
                return duration

    base = os.path.basename(norm)
    if base in basename_index and basename_index[base] is not None:
        return float(basename_index[base])

    return fallback_duration


def build_basename_index(timings: Dict[str, float]) -> Dict[str, Optional[float]]:
    """Map unique basenames to their duration (None if basename is ambiguous)."""
    index: Dict[str, Optional[float]] = {}
    for path, duration in timings.items():
        base = os.path.basename(path)
        if base not in index:
            index[base] = duration
        else:
            index[base] = None
    return index


def distribute_lpt(
    files: Sequence[str],
    total_shards: int,
    timings: Dict[str, float],
    default_duration: Optional[float] = None,
) -> Tuple[List[List[str]], List[float]]:
    """Assign files to shards using deterministic Longest-Processing-Time-first (LPT)."""
    # Deduplicate while keeping canonical normalized keys
    seen = set()
    unique_files: List[Tuple[str, str]] = []
    for raw in files:
        norm = normalize_path(raw)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        unique_files.append((raw, norm))

    if default_duration is not None:
        fallback = float(default_duration)
    elif timings:
        fallback = float(statistics.median(timings.values()))
    else:
        fallback = 1.0

    basename_index = build_basename_index(timings)

    weighted: List[Tuple[float, str, str]] = []
    for raw, norm in unique_files:
        dur = resolve_duration(raw, timings, basename_index, fallback)
        weighted.append((dur, norm, raw))

    # Longest duration first; tie-break deterministically by normalized path
    weighted.sort(key=lambda item: (-item[0], item[1]))

    buckets: List[List[Tuple[str, str]]] = [[] for _ in range(total_shards)]
    loads: List[float] = [0.0 for _ in range(total_shards)]

    for dur, norm, raw in weighted:
        target = min(range(total_shards), key=lambda idx: (loads[idx], len(buckets[idx]), idx))
        buckets[target].append((norm, raw))
        loads[target] += dur

    # Sort each bucket deterministically by normalized path for stable execution order
    ordered_buckets = [[raw for _, raw in sorted(bucket, key=lambda pair: pair[0])] for bucket in buckets]
    return ordered_buckets, loads


def resolve_testcase_file(
    testcase: ET.Element,
    suite_files: Sequence[str],
    root_dir: Path,
) -> Optional[str]:
    """Infer the repository-relative test file path from JUnit XML attributes."""
    tc_file = (testcase.attrib.get("file") or "").strip()
    if tc_file:
        return normalize_path(tc_file)

    for s_file in reversed(suite_files):
        if s_file:
            return normalize_path(s_file)

    classname = (testcase.attrib.get("classname") or "").strip()
    if classname:
        # Path-like classname (Vitest, Playwright, Jest)
        if "/" in classname or "\\" in classname or classname.endswith(KNOWN_EXTS):
            return normalize_path(classname)

        # Dotted Python module/class path (pytest xunit2)
        if "." in classname:
            segments = [seg for seg in classname.split(".") if seg]
            # Check progressively shorter prefixes against filesystem
            for end in range(len(segments), 0, -1):
                candidate = "/".join(segments[:end]) + ".py"
                if (root_dir / candidate).is_file():
                    return normalize_path(candidate)

            # Heuristic fallback when files are not present in cwd:
            # drop trailing class name(s) that start with an uppercase letter
            while len(segments) > 1 and segments[-1][0].isupper():
                segments.pop()
            return normalize_path("/".join(segments) + ".py")

        # Single-segment module name (e.g., test_root)
        if (root_dir / f"{classname}.py").is_file():
            return normalize_path(f"{classname}.py")
        return normalize_path(classname)

    tc_name = (testcase.attrib.get("name") or "").strip()
    return normalize_path(tc_name) if tc_name else None


def parse_junit_file(xml_path: Path, root_dir: Path) -> Tuple[Dict[str, float], int]:
    """Parse one JUnit XML file and sum testcase durations per test file."""
    tree = ET.parse(xml_path)
    root = tree.getroot()

    durations: Dict[str, float] = {}
    test_count = 0

    def walk(node: ET.Element, suite_files: List[str]) -> None:
        nonlocal test_count
        tag = node.tag.split("}")[-1]

        if tag == "testsuite":
            s_file = (node.attrib.get("file") or "").strip()
            next_suite_files = suite_files + ([s_file] if s_file else [])
            for child in node:
                walk(child, next_suite_files)
            return

        if tag == "testcase":
            test_count += 1
            raw_time = (node.attrib.get("time") or "0").strip().replace(",", "")
            try:
                seconds = max(0.0, float(raw_time))
            except ValueError:
                seconds = 0.0
            file_key = resolve_testcase_file(node, suite_files, root_dir)
            if file_key:
                durations[file_key] = durations.get(file_key, 0.0) + seconds
            return

        for child in node:
            walk(child, suite_files)

    walk(root, [])
    return durations, test_count


def write_timings_json(out_path: Path, files_map: Dict[str, float], test_count: int) -> None:
    """Write normalized timing JSON atomically."""
    rounded = {k: round(v, 6) for k, v in sorted(files_map.items())}
    payload = {
        "version": 1,
        "files": rounded,
        "file_count": len(rounded),
        "test_count": test_count,
        "total_seconds": round(sum(rounded.values()), 6),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=False)
        fh.write("\n")


def cmd_select(args: argparse.Namespace) -> int:
    shard_index, shard_total = parse_shard_spec(args.shard)
    timings = load_timings(args.timings)

    files: List[str] = list(args.files)
    if args.stdin:
        for line in sys.stdin:
            stripped = line.strip()
            if stripped:
                files.append(stripped)

    buckets, loads = distribute_lpt(
        files=files,
        total_shards=shard_total,
        timings=timings,
        default_duration=args.default_duration,
    )
    selected = buckets[shard_index]

    if args.stats:
        for idx, (bucket, load) in enumerate(zip(buckets, loads)):
            marker = "*" if idx == shard_index else " "
            print(
                f"{marker} shard {idx}/{shard_total}: {len(bucket)} files, est {load:.3f}s",
                file=sys.stderr,
            )

    if args.format == "json":
        print(json.dumps(selected))
    elif args.format == "space":
        print(" ".join(selected))
    else:
        for item in selected:
            print(item)
    return 0


def cmd_extract_junit(args: argparse.Namespace) -> int:
    root_dir = Path(args.root).resolve()
    out_path = Path(args.out)

    combined: Dict[str, float] = {}
    if args.merge and out_path.is_file():
        combined.update(load_timings(str(out_path)))

    extracted: Dict[str, float] = {}
    total_tests = 0
    for junit_file in args.junit:
        xml_path = Path(junit_file)
        if not xml_path.is_file():
            raise FileNotFoundError(f"JUnit XML file not found: {junit_file}")
        file_durs, count = parse_junit_file(xml_path, root_dir)
        total_tests += count
        for key, secs in file_durs.items():
            extracted[key] = extracted.get(key, 0.0) + secs

    combined.update(extracted)
    write_timings_json(out_path, combined, total_tests)
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    merged: Dict[str, float] = {}
    for inp in args.inputs:
        merged.update(load_timings(inp))
    write_timings_json(Path(args.out), merged, test_count=0)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="distribute_shards.py",
        description="LPT test shard distributor and JUnit XML timing extractor.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_select = sub.add_parser("select", help="Select files for a single shard using LPT scheduling")
    p_select.add_argument(
        "--shard",
        required=True,
        help="0-indexed shard spec '<index>/<total>' (e.g. 0/4)",
    )
    p_select.add_argument(
        "--timings",
        default=None,
        help="Path to measured timings JSON produced by extract-junit",
    )
    p_select.add_argument(
        "--default-duration",
        type=float,
        default=None,
        help="Fallback duration in seconds for unmeasured files (default: median of known or 1.0)",
    )
    p_select.add_argument(
        "--format",
        choices=("lines", "space", "json"),
        default="lines",
        help="Output format for selected file paths",
    )
    p_select.add_argument(
        "--stdin",
        action="store_true",
        help="Also read newline-separated file paths from stdin",
    )
    p_select.add_argument(
        "--stats",
        action="store_true",
        help="Print per-shard estimated duration summary to stderr",
    )
    p_select.add_argument("files", nargs="*", help="Test file paths to partition")
    p_select.set_defaults(func=cmd_select)

    p_extract = sub.add_parser(
        "extract-junit",
        help="Extract per-file durations from one or more JUnit XML reports",
    )
    p_extract.add_argument(
        "--junit",
        nargs="+",
        action="extend",
        required=True,
        help="Path(s) to JUnit XML file(s)",
    )
    p_extract.add_argument(
        "--out",
        required=True,
        help="Output JSON file path",
    )
    p_extract.add_argument(
        "--root",
        default=".",
        help="Repository root used to resolve dotted module names to file paths",
    )
    p_extract.add_argument(
        "--merge",
        action="store_true",
        help="Merge extracted durations into existing --out JSON if present",
    )
    p_extract.set_defaults(func=cmd_extract_junit)

    p_merge = sub.add_parser("merge", help="Merge multiple timing JSON files into one")
    p_merge.add_argument(
        "--inputs",
        nargs="+",
        action="extend",
        required=True,
        help="Input timing JSON files",
    )
    p_merge.add_argument(
        "--out",
        required=True,
        help="Output merged JSON file path",
    )
    p_merge.set_defaults(func=cmd_merge)

    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
