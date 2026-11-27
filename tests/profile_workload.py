"""Run isolated real-renderer workloads for repeatable sampling and timing."""

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

from app.config import Settings
from app.schema import CopyOrder, LabelRequest
from app.services.job_manager import JobManager


async def run_job(
    manager: JobManager, order: CopyOrder, records: int = 12
) -> dict[str, object]:
    request = LabelRequest(
        template_name="demo.glabels",
        data=[{"ITEM": f"Label {i} 中文", "CODE": f"A{i:03d}"} for i in range(records)],
        copies=2,
        copy_order=order,
        labels_per_page=1,
    )
    started = time.perf_counter()
    identifier = await manager.submit_job(request)
    async with asyncio.timeout(90):
        while True:
            job = await manager.get_job(identifier)
            assert job is not None
            if job.status in ("done", "failed"):
                break
            await asyncio.sleep(0.02)
    size = 0
    if job.status == "done":
        handle = await manager.open_download(identifier)
        try:
            pdf = await asyncio.to_thread(handle.read)
            assert pdf.startswith(b"%PDF-") and b"%%EOF" in pdf[-1024:]
            size = len(pdf)
        finally:
            await manager.release_download(identifier, handle)
    else:
        assert not (manager.cfg.OUTPUT_DIR / f"{identifier}.pdf").exists()
    return {
        "status": job.status,
        "seconds": round(time.perf_counter() - started, 4),
        "pdf_bytes": size,
    }


async def workload(
    root: Path, scenario: str, renderer: str, records: int = 12, batch_size: int = 8
) -> dict[str, object]:
    templates = root / "templates"
    templates.mkdir()
    shutil.copyfile(
        Path(__file__).parent / "fixtures" / f"{renderer}.glabels",
        templates / "demo.glabels",
    )
    cfg = Settings(
        _env_file=None,
        TEMPLATES_DIR=templates,
        TEMP_DIR=root / "temp",
        OUTPUT_DIR=root / "output",
        STATE_DIR=root / "state",
        GLABELS_EXECUTABLE="glabels-3-batch"
        if renderer == "gtk"
        else "glabels-batch-qt",
        MAX_LABELS_PER_BATCH=batch_size,
        MAX_INFLIGHT_JOBS=4,
        MAX_PENDING_JOBS=16,
        WORK_TOKENS=2,
        API_CPU_RESERVE=0,
    )
    manager = JobManager(cfg)
    started = time.perf_counter()
    await manager.start()
    startup = time.perf_counter() - started
    started = time.perf_counter()
    try:
        if scenario == "recovery":
            warm = await run_job(manager, "sets", records)
            assert warm["status"] == "done"
            child = manager.merger._child
            assert child is not None
            child.kill()
            failed = await run_job(manager, "sets", records)
            recovered = await run_job(manager, "per_record", records)
            results = [warm, failed, recovered]
            assert [job["status"] for job in results] == ["done", "failed", "done"]
            assert manager.merger.restarts == 1 and manager.ready
        else:
            count = 8 if scenario == "pressure" else 1
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(
                        run_job(manager, "per_record" if i % 2 else "sets", records),
                        name=f"load:{i}",
                    )
                    for i in range(count)
                ]
            results = [task.result() for task in tasks]
            assert all(job["status"] == "done" for job in results)
        return {
            "python": sys.version.split()[0],
            "scenario": scenario,
            "renderer": renderer,
            "records_per_job": records,
            "labels_per_job": records * 2,
            "labels_per_batch": batch_size,
            "work_tokens": manager.scheduler.budget,
            "startup_seconds": round(startup, 4),
            "work_seconds": round(time.perf_counter() - started, 4),
            "worker_restarts": manager.merger.restarts,
            "jobs": results,
        }
    finally:
        await manager.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario", choices=("normal", "pressure", "recovery"), default="normal"
    )
    parser.add_argument("--renderer", choices=("gtk", "qt"), default="gtk")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--records", type=int, default=12)
    parser.add_argument("--batch-size", type=int, default=8)
    args = parser.parse_args()
    if min(args.rounds, args.records, args.batch_size) < 1:
        parser.error("--rounds, --records and --batch-size must be positive")
    for _ in range(args.rounds):
        with tempfile.TemporaryDirectory(prefix="glabels-profile-") as directory:
            result = asyncio.run(
                workload(
                    Path(directory),
                    args.scenario,
                    args.renderer,
                    args.records,
                    args.batch_size,
                )
            )
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
