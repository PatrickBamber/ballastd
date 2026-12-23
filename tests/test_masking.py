"""What a command line may show."""

from __future__ import annotations

import time

import pytest

from ballastd.masking import MASK, masked


@pytest.mark.parametrize(
    ("argv", "shown"),
    [
        (["--api-key", "s3cret", "--port", "1"], ["--api-key", MASK, "--port", "1"]),
        (["--api-key=s3cret"], [f"--api-key={MASK}"]),
        (["HF_TOKEN=s3cret"], [f"HF_TOKEN={MASK}"]),
        (["--header", "X-Api-Key: s3cret"], ["--header", f"X-Api-Key: {MASK}"]),
        (["Authorization: Bearer s3cret"], [f"Authorization: Bearer {MASK}"]),
        (["-H", "use bearer s3cret now"], ["-H", f"use bearer {MASK} now"]),
        (['{"api_key": "s3cret", "n": 1}'], [f'{{"api_key": "{MASK}", "n": 1}}']),
        (["http://" + "me:s3cret" + "@host/x"], [f"http://{MASK}@host/x"]),
        (["--api-key", "one", "two", "--port", "1"], ["--api-key", MASK, MASK, "--port", "1"]),
        (["--hf-token", "--api-key", "s3cret"], ["--hf-token", "--api-key", MASK]),
        (["--api-key=one", "two"], [f"--api-key={MASK}", MASK]),
        (["--api-key", "-S3cret"], ["--api-key", MASK]),
        (['{"api_key" : "a,b\\"c", "n": 1}'], [f'{{"api_key" : "{MASK}", "n": 1}}']),
        (["{'token': 'a b'}"], [f"{{'token': '{MASK}'}}"]),
        (["-e", "HF_TOKEN=a,b"], ["-e", f"HF_TOKEN={MASK}"]),
        (["http://host/?token=s3cret&n=1"], [f"http://host/?token={MASK}&n=1"]),
    ],
)
def test_what_looks_like_a_secret_is_hidden(argv: list[str], shown: list[str]) -> None:
    assert list(masked(argv)) == shown


def test_ordinary_arguments_are_shown_as_they_are() -> None:
    argv = (
        "vllm/vllm-openai:nightly",
        "--max-num-batched-tokens",
        "8192",
        "--tokenizer",
        "org/model",
        "--tokenizer-mode=auto",
        "--kv-cache-memory-bytes",
        "10G",
        "http://127.0.0.1:8000/health",
        "--key-file",
        "a.pem",
        "monkey=1",
    )
    assert masked(argv) == argv


@pytest.mark.parametrize(
    "piece", ["a", "a-", "key", "key:", "://", "bearer ", "token= ", "'", 'key="', "\\"]
)
def test_a_long_argument_costs_no_time(piece: str) -> None:
    began = time.process_time()
    masked([piece * 100_000])
    assert time.process_time() - began < 2
