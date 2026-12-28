"""``[advanced]``: what most people never need to change.

* ``commit_*``: whether admissions respect the commit limit of the system, and how much of it
  they leave free. That limit (RAM plus page files) exists on Windows only; elsewhere these two
  have nothing to act on.
* ``queue_*``: in which order waiting work gets its turn (:mod:`ballastd.queuepolicy`).
* ``macos_*`` and ``heavy_*``: the limits of the guard on macOS. ``telemetry_*``: the rolling log
  on the disk. A limit of 0 turns its check off.
* ``sweep_interval_s``: how often the daemon looks at the memory.
* ``probe_timeout_s`` and ``shutdown_timeout_s``: how long a look at the memory and the end of the
  daemon may take. ``lease_idle_ttl_s``: when a lease that names no end is over.
* ``headroom_*``: what ``ballast headroom`` recommends. Advice only: no admission changes.
* ``bench_*``: how ``ballast bench`` measures. ``tune_*``: how ``ballast tune`` judges that.

Each value comes from the first of these that names it: a change that a person made while the
daemon ran (kept in ``<state_dir>/advanced.json``), ``[advanced]`` in the configuration file, the
default.
"""

from __future__ import annotations

from typing import Annotated, Any, Final

from pydantic import Field, ValidationInfo, field_validator
from pydantic.types import Strict

from ballastd.autosettings import Book, Setting, Value
from ballastd.headroom import HeadroomLimits
from ballastd.ledger import CommitGuard
from ballastd.queuepolicy import DEFAULT_POLICY, POLICIES, Rules
from ballastd.strict import MIN_SECONDS, StrictModel

__all__ = [
    "FILE_NAME",
    "SETTINGS",
    "AdvancedBook",
    "AdvancedSettings",
    "AdvancedSettingsChange",
]

FILE_NAME: Final = "advanced.json"

SETTINGS: Final = {
    each.name: each
    for each in (
        Setting(
            "commit_guard",
            "Respect the commit limit",
            "Windows charges all memory, VRAM too, against RAM plus page files. When on, work "
            "starts only if that limit has room for it.",
            "switch",
            True,
        ),
        Setting(
            "commit_floor_bytes",
            "Commit to leave free",
            "How much of the commit limit admissions never use.",
            "bytes",
            2**30,
            0,
            2**40,
        ),
        Setting(
            "queue_policy",
            "Order of waiting work",
            "Who goes first when several wait: "
            + "; ".join(f"{each.name}: {each.summary}" for each in POLICIES.values())
            + ".",
            "choice",
            DEFAULT_POLICY,
            choices=tuple(POLICIES),
        ),
        Setting(
            "queue_ageing_s",
            "Nobody waits for ever",
            "Under an order, whoever has waited this long goes ahead of all that waited less. "
            "0 turns it off.",
            "seconds",
            30.0,
            0.0,
            86400.0,
        ),
        Setting(
            "queue_backfill",
            "Let small work pass",
            "Under an order, work that fits now may pass work that is ahead of it and does not "
            "fit. Work that has waited for queue_ageing_s is never passed.",
            "switch",
            False,
            False,
            True,
        ),
        Setting(
            "sweep_interval_s",
            "Time between two looks at the memory",
            "The daemon looks at free memory this often. The same setting as sweep_interval_s of "
            "[daemon].",
            "seconds",
            2.0,
            MIN_SECONDS,
            3600.0,
        ),
        Setting(
            "probe_timeout_s",
            "Longest look at the memory",
            "A look that takes longer has failed: nothing new is admitted until one succeeds. A "
            "GPU driver that hangs then holds nobody up.",
            "seconds",
            30.0,
            1.0,
            600.0,
        ),
        Setting(
            "shutdown_timeout_s",
            "Longest end of the daemon",
            "How long a daemon that stops waits for starts and stops that are under way. What is "
            "left then is settled at the next start.",
            "seconds",
            120.0,
            1.0,
            3600.0,
        ),
        Setting(
            "lease_idle_ttl_s",
            "Leases that name no end",
            "A lease for which neither the request nor the profile names a timer ends this long "
            "after its last renewal, on top of the time that its start may take. 0 turns it off. "
            "'never' in the request asks for a standing lease.",
            "seconds",
            900.0,
            0.0,
            604800.0,
        ),
        Setting(
            "headroom_per_worker_mib",
            "Memory of one worker (MiB)",
            "How much memory `ballast headroom` counts for each further worker. Advice only: no "
            "admission changes.",
            "count",
            1024,
            16,
            1048576,
        ),
        Setting(
            "headroom_reserve_mib",
            "Memory to keep back (MiB)",
            "How much `ballast headroom` leaves free on top of the safety floor. Advice only: no "
            "admission changes.",
            "count",
            1024,
            0,
            1048576,
        ),
        Setting(
            "headroom_max_recommended_slots",
            "Most workers at once",
            "`ballast headroom` never recommends more workers than this in total. Advice only: no "
            "admission changes.",
            "count",
            16,
            1,
            1024,
        ),
        Setting(
            "headroom_swapout_mib_per_s",
            "No more workers while swapping (MiB/s)",
            "`ballast headroom` recommends no more workers while the system writes this much to "
            "swap each second. 0 turns the check off. Advice only: no admission changes.",
            "count",
            32,
            0,
            1048576,
        ),
        Setting(
            "bench_probes",
            "Measure the memory probes",
            "Whether a benchmark times how long this machine's memory takes to read.",
            "switch",
            True,
        ),
        Setting(
            "bench_daemon",
            "Measure a private daemon",
            "Whether a benchmark starts a daemon of its own, with the fake driver, and times it.",
            "switch",
            True,
        ),
        Setting(
            "bench_samples",
            "Looks at the memory",
            "How often a benchmark reads the memory of this machine.",
            "count",
            30,
            5,
            1000,
        ),
        Setting(
            "bench_sample_pause_s",
            "Pause between looks",
            "How long it waits between two of them.",
            "seconds",
            0.1,
            0.0,
            10.0,
        ),
        Setting(
            "bench_requests",
            "Requests of each kind",
            "How often it sends each request to the private daemon.",
            "count",
            40,
            5,
            1000,
        ),
        Setting(
            "bench_cycles",
            "Admissions and reservations",
            "How many of each it makes and releases in the private daemon.",
            "count",
            20,
            1,
            500,
        ),
        Setting(
            "bench_starts",
            "Starts of the daemon",
            "How often it starts the private daemon.",
            "count",
            3,
            1,
            20,
        ),
        Setting(
            "bench_time_limit_s",
            "Time limit",
            "A benchmark that takes longer is cut short, and keeps what it has.",
            "seconds",
            120.0,
            5.0,
            600.0,
        ),
        Setting(
            "bench_min_free_bytes",
            "Memory that has to be free",
            "With less free memory than this, a benchmark starts no private daemon.",
            "bytes",
            2**30,
            0,
            2**40,
        ),
        Setting(
            "bench_output_dir",
            "Folder of the results",
            "Where raw data and results go. Empty: the data folder of the user. Never in a "
            "checkout of ballastd.",
            "folder",
            "",
        ),
        Setting(
            "tune_min_samples",
            "Samples needed",
            "Fewer than this, and tune makes no proposal from them.",
            "count",
            10,
            5,
            1000,
        ),
        Setting(
            "tune_max_age_days",
            "A result stays valid",
            "Tune refuses a benchmark that is older than this many days.",
            "count",
            30,
            1,
            3650,
        ),
        Setting(
            "tune_sweep_percent",
            "Time for looking at the memory",
            "Tune proposes an interval at which the looks take no more than this share of the "
            "time.",
            "percent",
            2.0,
            0.1,
            50.0,
        ),
        Setting(
            "tune_sweep_max_s",
            "Longest interval to propose",
            "Tune never proposes a longer interval than this between two looks.",
            "seconds",
            5.0,
            1.0,
            60.0,
        ),
        Setting(
            "tune_min_change_percent",
            "Smallest change to propose",
            "Tune leaves a value alone if it would grow by less than this share.",
            "percent",
            20.0,
            0.0,
            100.0,
        ),
        Setting(
            "tune_swing_factor",
            "Times the swing",
            "Tune leaves this many times as much free as the free memory moved during the "
            "benchmark.",
            "count",
            2,
            1,
            10,
        ),
        Setting(
            "tune_spare_bytes",
            "On top of that",
            "How much it leaves free on top of that.",
            "bytes",
            256 * 2**20,
            0,
            2**40,
        ),
        Setting(
            "tune_floor_max_percent",
            "Most to leave free",
            "Tune never proposes to leave a larger share of a pool or of the commit limit free.",
            "percent",
            25.0,
            1.0,
            50.0,
        ),
        Setting(
            "macos_guard",
            "macOS: guard against memory pressure",
            "When on, new work waits outside while macOS itself is short of memory."
            " Nothing that runs is stopped.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "macos_refuse_at_warning",
            "macOS: refuse at 'warning'",
            "Refuse new work while the kernel reports the memory pressure level 'warning'.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "macos_refuse_at_critical",
            "macOS: refuse at 'critical'",
            "Refuse new work while the kernel reports the memory pressure level 'critical'.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "macos_segments_percent",
            "macOS: compressor segments",
            "Refuse new work once this share of the memory compressor's segments is"
            " in use. At 100% macOS can stop with a kernel panic. 0 turns the check"
            " off.",
            "percent",
            60.0,
            0.0,
            100.0,
        ),
        Setting(
            "macos_swap_used_percent",
            "macOS: swap in use",
            "Refuse new work once swap holds this much, as a share of the physical "
            "memory. 0 turns the check off.",
            "percent",
            50.0,
            0.0,
            1000.0,
        ),
        Setting(
            "macos_swapfiles",
            "macOS: swap files",
            "Refuse new work once there are this many swap files. 0 turns the check off.",
            "count",
            8,
            0,
            100,
        ),
        Setting(
            "macos_swapout_bytes_per_s",
            "macOS: swap-out rate",
            "Refuse new work while macOS writes this much to swap each second. 0 "
            "turns the check off.",
            "bytes",
            100 * 2**20,
            0,
            2**40,
        ),
        Setting(
            "macos_vm_free_bytes",
            "macOS: disk space for swap",
            "Refuse new work while the volume with the swap files has less free "
            "space than this. 0 turns the check off.",
            "bytes",
            8 * 2**30,
            0,
            2**44,
        ),
        Setting(
            "heavy_watch",
            "Other programs: watch",
            "macOS: add up the memory of programs that ballastd did not start, by "
            "program name, and show the heavy ones. Refuses nothing by itself.",
            "switch",
            False,
            False,
            True,
        ),
        Setting(
            "heavy_enforce",
            "Other programs: enforce the caps",
            "Refuse new work while a cap below is reached. Needs 'watch'. The "
            "programs themselves are never touched.",
            "switch",
            False,
            False,
            True,
        ),
        Setting(
            "heavy_min_bytes",
            "Other programs: heavy from",
            "Programs of one name count as heavy from this much memory together.",
            "bytes",
            2**30,
            2**20,
            2**40,
        ),
        Setting(
            "heavy_budget_percent",
            "Other programs: memory cap",
            "The most that all heavy programs may hold together, as a share of the "
            "physical memory. 0 turns the cap off.",
            "percent",
            60.0,
            0.0,
            1000.0,
        ),
        Setting(
            "heavy_max_processes",
            "Other programs: process cap",
            "The most processes that heavy programs of one name may have, for "
            "example the workers of a test runner. 0 turns the cap off.",
            "count",
            32,
            0,
            10000,
        ),
        Setting(
            "telemetry_log",
            "Crash log",
            "Keep a small log of memory figures on the disk, to find out after a "
            "crash what happened. It holds no arguments, paths, users or addresses.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "telemetry_interval_s",
            "Crash log: every",
            "The time between two entries.",
            "seconds",
            10.0,
            1.0,
            3600.0,
        ),
        Setting(
            "telemetry_pressure_interval_s",
            "Crash log: under pressure every",
            "The time between two entries while the guard refuses new work.",
            "seconds",
            2.0,
            1.0,
            3600.0,
        ),
        Setting(
            "telemetry_file_bytes",
            "Crash log: size of a file",
            "A file that reaches this size is closed and a new one begins.",
            "bytes",
            4 * 2**20,
            2**16,
            2**28,
        ),
        Setting(
            "telemetry_files",
            "Crash log: files to keep",
            "How many files are kept. The oldest one is deleted.",
            "count",
            4,
            1,
            50,
        ),
        Setting(
            "telemetry_processes",
            "Crash log: programs",
            "How many of the largest programs each entry names. 0 names none.",
            "count",
            8,
            0,
            50,
        ),
    )
}


def _range(name: str) -> Any:
    each = SETTINGS[name]
    if each.unit == "choice":
        return Field(
            description=each.help, strict=True, json_schema_extra={"enum": [*each.choices]}
        )
    if each.unit in ("switch", "folder"):
        return Field(description=each.help, strict=True)
    return Field(ge=each.low, le=each.high, description=each.help, strict=True)


class AdvancedSettings(StrictModel):
    """``[advanced]``. All values, checked."""

    commit_guard: Annotated[bool, Strict()] = True
    commit_floor_bytes: Annotated[int, Strict()] = 2**30
    queue_policy: Annotated[str, Strict()] = DEFAULT_POLICY
    queue_ageing_s: Annotated[float, Strict()] = 30.0
    queue_backfill: Annotated[bool, Strict()] = False
    sweep_interval_s: Annotated[float, Strict()] = 2.0
    probe_timeout_s: Annotated[float, Strict()] = 30.0
    shutdown_timeout_s: Annotated[float, Strict()] = 120.0
    lease_idle_ttl_s: Annotated[float, Strict()] = 900.0
    headroom_per_worker_mib: Annotated[int, Strict()] = 1024
    headroom_reserve_mib: Annotated[int, Strict()] = 1024
    headroom_max_recommended_slots: Annotated[int, Strict()] = 16
    headroom_swapout_mib_per_s: Annotated[int, Strict()] = 32
    bench_probes: Annotated[bool, Strict()] = True
    bench_daemon: Annotated[bool, Strict()] = True
    bench_samples: Annotated[int, Strict()] = 30
    bench_sample_pause_s: Annotated[float, Strict()] = 0.1
    bench_requests: Annotated[int, Strict()] = 40
    bench_cycles: Annotated[int, Strict()] = 20
    bench_starts: Annotated[int, Strict()] = 3
    bench_time_limit_s: Annotated[float, Strict()] = 120.0
    bench_min_free_bytes: Annotated[int, Strict()] = 2**30
    bench_output_dir: Annotated[str, Strict()] = ""
    tune_min_samples: Annotated[int, Strict()] = 10
    tune_max_age_days: Annotated[int, Strict()] = 30
    tune_sweep_percent: Annotated[float, Strict()] = 2.0
    tune_sweep_max_s: Annotated[float, Strict()] = 5.0
    tune_min_change_percent: Annotated[float, Strict()] = 20.0
    tune_swing_factor: Annotated[int, Strict()] = 2
    tune_spare_bytes: Annotated[int, Strict()] = 256 * 2**20
    tune_floor_max_percent: Annotated[float, Strict()] = 25.0
    macos_guard: Annotated[bool, Strict()] = True
    macos_refuse_at_warning: Annotated[bool, Strict()] = True
    macos_refuse_at_critical: Annotated[bool, Strict()] = True
    macos_segments_percent: Annotated[float, Strict()] = 60.0
    macos_swap_used_percent: Annotated[float, Strict()] = 50.0
    macos_swapfiles: Annotated[int, Strict()] = 8
    macos_swapout_bytes_per_s: Annotated[int, Strict()] = 100 * 2**20
    macos_vm_free_bytes: Annotated[int, Strict()] = 8 * 2**30
    heavy_watch: Annotated[bool, Strict()] = False
    heavy_enforce: Annotated[bool, Strict()] = False
    heavy_min_bytes: Annotated[int, Strict()] = 2**30
    heavy_budget_percent: Annotated[float, Strict()] = 60.0
    heavy_max_processes: Annotated[int, Strict()] = 32
    telemetry_log: Annotated[bool, Strict()] = True
    telemetry_interval_s: Annotated[float, Strict()] = 10.0
    telemetry_pressure_interval_s: Annotated[float, Strict()] = 2.0
    telemetry_file_bytes: Annotated[int, Strict()] = 4 * 2**20
    telemetry_files: Annotated[int, Strict()] = 4
    telemetry_processes: Annotated[int, Strict()] = 8

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> object:
        return SETTINGS[str(info.field_name)].check(value)

    def commit(self, *, host_limited: bool) -> CommitGuard:
        """``host_limited``: the platform has a commit limit, which the settings do not know."""
        return CommitGuard(self.commit_guard, self.commit_floor_bytes, host_limited)

    def queue(self) -> Rules:
        return Rules(self.queue_policy, self.queue_ageing_s, self.queue_backfill)

    def headroom(
        self,
        per_worker_mib: int | None = None,
        reserve_mib: int | None = None,
        max_recommended_slots: int | None = None,
    ) -> HeadroomLimits:
        """The limits of one recommendation. ``None``: as set here."""
        slots = max_recommended_slots
        return HeadroomLimits(
            self.headroom_per_worker_mib if per_worker_mib is None else per_worker_mib,
            self.headroom_reserve_mib if reserve_mib is None else reserve_mib,
            self.headroom_max_recommended_slots if slots is None else slots,
            self.headroom_swapout_mib_per_s,
        )


class AdvancedSettingsChange(StrictModel):
    """Body of ``POST /settings/advanced``. What is left out stays as it is; ``null`` goes back
    to the configuration file or the default."""

    commit_guard: Annotated[bool, _range("commit_guard")] | None = None
    commit_floor_bytes: Annotated[int, _range("commit_floor_bytes")] | None = None
    sweep_interval_s: Annotated[float, _range("sweep_interval_s")] | None = None
    probe_timeout_s: Annotated[float, _range("probe_timeout_s")] | None = None
    shutdown_timeout_s: Annotated[float, _range("shutdown_timeout_s")] | None = None
    lease_idle_ttl_s: Annotated[float, _range("lease_idle_ttl_s")] | None = None
    headroom_per_worker_mib: Annotated[int, _range("headroom_per_worker_mib")] | None = None
    headroom_reserve_mib: Annotated[int, _range("headroom_reserve_mib")] | None = None
    headroom_max_recommended_slots: (
        Annotated[int, _range("headroom_max_recommended_slots")] | None
    ) = None
    headroom_swapout_mib_per_s: Annotated[int, _range("headroom_swapout_mib_per_s")] | None = None
    bench_probes: Annotated[bool, _range("bench_probes")] | None = None
    bench_daemon: Annotated[bool, _range("bench_daemon")] | None = None
    bench_samples: Annotated[int, _range("bench_samples")] | None = None
    bench_sample_pause_s: Annotated[float, _range("bench_sample_pause_s")] | None = None
    bench_requests: Annotated[int, _range("bench_requests")] | None = None
    bench_cycles: Annotated[int, _range("bench_cycles")] | None = None
    bench_starts: Annotated[int, _range("bench_starts")] | None = None
    bench_time_limit_s: Annotated[float, _range("bench_time_limit_s")] | None = None
    bench_min_free_bytes: Annotated[int, _range("bench_min_free_bytes")] | None = None
    bench_output_dir: Annotated[str, _range("bench_output_dir")] | None = None
    tune_min_samples: Annotated[int, _range("tune_min_samples")] | None = None
    tune_max_age_days: Annotated[int, _range("tune_max_age_days")] | None = None
    tune_sweep_percent: Annotated[float, _range("tune_sweep_percent")] | None = None
    tune_sweep_max_s: Annotated[float, _range("tune_sweep_max_s")] | None = None
    tune_min_change_percent: Annotated[float, _range("tune_min_change_percent")] | None = None
    tune_swing_factor: Annotated[int, _range("tune_swing_factor")] | None = None
    tune_spare_bytes: Annotated[int, _range("tune_spare_bytes")] | None = None
    tune_floor_max_percent: Annotated[float, _range("tune_floor_max_percent")] | None = None
    queue_policy: Annotated[str, _range("queue_policy")] | None = None
    queue_ageing_s: Annotated[float, _range("queue_ageing_s")] | None = None
    queue_backfill: Annotated[bool, _range("queue_backfill")] | None = None
    macos_guard: Annotated[bool, _range("macos_guard")] | None = None
    macos_refuse_at_warning: Annotated[bool, _range("macos_refuse_at_warning")] | None = None
    macos_refuse_at_critical: Annotated[bool, _range("macos_refuse_at_critical")] | None = None
    macos_segments_percent: Annotated[float, _range("macos_segments_percent")] | None = None
    macos_swap_used_percent: Annotated[float, _range("macos_swap_used_percent")] | None = None
    macos_swapfiles: Annotated[int, _range("macos_swapfiles")] | None = None
    macos_swapout_bytes_per_s: Annotated[int, _range("macos_swapout_bytes_per_s")] | None = None
    macos_vm_free_bytes: Annotated[int, _range("macos_vm_free_bytes")] | None = None
    heavy_watch: Annotated[bool, _range("heavy_watch")] | None = None
    heavy_enforce: Annotated[bool, _range("heavy_enforce")] | None = None
    heavy_min_bytes: Annotated[int, _range("heavy_min_bytes")] | None = None
    heavy_budget_percent: Annotated[float, _range("heavy_budget_percent")] | None = None
    heavy_max_processes: Annotated[int, _range("heavy_max_processes")] | None = None
    telemetry_log: Annotated[bool, _range("telemetry_log")] | None = None
    telemetry_interval_s: Annotated[float, _range("telemetry_interval_s")] | None = None
    telemetry_pressure_interval_s: (
        Annotated[float, _range("telemetry_pressure_interval_s")] | None
    ) = None
    telemetry_file_bytes: Annotated[int, _range("telemetry_file_bytes")] | None = None
    telemetry_files: Annotated[int, _range("telemetry_files")] | None = None
    telemetry_processes: Annotated[int, _range("telemetry_processes")] | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> Value | None:
        return None if value is None else SETTINGS[str(info.field_name)].check(value)

    def audited(self) -> dict[str, bool | int | float | str | None]:
        """What the audit log may hold: that a folder changed, never where it is."""
        asked = self.model_dump(exclude_unset=True)
        return {
            name: "changed" if value is not None and SETTINGS[name].unit == "folder" else value
            for name, value in asked.items()
        }


class AdvancedBook(Book[AdvancedSettings, AdvancedSettingsChange]):
    """The book of ``[advanced]``."""

    file_name = FILE_NAME
    change_model = AdvancedSettingsChange
    temporary_prefix = ".advanced-"
