"""The orchestrator pins exact bytes, tags only reviewed trees, and never publishes itself."""
from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
import tempfile
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import orchestrate as o  # noqa: E402

REPO = "buchochelliq-labs/intentumdiff-python"
SOURCE = "a" * 40
CORE = "c" * 40
TREE = "t" * 40
HEAD = "b" * 40
RUN = "https://github.com/buchochelliq-labs/intentumdiff-release/actions/runs/77"
WHEEL_TAG = {"ubuntu-latest": "manylinux_2_39_x86_64", "macos-latest": "macosx_11_0_arm64",
             "windows-latest": "win_amd64", "windows-11-arm": "win_arm64"}


def package(**overrides) -> dict:
    base = {"name": "intentumdiff-python", "repo": REPO, "kind": "pypi-wheels",
            "distribution": "intentumdiff-python", "version": "0.0.3b2", "tag": "v0.0.3b2",
            "branch": "main", "rc_branch": "release/v0.0.3-rc", "workflow": "publish.yml", "pins": None}
    base.update(overrides)
    return base


def evidence(platform: str, *, source=SOURCE, core=CORE, profile="release", lie=False) -> tuple[bytes, str]:
    wheel = f"dist/intentumdiff_python-0.0.3b2-py3-none-{WHEEL_TAG[platform]}.whl"
    payload = f"wheel for {platform}".encode()
    digest = hashlib.sha256(payload).hexdigest()
    recorded = "0" * 64 if lie else digest
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(wheel, payload)
        archive.writestr("evidence/wheels.sha256", f"# sums\n{recorded}  {wheel}\n")
        archive.writestr("evidence/python-tested-commit.txt", source + "\n")
        archive.writestr("evidence/core-commit.txt", core + "\n")
        archive.writestr("evidence/wheel-build-profile.txt", profile + "\n")
    return buffer.getvalue(), digest


def embedding_workflow(step: str | None = None) -> str:
    """A publish.yml that embeds the release-mode step, as the package repositories do."""
    body = step if step is not None else o.RELEASE_MODE_STEP.read_text()
    run = "".join(("          " + line) if line.strip() else "\n" for line in body.splitlines(True))
    return ("jobs:\n  mode:\n    steps:\n      - name: Read the tag's Release-Orchestrator marker\n"
            "        id: mode\n        run: |\n" + run + "  promote:\n    steps: []\n")


class FakeGitHub:
    """Routes the handful of endpoints the orchestrator reads and writes."""

    def __init__(self):
        self.routes: dict[str, object] = {}
        self.blobs: dict[str, bytes] = {}
        self.posts: list[tuple[str, dict]] = []
        self.tags: dict[str, dict] = {}
        self.run_status = "completed"
        self.run_conclusion = "success"

    def get(self, path):
        if path in self.routes:
            value = self.routes[path]
            if isinstance(value, Exception):
                raise value
            return copy.deepcopy(value)
        if "/git/ref/tags/" in path:
            name = path.rsplit("/", 1)[1]
            if name not in self.tags:
                raise o.NotFound(path)
            return {"object": {"type": "tag", "sha": f"obj-{name}"}}
        if "/git/tags/obj-" in path:
            return self.tags[path.rsplit("obj-", 1)[1]]
        if "/actions/workflows/publish.yml/runs" in path:
            dispatched = [b for p, b in self.posts if p.endswith("/dispatches")]
            if not dispatched:
                return {"workflow_runs": []}
            return {"workflow_runs": [{"id": 900, "created_at": "2999-01-01T00:00:00Z",
                                       "display_title": f"Orchestrated release of v0.0.3b2 ({RUN})"}]}
        if path.endswith("/actions/runs/900"):
            return {"status": self.run_status, "conclusion": self.run_conclusion, "html_url": "u"}
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path, body):
        self.posts.append((path, body))
        if path.endswith("/git/tags"):
            self.tags[body["tag"]] = {"message": body["message"], "object": {"sha": body["object"]}}
            return {"sha": f"obj-{body['tag']}"}
        return {}

    def download(self, path):
        return self.blobs[path]

    def raw(self, path):
        return embedding_workflow().encode()


def ci_run(gh: FakeGitHub, run_id=55, **run_overrides) -> dict:
    run = {"name": "CI", "event": "push", "head_branch": "release/v0.0.3-rc", "status": "completed",
           "conclusion": "success", "head_sha": SOURCE, "run_attempt": 1}
    run.update(run_overrides)
    gh.routes[f"repos/{REPO}/actions/runs/{run_id}"] = run
    gh.routes[f"repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100"] = {
        "jobs": [{"name": f"Python full suite ({p})", "conclusion": "success"} for p in WHEEL_TAG]}
    artifacts, digests = [], {}
    for index, platform in enumerate(WHEEL_TAG):
        blob, digest = evidence(platform)
        artifact_id = 1000 + index
        gh.blobs[f"repos/{REPO}/actions/artifacts/{artifact_id}/zip"] = blob
        artifacts.append({"id": artifact_id, "name": f"candidate-evidence-{platform}-1", "expired": False,
                          "digest": "sha256:" + hashlib.sha256(blob).hexdigest()})
        gh.routes[f"repos/{REPO}/actions/artifacts/{artifact_id}"] = {
            "name": f"candidate-evidence-{platform}-1", "expired": False,
            "workflow_run": {"id": run_id, "head_sha": SOURCE}}
        digests[platform] = digest
    gh.routes[f"repos/{REPO}/actions/runs/{run_id}/artifacts?per_page=100"] = {"artifacts": artifacts}
    return digests


def releasable(gh: FakeGitHub) -> dict:
    ci_run(gh)
    pinned = package()
    pinned["pins"], _ = o.PypiWheels.pin(gh, pinned, 55)
    gh.routes[f"repos/{REPO}/commits/main"] = {"sha": HEAD}
    gh.routes[f"repos/{REPO}/git/commits/{HEAD}"] = {"tree": {"sha": TREE}}
    gh.routes[f"repos/{REPO}/git/commits/{SOURCE}"] = {"tree": {"sha": TREE}}
    return pinned


def never_published(url):
    return None


class PinTest(unittest.TestCase):
    def test_pins_the_four_wheels_their_own_evidence_recorded(self):
        gh = FakeGitHub()
        digests = ci_run(gh)
        pins, notes = o.PypiWheels.pin(gh, package(), 55)
        self.assertEqual(pins["run_id"], 55)
        self.assertEqual(pins["source_sha"], SOURCE)
        self.assertEqual(pins["core_sha"], CORE)
        self.assertEqual({p: w["sha256"] for p, w in pins["wheels"].items()}, digests)
        self.assertEqual(len(notes), 5)

    def test_refuses_a_run_that_did_not_test_the_release_branch(self):
        for overrides in ({"head_branch": "main"}, {"event": "pull_request"}, {"conclusion": "failure"},
                          {"name": "Something else"}):
            gh = FakeGitHub()
            ci_run(gh, **overrides)
            with self.assertRaises(o.ReleaseError):
                o.PypiWheels.pin(gh, package(), 55)

    def test_refuses_a_wheel_whose_evidence_records_another_hash(self):
        gh = FakeGitHub()
        ci_run(gh)
        blob, _ = evidence("macos-latest", lie=True)
        gh.blobs[f"repos/{REPO}/actions/artifacts/1001/zip"] = blob
        listing = gh.routes[f"repos/{REPO}/actions/runs/55/artifacts?per_page=100"]
        listing["artifacts"][1]["digest"] = "sha256:" + hashlib.sha256(blob).hexdigest()
        with self.assertRaisesRegex(o.ReleaseError, "evidence recorded"):
            o.PypiWheels.pin(gh, package(), 55)

    def test_refuses_an_archive_that_is_not_the_bytes_github_recorded(self):
        gh = FakeGitHub()
        ci_run(gh)
        gh.routes[f"repos/{REPO}/actions/runs/55/artifacts?per_page=100"]["artifacts"][0]["digest"] = "sha256:" + "0" * 64
        with self.assertRaisesRegex(o.ReleaseError, "recorded digest"):
            o.PypiWheels.pin(gh, package(), 55)

    def test_refuses_platforms_built_from_different_cores(self):
        gh = FakeGitHub()
        ci_run(gh)
        blob, _ = evidence("windows-11-arm", core="d" * 40)
        gh.blobs[f"repos/{REPO}/actions/artifacts/1003/zip"] = blob
        gh.routes[f"repos/{REPO}/actions/runs/55/artifacts?per_page=100"]["artifacts"][3]["digest"] = (
            "sha256:" + hashlib.sha256(blob).hexdigest())
        with self.assertRaisesRegex(o.ReleaseError, "different core"):
            o.PypiWheels.pin(gh, package(), 55)


class ReleaseTest(unittest.TestCase):
    def run_release(self, gh, pinned, dry_run=False, fetch=never_published):
        said = []
        o.release_package(gh, pinned, RUN, dry_run, said.append, sleep=lambda s: None, fetch=fetch)
        return said

    def test_tags_annotated_then_dispatches_publish_with_every_pin_as_an_input(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        served = []

        def pypi(url):
            served.append(url)
            if len(served) == 1:
                return None
            return {"urls": [{"packagetype": "bdist_wheel", "digests": {"sha256": w["sha256"]}}
                             for w in pinned["pins"]["wheels"].values()]}

        said = self.run_release(gh, pinned, fetch=pypi)
        paths = [p for p, _ in gh.posts]
        self.assertEqual(paths, [f"repos/{REPO}/git/tags", f"repos/{REPO}/git/refs",
                                 f"repos/{REPO}/actions/workflows/publish.yml/dispatches"])
        tag = gh.posts[0][1]
        self.assertEqual((tag["tag"], tag["object"], tag["type"]), ("v0.0.3b2", HEAD, "commit"))
        self.assertIn(f"\nRelease-Orchestrator: {RUN}\n", tag["message"])
        dispatch = gh.posts[2][1]
        self.assertEqual(dispatch["ref"], "v0.0.3b2")
        inputs = dispatch["inputs"]
        self.assertEqual(inputs["dry_run"], "false")
        self.assertEqual(inputs["orchestrator_run"], RUN)
        self.assertEqual(inputs["candidate_run_id"], "55")
        self.assertEqual(inputs["candidate_source_sha"], SOURCE)
        self.assertEqual(inputs["candidate_core_sha"], CORE)
        self.assertEqual(json.loads(inputs["candidate_wheels_json"]), pinned["pins"]["wheels"])
        self.assertTrue(set(o.PypiWheels.required_inputs) <= set(inputs))
        self.assertIn("published", said[-1])

    def test_a_rehearsal_tags_nothing_and_runs_on_the_branch(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        said = self.run_release(gh, pinned, dry_run=True)
        self.assertEqual([p for p, _ in gh.posts], [f"repos/{REPO}/actions/workflows/publish.yml/dispatches"])
        self.assertEqual(gh.posts[0][1]["ref"], "main")
        self.assertEqual(gh.posts[0][1]["inputs"]["dry_run"], "true")
        self.assertIn("rehearsal passed", said[-1])

    def test_refuses_a_branch_whose_tree_is_not_the_reviewed_one(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        gh.routes[f"repos/{REPO}/git/commits/{HEAD}"] = {"tree": {"sha": "f" * 40}}
        with self.assertRaisesRegex(o.ReleaseError, "reviewed tree"):
            self.run_release(gh, pinned)
        self.assertEqual(gh.posts, [])

    def test_leaves_a_repo_release_tag_to_its_own_tag_push(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        gh.tags["v0.0.3b2"] = {"message": "v0.0.3b2\n", "object": {"sha": HEAD}}
        with self.assertRaisesRegex(o.ReleaseError, "repo release"):
            self.run_release(gh, pinned)
        self.assertEqual(gh.posts, [])

    def test_resumes_on_its_own_tag_without_retagging(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        gh.tags["v0.0.3b2"] = {"message": o.tag_message(pinned, RUN), "object": {"sha": HEAD}}
        self.run_release(gh, pinned, dry_run=True)
        self.assertEqual([p for p, _ in gh.posts], [f"repos/{REPO}/actions/workflows/publish.yml/dispatches"])
        self.assertEqual(gh.posts[0][1]["ref"], "v0.0.3b2")

    def test_skips_a_version_the_registry_already_serves_with_the_pinned_bytes(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        served = {"urls": [{"packagetype": "bdist_wheel", "digests": {"sha256": w["sha256"]}}
                           for w in pinned["pins"]["wheels"].values()]}
        said = self.run_release(gh, pinned, fetch=lambda url: served)
        self.assertEqual(gh.posts, [])
        self.assertIn("already published", said[0])

    def test_refuses_when_the_registry_serves_other_bytes(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        other = {"urls": [{"packagetype": "bdist_wheel", "digests": {"sha256": "9" * 64}}]}
        with self.assertRaisesRegex(o.ReleaseError, "different wheels"):
            self.run_release(gh, pinned, fetch=lambda url: other)

    def test_a_failed_publish_run_stops_the_release(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        gh.run_conclusion = "failure"
        with self.assertRaisesRegex(o.ReleaseError, "ended failure"):
            self.run_release(gh, pinned)

    def test_refuses_a_package_without_the_release_mode_step(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        gh.raw = lambda path: b"jobs: {}\n"
        with self.assertRaisesRegex(o.ReleaseError, "intentumdiff-release-contract"):
            self.run_release(gh, pinned)

    def test_refuses_a_package_whose_release_mode_step_drifted(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        gh.raw = lambda path: embedding_workflow(o.RELEASE_MODE_STEP.read_text() + "echo extra\n").encode()
        with self.assertRaisesRegex(o.ReleaseError, "differs"):
            self.run_release(gh, pinned)

    def test_refuses_an_expired_pin(self):
        gh = FakeGitHub()
        pinned = releasable(gh)
        gh.routes[f"repos/{REPO}/actions/artifacts/1002"]["expired"] = True
        with self.assertRaisesRegex(o.ReleaseError, "expired"):
            self.run_release(gh, pinned)


class ManifestTest(unittest.TestCase):
    def test_the_committed_manifest_is_valid(self):
        o.load()

    def test_rejects_a_tag_that_is_not_the_version(self):
        data = {"release": "x", "packages": [package(tag="v9.9.9")]}
        with self.assertRaisesRegex(o.ReleaseError, "tag must be"):
            o.check(data)

    def test_rejects_repositories_outside_the_estate(self):
        data = {"release": "x", "packages": [package(repo="someone/else")]}
        with self.assertRaisesRegex(o.ReleaseError, "buchochelliq-labs"):
            o.check(data)

    def test_release_requires_a_run_of_this_repository(self):
        self.assertEqual(o.main(["release", "--orchestrator-run", "https://example.com/x"], gh=FakeGitHub()), 1)

    def test_the_step_reads_the_trailer_this_program_writes(self):
        text = o.RELEASE_MODE_STEP.read_text()
        self.assertIn(o.CONTRACT, text)
        self.assertIn("buchochelliq-labs/intentumdiff-release/actions/runs", text)
        self.assertRegex(o.tag_message(package(), RUN), o.TRAILER)
        self.assertEqual(o.workflow_step(embedding_workflow()), text)

VSCODE = "buchochelliq-labs/intentumdiff-vscode"


def vscode_package(**overrides) -> dict:
    base = {"name": "intentumdiff-vscode", "repo": VSCODE, "kind": "vsix", "version": "0.0.4", "tag": "v0.0.4",
            "branch": "main", "rc_branch": "release/v0.0.3-rc", "workflow": "publish.yml",
            "open_vsx": "buchochelliq-labs/intentumdiff", "pins": None}
    base.update(overrides)
    return base


def zipped(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def acceptance_run(gh: FakeGitHub, *, media_overrides=None, run_id=66) -> str:
    vsix = b"the reviewed vsix"
    vsix_sha = hashlib.sha256(vsix).hexdigest()
    png = b"\x89PNG fake surface"
    manifest = {"schema_version": 2, "generated_by": "scripts/build_release_media.py", "status": "captured",
                "extension_version": "0.0.4", "commit": SOURCE, "vsix_sha256": vsix_sha, "workflow_run": run_id,
                "screenshots": [{"surface": "review", "screenshot_path": "intentumdiff-vscode-review.png",
                                 "sha256": hashlib.sha256(png).hexdigest()}]}
    manifest.update(media_overrides or {})
    blobs = {2001: zipped({"intentumdiff-0.0.4.vsix": vsix, "candidate-vsix.sha256": b"x"}),
             2002: zipped({"manifest.json": json.dumps(manifest).encode(), "intentumdiff-vscode-review.png": png})}
    gh.routes[f"repos/{VSCODE}/actions/runs/{run_id}"] = {
        "id": run_id, "name": "Packaged extension real-runtime acceptance", "event": "push",
        "head_branch": "release/v0.0.3-rc", "status": "completed", "conclusion": "success", "head_sha": SOURCE}
    gh.routes[f"repos/{VSCODE}/actions/runs/{run_id}/jobs?per_page=100"] = {"jobs": [{"name": "acceptance", "conclusion": "success"}]}
    artifacts = []
    for artifact_id, name in ((2001, "rc-candidate-vsix"), (2002, "rc-release-media")):
        gh.blobs[f"repos/{VSCODE}/actions/artifacts/{artifact_id}/zip"] = blobs[artifact_id]
        artifacts.append({"id": artifact_id, "name": name, "expired": False,
                          "digest": "sha256:" + hashlib.sha256(blobs[artifact_id]).hexdigest()})
    gh.routes[f"repos/{VSCODE}/actions/runs/{run_id}/artifacts?per_page=100"] = {"artifacts": artifacts}
    return vsix_sha


class VsixPinTest(unittest.TestCase):
    def test_pins_the_vsix_and_the_release_media_from_the_same_run(self):
        gh = FakeGitHub()
        vsix_sha = acceptance_run(gh)
        pins, notes = o.Vsix.pin(gh, vscode_package(), 66)
        self.assertEqual((pins["artifact_id"], pins["sha256"], pins["source_sha"]), (2001, vsix_sha, SOURCE))
        self.assertEqual(pins["media_artifact_id"], 2002)
        self.assertRegex(pins["media_sha256"], "^[0-9a-f]{64}$")
        self.assertIn("release media", notes[-1])
        inputs = o.Vsix.inputs({**vscode_package(), "pins": pins})
        self.assertTrue(set(o.Vsix.required_inputs) <= set(inputs))
        self.assertEqual(inputs["candidate_media_artifact_id"], "2002")

    def test_refuses_media_that_does_not_match_the_candidate(self):
        for overrides, message in (({"commit": "f" * 40}, "another commit"), ({"vsix_sha256": "0" * 64}, "another VSIX"),
                                   ({"extension_version": "0.0.3"}, "another version"), ({"workflow_run": 1}, "another run"),
                                   ({"status": "approved"}, "build_release_media")):
            gh = FakeGitHub()
            acceptance_run(gh, media_overrides=overrides)
            with self.assertRaisesRegex(o.ReleaseError, message):
                o.Vsix.pin(gh, vscode_package(), 66)

    def test_refuses_media_whose_images_differ_from_its_manifest(self):
        gh = FakeGitHub()
        acceptance_run(gh, media_overrides={"screenshots": [{"screenshot_path": "intentumdiff-vscode-review.png", "sha256": "0" * 64}]})
        with self.assertRaisesRegex(o.ReleaseError, "differs from its manifest"):
            o.Vsix.pin(gh, vscode_package(), 66)

    def test_a_vsix_pin_without_media_is_invalid(self):
        pins = {"run_id": 1, "artifact_id": 2, "sha256": "a" * 64, "source_sha": SOURCE}
        with self.assertRaisesRegex(o.ReleaseError, "media_artifact_id"):
            o.Vsix.check_pins("intentumdiff-vscode", pins)


@unittest.skipIf(shutil.which("bash") is None, "bash runs the release-mode step")
class ReleaseModeStepTest(unittest.TestCase):
    """scripts/release_mode_step.sh, the only release logic a package repository carries."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "bin").mkdir()
        gh = self.tmp / "bin" / "gh"
        gh.write_text("""#!/bin/bash
case "$2" in
  */git/ref/tags/*) case "$TAGKIND" in light) echo "commit abc";; *) echo "tag obj1";; esac;;
  */git/tags/obj1) case "$TAGKIND" in
    ours) printf 'x\\n\\nRelease-Orchestrator: https://github.com/buchochelliq-labs/intentumdiff-release/actions/runs/9\\n';;
    foreign) printf 'Release-Orchestrator: https://github.com/someone/else/actions/runs/1\\n';; esac;;
esac
""")
        gh.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def mode(self, **env):
        full = {"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(self.tmp / "out"),
                "GITHUB_STEP_SUMMARY": str(self.tmp / "summary"), "REPOSITORY": "o/r",
                "REF": "refs/tags/v1.0.0", "REF_NAME": "v1.0.0", **env}
        result = subprocess.run(["bash", str(o.RELEASE_MODE_STEP)], env=full, capture_output=True, text=True)
        if result.returncode != 0:
            return "error"
        return re.search(r"release mode: (\S+)", result.stdout).group(1)

    def test_every_mode_and_refusal(self):
        dispatch = {"EVENT_NAME": "workflow_dispatch"}
        cases = {
            "repo": self.mode(EVENT_NAME="push", TAGKIND="light"),
            "deferred": self.mode(EVENT_NAME="push", TAGKIND="ours"),
            "none": self.mode(EVENT_NAME="push", TAGKIND="light", REF="refs/heads/main", REF_NAME="main"),
            "orchestrated": self.mode(**dispatch, TAGKIND="ours", DRY_RUN="false", ORCHESTRATOR_RUN=RUN),
            "orchestrated-dry-run": self.mode(**dispatch, TAGKIND="light", DRY_RUN="true", ORCHESTRATOR_RUN=RUN,
                                              REF="refs/heads/main", REF_NAME="main"),
            "rehearsal": self.mode(**dispatch, TAGKIND="light", DRY_RUN="false"),
        }
        self.assertEqual(cases, {k: k for k in cases})
        self.assertEqual(self.mode(**dispatch, TAGKIND="light", DRY_RUN="false", DISPATCH_PUBLISHES_FROM_TAG="true"), "repo")
        self.assertEqual(self.mode(**dispatch, TAGKIND="light", DRY_RUN="true", DISPATCH_PUBLISHES_FROM_TAG="true"), "rehearsal")
        self.assertEqual(self.mode(EVENT_NAME="pull_request", TAGKIND="light", REF="refs/pull/1/merge", REF_NAME="1/merge"), "none")

    def test_refusals(self):
        dispatch = {"EVENT_NAME": "workflow_dispatch", "DRY_RUN": "false"}
        for env in ({"EVENT_NAME": "push", "TAGKIND": "foreign"},
                    {**dispatch, "TAGKIND": "light", "ORCHESTRATOR_RUN": RUN},
                    {**dispatch, "TAGKIND": "ours", "ORCHESTRATOR_RUN": "https://github.com/someone/else/actions/runs/1"},
                    {**dispatch, "TAGKIND": "light", "ORCHESTRATOR_RUN": RUN, "REF": "refs/heads/main", "REF_NAME": "main"}):
            self.assertEqual(self.mode(**env), "error", env)
