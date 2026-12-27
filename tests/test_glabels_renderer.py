import asyncio
import os
import sys
from pathlib import Path

import pytest

from app.utils.glabels_renderer import (
    GlabelsRenderer,
    GlabelsRunError,
    GlabelsTimeoutError,
)


@pytest.mark.asyncio
async def test_verify_binds_relative_executable_before_template_cwd(
    tmp_path, monkeypatch
):
    executable = tmp_path / "bin" / "renderer.exe"
    executable.parent.mkdir()
    executable.write_bytes(b"argv fixture; native execution is replaced below")
    executable.chmod(0o755)
    templates = tmp_path / "templates"
    templates.mkdir()
    template, data = templates / "demo.glabels", tmp_path / "data.csv"
    template.write_text("opaque")
    data.write_text("ITEM\nA")
    monkeypatch.chdir(tmp_path)
    renderer = GlabelsRenderer(glabels_bin=os.path.join("bin", "renderer.exe"))
    renderer.verify()
    original, observed = asyncio.create_subprocess_exec, []

    async def spawn(*argv, **kwargs):
        observed.append((argv, kwargs))
        return await original(sys.executable, "-c", "raise SystemExit(3)", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(GlabelsRunError):
        await renderer.run_batch(
            output_pdf=tmp_path / "out.pdf", template_path=template, csv_path=data
        )
    invoked = Path(observed[0][0][0])
    assert invoked.is_absolute()
    assert invoked.samefile(executable)
    assert observed[0][1]["cwd"] == templates.resolve()


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.name == "nt",
    reason="POSIX executable script; Windows argv lookup is tested separately",
)
@pytest.mark.parametrize("selection", ["relative", "absolute", "path"])
async def test_native_executable_lookup_survives_template_cwd(
    tmp_path, monkeypatch, selection
):
    executable = tmp_path / "bin" / "label wrapper"
    executable.parent.mkdir()
    executable.write_text('#!/bin/sh\nprintf "%%PDF-fixture\\n" > "$2"\n')
    executable.chmod(0o755)
    templates = tmp_path / "templates"
    templates.mkdir()
    template, data, output = (
        templates / "demo.glabels",
        tmp_path / "data.csv",
        tmp_path / "out.pdf",
    )
    template.write_text("opaque")
    data.write_text("ITEM\nA")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(executable.parent) + os.pathsep + os.environ["PATH"])
    command = {
        "relative": "bin/label wrapper",
        "absolute": str(executable),
        "path": executable.name,
    }[selection]
    renderer = GlabelsRenderer(glabels_bin=command)
    renderer.verify()
    await renderer.run_batch(output_pdf=output, template_path=template, csv_path=data)
    assert output.read_bytes() == b"%PDF-fixture\n"


def test_verify_rejects_missing_executable(tmp_path):
    with pytest.raises(FileNotFoundError):
        GlabelsRenderer(glabels_bin=str(tmp_path / "missing.exe")).verify()


def test_verify_preserves_executable_symlink_name(tmp_path, monkeypatch):
    target, alias = tmp_path / "target.exe", tmp_path / "label-wrapper.exe"
    target.write_bytes(b"executable lookup fixture")
    target.chmod(0o755)
    try:
        alias.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Host cannot create executable symlink: {exc}")
    monkeypatch.chdir(tmp_path)
    renderer = GlabelsRenderer(glabels_bin=alias.name)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    renderer.verify()
    assert renderer.glabels_bin == str(alias.absolute())


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_segment", [False, True])
async def test_native_process_argv_and_bounded_diagnostics(
    tmp_path, monkeypatch, parent_segment
):
    if parent_segment:
        # Exercise path normalization even when Windows short names are absent.
        nested = tmp_path / "nested"
        nested.mkdir()
        tmp_path = nested / ".."
    template, data, output = [
        tmp_path / n for n in ("with spaces.glabels", "data.csv", "out.pdf")
    ]
    template.write_text("opaque")
    data.write_text("ITEM\nA")
    original = asyncio.create_subprocess_exec
    observed = []

    async def spawn(*argv, **kwargs):
        observed.append((argv, kwargs))
        return await original(
            sys.executable,
            "-c",
            "import sys;sys.stderr.write('x'*100000);sys.exit(3)",
            **kwargs,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    renderer = GlabelsRenderer(glabels_bin=sys.executable)
    with pytest.raises(GlabelsRunError) as error:
        await renderer.run_batch(
            template_path=template, csv_path=data, output_pdf=output
        )
    assert len(str(error.value)) < 4200
    assert observed[0][0] == (
        sys.executable,
        "-o",
        str(output.resolve()),
        "-i",
        str(data.resolve()),
        "--copies=1",
        str(template.resolve()),
    )
    assert observed[0][1]["cwd"] == template.resolve().parent


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_and_cancellation_reap_actual_child(
    tmp_path, monkeypatch, cancel
):
    template, data = tmp_path / "demo.glabels", tmp_path / "data.csv"
    template.write_text("opaque")
    data.write_text("ITEM\nA")
    original = asyncio.create_subprocess_exec
    children = []

    async def spawn(*argv, **kwargs):
        # Keep taskkill itself functional on Windows.
        if argv[0] == "taskkill.exe":
            return await original(*argv, **kwargs)
        child = await original(
            sys.executable, "-c", "import time;time.sleep(60)", **kwargs
        )
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    renderer = GlabelsRenderer(
        glabels_bin=sys.executable, default_timeout=10 if cancel else 0.2
    )
    task = asyncio.create_task(
        renderer.run_batch(
            template_path=template, csv_path=data, output_pdf=tmp_path / "out.pdf"
        )
    )
    if cancel:
        while not children:
            await asyncio.sleep(0.01)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else GlabelsTimeoutError):
        await task
    assert children[0].returncode is not None
