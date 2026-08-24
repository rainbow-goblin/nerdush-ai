# Ollama benchmark

`scripts/benchmark_ollama.py` separates the main latency components reported by
the native Ollama `/api/generate` response:

- `load_seconds`: model/context loading and reload overhead;
- `prompt_tokens_per_second`: prompt ingestion and KV-cache population;
- `eval_tokens_per_second`: output token generation;
- `wall_seconds`: client-observed end-to-end duration;
- `/api/ps` placement: model size, VRAM allocation, and loaded context.

The script uses only the Python standard library. Run it while no Nerdush agent
requests or Ollama warmup jobs are active. `OLLAMA_NUM_PARALLEL=1` means concurrent
traffic queues and invalidates a single-request benchmark.

## Current 24576 context

```bash
python3 scripts/benchmark_ollama.py \
  --url http://192.168.10.111:11434 \
  --model qwen3:14b \
  --contexts 24576 \
  --repeats 2 \
  --output-dir ./benchmark-results
```

This performs one warmup, prompt sweeps at 256/12000/24000 characters, and
decode sweeps capped at 64/256/768 tokens. Ollama reports actual tokenizer counts,
so comparisons use `prompt_eval_count`, not the requested character count.

## Context/offload comparison

```bash
python3 scripts/benchmark_ollama.py \
  --url http://192.168.10.111:11434 \
  --model qwen3:14b \
  --contexts 8192,16384,24576 \
  --prompt-chars 256,12000,24000 \
  --decode-tokens 64,256 \
  --repeats 2 \
  --output-dir ./benchmark-results
```

Changing `num_ctx` can reload the model and change GPU offload. The script leaves
the model loaded with the last listed context; keep `24576` last for the current
production configuration. It does not unload, stop, or modify the stored model.

## Interpretation

- Low `load_seconds` after warmup confirms a resident model.
- Falling prompt throughput as the prompt grows indicates prompt/KV pressure.
- Low decode throughput with stable prompt throughput points to model compute or
  partial CPU offload.
- A lower `/api/ps` VRAM percentage at larger contexts confirms that KV-cache is
  displacing model layers from GPU memory.
- A large difference between `wall_seconds` and Ollama `total_seconds` indicates
  network/client overhead or queueing.

The JSON file contains raw measurements plus median summaries. The CSV file is
intended for spreadsheet comparison. Attach the JSON result for analysis.
