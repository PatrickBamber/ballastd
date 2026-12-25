"""Speed and memory of the model that vLLM serves now. Prompts and answers are not kept."""

from __future__ import annotations

import json
import os
import random
import re
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from benchmark.common import GIB, REPO, milliseconds, now, record_run, write_csv
from benchmark.live import production

Row = dict[str, object]
URL = "http://127.0.0.1:8000"
AT_ONCE = 8
SHORT = (
    "Write a Python function that merges two sorted lists. Explain briefly.",
    "What is 17*23? Show steps.",
    "Name the capital cities of France, Japan, Peru and Kenya.",
)


def _request(path: str, body: object = None) -> urllib.request.Request:
    return urllib.request.Request(
        URL + path,
        None if body is None else json.dumps(body).encode(),
        {
            "Authorization": f"Bearer {os.environ['VLLM_PORT_KEY']}",
            "Content-Type": "application/json",
        },
    )


def counter(name: str) -> float:
    with urllib.request.urlopen(_request("/metrics"), timeout=30) as answer:
        text = answer.read().decode()
    found = re.findall(rf"^vllm:{name}(?:{{[^}}]*}})? (\S+)$", text, re.MULTILINE)
    if not found:
        raise LookupError(name)
    return sum(float(value) for value in found)


def ask(model: str, prompt: str, tokens: int) -> dict[str, float]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": tokens,
        "temperature": 0,
        "seed": 1,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    begun, first, usage = time.monotonic(), 0.0, {"prompt_tokens": 0, "completion_tokens": 0}
    with urllib.request.urlopen(_request("/v1/chat/completions", body), timeout=120) as answer:
        for line in answer:
            if not line.startswith(b"data: {"):
                continue
            data = json.loads(line[6:])
            usage = data.get("usage") or usage
            for choice in data.get("choices", []):
                delta = choice["delta"]
                text = (
                    delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning")
                )
                if text and not first:
                    first = time.monotonic()
    total = milliseconds(begun)
    if not first or usage["completion_tokens"] < 2:
        raise RuntimeError("the model gave no usable answer")
    ttft = round((first - begun) * 1000, 3)
    return {
        "prompt_tokens": usage["prompt_tokens"],
        "completion_tokens": usage["completion_tokens"],
        "ttft_ms": ttft,
        "total_ms": total,
        "decode_tps": round((usage["completion_tokens"] - 1) * 1000 / (total - ttft), 2),
    }


def memory(workload: str) -> tuple[int, int, int]:
    for load in production().call("GET", "/status")["workloads"]:
        if load["spec_name"] == workload:
            held = load["memory"]
            return held["gpu_bytes"], held["host_bytes"], sum(load["charges"].values())
    raise LookupError(workload)


def wait_until_free(limit: float = 15.0) -> None:
    """vLLM updates its gauges with a delay, so our own last request may still show."""
    end = time.monotonic() + limit
    while counter("num_requests_running") + counter("num_requests_waiting") > 0:
        if time.monotonic() > end:
            raise RuntimeError("somebody is using the model: try again later")
        time.sleep(0.5)


def one_round(model: str, number: int, long: str) -> list[Row]:
    rows: list[Row] = []

    def note(kind: str, result: dict[str, float]) -> None:
        rows.append({"round": number, "kind": kind, **result})

    for prompt in SHORT:
        note("short", ask(model, prompt, 200))
    for _ in range(2):
        text = f"[{uuid.uuid4()}] {long}\n\nSummarise the text above in three sentences."
        note("long", ask(model, text, 150))
    stories = [f"Write a story about the number {index}." for index in range(AT_ONCE)]
    begun = time.monotonic()
    with ThreadPoolExecutor(AT_ONCE) as pool:
        results = list(pool.map(lambda prompt: ask(model, prompt, 200), stories))
    wall = milliseconds(begun)
    tokens = sum(result["completion_tokens"] for result in results)
    for result in results:
        note("parallel", result)
    rows.append(
        {
            "round": number,
            "kind": "parallel-total",
            "prompt_tokens": sum(result["prompt_tokens"] for result in results),
            "completion_tokens": tokens,
            "ttft_ms": max(result["ttft_ms"] for result in results),
            "total_ms": wall,
            "decode_tps": round(tokens * 1000 / wall, 2),
        }
    )
    return rows


def main(out: Path, model: str, workload: str, *, quick: bool) -> None:
    started = now()
    words = (REPO / "docs" / "REFERENCE.md").read_text().split()
    long = " ".join(random.Random(7).sample(words, min(len(words), 6000)))
    rows: list[Row] = []
    usage: list[Row] = []
    sent = 3 + 2 + AT_ONCE
    wanted, number, thrown = (1 if quick else 5), 0, 0

    def look(when: str) -> None:
        gpu, host, charge = memory(workload)
        usage.append({"when": when, "gpu_bytes": gpu, "host_bytes": host, "charge_bytes": charge})
        print(f"{when}: {(gpu + host) / GIB:.2f} GiB")

    look("before")
    ask(model, "hi", 4)
    while number < wanted:
        wait_until_free()
        before = counter("request_success_total")
        batch = one_round(model, number + 1, long)
        wait_until_free()
        time.sleep(1)
        if counter("request_success_total") - before != sent:
            thrown += 1
            if thrown > 3:
                raise RuntimeError("somebody else keeps using the model")
            continue
        number += 1
        rows += batch
        look(f"round {number}")
    time.sleep(5 if quick else 60)
    look("after")
    write_csv(out / "raw" / "speed.csv", rows)
    write_csv(out / "raw" / "speed_memory.csv", usage)
    record_run(out, "speed", started, model=model, rounds_thrown_away=thrown)
