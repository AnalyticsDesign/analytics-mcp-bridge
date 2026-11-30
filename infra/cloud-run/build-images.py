#!/usr/bin/env python3
"""Submit the allowlisted product sources to regional Cloud Build."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


INFRA = Path(__file__).resolve().parent
ROOT = INFRA.parents[1]
DOCKERFILE = "spikes/m2-connectivity/infra/Dockerfile"
BUILDER = "gcr.io/cloud-builders/docker@sha256:dccbdf9b7877dc1b66427d769a55fe9d82c21655a88301e5eba3d0754c76d146"
TARGETS = {
    "gateway": "import product_app; from tool_contracts import ToolContracts; assert len(ToolContracts().tools()) == 8",
    "upstream": "from upstream_runtime import verify_dependency_lock; verify_dependency_lock(); import upstream_health",
}


def output(*command):
    return subprocess.check_output(command, cwd=ROOT, text=True)


def snapshot(destination):
    names = sorted(output("gcloud", "meta", "list-files-for-upload").splitlines())
    paths = [Path(name) for name in names if name != "config/m2-environment.json"]
    required = {Path(name) for name in (DOCKERFILE, "apps/gateway/main.py", "schemas/mcp-tools.json")}
    if not required.issubset(paths):
        raise SystemExit("Incomplete build source")

    fingerprint = sha256()
    for path in paths:
        source = ROOT / path
        if not source.resolve().is_relative_to(ROOT) or source.is_symlink():
            raise SystemExit("Unexpected source path")
        content = source.read_bytes()
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        fingerprint.update(path.as_posix().encode() + b"\0" + sha256(content).digest())
    # Docker applies its own allowlist to this staging directory.
    shutil.copyfile(ROOT / ".dockerignore", destination / ".dockerignore")
    fingerprint.update((destination / ".dockerignore").read_bytes())
    return fingerprint.hexdigest()


def cloud_build_config(build, source, *, attempt=1):
    steps = []
    images = {}
    tag = f"src-{source}" if attempt == 1 else f"src-{source}-a{attempt}"
    for kind, check in TARGETS.items():
        image = f"{build['repository']}/{kind}:{tag}"
        images[kind] = image
        steps.append({"name": BUILDER, "args": [
            "build", "--platform=linux/amd64", "--file", DOCKERFILE, "--target", f"product-{kind}",
            "--label", f"org.ga4-bridge.source-sha256={source}", "--tag", image, ".",
        ]})
        module_path = "/app/apps/gateway:/app/spikes/m2-connectivity" if kind == "gateway" else "/app/upstream"
        steps.append({"name": BUILDER, "args": [
            "run", "--rm", "--network=none", "--env", f"PYTHONPATH={module_path}",
            "--entrypoint=python", image, "-c", f"import os; assert os.getuid() == 10001; {check}",
        ]})
    return {
        "steps": steps, "images": list(images.values()),
        "serviceAccount": build["account"], "logsBucket": f"gs://{build['bucket']}",
        "options": {"logging": "GCS_ONLY", "machineType": "E2_STANDARD_2"}, "timeout": "1200s",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--attempt", default=1, type=int, help="Unique attempt number for re-running an immutable build.")
    parser.add_argument("--settings", type=Path, help="Use an exported Terraform build output for this environment.")
    parser.add_argument("--apply", action="store_true", help="Submit the build. Default only previews the immutable tags.")
    args = parser.parse_args()
    if not 1 <= args.attempt <= 999:
        parser.error("--attempt must be between 1 and 999")
    build = json.loads(args.settings.read_text() if args.settings else
                       output("terraform", f"-chdir={INFRA}", "output", "-json", "build"))
    with TemporaryDirectory(prefix="ga4-bridge-build-") as temporary:
        root = Path(temporary)
        source = root / "source"
        fingerprint = snapshot(source)
        config = cloud_build_config(build, fingerprint, attempt=args.attempt)
        print(json.dumps({"source_sha256": fingerprint, "images": config["images"], "submitted": args.apply}), flush=True)
        if not args.apply:
            return
        config_file = root / "build.json"
        config_file.write_text(json.dumps(config))
        # The temporary upload tree contains only the audited snapshot plus this Docker allowlist.
        ignore_file = root / "gcloud.ignore"
        ignore_file.write_text("# Already allowlisted snapshot\n")
        result = json.loads(output(
            "gcloud", "builds", "submit", str(source),
            f"--project={build['project']}", f"--region={build['region']}", f"--config={config_file}",
            f"--ignore-file={ignore_file}", f"--gcs-source-staging-dir=gs://{build['bucket']}/source",
            "--async", "--format=json", "--quiet",
        ))
        print(json.dumps({"build_id": result["id"], "status": result["status"]}))


if __name__ == "__main__":
    main()
