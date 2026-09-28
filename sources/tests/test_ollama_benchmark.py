from scripts.benchmark_ollama import (
    build_prompt,
    parse_int_csv,
    result_record,
    summarize,
)


# Regression case: parse int csv and prompt size.
def test_parse_int_csv_and_prompt_size() -> None:
    assert parse_int_csv("8192, 16384,24576") == [8192, 16384, 24576]
    assert len(build_prompt(4096, decode=False)) == 4096
    assert len(build_prompt(256, decode=True)) == 256


# Regression case: result record calculates native ollama rates.
def test_result_record_calculates_native_ollama_rates() -> None:
    record = result_record(
        phase="decode",
        context_length=24576,
        requested_prompt_chars=256,
        requested_eval_tokens=64,
        repeat=1,
        response={
            "total_duration": 12_000_000_000,
            "load_duration": 1_000_000_000,
            "prompt_eval_count": 300,
            "prompt_eval_duration": 2_000_000_000,
            "eval_count": 64,
            "eval_duration": 8_000_000_000,
            "done_reason": "length",
        },
        wall_seconds=12.5,
        placement={
            "model_size_bytes": 10_000,
            "model_size_vram_bytes": 8_000,
            "vram_percent": 80.0,
            "loaded_context_length": 24576,
        },
    )

    assert record["prompt_tokens_per_second"] == 150.0
    assert record["eval_tokens_per_second"] == 8.0
    assert record["vram_percent"] == 80.0


# Regression case: summary uses medians and excludes warmup.
def test_summary_uses_medians_and_excludes_warmup() -> None:
    records = []
    for repeat, output_rate in ((1, 6.0), (2, 8.0)):
        records.append(
            {
                "phase": "decode",
                "context_length": 24576,
                "requested_prompt_chars": 256,
                "requested_eval_tokens": 64,
                "repeat": repeat,
                "wall_seconds": 10.0,
                "prompt_eval_tokens": 100,
                "prompt_tokens_per_second": 100.0,
                "eval_tokens": 64,
                "eval_tokens_per_second": output_rate,
                "vram_percent": 84.0,
                "error": "",
            }
        )
    records.append({"phase": "warmup", "error": ""})

    summary = summarize(records)

    assert len(summary) == 1
    assert summary[0]["median_eval_tokens_per_second"] == 7.0
    assert summary[0]["median_vram_percent"] == 84.0
