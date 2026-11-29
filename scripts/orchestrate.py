#!/usr/bin/env python3
"""Release the IntentumDiff estate from one place.

``release.json`` lists the packages in release order and holds their *pins*: the CI run,
source commit and exact artifact bytes each one ships. Nothing is rebuilt here. Each
package's own ``publish.yml`` still does the publishing (PyPI Trusted Publishing and the
Marketplace tokens stay in those repositories); this program creates the tag and
dispatches that workflow with every pin as an input.

    orchestrate.py check                       validate release.json
    orchestrate.py pin NAME --run ID [--dry-run]   pin NAME to a passed RC CI run
    orchestrate.py plan                        what a release would do, read-only
    orchestrate.py release --orchestrator-run URL [--package NAME] [--dry-run]
    orchestrate.py repositories                comma list of repository names (for the App token)

An orchestrated release is told apart from a repo release (a maintainer pushing a tag in
the package's own repository, which keeps working) by the tag itself: the orchestrator
creates an *annotated* tag whose message ends in ``Release-Orchestrator: <run URL>``. This
repository owns that decision and every pin. A package's ``publish.yml`` only reads the
marker, in the shell step ``scripts/release_mode_step.sh``, which it must embed verbatim
(``plan`` and ``release`` check), so a binding repository carries no release logic.

GitHub is reached through the GitHub CLI (``gh api``), so the same code runs in Actions
(``GH_TOKEN`` from the release App) and on a maintainer's machine (``gh auth login``).
Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "release.json"
RELEASE_MODE_STEP = ROOT / "scripts" / "release_mode_step.sh"
CONTRACT = "intentumdiff-release-contract: 1"
STEP_NAME = "name: Read the tag's Release-Orchestrator marker"
ORCHESTRATOR = "buchochelliq-labs/intentumdiff-release"
ORCHESTRATOR_RUN = re.compile(
    r"^https://github\.com/" + re.escape(ORCHESTRATOR) + r"/actions/runs/[0-9]+(?:/attempts/[0-9]+)?$"
)
TRAILER = re.compile(r"^Release-Orchestrator:[ \t]*(\S+)[ \t]*$", re.MULTILINE)
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
VERSION = re.compile(r"^(\d+\.\d+\.\d+)(?:(?:a|b|rc)\d+)?$")
KINDS = ("pypi-wheels", "vsix")


class ReleaseError(Exception):
    """Refuse: something does not match what was reviewed."""


class NotFound(ReleaseError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ReleaseError(message)


# ---------------------------------------------------------------- GitHub access


class GitHub:
    """``gh api`` with JSON in and out. Tests replace it with a fake of the same shape."""

    def _run(self, args: list[str], body: dict | None = None) -> bytes:
        result = subprocess.run(
            ["gh", "api", *args],
            input=json.dumps(body).encode() if body is not None else None,
            capture_output=True,
        )
        if result.returncode != 0:
            text = (result.stderr or result.stdout).decode(errors="replace").strip()
            if "HTTP 404" in text:
                raise NotFound(text)
            raise ReleaseError(f"gh api {' '.join(args)}: {text}")
        return result.stdout

    def get(self, path: str) -> dict:
        return json.loads(self._run([path]) or b"{}")

    def post(self, path: str, body: dict) -> dict:
        out = self._run(["-X", "POST", path, "--input", "-"], body)
        return json.loads(out) if out.strip() else {}

    def download(self, path: str) -> bytes:
        return self._run([path])

    def raw(self, path: str) -> bytes:
        return self._run(["-H", "Accept: application/vnd.github.raw", path])


def http_json(url: str) -> dict | None:
    """GET a public JSON document; ``None`` on 404."""
    request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "intentumdiff-release"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - https only
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


# ---------------------------------------------------------------- manifest


def load(path: Path = MANIFEST) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    check(data)
    return data


def save(data: dict, path: Path = MANIFEST) -> None:
    check(data)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def rc_branch(package: dict) -> str:
    if package.get("rc_branch"):
        return package["rc_branch"]
    match = VERSION.match(package["version"])
    require(match is not None, f"{package['name']}: unsupported version {package['version']!r}")
    return f"release/v{match.group(1)}-rc"


def check(data: dict) -> None:
    require(isinstance(data.get("release"), str) and data["release"], "release.json: 'release' missing")
    packages = data.get("packages")
    require(isinstance(packages, list) and packages, "release.json: no packages")
    seen = set()
    for package in packages:
        name = package.get("name")
        require(isinstance(name, str) and name and name not in seen, f"release.json: bad or duplicate name {name!r}")
        seen.add(name)
        for field in ("repo", "kind", "version", "tag", "branch", "workflow"):
            require(isinstance(package.get(field), str) and package[field], f"{name}: '{field}' missing")
        require(package["kind"] in KINDS, f"{name}: kind must be one of {KINDS}")
        require(re.fullmatch(r"buchochelliq-labs/[A-Za-z0-9._-]+", package["repo"]) is not None,
                f"{name}: repo must be in buchochelliq-labs")
        require(VERSION.match(package["version"]) is not None, f"{name}: unsupported version")
        require(package["tag"] == f"v{package['version']}", f"{name}: tag must be v<version>")
        pins = package.get("pins")
        if pins is not None:
            KIND[package["kind"]].check_pins(name, pins)


# ---------------------------------------------------------------- shared checks


def successful_run(gh: GitHub, package: dict, run_id: int, workflow_name: str) -> dict:
    repo = package["repo"]
    run = gh.get(f"repos/{repo}/actions/runs/{run_id}")
    require(run.get("name") == workflow_name, f"{package['name']}: run {run_id} is {run.get('name')!r}, not {workflow_name!r}")
    require(run.get("event") == "push", f"{package['name']}: run {run_id} was not a push to the release branch")
    branch = rc_branch(package)
    require(run.get("head_branch") == branch, f"{package['name']}: run {run_id} tested {run.get('head_branch')!r}, not {branch}")
    require(run.get("status") == "completed" and run.get("conclusion") == "success",
            f"{package['name']}: run {run_id} did not succeed ({run.get('status')}/{run.get('conclusion')})")
    jobs = gh.get(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100").get("jobs", [])
    failed = [j.get("name") for j in jobs if j.get("conclusion") not in ("success", "skipped")]
    require(jobs and not failed, f"{package['name']}: run {run_id} has jobs that did not pass: {failed}")
    return run


def run_artifacts(gh: GitHub, repo: str, run_id: int) -> list[dict]:
    return gh.get(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100").get("artifacts", [])


def one_artifact(artifacts: list[dict], name: str, where: str) -> dict:
    found = [a for a in artifacts if a.get("name") == name]
    require(len(found) == 1, f"{where}: expected exactly one artifact {name!r}, found {len(found)}")
    require(found[0].get("expired") is False, f"{where}: artifact {name!r} has expired")
    return found[0]


def fetch_archive(gh: GitHub, repo: str, artifact: dict) -> zipfile.ZipFile:
    blob = gh.download(f"repos/{repo}/actions/artifacts/{artifact['id']}/zip")
    digest = artifact.get("digest") or ""
    if digest.startswith("sha256:"):
        require(hashlib.sha256(blob).hexdigest() == digest.split(":", 1)[1],
                f"artifact {artifact['id']}: archive bytes differ from GitHub's recorded digest")
    archive = zipfile.ZipFile(io.BytesIO(blob))
    for name in archive.namelist():
        parts = Path(name).parts
        require(not Path(name).is_absolute() and ".." not in parts, f"artifact {artifact['id']}: unsafe path {name!r}")
    return archive


def artifact_alive(gh: GitHub, repo: str, artifact_id: int, run_id: int, source: str, name_pattern: str) -> None:
    art = gh.get(f"repos/{repo}/actions/artifacts/{artifact_id}")
    require(re.fullmatch(name_pattern, art.get("name", "")) is not None, f"artifact {artifact_id}: unexpected name {art.get('name')!r}")
    require(art.get("expired") is False, f"artifact {artifact_id} has expired: pin a newer run")
    origin = art.get("workflow_run") or {}
    require(origin.get("id") == run_id and origin.get("head_sha") == source,
            f"artifact {artifact_id} is not from run {run_id} at {source[:12]}")


# ---------------------------------------------------------------- package kinds


class PypiWheels:
    """intentumdiff-python: four platform wheels from one release-branch ``CI`` run."""

    workflow_name = "CI"
    platforms = {
        "ubuntu-latest": r"manylinux[^/]*_x86_64",
        "macos-latest": r"macosx_",
        "windows-latest": r"win_amd64",
        "windows-11-arm": r"win_arm64",
    }
    required_inputs = ("candidate_run_id", "candidate_source_sha", "candidate_core_sha", "candidate_wheels_json")

    @classmethod
    def check_pins(cls, name: str, pins: dict) -> None:
        require(isinstance(pins.get("run_id"), int), f"{name}: pins.run_id must be an integer")
        require(HEX40.match(str(pins.get("source_sha"))) is not None, f"{name}: pins.source_sha must be 40 hex")
        require(HEX40.match(str(pins.get("core_sha"))) is not None, f"{name}: pins.core_sha must be 40 hex")
        wheels = pins.get("wheels")
        require(isinstance(wheels, dict) and set(wheels) == set(cls.platforms), f"{name}: pins.wheels must cover {sorted(cls.platforms)}")
        for platform, spec in wheels.items():
            require(isinstance(spec.get("id"), int) and HEX64.match(str(spec.get("sha256"))) is not None,
                    f"{name}: pins.wheels.{platform} needs an integer id and a 64-hex sha256")

    @classmethod
    def pin(cls, gh: GitHub, package: dict, run_id: int) -> tuple[dict, list[str]]:
        repo, version = package["repo"], package["version"]
        run = successful_run(gh, package, run_id, cls.workflow_name)
        source = run["head_sha"]
        attempt = int(run.get("run_attempt") or 0)
        require(attempt > 0, f"run {run_id}: no run attempt")
        artifacts = run_artifacts(gh, repo, run_id)
        wheels, cores, notes = {}, set(), []
        dist = re.sub(r"[-.]+", "_", package.get("distribution", package["name"])).lower()
        for platform, tag_pattern in cls.platforms.items():
            artifact = one_artifact(artifacts, f"candidate-evidence-{platform}-{attempt}", f"{package['name']} {platform}")
            archive = fetch_archive(gh, repo, artifact)
            names = archive.namelist()
            found = [n for n in names if n.startswith("dist/") and n.endswith(".whl")]
            require(len(found) == 1, f"{platform}: expected one wheel in the evidence, found {found}")
            wheel = found[0]
            require(Path(wheel).name.startswith(f"{dist}-{version}-"), f"{platform}: {wheel} is not {dist} {version}")
            require(re.search(tag_pattern, wheel) is not None, f"{platform}: {wheel} is not a {platform} wheel")
            digest = hashlib.sha256(archive.read(wheel)).hexdigest()

            def text(member: str) -> str:
                require(member in names, f"{platform}: evidence lacks {member}")
                return archive.read(member).decode().strip()

            require(f"{digest}  {wheel}" in text("evidence/wheels.sha256").splitlines(),
                    f"{platform}: the wheel's SHA-256 is not the one its own evidence recorded")
            require(text("evidence/python-tested-commit.txt") == source, f"{platform}: evidence tested another commit")
            require(text("evidence/wheel-build-profile.txt") == "release", f"{platform}: not a release-profile wheel")
            cores.add(text("evidence/core-commit.txt"))
            wheels[platform] = {"id": int(artifact["id"]), "sha256": digest}
            notes.append(f"{platform}: artifact {artifact['id']} {Path(wheel).name} sha256 {digest[:12]}")
        require(len(cores) == 1, f"platforms were built from different core commits: {sorted(cores)}")
        core = cores.pop()
        require(HEX40.match(core) is not None, f"core commit {core!r} is not 40 hex")
        pins = {"run_id": run_id, "source_sha": source, "core_sha": core, "wheels": wheels}
        cls.check_pins(package["name"], pins)
        return pins, [f"run {run_id} ({run.get('head_branch')} at {source[:12]}, core {core[:12]})", *notes]

    @classmethod
    def verify_alive(cls, gh: GitHub, package: dict) -> None:
        pins = package["pins"]
        for platform, spec in pins["wheels"].items():
            artifact_alive(gh, package["repo"], spec["id"], pins["run_id"], pins["source_sha"],
                           rf"candidate-evidence-{re.escape(platform)}-[0-9]+")

    @classmethod
    def inputs(cls, package: dict) -> dict:
        pins = package["pins"]
        return {
            "candidate_run_id": str(pins["run_id"]),
            "candidate_source_sha": pins["source_sha"],
            "candidate_core_sha": pins["core_sha"],
            "candidate_wheels_json": json.dumps(pins["wheels"], separators=(",", ":"), sort_keys=True),
        }

    @classmethod
    def published(cls, package: dict, fetch=http_json) -> bool | None:
        """True: this version is on PyPI with exactly the pinned wheels. None: not yet."""
        name = package.get("distribution", package["name"])
        document = fetch(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/{urllib.parse.quote(package['version'])}/json")
        if document is None:
            return None
        served = {u["digests"]["sha256"] for u in document.get("urls", []) if u.get("packagetype") == "bdist_wheel"}
        pinned = {spec["sha256"] for spec in package["pins"]["wheels"].values()}
        if not served:
            return None
        require(served == pinned, f"{name} {package['version']} is on PyPI with different wheels than pinned")
        return True


class Vsix:
    """intentumdiff-vscode: the one VSIX that installed-runtime acceptance reviewed."""

    workflow_name = "Packaged extension real-runtime acceptance"
    artifact_name = "rc-candidate-vsix"
    media_name = "rc-release-media"
    required_inputs = ("candidate_run_id", "candidate_artifact_id", "candidate_sha256", "candidate_source_sha",
                       "candidate_media_artifact_id", "candidate_media_sha256")

    @classmethod
    def check_pins(cls, name: str, pins: dict) -> None:
        require(isinstance(pins.get("run_id"), int), f"{name}: pins.run_id must be an integer")
        require(isinstance(pins.get("artifact_id"), int), f"{name}: pins.artifact_id must be an integer")
        require(HEX64.match(str(pins.get("sha256"))) is not None, f"{name}: pins.sha256 must be 64 hex")
        require(HEX40.match(str(pins.get("source_sha"))) is not None, f"{name}: pins.source_sha must be 40 hex")
        require(isinstance(pins.get("media_artifact_id"), int), f"{name}: pins.media_artifact_id must be an integer")
        require(HEX64.match(str(pins.get("media_sha256"))) is not None, f"{name}: pins.media_sha256 must be 64 hex")

    @classmethod
    def media(cls, gh: GitHub, package: dict, artifacts: list[dict], run: dict, vsix_sha256: str) -> tuple[dict, str]:
        """The run's rc-release-media: built by build_release_media.py from this candidate's captures."""
        artifact = one_artifact(artifacts, cls.media_name, package["name"])
        archive = fetch_archive(gh, package["repo"], artifact)
        require("manifest.json" in archive.namelist(), f"{package['name']}: release media has no manifest.json")
        manifest = json.loads(archive.read("manifest.json"))
        require(manifest.get("schema_version") == 2 and manifest.get("status") == "captured"
                and manifest.get("generated_by") == "scripts/build_release_media.py",
                f"{package['name']}: release media was not built by build_release_media.py")
        require(manifest.get("extension_version") == package["version"], f"{package['name']}: release media is for another version")
        require(manifest.get("commit") == run["head_sha"], f"{package['name']}: release media is for another commit")
        require(manifest.get("vsix_sha256") == vsix_sha256, f"{package['name']}: release media was captured from another VSIX")
        require(manifest.get("workflow_run") == run["id"], f"{package['name']}: release media is from another run")
        for entry in manifest.get("screenshots") or []:
            name = entry.get("screenshot_path", "")
            require(name in archive.namelist() and hashlib.sha256(archive.read(name)).hexdigest() == entry.get("sha256"),
                    f"{package['name']}: release media {name!r} differs from its manifest")
        require(manifest.get("screenshots"), f"{package['name']}: release media has no screenshots")
        digest = (artifact.get("digest") or "").split(":", 1)[-1]
        require(HEX64.match(digest) is not None, f"{package['name']}: GitHub records no digest for the release media")
        return ({"media_artifact_id": int(artifact["id"]), "media_sha256": digest},
                f"release media: artifact {artifact['id']}, {len(manifest['screenshots'])} surfaces, sha256 {digest[:12]} (look at them before merging the pin)")

    @classmethod
    def pin(cls, gh: GitHub, package: dict, run_id: int) -> tuple[dict, list[str]]:
        repo, version = package["repo"], package["version"]
        run = successful_run(gh, package, run_id, cls.workflow_name)
        artifacts = run_artifacts(gh, repo, run_id)
        artifact = one_artifact(artifacts, cls.artifact_name, package["name"])
        archive = fetch_archive(gh, repo, artifact)
        found = [n for n in archive.namelist() if n.endswith(".vsix")]
        expected = f"{package.get('vsix_name', 'intentumdiff')}-{version}.vsix"
        require(found == [expected], f"{package['name']}: expected exactly {expected}, found {found}")
        digest = hashlib.sha256(archive.read(expected)).hexdigest()
        media, media_note = cls.media(gh, package, artifacts, run, digest)
        pins = {"run_id": run_id, "artifact_id": int(artifact["id"]), "sha256": digest, "source_sha": run["head_sha"], **media}
        cls.check_pins(package["name"], pins)
        return pins, [f"run {run_id} ({run.get('head_branch')} at {run['head_sha'][:12]})",
                      f"artifact {artifact['id']} {expected} sha256 {digest[:12]}", media_note]

    @classmethod
    def verify_alive(cls, gh: GitHub, package: dict) -> None:
        pins = package["pins"]
        artifact_alive(gh, package["repo"], pins["artifact_id"], pins["run_id"], pins["source_sha"],
                       re.escape(cls.artifact_name))
        artifact_alive(gh, package["repo"], pins["media_artifact_id"], pins["run_id"], pins["source_sha"],
                       re.escape(cls.media_name))

    @classmethod
    def inputs(cls, package: dict) -> dict:
        pins = package["pins"]
        return {
            "candidate_run_id": str(pins["run_id"]),
            "candidate_artifact_id": str(pins["artifact_id"]),
            "candidate_sha256": pins["sha256"],
            "candidate_source_sha": pins["source_sha"],
            "candidate_media_artifact_id": str(pins["media_artifact_id"]),
            "candidate_media_sha256": pins["media_sha256"],
        }

    @classmethod
    def published(cls, package: dict, fetch=http_json) -> bool | None:
        listing = package.get("open_vsx")
        if not listing:
            return None
        document = fetch(f"https://open-vsx.org/api/{listing}/{urllib.parse.quote(package['version'])}")
        return True if document and document.get("version") == package["version"] else None


KIND = {"pypi-wheels": PypiWheels, "vsix": Vsix}


# ---------------------------------------------------------------- release steps


def tag_message(package: dict, orchestrator_run: str) -> str:
    return (
        f"{package['name']} {package['version']}\n\n"
        f"Released by the IntentumDiff release orchestrator ({ORCHESTRATOR}).\n"
        f"Publishes from that run's dispatch of {package['workflow']}, not from this tag push.\n\n"
        f"Release-Orchestrator: {orchestrator_run}\n"
    )


def existing_tag(gh: GitHub, package: dict) -> dict | None:
    """``{'commit', 'orchestrator'}`` for an existing tag, else ``None``."""
    repo, tag = package["repo"], package["tag"]
    try:
        ref = gh.get(f"repos/{repo}/git/ref/tags/{tag}")
    except NotFound:
        return None
    target = ref.get("object") or {}
    if target.get("type") == "commit":
        return {"commit": target["sha"], "orchestrator": None}
    require(target.get("type") == "tag", f"{tag}: unexpected tag target {target.get('type')!r}")
    tag_object = gh.get(f"repos/{repo}/git/tags/{target['sha']}")
    found = TRAILER.findall(tag_object.get("message", ""))
    return {"commit": (tag_object.get("object") or {}).get("sha"), "orchestrator": found[0] if len(found) == 1 else None}


def tree_of(gh: GitHub, repo: str, commit: str) -> str:
    return gh.get(f"repos/{repo}/git/commits/{commit}")["tree"]["sha"]


def workflow_step(workflow: str) -> str:
    """The release-mode step's shell, as a workflow embeds it (dedented ``run: |`` block)."""
    lines = workflow.splitlines()
    at = next((i for i, line in enumerate(lines) if line.strip().endswith(STEP_NAME)), None)
    require(at is not None, "no release-mode step")
    run = next((i for i in range(at + 1, len(lines)) if lines[i].strip() == "run: |"), None)
    require(run is not None, "release-mode step has no run block")
    indent = len(lines[run + 1]) - len(lines[run + 1].lstrip())
    body = []
    for line in lines[run + 1:]:
        if line.strip() and not line.startswith(" " * indent):
            break
        body.append(line[indent:])
    while body and not body[-1].strip():
        body.pop()
    return "\n".join(body) + "\n"


def release_mode_matches(gh: GitHub, package: dict, ref: str) -> None:
    """The package's publish.yml must embed this repository's release-mode step, verbatim.

    That step reads the Release-Orchestrator line on the tag; without it the package cannot
    tell an orchestrated release from a repo release, so its tag push would publish too.
    """
    try:
        workflow = gh.raw(f"repos/{package['repo']}/contents/.github/workflows/{package['workflow']}?ref={ref}").decode()
    except NotFound:
        raise ReleaseError(f"{package['name']}: {ref} has no {package['workflow']}") from None
    require(CONTRACT in workflow, f"{package['name']}: {package['workflow']} at {ref} does not declare {CONTRACT!r}; "
            "land the release-mode step there first")
    try:
        step = workflow_step(workflow)
    except ReleaseError as error:
        raise ReleaseError(f"{package['name']}: {package['workflow']} at {ref}: {error}") from None
    require(step == RELEASE_MODE_STEP.read_text(),
            f"{package['name']}: the release-mode step in {package['workflow']} at {ref} differs from scripts/release_mode_step.sh")


def plan_package(gh: GitHub, package: dict) -> dict:
    """Read-only: the commit to tag and every check a release would make before acting."""
    name = package["name"]
    pins = package.get("pins")
    require(pins is not None, f"{name}: not pinned yet (run: orchestrate.py pin {name} --run <RC CI run>)")
    kind = KIND[package["kind"]]
    repo = package["repo"]
    head = gh.get(f"repos/{repo}/commits/{package['branch']}")["sha"]
    require(tree_of(gh, repo, head) == tree_of(gh, repo, pins["source_sha"]),
            f"{name}: {package['branch']} ({head[:12]}) does not have the reviewed tree of {pins['source_sha'][:12]}; "
            "merge the release PR (with a merge commit) first")
    release_mode_matches(gh, package, head)
    kind.verify_alive(gh, package)
    tag = existing_tag(gh, package)
    if tag is not None:
        require(tag["orchestrator"] is not None,
                f"{name}: {package['tag']} already exists as a repo release (no Release-Orchestrator line); "
                "it publishes from its own tag push, not from here")
        require(tree_of(gh, repo, tag["commit"]) == tree_of(gh, repo, pins["source_sha"]),
                f"{name}: {package['tag']} exists on a commit without the reviewed tree")
    return {"head": head, "tag": tag}


def find_dispatched_run(gh: GitHub, package: dict, orchestrator_run: str, since: float,
                        sleep=time.sleep, attempts: int = 20) -> dict:
    """The dispatch API may not return the run; its run name carries the orchestrator URL."""
    path = f"repos/{package['repo']}/actions/workflows/{package['workflow']}/runs?event=workflow_dispatch&per_page=30"
    for _ in range(attempts):
        for run in gh.get(path).get("workflow_runs", []):
            created = run.get("created_at", "")
            if orchestrator_run in (run.get("display_title") or "") and created >= time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(since - 120)):
                return run
        sleep(15)
    raise ReleaseError(f"{package['name']}: the dispatched {package['workflow']} run did not appear")


def wait_for(gh: GitHub, package: dict, run_id: int, minutes: int, sleep=time.sleep) -> dict:
    deadline = time.time() + minutes * 60
    while True:
        run = gh.get(f"repos/{package['repo']}/actions/runs/{run_id}")
        if run.get("status") == "completed":
            require(run.get("conclusion") == "success",
                    f"{package['name']}: {package['workflow']} run {run_id} ended {run.get('conclusion')}: {run.get('html_url')}")
            return run
        require(time.time() < deadline, f"{package['name']}: run {run_id} still {run.get('status')} after {minutes} minutes")
        sleep(30)


def release_package(gh: GitHub, package: dict, orchestrator_run: str, dry_run: bool, say,
                    minutes: int = 120, sleep=time.sleep, fetch=http_json) -> None:
    name = package["name"]
    kind = KIND[package["kind"]]
    if kind.published(package, fetch):
        say(f"{name} {package['version']}: already published with the pinned bytes; skipped")
        return
    plan = plan_package(gh, package)
    head, tag = plan["head"], plan["tag"]
    ref = package["tag"]
    if tag is None:
        if dry_run:
            ref = package["branch"]
            say(f"{name}: would tag {package['tag']} on {head[:12]}; rehearsing on {ref}")
        else:
            tag_object = gh.post(f"repos/{package['repo']}/git/tags", {
                "tag": package["tag"], "message": tag_message(package, orchestrator_run),
                "object": head, "type": "commit"})
            gh.post(f"repos/{package['repo']}/git/refs", {"ref": f"refs/tags/{package['tag']}", "sha": tag_object["sha"]})
            say(f"{name}: tagged {package['tag']} on {head[:12]} (annotated, Release-Orchestrator)")
    else:
        say(f"{name}: {package['tag']} already exists from {tag['orchestrator']}; dispatching again")
    inputs = {**kind.inputs(package), "dry_run": "true" if dry_run else "false", "orchestrator_run": orchestrator_run}
    since = time.time()
    gh.post(f"repos/{package['repo']}/actions/workflows/{package['workflow']}/dispatches",
            {"ref": ref, "inputs": inputs})
    run_id = find_dispatched_run(gh, package, orchestrator_run, since, sleep)["id"]
    say(f"{name}: dispatched {package['workflow']} on {ref}: https://github.com/{package['repo']}/actions/runs/{run_id}")
    wait_for(gh, package, int(run_id), minutes, sleep)
    if dry_run:
        say(f"{name}: rehearsal passed")
        return
    for _ in range(30):
        if kind.published(package, fetch):
            say(f"{name} {package['version']}: published, and the registry serves the pinned bytes")
            return
        sleep(30)
    raise ReleaseError(f"{name}: {package['workflow']} succeeded but the registry does not serve {package['version']} yet")


# ---------------------------------------------------------------- commands


def selected(data: dict, only: str | None) -> list[dict]:
    if not only:
        return data["packages"]
    chosen = [p for p in data["packages"] if p["name"] == only]
    require(chosen, f"no package {only!r} in release.json")
    return chosen


def summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("".join(f"- {line}\n" for line in lines))


def main(argv: list[str] | None = None, gh: GitHub | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    sub.add_parser("repositories")
    sub.add_parser("plan")
    pin = sub.add_parser("pin")
    pin.add_argument("name")
    pin.add_argument("--run", type=int, required=True)
    pin.add_argument("--dry-run", action="store_true")
    rel = sub.add_parser("release")
    rel.add_argument("--orchestrator-run", required=True)
    rel.add_argument("--package")
    rel.add_argument("--dry-run", action="store_true")
    rel.add_argument("--wait-minutes", type=int, default=120)
    args = parser.parse_args(argv)
    gh = gh or GitHub()
    lines: list[str] = []

    def say(line: str) -> None:
        print(line, flush=True)
        lines.append(line)

    try:
        data = load()
        if args.command == "check":
            say(f"release.json is valid: {data['release']}, {len(data['packages'])} package(s)")
        elif args.command == "repositories":
            print(",".join(sorted({p["repo"].split("/", 1)[1] for p in data["packages"]})))
        elif args.command == "pin":
            package = selected(data, args.name)[0]
            pins, notes = KIND[package["kind"]].pin(gh, package, args.run)
            for note in notes:
                say(f"{package['name']}: {note}")
            if args.dry_run:
                say("dry run: release.json not changed")
            else:
                package["pins"] = pins
                save(data)
                say("wrote release.json: commit it and merge it before releasing")
        elif args.command == "plan":
            for package in data["packages"]:
                if package.get("pins") is None:
                    say(f"{package['name']}: not pinned; skipped by a release")
                    continue
                result = plan_package(gh, package)
                state = "absent" if result["tag"] is None else f"exists ({result['tag']['orchestrator']})"
                say(f"{package['name']} {package['version']}: tag {package['tag']} {state}; "
                    f"would release {package['branch']} at {result['head'][:12]}")
        elif args.command == "release":
            require(ORCHESTRATOR_RUN.match(args.orchestrator_run) is not None,
                    f"--orchestrator-run must be a run URL of {ORCHESTRATOR}")
            packages = [p for p in selected(data, args.package) if p.get("pins") is not None]
            require(packages, "nothing is pinned: run orchestrate.py pin first")
            say(f"{'Rehearsal' if args.dry_run else 'Release'} {data['release']}: "
                + ", ".join(p["name"] for p in packages))
            for package in packages:
                release_package(gh, package, args.orchestrator_run, args.dry_run, say, args.wait_minutes)
    except ReleaseError as error:
        print(f"::error::{error}", file=sys.stderr)
        summary([*lines, f"**Refused:** {error}"])
        return 1
    summary(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
