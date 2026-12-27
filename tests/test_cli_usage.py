"""Usage errors at the root and in subcommands."""

import json

import pytest
from click.testing import CliRunner

from ballastd.cli import main


@pytest.mark.parametrize(
    ("args", "fragment"),
    [
        (["status", "--json", "--bad"], "--bad"),
        (["status", "--bad", "--json"], "--bad"),
        (["run", "--json", "--bad", "workload"], "--bad"),
        (["reserve", "--bad", "--json", "1MiB"], "--bad"),
        (["--json", "status", "--bad"], "--json"),
        (["plan", "--json"], "WORKLOAD"),
        (["reserve", "--json", "--ttl", "abc", "1MiB"], "abc"),
        (["nonesuch", "--json"], "nonesuch"),
        (["lease", "nonesuch", "--json"], "nonesuch"),
    ],
)
def test_json_usage_error(args: list[str], fragment: str) -> None:
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    message = payload["error"]["message"]
    assert fragment in message
    assert payload == {"error": {"code": "invalid_argument", "message": message}}
    assert result.stderr == f"invalid_argument: {message}\n"


@pytest.mark.parametrize(
    "args",
    [
        ["status", "--bad"],
        ["plan"],
        ["reserve", "--ttl", "abc", "1MiB"],
        ["nonesuch"],
        ["reserve", "--ttl", "abc", "1MiB", "--", "child", "--json"],
    ],
)
def test_human_usage_error(args: list[str]) -> None:
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Usage:")
    assert "Error:" in result.stderr
