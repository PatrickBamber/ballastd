"""What a command line may show."""

from __future__ import annotations

import time

import pytest

from ballastd.masking import MASK, homeless, masked


@pytest.mark.parametrize(
    ("argv", "shown"),
    [
        (["--api-key", "s3cret", "--port", "1"], ["--api-key", MASK, "--port", "1"]),
        (["--api-key=s3cret"], [f"--api-key={MASK}"]),
        (["HF_TOKEN=s3cret"], [f"HF_TOKEN={MASK}"]),
        (["--header", "X-Api-Key: s3cret"], ["--header", f"X-Api-Key: {MASK}"]),
        (["-H", "Authorization: Bearer s3cret"], ["-H", f"Authorization: {MASK}"]),
        (["-H", "Authorization: ApiKey s3cret"], ["-H", f"Authorization: {MASK}"]),
        (["-H", "use bearer s3cret now"], ["-H", f"use bearer {MASK}"]),
        (["http://" + "me:s3@cret" + "@host/x"], [f"http://{MASK}@host/x"]),
        (["--api-key", "one", "two", "--port", "1"], ["--api-key", MASK, MASK, "--port", "1"]),
        (["--hf-token", "--api-key", "s3cret"], ["--hf-token", "--api-key", MASK]),
        (["--api-key=one", "two"], [f"--api-key={MASK}", MASK]),
        (["--api-key", "-S3cret"], ["--api-key", MASK]),
        (["--hfToken", "s3cret"], ["--hfToken", MASK]),
        (['{"n": 1, "api_key" : "a,b\\"c"}'], [f'{{"n": 1, "api_key" : {MASK}']),
        (['{"api_keys": ["one", "two"]}'], [f'{{"api_keys": {MASK}']),
        (['{"api_key":\n                "s3cret"}'], [f'{{"api_key":\n                {MASK}']),
        (['{\\"accessToken\\": \\"s3cret\\"}'], [f'{{\\"accessToken\\": {MASK}']),
        (['{"hfToken": "s3cret"}'], [f'{{"hfToken": {MASK}']),
        (["{'token': 'a b'}"], [f"{{'token': {MASK}"]),
        (["-Hauthorization: ApiKey s3cret"], [f"-Hauthorization: {MASK}"]),
        (["-ePASSWORD=s3cret", "img"], [f"-ePASSWORD={MASK}", MASK]),
        (['{"access_tokens":["s3cret"]}'], [f'{{"access_tokens":{MASK}']),
        (["--pass", "s3cret"], ["--pass", MASK]),
        (["-e", "HF_TOKEN=a,b"], ["-e", f"HF_TOKEN={MASK}"]),
        (["http://host/?n=1&token=s3cret&m=2"], [f"http://host/?n=1&token={MASK}"]),
    ],
)
def test_what_looks_like_a_secret_is_hidden(argv: list[str], shown: list[str]) -> None:
    assert list(masked(argv)) == shown


def test_ordinary_arguments_are_shown_as_they_are() -> None:
    argv = (
        "vllm/vllm-openai:nightly",
        "--max-num-batched-tokens",
        "8192",
        '{"max_tokens": 4096}',
        "--max-tokens=100",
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
    "piece",
    ["a", "a-", "key", "key:", "://", "bearer ", "token= ", "key ", " ", "@", "'", 'key="', "\\"],
)
def test_a_long_argument_costs_no_time(piece: str) -> None:
    began = time.process_time()
    masked([piece * 100_000])
    assert time.process_time() - began < 2


@pytest.mark.parametrize(
    ("argument", "shown"),
    [
        ("/@home/ada/models/m.gguf", "~/models/m.gguf"),
        ("/@home/ada/.cache:/root/.cache", "~/.cache:/root/.cache"),
        ("--model=/@Users/ada/m.gguf", "--model=~/m.gguf"),
        ("C:\\@Users\\Ada Lovelace\\m.gguf", "~\\m.gguf"),
        ('{"path": "/@home/ada/x", "n": 1}', '{"path": "~/x", "n": 1}'),
        ("/var/@home/ada/x", "~/x"),
        ("/mnt/@home/ada/x", "/mnt/~/x"),
        ("/srv/people/grace/x:/x", "~/x:/x"),
        ("/srv/people/grace-2/x", "/srv/people/grace-2/x"),
        ("/@home/ada", "~"),
        ("/homes/ada", "/homes/ada"),
        ("http://127.0.0.1/api/users/me", "http://127.0.0.1/api/users/me"),
        ("c:/@users/ada/m.gguf", "~/m.gguf"),
        ("--host", "--host"),
        ("vllm/vllm-openai:nightly", "vllm/vllm-openai:nightly"),
    ],
)
def test_a_home_folder_names_nobody(argument: str, shown: str) -> None:
    """``@`` keeps the examples from being taken for real paths."""
    assert homeless([argument.replace("@", "")], "/srv/people/grace") == (shown,)


@pytest.mark.parametrize("home", ["", "/", "/root"])
def test_a_home_that_names_nobody_changes_nothing(home: str) -> None:
    assert homeless(["/root/.cache:/x", "/"], home) == ("/root/.cache:/x", "/")


@pytest.mark.parametrize("piece", ["/@home/", "/@home/a", "C:\\@Users\\a ", "/var"])
def test_a_long_argument_with_homes_takes_linear_time(piece: str) -> None:
    begun = time.perf_counter()
    homeless([piece.replace("@", "") * 50_000], "/a")
    assert time.perf_counter() - begun < 2
