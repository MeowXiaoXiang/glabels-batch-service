"""Exercise a running production image using only the Python standard library."""

import argparse
import hashlib
import json
import time
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import UUID


def smoke(base_url: str) -> dict[str, str]:
    def get(path: str):
        return urlopen(base_url + path, timeout=10)  # nosec B310

    request = Request(
        base_url + "/labels/print",
        data=json.dumps(
            {
                "template_name": "demo.glabels",
                "data": [
                    {"ITEM": "CI-A", "CODE": "123"},
                    {"ITEM": "CI-B", "CODE": "456"},
                ],
                "copies": 2,
                "labels_per_page": 1,
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=10) as response:  # nosec B310
        assert response.status == 202
        identifier = str(UUID(json.load(response)["job_id"]))
    deadline = time.monotonic() + 60
    while True:
        with get(f"/labels/jobs/{identifier}") as response:
            job = json.load(response)
        if job["status"] in ("done", "failed"):
            assert job["status"] == "done", job
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Production job did not complete: {job}")
        time.sleep(0.2)
    with get(job["download_url"]) as response:
        assert response.headers.get_content_type() == "application/pdf"
        pdf = response.read()
    assert pdf.startswith(b"%PDF-") and b"%%EOF" in pdf[-1024:]
    print(f"Production HTTP job {identifier}: done, downloaded {len(pdf)} PDF bytes")
    return {
        "job_id": identifier,
        "expires_at": job["expires_at"],
        "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
    }


def verify_retained(base_url: str, receipt: dict[str, str]) -> None:
    identifier = str(UUID(receipt["job_id"]))
    with urlopen(base_url + f"/labels/jobs/{identifier}", timeout=10) as response:  # nosec B310
        job = json.load(response)
    assert job["job_id"] == identifier, job
    assert job["status"] == "done", job
    assert job["expires_at"] == receipt["expires_at"], job
    assert job["copies"] == 2 and job["copy_order"] == "sets", job
    assert job["labels_per_page"] == 1, job
    with urlopen(base_url + job["download_url"], timeout=10) as response:  # nosec B310
        assert response.headers.get_content_type() == "application/pdf"
        pdf = response.read()
    assert hashlib.sha256(pdf).hexdigest() == receipt["pdf_sha256"]
    print(f"Retained job {identifier}: PDF hash, options and original expiry match")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    receipt_options = parser.add_mutually_exclusive_group()
    receipt_options.add_argument(
        "--save", type=Path, help="Save a completed job receipt"
    )
    receipt_options.add_argument(
        "--verify", type=Path, help="Verify a retained job receipt"
    )
    args = parser.parse_args()
    if args.verify:
        verify_retained(
            args.base_url, json.loads(args.verify.read_text(encoding="utf-8"))
        )
    else:
        receipt = smoke(args.base_url)
        if args.save:
            args.save.write_text(json.dumps(receipt), encoding="utf-8")
