import asyncio
import threading
from pathlib import Path
from uuid import uuid4

import pytest

import app.services.job_manager as manager_module
from app.core.errors import ExecutionUnavailable
from app.schema import LabelRequest
from app.services.job_manager import JobManager
from app.services.job_store import now_ms
from app.utils.files import remove_workspace


async def settled(manager):
    await asyncio.wait_for(manager._idle.wait(), 20)


@pytest.mark.asyncio
async def test_cleanup_interval_retries_without_waiting_for_expiry(
    service_settings, fake_renderer, monkeypatch
):
    service_settings.CLEANUP_INTERVAL = 0.05
    manager = JobManager(service_settings)
    await manager.start()
    busy = True

    def remove(root, identifier):
        nonlocal busy
        if busy:
            busy = False
            raise PermissionError("one transient cleanup failure")
        remove_workspace(root, identifier)

    monkeypatch.setattr(manager_module, "remove_workspace", remove)
    try:
        identifier = await manager.submit_job(
            LabelRequest(template_name="demo.glabels", data=[{"ITEM": "A"}])
        )
        await settled(manager)
        async with asyncio.timeout(5):
            while (service_settings.TEMP_DIR / identifier).exists():
                await asyncio.sleep(0.01)
        assert (await manager.get_job(identifier)).status == "done"
        assert manager.completed == 1 and manager.failed == 0
        assert manager.cleanup_failures == 1
    finally:
        await manager.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_template", [False, True])
async def test_cleanup_failure_keeps_terminal_result_and_retries(
    service_settings, fake_renderer, monkeypatch, bad_template
):
    cfg = service_settings
    if bad_template:
        (cfg.TEMPLATES_DIR / "demo.glabels").write_bytes(b"bad")
    manager = JobManager(cfg)
    await manager.start()
    try:
        with monkeypatch.context() as fault:

            def deny(*args):
                raise PermissionError("workspace temporarily busy")

            fault.setattr(manager_module, "remove_workspace", deny)
            identifier = await manager.submit_job(
                LabelRequest(template_name="demo.glabels", data=[{"ITEM": "A"}])
            )
            await settled(manager)
            before = await manager.get_job(identifier)
            assert before.status == ("failed" if bad_template else "done")
            assert manager.completed == (0 if bad_template else 1)
            assert manager.failed == (1 if bad_template else 0)
            assert manager.cleanup_failures == 1 and manager.ready
            assert (cfg.TEMP_DIR / identifier).is_dir()
            await manager.cleanup()
            assert manager.cleanup_failures == 2
            assert (
                await manager.get_job(identifier)
            ).model_dump() == before.model_dump()
        final = cfg.OUTPUT_DIR / f"{identifier}.pdf"
        original = final.read_bytes() if final.exists() else None
        await manager.cleanup()
        assert not (cfg.TEMP_DIR / identifier).exists()
        assert identifier not in manager.pipeline.workspace_bytes
        assert identifier not in manager._temporary_retries
        after = await manager.get_job(identifier)
        assert after.model_dump() == before.model_dump()
        assert (final.read_bytes() if final.exists() else None) == original
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_temporary_retries_are_bounded_and_rotate_failures(
    service_settings, fake_renderer, monkeypatch
):
    manager = JobManager(service_settings)
    await manager.start()
    try:
        blocked = set()
        deny_all = True

        def remove(root, identifier):
            if deny_all or identifier in blocked:
                raise PermissionError("busy")
            remove_workspace(root, identifier)

        monkeypatch.setattr(manager_module, "remove_workspace", remove)
        identifiers = [
            await manager.submit_job(
                LabelRequest(template_name="demo.glabels", data=[{"ITEM": "A"}])
            )
            for _ in range(2)
        ]
        await settled(manager)
        order = list(manager._temporary_retries)
        assert set(order) == set(identifiers)
        blocked.add(order[0])
        deny_all = False
        service_settings.CLEANUP_BATCH_SIZE = 1
        await manager.cleanup()
        assert all(
            (service_settings.TEMP_DIR / identifier).exists()
            for identifier in identifiers
        )
        await manager.cleanup()
        assert (service_settings.TEMP_DIR / order[0]).exists()
        assert not (service_settings.TEMP_DIR / order[1]).exists()
        assert manager.completed == 2 and manager.failed == 0
    finally:
        await manager.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("residue", ["workspace", "part", "both"])
async def test_restart_recovers_temporary_cleanup_without_changing_results(
    service_settings, fake_renderer, monkeypatch, residue
):
    cfg = service_settings
    manager = JobManager(cfg)
    await manager.start()
    with monkeypatch.context() as fault:

        def deny(*args):
            raise PermissionError("workspace busy")

        fault.setattr(manager_module, "remove_workspace", deny)
        try:
            identifier = await manager.submit_job(
                LabelRequest(template_name="demo.glabels", data=[{"ITEM": "A"}])
            )
            await settled(manager)
            before = await manager.get_job(identifier)
        finally:
            await manager.stop()
    final = cfg.OUTPUT_DIR / f"{identifier}.pdf"
    original = final.read_bytes()
    if residue == "part":
        remove_workspace(cfg.TEMP_DIR, identifier)
    staging = cfg.OUTPUT_DIR / f"{identifier}.part"
    if residue in ("part", "both"):
        staging.write_bytes(b"leftover staging")
    restored = JobManager(cfg)
    await restored.start()
    try:
        assert not (cfg.TEMP_DIR / identifier).exists()
        assert not staging.exists()
        assert not restored._temporary_retries
        assert (await restored.get_job(identifier)).model_dump() == before.model_dump()
        handle = await restored.open_download(identifier)
        try:
            assert handle.read() == original
        finally:
            await restored.release_download(identifier, handle)
    finally:
        await restored.stop()


@pytest.mark.asyncio
async def test_staging_retry_is_independent_of_workspace_accounting(
    service_settings, fake_renderer, monkeypatch
):
    cfg = service_settings
    manager = JobManager(cfg)
    await manager.start()
    try:
        identifier = await manager.submit_job(
            LabelRequest(template_name="demo.glabels", data=[{"ITEM": "A"}])
        )
        await settled(manager)
        before = await manager.get_job(identifier)
        workspace = cfg.TEMP_DIR / identifier
        workspace.mkdir()
        (workspace / "leftover").write_bytes(b"temporary")
        manager.pipeline.workspace_bytes[identifier] = 9
        staging = cfg.OUTPUT_DIR / f"{identifier}.part"
        staging.write_bytes(b"leftover")
        original = Path.unlink

        def deny(path, *args, **kwargs):
            if path == staging:
                raise PermissionError("staging busy")
            return original(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "unlink", deny)
            assert not await manager._cleanup_temporary(identifier)
        assert not workspace.exists() and staging.exists()
        assert identifier not in manager.pipeline.workspace_bytes
        await manager.cleanup()
        assert not staging.exists()
        assert (await manager.get_job(identifier)).model_dump() == before.model_dump()
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_expiry_clears_residue_and_accounting(
    service_settings, fake_renderer, monkeypatch
):
    cfg = service_settings
    manager = JobManager(cfg)
    await manager.start()
    try:
        with monkeypatch.context() as fault:

            def deny(*args):
                raise PermissionError("busy")

            fault.setattr(manager_module, "remove_workspace", deny)
            identifier = await manager.submit_job(
                LabelRequest(template_name="demo.glabels", data=[{"ITEM": "A"}])
            )
            await settled(manager)
            await manager.store.execute(
                "UPDATE jobs SET expires_at=? WHERE job_id=?",
                (now_ms() - 1, identifier),
            )
            await manager.cleanup()
            assert (cfg.TEMP_DIR / identifier).exists()
            assert await manager.store.rows(
                "SELECT * FROM jobs WHERE job_id=?", (identifier,)
            )
        await manager.cleanup()
        assert not (cfg.TEMP_DIR / identifier).exists()
        assert identifier not in manager.pipeline.workspace_bytes
        assert not await manager.store.rows(
            "SELECT * FROM jobs WHERE job_id=?", (identifier,)
        )
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_cleanup_never_claims_unindexed_artifacts(service_settings):
    cfg = service_settings
    cfg.TEMP_DIR.mkdir()
    cfg.OUTPUT_DIR.mkdir()
    identifier = str(uuid4())
    unknown = cfg.TEMP_DIR / identifier
    unknown.mkdir()
    staging = cfg.OUTPUT_DIR / f"{identifier}.part"
    legacy = cfg.OUTPUT_DIR / "legacy.pdf"
    staging.write_bytes(b"unindexed")
    legacy.write_bytes(b"unindexed")
    manager = JobManager(cfg)
    await manager.start()
    try:
        await manager.cleanup()
        assert unknown.is_dir() and staging.is_file() and legacy.is_file()
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_unconfirmed_exit_retains_expired_workspace(
    service_settings, monkeypatch
):
    cfg = service_settings
    manager = JobManager(cfg)
    await manager.start()
    try:

        async def unsafe(identifier, request):
            (cfg.TEMP_DIR / identifier).mkdir()
            await manager.store.stage(identifier, "rendering")
            manager.renderer.healthy = False
            raise ExecutionUnavailable("injected unconfirmed child exit")

        monkeypatch.setattr(manager.pipeline, "run", unsafe)
        identifier = await manager.submit_job(
            LabelRequest(template_name="demo.glabels", data=[{"ITEM": "A"}])
        )
        await settled(manager)
        await manager.store.execute(
            "UPDATE jobs SET expires_at=? WHERE job_id=?", (now_ms() - 1, identifier)
        )
        await manager.cleanup()
        assert (cfg.TEMP_DIR / identifier).exists()
        assert await manager.store.rows(
            "SELECT * FROM jobs WHERE job_id=?", (identifier,)
        )
        assert not manager.ready
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_cleanup_io(
    service_settings, fake_renderer, monkeypatch
):
    manager = JobManager(service_settings)
    await manager.start()
    entered, release = threading.Event(), threading.Event()

    def held_remove(root, identifier):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("test cleanup was not released")
        remove_workspace(root, identifier)

    monkeypatch.setattr(manager_module, "remove_workspace", held_remove)
    try:
        identifier = await manager.submit_job(
            LabelRequest(template_name="demo.glabels", data=[{"ITEM": "A"}])
        )
        assert await asyncio.to_thread(entered.wait, 10)
        task = manager.active[identifier]
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        await settled(manager)
        assert (await manager.get_job(identifier)).status == "done"
        assert manager.completed == 1 and manager.failed == 0
        assert not (service_settings.TEMP_DIR / identifier).exists()
    finally:
        release.set()
        await manager.stop()
