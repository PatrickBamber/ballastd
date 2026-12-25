"""Auto Optimise with real models: the defaults, the tuned settings, and those with protection.

A second daemon runs copies of the model profiles of the production daemon, on loopback ports. The
production daemon and its speech services go on; only its language model is stopped, as two do not
fit, and started again at the end, whatever happens. Every arm sees the same requests and the same
other program that takes memory. Time runs ten times faster than in real use: a model counts as
idle after 90 s instead of 900 s, and so on. The start of a model does not run faster.
"""

from __future__ import annotations

import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

from ballastd.client import ApiError, BallastClient, DaemonUnreachable
from ballastd.clientconf import resolve_connection
from benchmark.common import GIB, meminfo, now, record_run, write_csv, write_json
from benchmark.isolated import OWNER, PORT, Daemon, Row, daemon

SPEED: Final = 10
MAIN, OTHER = "vllm-qwen4", "glimmer"
PORTS: Final = {MAIN: 17601, OTHER: 17602}
SEED: Final = 9101
MOST_PAIRS: Final = 8
ENOUGH: Final = 5
"""Pairs that differ. If all point the same way, chance does that in 1 of 32 trials."""
DEEP: Final = ("runaway", "deep")
ARMS: Final[dict[str, dict[str, float]]] = {
    "default": {},
    "tuned": {"balanced_room_percent": 3.0, "balanced_pressure_s": 15.0, "cooldown_s": 30.0},
    "guarded": {
        "balanced_room_percent": 3.0,
        "balanced_pressure_s": 15.0,
        "cooldown_s": 30.0,
        "protect_recent_s": 3600.0 / SPEED,
    },
}
KNOBS: Final = ("balanced_room_percent", "balanced_pressure_s", "cooldown_s", "protect_recent_s")
GIVE_UP_S: Final = 300.0
SENTENCES: Final = (
    "The meeting starts at nine tomorrow morning.",
    "Please read the last paragraph again, a little slower this time.",
    "It will rain in the afternoon, so take a coat with you.",
)


def plan(seed: int) -> list[Row]:
    """The blocks of the trial, drawn before it. All arms of a block get the same.

    A model is used, memory gets short while it is idle, and somebody wants it again. In a
    ``shallow`` block 4 to 9% of the memory stays free, where only the defaults act. In the others
    all settings act, so only there protection after use can make a difference.
    """
    rng = random.Random(seed)
    blocks: list[Row] = []
    for number, kind in enumerate(["shallow"] * MOST_PAIRS + list(DEEP), 1):
        low, high = {"shallow": (4, 9), "deep": (0.5, 2.5), "runaway": (-10, -7)}[kind]
        arms = ["default", "tuned"] if kind == "shallow" else list(ARMS)
        turn = number % len(arms)
        at = rng.uniform(55, 80)
        blocks.append(
            {
                "block": number,
                "kind": kind,
                "arms": arms[turn:] + arms[:turn],
                "room_pct": round(rng.uniform(low, high), 2),
                "at_s": round(at, 1),
                "until_s": round(at + rng.uniform(85, 100), 1),
                "again_s": round(rng.uniform(190, 225), 1),
                "speech_s": round(rng.uniform(15, 150), 1),
                "sentences": rng.randint(1, 3),
            }
        )
    return blocks


def toml(value: object) -> str:
    """Enough of TOML for a profile. A JSON string, number or list is one of TOML, too."""
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {toml(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(toml(each) for each in value) + "]"
    return json.dumps(value)


def moved(profile: dict[str, Any], port: int) -> dict[str, Any]:
    """The same profile on another port, for this machine only."""
    old = str(profile["readiness"]["url"]).split(":")[2].split("/")[0]

    def change(text: str) -> str:
        if text == f"0.0.0.0:{old}:{old}":
            return f"127.0.0.1:{port}:{old}"
        return text.replace(f"127.0.0.1:{old}", f"127.0.0.1:{port}")

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: walk(each) for key, each in value.items()}
        if isinstance(value, list):
            return [walk(each) for each in value]
        return change(value) if isinstance(value, str) else value

    found: dict[str, Any] = walk(profile)
    if found.get("driver") != "docker":
        argv = found["launch"]["argv"]
        argv[argv.index("--port") + 1] = str(port)
        argv[argv.index("--host") + 1] = "127.0.0.1"
    found.pop("idle_ttl_s", None)
    return found


def profiles(config: Path) -> Callable[[Path], str]:
    found = {each["name"]: each for each in tomllib.loads(config.read_text())["workloads"]}

    def text(_: Path) -> str:
        return "".join(
            "\n[[workloads]]\n"
            + "".join(f"{key} = {toml(v)}\n" for key, v in moved(found[name], port).items())
            + f"[policies.{name}]\nidle_after_s = {900.0 / SPEED}\n"
            + f"recent_within_s = {3600.0 / SPEED}\n"
            for name, port in PORTS.items()
        )

    return text


def post(url: str, body: bytes, kind: str, limit: float) -> Any:
    headers = {"Authorization": f"Bearer {os.environ['VLLM_PORT_KEY']}", "Content-Type": kind}
    return urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=limit)


def talk(port: int, model: str, tokens: int = 120) -> float:
    """Seconds until the first word of the answer. The answer is read to its end, not kept."""
    begun, first = time.monotonic(), 0.0
    body = {
        "model": model,
        "messages": [{"role": "user", "content": f"[{uuid.uuid4()}] Explain rain in a few words."}],
        "max_tokens": tokens,
        "stream": True,
    }
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    with post(url, json.dumps(body).encode(), "application/json", 120) as answer:
        for line in answer:
            if not first and line.startswith(b"data: {") and json.loads(line[6:]).get("choices"):
                first = time.monotonic()
    if not first:
        raise ValueError("no answer")
    return first - begun


def speak(sentence: str) -> tuple[float, float]:
    """Seconds for a sentence to become speech, and for that speech to become text again."""
    begun = time.monotonic()
    body = json.dumps({"input": sentence, "response_format": "wav"}).encode()
    with post("http://127.0.0.1:8880/v1/audio/speech", body, "application/json", 120) as answer:
        sound = answer.read()
    said = time.monotonic()
    edge = uuid.uuid4().hex
    head = f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\n'
    form = head.encode() + sound + f"\r\n--{edge}--\r\n".encode()
    kind = f"multipart/form-data; boundary={edge}"
    with post("http://127.0.0.1:8890/v1/audio/transcriptions", form, kind, 120) as answer:
        if not json.load(answer)["text"].strip():
            raise ValueError("no text")
    return said - begun, time.monotonic() - said


class Production:
    """The daemon that is in use every day. Its language model is given back as it was."""

    def __init__(self) -> None:
        found = resolve_connection("mutate")
        self.client = BallastClient(found.url, uds=found.uds, token=found.token, timeout=1300)
        self.before = self.leases()

    def leases(self) -> dict[str, dict[str, Any]]:
        status = self.client.call("GET", "/status")
        names = {w["workload_id"]: w["spec_name"] for w in status["workloads"]}
        return {
            names[each["workload_id"]]: {
                k: each[k] for k in ("lease_id", "owner", "ttl_s", "idle_ttl_s")
            }
            for each in status["leases"]
            if each["workload_id"] in names
        }

    def in_use(self) -> bool:
        for each in self.client.call("GET", "/status")["workloads"]:
            if each["spec_name"] == MAIN:
                last = each["use"]["last_used_s"]
                return last is None or float(last) < 60
        return False

    def stop(self) -> None:
        lease = self.before[MAIN]
        body = {"owner": lease["owner"], "wait": True}
        self.client.call("DELETE", f"/leases/{lease['lease_id']}", body)

    def restore(self) -> None:
        lease = self.before[MAIN]
        for _ in range(60):
            if MAIN in self.leases():
                break
            body = {
                "workload": MAIN,
                "owner": lease["owner"],
                "ttl_s": lease["ttl_s"] or "never",
                "idle_ttl_s": lease["idle_ttl_s"] or "never",
            }
            try:
                self.client.call("POST", "/leases", body)
            except (ApiError, DaemonUnreachable) as exc:
                print(f"production model not back yet: {type(exc).__name__}", flush=True)
                time.sleep(10)
        after = self.leases()
        for name, was in self.before.items():
            now_is = {**after.get(name, {}), "lease_id": None}
            if now_is != {**was, "lease_id": None}:
                raise RuntimeError(f"{name} is not as it was")
        talk(8000, "qwen4-35b-a3b", 8)
        speak(SENTENCES[0])
        print("production is as it was, and all three services answer", flush=True)


class Hog:
    def __init__(self) -> None:
        self.short = 0
        self.wanted = 0.0
        self._program = subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("hog.py"))],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        if self._program.stdin is None or self._program.stdout is None:
            raise RuntimeError("no way to talk to the other program")
        self._input, self._output = self._program.stdin, self._program.stdout
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self) -> None:
        for _ in self._output:
            self.short += 1

    def hold(self, gib: float) -> None:
        self.wanted = max(0.0, gib)
        self._input.write(f"{self.wanted}\n")
        self._input.flush()

    def end(self) -> None:
        self._program.kill()
        self._program.wait()


def config_file() -> Path:
    return Path(os.environ.get("BALLASTD_CONFIG", "~/.config/ballastd/ballastd.toml")).expanduser()


def served(config: Path) -> dict[str, str]:
    """What each of the two models is called in a request."""
    found = {}
    for each in tomllib.loads(config.read_text())["workloads"]:
        if each["name"] in PORTS:
            argv = each["launch"]["argv"]
            flag = "--served-model-name" if "--served-model-name" in argv else "--alias"
            found[each["name"]] = argv[argv.index(flag) + 1]
    return found


class Trial:
    def __init__(self, host: Daemon, hog: Hog, names: dict[str, str]) -> None:
        self.host = host
        self.slow = BallastClient(f"http://127.0.0.1:{PORT}", timeout=1300)
        self.hog = hog
        self.names = names
        self.rows: dict[str, list[Row]] = {
            k: [] for k in ("requests", "stops", "samples", "speech")
        }

    def status(self) -> dict[str, Any]:
        found: dict[str, Any] = self.host.client.call("GET", "/status")
        return found

    def running(self) -> dict[str, dict[str, Any]]:
        status = self.status()
        leases = {each["workload_id"]: each for each in status["leases"]}
        return {
            w["spec_name"]: leases[w["workload_id"]]
            for w in status["workloads"]
            if w["spec_name"] in PORTS and w["state"] == "running" and w["workload_id"] in leases
        }

    def ready(self, name: str) -> bool:
        """Start it if it is not there. One of the two at a time, as on a real machine."""
        begun = time.monotonic()
        while time.monotonic() - begun < GIVE_UP_S:
            there = self.running()
            if name in there:
                return True
            body = {"workload": name, "owner": OWNER, "ttl_s": "never", "idle_ttl_s": "never"}
            try:
                for lease in there.values():
                    self.host.release(lease)
                self.slow.call("POST", "/leases", body)
            except ApiError as exc:
                print(f"  {name}: {exc.code}", flush=True)
                time.sleep(5)
        return False

    def ask(self, run: Row, begun: float, name: str) -> None:
        """From the wish to the first word, with the start of the model if it was gone."""
        asked = time.monotonic()
        there, error, waited = name in self.running(), "", GIVE_UP_S
        try:
            if self.ready(name):
                waited = time.monotonic() - asked
                waited += talk(PORTS[name], self.names[name])
            else:
                error = "refused"
        except (OSError, ValueError, ApiError) as exc:
            error = type(exc).__name__
        self.rows["requests"].append(
            {
                **run,
                "at_s": round(asked - begun, 1),
                "model": name,
                "loaded": int(there),
                "waited_s": round(waited, 2),
                "error": error,
            }
        )

    def _speak(self, run: Row, begun: float, rng: random.Random, sentences: int) -> None:
        for _ in range(sentences):
            at, said, heard, error = time.monotonic() - begun, 0.0, 0.0, ""
            try:
                said, heard = speak(rng.choice(SENTENCES))
            except (OSError, ValueError, KeyError) as exc:
                error = type(exc).__name__
            self.rows["speech"].append(
                {
                    **run,
                    "at_s": round(at, 1),
                    "speech_s": round(said, 2),
                    "text_s": round(heard, 2),
                    "error": error,
                }
            )

    def _sample(self, run: Row, begun: float, over: threading.Event) -> None:
        """Every 2 s. A failed question leaves a gap, not a made-up line."""
        while not over.wait(2):
            try:
                status = self.status()
            except (ApiError, DaemonUnreachable, OSError):
                continue
            pool = status["pools"][0]
            names = {w["spec_name"]: w["state"] for w in status["workloads"]}
            self.rows["samples"].append(
                {
                    **run,
                    "at_s": round(time.monotonic() - begun, 1),
                    "room_bytes": pool["admissible_bytes"] or 0,
                    "room_known": int(pool["admissible_bytes"] is not None),
                    "available_bytes": meminfo("MemAvailable"),
                    "swap_used_bytes": meminfo("SwapTotal") - meminfo("SwapFree"),
                    "other_gib": round(self.hog.wanted, 1),
                    "short": self.hog.short,
                    "model": names.get(MAIN, "gone"),
                    "second": names.get(OTHER, "gone"),
                }
            )

    def one(self, block: Row, arm: str) -> bool:
        """One arm of a block. Whether the model was stopped, though it was wanted again."""
        run: Row = {"repeat": block["block"], "kind": block["kind"], "arm": arm}
        print(f"{now()} {run}", flush=True)
        if not self.ready(MAIN):
            raise RuntimeError("the model of the trial does not start")
        talk(PORTS[MAIN], self.names[MAIN], 8)
        begun, over = time.monotonic(), threading.Event()
        settings = {name: ARMS[arm].get(name) for name in KNOBS}
        self.host.client.call("POST", "/optimise/settings", settings)
        self.host.client.call("POST", "/optimise/auto", {"mode": "balanced"})

        def until(key: str) -> None:
            time.sleep(max(0.0, begun + float(str(block[key])) - time.monotonic()))

        def memory() -> None:
            until("at_s")
            pool = self.status()["pools"][0]
            share = float(str(block["room_pct"])) / 100
            self.hog.hold((pool["admissible_bytes"] - share * pool["capacity_bytes"]) / GIB)
            until("until_s")
            self.hog.hold(0)

        def speech() -> None:
            until("speech_s")
            self._speak(run, begun, random.Random(SEED), int(str(block["sentences"])))

        def watch() -> None:
            self._sample(run, begun, over)

        helpers = [threading.Thread(target=each, daemon=True) for each in (memory, speech, watch)]
        for each in helpers:
            each.start()
        try:
            until("again_s")
            self.ask(run, begun, MAIN)
        finally:
            self.host.client.call("POST", "/optimise/auto", {"mode": "off"})
            self.hog.hold(0)
            over.set()
        for each in helpers:
            each.join(timeout=300)
        ended, stopped = time.monotonic() - begun, False
        for stop in self.host.client.call("GET", "/optimise/shadow")["recent"]:
            if stop["arm"] == "real" and stop["ago_s"] <= ended:
                stopped = True
                self.rows["stops"].append(
                    {
                        **run,
                        "at_s": round(time.monotonic() - begun - stop["ago_s"], 1),
                        "model": stop["spec_name"],
                        "idle_s": round(stop["idle_s"], 1),
                        "room_bytes": stop["room_bytes"],
                        "frees_bytes": stop["frees_bytes"],
                    }
                )
        return stopped

    def switch(self) -> None:
        """To the other model and back, once. It reports no use, so it is never stopped."""
        run: Row = {"repeat": 0, "kind": "switch", "arm": "none"}
        begun = time.monotonic()
        for name in (OTHER, MAIN):
            self.ask(run, begun, name)

    def run(self, blocks: list[Row], check: Callable[[], None]) -> None:
        """Pairs until enough of them differ, then the other model, then the deeper shortages."""
        differ = 0
        for block in blocks:
            if block["kind"] == "shallow" and differ >= ENOUGH:
                continue
            if block["kind"] == DEEP[0]:
                self.switch()
            stopped = {}
            for arm in list(block["arms"]):  # type: ignore[call-overload]
                check()
                stopped[arm] = self.one(block, arm)
            differ += stopped.get("default") != stopped.get("tuned")


@contextmanager
def without_model(production: Production) -> Iterator[None]:
    """Stop the language model in daily use, and give it back also if the trial fails."""
    if MAIN not in production.before:
        raise RuntimeError("the model is not running, so there is nothing to give back")
    if production.in_use():
        raise RuntimeError("somebody used the model in the last minute: try again later")
    try:
        production.stop()
        yield
    finally:
        production.restore()


def main(out: Path, *, quick: bool) -> None:
    """``quick``: one pair and one runaway block, to see that all of it works. Not scored."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("ended from outside"))
    started, config = now(), config_file()
    production = Production()
    write_json(out / "raw" / "production_before.json", production.before)
    seed = 1 if quick else SEED
    blocks = [each for each in plan(seed) if not quick or each["block"] in (1, MOST_PAIRS + 1)]
    write_json(out / "raw" / "trial_plan.json", blocks)
    key = "EnvironmentFile=" + str(config.parent / "vllm-metrics.env")

    def undisturbed() -> None:
        if MAIN in production.leases():
            raise RuntimeError("the model in daily use was started by somebody")

    hog = Hog()
    try:
        with without_model(production), daemon(profiles(config), (key,)) as host:
            trial = Trial(host, hog, served(config))
            try:
                trial.run(blocks, undisturbed)
            finally:
                hog.hold(0)
                for name, rows in trial.rows.items():
                    if rows:
                        write_csv(out / "raw" / f"trial_{name}.csv", rows)
    finally:
        hog.end()
    record_run(out, "trial", started, seed=seed, speed=SPEED, quick=quick)
