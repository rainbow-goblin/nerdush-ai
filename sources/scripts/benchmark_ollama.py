#!/usr/bin/env python3
"""Repeatable Ollama prompt/decode benchmark with no third-party dependencies."""

from __future__ import annotations

import argparse
import csv
import json
import platform
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


CSV_FIELDS = (
    "phase",
    "context_length",
    "requested_prompt_chars",
    "requested_eval_tokens",
    "repeat",
    "wall_seconds",
    "total_seconds",
    "load_seconds",
    "prompt_eval_tokens",
    "prompt_eval_seconds",
    "prompt_tokens_per_second",
    "eval_tokens",
    "eval_seconds",
    "eval_tokens_per_second",
    "model_size_bytes",
    "model_size_vram_bytes",
    "vram_percent",
    "loaded_context_length",
    "done_reason",
    "error",
)


# Parse int csv.
def parse_int_csv(value: str) -> list[int]:
    values: list[int] = []
    for raw in value.split(","):
        item = raw.strip()
        if not item:
            continue
        parsed = int(item)
        if parsed < 1:
            raise argparse.ArgumentTypeError("values must be positive integers")
        values.append(parsed)
    if not values:
        raise argparse.ArgumentTypeError("at least one integer is required")
    return values


# Parse keep alive.
def parse_keep_alive(value: str) -> str | int:
    stripped = value.strip()
    try:
        return int(stripped)
    except ValueError:
        return stripped


# Build prompt.
def build_prompt(target_chars: int, *, decode: bool) -> str:
    if target_chars < 1:
        raise ValueError("target_chars must be positive")
    if decode:
        prefix = (
            "Output the word benchmark followed by one space repeatedly. "
            "Do not explain, summarize, count, or stop voluntarily.\n"
        )
    else:
        prefix = (
            "Read all benchmark data below, then answer only OK. "
            "Do not summarize the data.\n"
        )
    pieces = [prefix]
    current_length = len(prefix)
    index = 0
    while current_length < target_chars:
        item = f" benchmark-data-{index:06d}"
        pieces.append(item)
        current_length += len(item)
        index += 1
    return "".join(pieces)[:target_chars]


# Produce ns to seconds for this module's workflow.
def ns_to_seconds(value: object) -> float:
    try:
        return max(0.0, int(value or 0) / 1_000_000_000)
    except (TypeError, ValueError):
        return 0.0


# Produce rate for this module's workflow.
def rate(count: int, seconds: float) -> float | None:
    return round(count / seconds, 3) if count > 0 and seconds > 0 else None


# Produce request json for this module's workflow.
def request_json(
    base_url: str,
    path: str,
    *,
    payload: dict[str, Any] | None,
    timeout: float,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    method = "GET"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {path}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Cannot reach {url}: {exc.reason}") from exc
    try:
        value = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from {path}: {body[:500]}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"Unexpected response from {path}: {type(value).__name__}")
    return value


# Produce model placement for this module's workflow.
def model_placement(
    base_url: str,
    model: str,
    *,
    timeout: float,
) -> dict[str, int | float | None]:
    response = request_json(base_url, "/api/ps", payload=None, timeout=timeout)
    candidates = response.get("models", [])
    if not isinstance(candidates, list):
        candidates = []
    selected: dict[str, Any] | None = None
    for item in candidates:
        if not isinstance(item, dict):
            continue
        if item.get("name") == model or item.get("model") == model:
            selected = item
            break
    if selected is None:
        return {
            "model_size_bytes": None,
            "model_size_vram_bytes": None,
            "vram_percent": None,
            "loaded_context_length": None,
        }
    size = int(selected.get("size") or 0)
    size_vram = int(selected.get("size_vram") or 0)
    return {
        "model_size_bytes": size or None,
        "model_size_vram_bytes": size_vram or None,
        "vram_percent": round(size_vram * 100 / size, 2) if size else None,
        "loaded_context_length": int(selected.get("context_length") or 0) or None,
    }


# Produce result record for this module's workflow.
def result_record(
    *,
    phase: str,
    context_length: int,
    requested_prompt_chars: int,
    requested_eval_tokens: int,
    repeat: int,
    response: dict[str, Any],
    wall_seconds: float,
    placement: dict[str, int | float | None],
) -> dict[str, Any]:
    prompt_count = int(response.get("prompt_eval_count") or 0)
    prompt_seconds = ns_to_seconds(response.get("prompt_eval_duration"))
    eval_count = int(response.get("eval_count") or 0)
    eval_seconds = ns_to_seconds(response.get("eval_duration"))
    return {
        "phase": phase,
        "context_length": context_length,
        "requested_prompt_chars": requested_prompt_chars,
        "requested_eval_tokens": requested_eval_tokens,
        "repeat": repeat,
        "wall_seconds": round(wall_seconds, 6),
        "total_seconds": round(ns_to_seconds(response.get("total_duration")), 6),
        "load_seconds": round(ns_to_seconds(response.get("load_duration")), 6),
        "prompt_eval_tokens": prompt_count,
        "prompt_eval_seconds": round(prompt_seconds, 6),
        "prompt_tokens_per_second": rate(prompt_count, prompt_seconds),
        "eval_tokens": eval_count,
        "eval_seconds": round(eval_seconds, 6),
        "eval_tokens_per_second": rate(eval_count, eval_seconds),
        **placement,
        "done_reason": str(response.get("done_reason") or ""),
        "error": "",
    }


# Produce error record for this module's workflow.
def error_record(
    *,
    phase: str,
    context_length: int,
    requested_prompt_chars: int,
    requested_eval_tokens: int,
    repeat: int,
    error: Exception,
) -> dict[str, Any]:
    record = {key: None for key in CSV_FIELDS}
    record.update(
        {
            "phase": phase,
            "context_length": context_length,
            "requested_prompt_chars": requested_prompt_chars,
            "requested_eval_tokens": requested_eval_tokens,
            "repeat": repeat,
            "error": f"{type(error).__name__}: {error}",
        }
    )
    return record


# Produce benchmark request for this module's workflow.
def benchmark_request(
    args: argparse.Namespace,
    *,
    phase: str,
    context_length: int,
    prompt_chars: int,
    eval_tokens: int,
    repeat: int,
) -> dict[str, Any]:
    prompt = build_prompt(prompt_chars, decode=phase == "decode")
    payload = {
        "model": args.model,
        "prompt": prompt,
        "stream": False,
        "think": False,
        "keep_alive": parse_keep_alive(args.keep_alive),
        "options": {
            "num_ctx": context_length,
            "num_predict": eval_tokens,
            "temperature": 0,
            "seed": args.seed,
        },
    }
    started = time.perf_counter()
    response = request_json(
        args.url,
        "/api/generate",
        payload=payload,
        timeout=args.timeout,
    )
    wall_seconds = time.perf_counter() - started
    placement = (
        model_placement(args.url, args.model, timeout=args.timeout)
        if args.capture_ps
        else {
            "model_size_bytes": None,
            "model_size_vram_bytes": None,
            "vram_percent": None,
            "loaded_context_length": None,
        }
    )
    return result_record(
        phase=phase,
        context_length=context_length,
        requested_prompt_chars=prompt_chars,
        requested_eval_tokens=eval_tokens,
        repeat=repeat,
        response=response,
        wall_seconds=wall_seconds,
        placement=placement,
    )


# Produce median or none for this module's workflow.
def median_or_none(values: Iterable[object]) -> float | None:
    numbers = [float(value) for value in values if isinstance(value, (int, float))]
    return round(statistics.median(numbers), 3) if numbers else None


# Produce summarize for this module's workflow.
def summarize(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, int, int, int], list[dict[str, Any]]] = {}
    for record in records:
        if record.get("error") or record.get("phase") == "warmup":
            continue
        key = (
            str(record["phase"]),
            int(record["context_length"]),
            int(record["requested_prompt_chars"]),
            int(record["requested_eval_tokens"]),
        )
        grouped.setdefault(key, []).append(record)
    summaries: list[dict[str, Any]] = []
    for key, items in sorted(grouped.items()):
        phase, context_length, prompt_chars, eval_tokens = key
        summaries.append(
            {
                "phase": phase,
                "context_length": context_length,
                "requested_prompt_chars": prompt_chars,
                "requested_eval_tokens": eval_tokens,
                "runs": len(items),
                "median_wall_seconds": median_or_none(
                    item.get("wall_seconds") for item in items
                ),
                "median_prompt_tokens": median_or_none(
                    item.get("prompt_eval_tokens") for item in items
                ),
                "median_prompt_tokens_per_second": median_or_none(
                    item.get("prompt_tokens_per_second") for item in items
                ),
                "median_eval_tokens": median_or_none(
                    item.get("eval_tokens") for item in items
                ),
                "median_eval_tokens_per_second": median_or_none(
                    item.get("eval_tokens_per_second") for item in items
                ),
                "median_vram_percent": median_or_none(
                    item.get("vram_percent") for item in items
                ),
            }
        )
    return summaries


# Produce print record for this module's workflow.
def print_record(record: dict[str, Any]) -> None:
    if record.get("error"):
        print(
            f"ERROR phase={record['phase']} ctx={record['context_length']} "
            f"repeat={record['repeat']}: {record['error']}",
            flush=True,
        )
        return
    print(
        " ".join(
            [
                f"phase={record['phase']}",
                f"ctx={record['context_length']}",
                f"prompt={record['prompt_eval_tokens']}tok",
                f"prompt_tps={record['prompt_tokens_per_second']}",
                f"eval={record['eval_tokens']}tok",
                f"eval_tps={record['eval_tokens_per_second']}",
                f"wall={record['wall_seconds']}s",
                f"vram={record['vram_percent']}%",
            ]
        ),
        flush=True,
    )


# Write results.
def write_results(
    output_dir: Path,
    metadata: dict[str, Any],
    records: list[dict[str, Any]],
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = output_dir / f"ollama-benchmark-{stamp}"
    json_path = base.with_suffix(".json")
    csv_path = base.with_suffix(".csv")
    summaries = summarize(records)
    json_path.write_text(
        json.dumps(
            {"metadata": metadata, "records": records, "summary": summaries},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    return json_path, csv_path


# Build parser.
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Benchmark Ollama prompt evaluation and token generation separately. "
            "The model remains loaded with the last context in --contexts."
        )
    )
    parser.add_argument("--url", default="http://127.0.0.1:11434")
    parser.add_argument("--model", default="qwen3:14b")
    parser.add_argument("--contexts", type=parse_int_csv, default=[24_576])
    parser.add_argument(
        "--prompt-chars",
        type=parse_int_csv,
        default=[256, 12_000, 24_000],
        help="Prompt character sizes; actual tokenizer counts come from Ollama.",
    )
    parser.add_argument(
        "--decode-tokens",
        type=parse_int_csv,
        default=[64, 256, 768],
    )
    parser.add_argument("--decode-prompt-chars", type=int, default=256)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--warmup-runs", type=int, default=1)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--keep-alive", default="-1")
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--pause-seconds", type=float, default=0.2)
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    parser.add_argument(
        "--capture-ps",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Capture model size, VRAM size, and loaded context from /api/ps.",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser


# Produce planned cases for this module's workflow.
def planned_cases(args: argparse.Namespace) -> list[tuple[str, int, int, int, int]]:
    cases: list[tuple[str, int, int, int, int]] = []
    for context_length in args.contexts:
        for repeat in range(1, args.warmup_runs + 1):
            cases.append(("warmup", context_length, 128, 1, repeat))
        for repeat in range(1, args.repeats + 1):
            for prompt_chars in args.prompt_chars:
                cases.append(("prompt", context_length, prompt_chars, 1, repeat))
            for eval_tokens in args.decode_tokens:
                cases.append(
                    (
                        "decode",
                        context_length,
                        args.decode_prompt_chars,
                        eval_tokens,
                        repeat,
                    )
                )
    return cases


# Run the command-line entry point for this module.
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.repeats < 1 or args.warmup_runs < 0:
        raise SystemExit("--repeats must be >= 1 and --warmup-runs must be >= 0")
    if args.decode_prompt_chars < 1:
        raise SystemExit("--decode-prompt-chars must be positive")
    cases = planned_cases(args)
    print(
        f"Ollama benchmark: model={args.model} url={args.url} "
        f"contexts={args.contexts} cases={len(cases)}",
        flush=True,
    )
    if args.dry_run:
        for phase, context_length, prompt_chars, eval_tokens, repeat in cases:
            print(
                f"phase={phase} ctx={context_length} prompt_chars={prompt_chars} "
                f"eval_tokens={eval_tokens} repeat={repeat}"
            )
        return 0

    records: list[dict[str, Any]] = []
    for phase, context_length, prompt_chars, eval_tokens, repeat in cases:
        try:
            record = benchmark_request(
                args,
                phase=phase,
                context_length=context_length,
                prompt_chars=prompt_chars,
                eval_tokens=eval_tokens,
                repeat=repeat,
            )
        except (RuntimeError, TimeoutError, OSError) as exc:
            record = error_record(
                phase=phase,
                context_length=context_length,
                requested_prompt_chars=prompt_chars,
                requested_eval_tokens=eval_tokens,
                repeat=repeat,
                error=exc,
            )
        records.append(record)
        print_record(record)
        if args.pause_seconds > 0:
            time.sleep(args.pause_seconds)

    metadata = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "url": args.url,
        "model": args.model,
        "contexts": args.contexts,
        "prompt_chars": args.prompt_chars,
        "decode_tokens": args.decode_tokens,
        "decode_prompt_chars": args.decode_prompt_chars,
        "repeats": args.repeats,
        "warmup_runs": args.warmup_runs,
        "keep_alive": args.keep_alive,
        "capture_ps": args.capture_ps,
    }
    json_path, csv_path = write_results(args.output_dir, metadata, records)
    print(f"JSON: {json_path}")
    print(f"CSV:  {csv_path}")
    failures = sum(bool(record.get("error")) for record in records)
    if failures:
        print(f"Completed with {failures} failed case(s).", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
