"""Dispatch compatible map or comparison rows together to qcp_dens."""

from copy import copy
from dataclasses import dataclass
from fcntl import LOCK_EX, flock
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import TYPE_CHECKING

import yaml
from qcp_global_utils.convenience.chdir import chdir

from orm_import.database_declaration import (
    DMP_ESP_SRF, DMP_ESP_SRF_File, DMP_vs_DNS_ESP_SRF, DMP_vs_DNS_ESP_SRF_File, DMP_vs_DNS_ESP_SRF_Stats,
    MOL_ESP_SRF, MOL_ESP_SRF_File, MOL_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF_File, MOL_vs_DNS_ESP_SRF_Stats,
    DNS_ESP_SRF_File, ISD_SRF_File, Molecular_Multipoles,
)
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from run_routines.resource_usage import resource_summary
from util.job_warnings import capture_job_warnings, job_log_warnings
from util.run_utils import Tracker
from util.producers import Producer
from util.esp_series import selections, stats_identity

if TYPE_CHECKING:
    from server_external.client.registry import ChainRegistry


# Keep the two comparison tables independent, even when their primary keys overlap.
COMPARISONS = {
    DMP_vs_DNS_ESP_SRF: (DMP_ESP_SRF, "dmp_map_id", DMP_ESP_SRF_File, DMP_vs_DNS_ESP_SRF_File, DMP_vs_DNS_ESP_SRF_Stats),
    MOL_vs_DNS_ESP_SRF: (MOL_ESP_SRF, "mol_map_id", MOL_ESP_SRF_File, MOL_vs_DNS_ESP_SRF_File, MOL_vs_DNS_ESP_SRF_Stats),
}


@dataclass
class SurfaceTask:
    tracker: Tracker
    record: DMP_vs_DNS_ESP_SRF | MOL_vs_DNS_ESP_SRF | DMP_ESP_SRF | MOL_ESP_SRF
    command: tuple
    registry: "ChainRegistry"

    @property
    def batch_key(self):
        row = self.record
        return type(row), row.surface_id, getattr(row, "rho_map_id", None), self.command, self.registry.store_map, self.trial.series

    def __call__(self):
        # Direct claims use the same path and result validation as a batch.
        return run_batch([self])[0]

    @property
    def trial(self):
        if type(self.record) not in COMPARISONS:
            return self.record
        model, key, *_ = COMPARISONS[type(self.record)]
        return self.registry.records[model, getattr(self.record, key)]

    def map_inputs(self):
        from .workflow import MAPS

        # Use the stored sum. Translating already summed moments a second time changes the potential.
        trial = self.trial
        directory = Path(self.tracker.working_dir)
        prepare, *_ = MAPS[type(trial)]
        moments, center = prepare(trial, self.registry, directory)
        sources = {isinstance(trial, MOL_ESP_SRF): (moments, center)}
        if isinstance(trial, DMP_ESP_SRF):
            total, = [v for (model, _), v in self.registry.records.items() if model is Molecular_Multipoles]
            path = directory / "sum.json"
            path.write_text(total.validated().as_site().model_dump_json())
            sources[True] = path, None

        # Preserve source order and emit just the requested cumulative cutoffs.
        return [dict(multipoles=str(sources[kind][0]), expansion_center=sources[kind][1],
                     max_rank=mask.bit_length() - 1) for kind, mask in selections(trial)]

    def series_paths(self):
        root = self.registry.series_directory(self.trial)
        return [root / f"{int(kind)}-{mask}.npz" for kind, mask in selections(self.trial)]

    def comparison_inputs(self):
        from .workflow import trial_input

        trial = self.trial
        if not trial.series:
            model, key, file_model, *_ = COMPARISONS[type(self.record)]
            path = trial_input(model, getattr(self.record, key), file_model, self.registry, Path(self.tracker.working_dir))
            return [str(path)]

        # Concurrent references can request the same missing series after a client restart.
        paths = self.series_paths()
        root = paths[0].parent
        root.mkdir(parents=True, exist_ok=True)
        with (root / "lock").open("a") as lock:
            flock(lock, LOCK_EX)
            if not all(path.is_file() for path in paths):
                if trial.status != RecordStatus.succeeded:
                    raise ValueError(f"Trial {trial.id} has not succeeded")
                registry = copy(self.registry)
                registry.trial_sources = {type(trial)}
                command = (*registry.commands[Producer.DENSITY], "MUL_ESP", "--execute", *registry.replay_options)
                replay = SurfaceTask(self.tracker, trial, command, registry)
                with TemporaryDirectory(dir=root) as work:
                    items, _, _ = evaluate_group(replay, replay.map_inputs(), Path(work))
                    replay.cache_maps(items)
        return list(map(str, paths))

    def prepare_input(self):
        self.tracker.archive_exclusions.append("inputs")
        with chdir(self.tracker.working_dir):
            if type(self.record) in COMPARISONS:
                return self.comparison_inputs()
            return self.map_inputs()

    def cache_maps(self, items):
        # Only publish complete trials. All paths are outside the uploaded directory.
        paths = self.series_paths()
        paths[0].parent.mkdir(parents=True, exist_ok=True)
        for item, path in zip(items, paths, strict=True):
            if "error" in item:
                raise ValueError(item["error"])
            Path(item["map"]).replace(path)

    def finish(self, items, usage):
        from .workflow import MAPS

        # All rows for one evaluation are validated and uploaded as a single transaction.
        directory = Path(self.tracker.working_dir)
        model, trial = type(self.record), self.trial
        files = {}
        if model in MAPS:
            _, _, output, stats = MAPS[model]
            if model in self.registry.trial_sources:
                self.cache_maps(items)
        else:
            _, _, _, output, stats = COMPARISONS[model]
            if not trial.series and self.registry.store_map:
                files[output.__name__] = str(Path(items[0]["map"]).replace(directory / "difference.json.xz"))
        children = []
        for (molecular, mask), item in zip(selections(trial), items, strict=True):
            identity = stats_identity(trial, self.record.id, molecular, mask)
            children.append(stats.model_validate({**identity, **item["statistics"]}))
        data = my_run_data(run_directory=str(directory), resource_usage=usage, stats_only=not files)
        self.record.status = RecordStatus.succeeded
        return self.tracker, job_results(record=self.record, run_data=data, sub_entries={stats.__name__: children},
                                         files_for_entries=files)

    def failed(self, error):
        self.tracker.add_error(str(error))
        self.record.status = RecordStatus.failed
        data = my_run_data(run_directory=self.tracker.working_dir)
        return self.tracker, job_results(record=self.record, run_data=data)


def evaluate_group(first, inputs, directory):
    from .workflow import run_command, surface_config, surface_report

    # Use the same registry files as MUL_ESP and keep shared scratch out of run archives.
    registry, row = first.registry, first.record
    target = Path(first.tracker.working_dir)
    mesh = registry.surface_input(ISD_SRF_File, row.surface_id, target)
    compare = type(row) in COMPARISONS
    if compare:
        reference = registry.surface_input(DNS_ESP_SRF_File, row.rho_map_id, target)
        targets = dict(grid=str(mesh), reference=str(reference), trials=inputs)
        job, output = "ESP_DIFF", directory / "difference.json.xz"
    else:
        targets = dict(grid=str(mesh), batch=inputs)
        job, output = "MUL_ESP", directory / "trial.npz"

    # Keep trial arrays in registry scratch until their consumers have finished.
    with chdir(directory):
        write = (registry.store_map and not first.trial.series) if compare else type(row) in registry.trial_sources
        config = surface_config(first.command, job, output, store_map=write,
                                job_targets=targets)
        source = directory / f"{job}.yml"
        source.write_text(yaml.safe_dump(config, sort_keys=False))
        start = perf_counter()
        run_command(first.command, ["-c", source])
        elapsed = perf_counter() - start
        report = surface_report(directory)
        resource = yaml.safe_load((directory / f"results_supp/{job}_resources.yml").read_text())

    # Reject incomplete or reordered output before attaching statistics to any row.
    items = report["comparisons" if compare else "maps"]
    if compare:
        if [item["trial"] for item in items] != inputs:
            raise ValueError("ESP_DIFF returned different trials than requested")
    elif [(item["index"], item["max_rank"]) for item in items] != list(enumerate(i["max_rank"] for i in inputs)):
        raise ValueError("MUL_ESP returned different cutoffs than requested")
    timings = dict(resource.get("import_timings", {}), batch_id=first.tracker.worker_id,
                   batch_size=len(items), batch_seconds=elapsed,
                   shared_seconds=report["shared_seconds"])
    return items, resource_summary(resource), timings


def run_batch(tasks):
    # A missing trial must not prevent comparison of healthy siblings.
    results, ready, inputs, slices = [], [], [], []
    for task in tasks:
        try:
            block = task.prepare_input()
            slices.append(slice(len(inputs), len(inputs) + len(block)))
            inputs.extend(block)
            ready.append(task)
        except Exception as error:
            results.append(task.failed(error))
    if not ready:
        return results

    # Read each shared input once and split the report before removing temporary files.
    with TemporaryDirectory(dir=ready[0].registry.staging) as work:
        try:
            with capture_job_warnings() as messages:
                items, usage, timings = evaluate_group(ready[0], inputs, Path(work))
            warnings = [*messages, *(message for _, _, message in job_log_warnings(work))]
        except Exception as error:
            return results + [task.failed(error) for task in ready]

        # Charge each row its own incremental time. Shared overhead is reported at batch scope.
        for task, selection in zip(ready, slices, strict=True):
            block = items[selection]
            for warning in warnings:
                task.tracker.add_warning(warning)
            try:
                for item in block:
                    if "error" in item:
                        raise ValueError(item["error"])
                field = "comparison_seconds" if type(task.record) in COMPARISONS else "map_seconds"
                seconds = sum(item["seconds"] for item in block)
                timing = {**timings, "evaluations": len(ready), field: seconds}
                metrics = dict(usage, production_time=seconds, timing_list=json.dumps(timing))
                results.append(task.finish(block, metrics))
            except Exception as error:
                results.append(task.failed(error))
    return results
