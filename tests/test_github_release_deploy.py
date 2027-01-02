"""GitHub Release deploy: docs/2026-11-10-github-release-deploy-design.md, R1–R42."""
import hashlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import deploy_gates as dg  # noqa: E402
import deploy_verify as dv  # noqa: E402
import github_release as gr  # noqa: E402
from test_deploy import harness, install  # noqa: E402,F401


SHA = "a" * 40
OLD_SHA = "b" * 40
_REAL_UPDATE = dg.update
_REAL_VERIFY = dg.verify
_REAL_GH = gr._gh
_REAL_ON_HOST = dg.on_host
REAL_SHA = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout.strip()
REAL_VERSION = json.loads(subprocess.run(
    ["git", "show", f"{REAL_SHA}:plugins/gates/.kimi-plugin/plugin.json"], cwd=ROOT,
    capture_output=True, text=True, check=True).stdout)["version"]


def _zip(entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as bundle:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            bundle.writestr(info, data)
    return out.getvalue()


def _valid_zip(version="9.9.9"):
    return _zip([
        (".kimi-plugin/plugin.json", json.dumps({"version": version}).encode(), 0o100644),
        (".claude-plugin/plugin.json", json.dumps({"version": version}).encode(), 0o100644),
        ("scripts/gate.py", b"gate\n", 0o100755),
    ])


def _tree(root):
    result = {}
    for path in root.rglob("*"):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = " ".join(dv.blob_entry(path))
    return result


def test_r35_release_url_is_derived_only_from_a_strict_version():
    identity = gr.release_identity("1.2.3")
    assert identity == {
        "version": "1.2.3", "tag": "v1.2.3", "asset": "gates-1.2.3.zip",
        "url": "https://github.com/shagiev/claude-gates/releases/download/v1.2.3/gates-1.2.3.zip",
        "checksum_asset": "gates-1.2.3.zip.sha256",
    }
    for invalid in ("1.2", "1.2.3+local", "v1.2.3", "1.2.3/../../x", "１.2.3", "1.2.3?x=1"):
        with pytest.raises(gr.ReleaseError):
            gr.release_identity(invalid)


def test_r35_arbitrary_sources_never_reach_kimi_install(monkeypatch):
    calls = []
    monkeypatch.setattr(dv.ka, "_api", lambda *args: calls.append(args))
    for source in ("/tmp/gates", "file:///tmp/gates.zip", "https://fork/x.zip",
                   "https://user@github.com/shagiev/claude-gates/x.zip",
                   gr.release_identity("1.2.3")["url"] + "?raw=1"):
        with pytest.raises(dv.InstallError):
            dv.cmd_update(json.dumps({"version": "1.2.3", "source": source}))
    assert calls == []


def test_r4_archive_rejects_unsafe_or_wrong_layout(tmp_path):
    required = [(".kimi-plugin/plugin.json", b'{"version":"9.9.9"}', 0o100644),
                (".claude-plugin/plugin.json", b'{"version":"9.9.9"}', 0o100644)]
    archives = [
        _zip([("plugins/gates/.kimi-plugin/plugin.json", b"{}", 0o100644)]),
        _zip([("../escape", b"x", 0o100644), *required]),
        _zip([("/absolute", b"x", 0o100644), *required]),
        _zip([("scripts/__pycache__/x.pyc", b"x", 0o100644), *required]),
        _zip([("scripts/link", b"../../outside", 0o120777), *required]),
    ]
    for index, data in enumerate(archives):
        with pytest.raises(gr.ReleaseError):
            gr.inspect_archive(data, tmp_path / f"out-{index}")


def test_r4_publisher_enforces_entry_and_cumulative_extract_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(gr, "_MAX_ENTRY_BYTES", 100)
    with pytest.raises(gr.ReleaseError, match="entry"):
        gr.inspect_archive(_zip([("big", b"x" * 101, 0o100644)]), tmp_path / "entry")
    monkeypatch.setattr(gr, "_MAX_EXTRACT_BYTES", 150)
    with pytest.raises(gr.ReleaseError, match="total"):
        gr.inspect_archive(_zip([("a", b"x" * 100, 0o100644),
                                 ("b", b"y" * 100, 0o100644)]), tmp_path / "total")


def test_r4_host_enforces_entry_and_cumulative_extract_limits(tmp_path, monkeypatch):
    source = gr.release_identity("9.9.9")["url"]
    monkeypatch.setattr(dv, "_MAX_ENTRY_BYTES", 100)
    monkeypatch.setattr(dv.ka.urllib.request, "urlopen", lambda *args, **kwargs:
                        io.BytesIO(_zip([("big", b"x" * 101, 0o100644)])))
    with pytest.raises(dv.ReleaseArchiveError, match="entry"):
        dv._extract_release(source, "9.9.9", tmp_path / "entry")
    monkeypatch.setattr(dv, "_MAX_EXTRACT_BYTES", 150)
    monkeypatch.setattr(dv.ka.urllib.request, "urlopen", lambda *args, **kwargs:
                        io.BytesIO(_zip([("a", b"x" * 100, 0o100644),
                                         ("b", b"y" * 100, 0o100644)])))
    with pytest.raises(dv.ReleaseArchiveError, match="total"):
        dv._extract_release(source, "9.9.9", tmp_path / "total")


def test_r4_host_rejects_duplicate_zip_names(tmp_path, monkeypatch):
    data = _zip([("same", b"first", 0o100644), ("same", b"second", 0o100644)])
    monkeypatch.setattr(dv.ka.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(data))
    with pytest.raises(dv.ReleaseArchiveError, match="duplicate"):
        dv._extract_release(gr.release_identity("9.9.9")["url"], "9.9.9", tmp_path / "plugin")


def test_r14_source_tree_is_artifact_but_download_outage_is_not(tmp_path, monkeypatch):
    data = _valid_zip()
    extracted = gr.inspect_archive(data, tmp_path / "expected", "9.9.9")
    want = {"version": "9.9.9", "source": gr.release_identity("9.9.9")["url"],
            "tree": _tree(extracted), "enabled": False, "checks": ["source"]}
    want["tree"]["scripts/gate.py"] = "100755 " + "f" * 40
    monkeypatch.setattr(dv, "installed", lambda _ch: {
        "state": "installed", "version": "9.9.9", "source": want["source"],
        "path": str(extracted), "enabled": False})
    monkeypatch.setattr(dv.ka.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(data))
    report = dv.cmd_verify(json.dumps({"channels": {"kimi": want}}))
    assert [problem["code"] for problem in report["problems"]] == ["source-tree"]
    assert "source-tree" in dg._ARTIFACT_PROBLEM_CODES

    def outage(*args, **kwargs):
        raise OSError("network down")

    monkeypatch.setattr(dv.ka.urllib.request, "urlopen", outage)
    report = dv.cmd_verify(json.dumps({"channels": {"kimi": want}}))
    assert [problem["code"] for problem in report["problems"]] == ["source"]
    assert "source" not in dg._ARTIFACT_PROBLEM_CODES


def test_r3_real_git_archive_is_repeatable_and_matches_commit_tree(tmp_path):
    artifact = gr.build_release_artifact(REAL_SHA, REAL_VERSION, dg.expected_tree(REAL_SHA), tmp_path)
    again = gr.build_release_artifact(REAL_SHA, REAL_VERSION, dg.expected_tree(REAL_SHA),
                                      tmp_path / "again")
    assert artifact["zip_sha256"] == again["zip_sha256"]
    assert artifact["tree"] == dg.expected_tree(REAL_SHA)
    assert artifact["digest"] == dv.tree_digest(artifact["tree"])
    assert hashlib.sha256(Path(artifact["zip"]).read_bytes()).hexdigest() == artifact["zip_sha256"]


def test_r3_build_uses_binary_trusted_git_not_working_tree(monkeypatch, tmp_path):
    data = _valid_zip()
    calls = []

    def git_bytes(*args, cwd=None):
        calls.append(args)
        payload = b"1794292116\n" if args[0] == "show" else data
        return subprocess.CompletedProcess(args, 0, payload, b"")

    monkeypatch.setattr(gr.g, "_trusted_git_bytes", git_bytes)
    monkeypatch.setattr(gr, "expected_disk_tree", lambda _root: {
        ".kimi-plugin/plugin.json": "100644 " + "0" * 40,
        ".claude-plugin/plugin.json": "100644 " + "1" * 40,
        "scripts/gate.py": "100755 " + "2" * 40,
    })
    want = {
        ".kimi-plugin/plugin.json": "100644 " + "0" * 40,
        ".claude-plugin/plugin.json": "100644 " + "1" * 40,
        "scripts/gate.py": "100755 " + "2" * 40,
    }
    artifact = gr.build_release_artifact(SHA, "9.9.9", want, tmp_path)
    assert calls == [("show", "-s", "--format=%ct", SHA),
                     ("archive", "--format=zip", "--mtime=@1794292116",
                      f"{SHA}:plugins/gates")] * 2
    assert artifact["zip_sha256"] == hashlib.sha256(data).hexdigest()


class FakeGh:
    def __init__(self, release=None):
        self.release = release
        self.calls = []
        self.uploads = []

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["release", "view"]:
            if self.release is None:
                return subprocess.CompletedProcess(args, 1, "", "release not found")
            payload = {"isDraft": False, "isPrerelease": True, "targetCommitish": SHA,
                       **self.release}
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        if args[:2] == ["release", "create"]:
            self.release = {"tagName": args[2], "assets": [], "isDraft": True}
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["release", "upload"]:
            self.uploads.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "api" and "/git/ref/tags/" in args[1]:
            if (self.release or {}).get("isDraft", False) and not any("--draft=false" in c for c in self.calls):
                return subprocess.CompletedProcess(args, 1, "", "gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(args, 0, "refs/tags/v9.9.9\n", "")
        if args[0] == "api":
            return subprocess.CompletedProcess(args, 0, SHA + "\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")


def _artifact(tmp_path):
    data = _valid_zip()
    path = tmp_path / "gates-9.9.9.zip"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    checksum = tmp_path / "gates-9.9.9.zip.sha256"
    checksum.write_text(f"{digest}  gates-9.9.9.zip\n")
    return {**gr.release_identity("9.9.9"), "sha": SHA, "zip": str(path),
            "checksum": str(checksum), "zip_sha256": digest, "zip_bytes": data,
            "tree": {"x": "100644 " + "0" * 40}, "digest": "tree-digest"}


def test_r5_new_release_is_prerelease_not_latest_and_has_two_assets(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh()
    monkeypatch.setattr(gr, "download_and_verify", lambda *args, **kwargs: None)
    gr.publish_release(artifact, gh=gh)
    create = next(call for call in gh.calls if call[:2] == ["release", "create"])
    assert {"--draft", "--prerelease", "--latest=false"} <= set(create)
    assert "--target" in create and SHA in create
    assert str(tmp_path / "gates-9.9.9.zip.sha256") in create
    assert not any("--clobber" in call for call in gh.calls)


def test_r6_identical_release_is_not_rewritten(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "assets": [
        {"name": "gates-9.9.9.zip"}, {"name": "gates-9.9.9.zip.sha256"}]})
    monkeypatch.setattr(gr, "download_and_verify", lambda *args, **kwargs: None)
    gr.publish_release(artifact, gh=gh)
    assert not any(call[:2] in (["release", "create"], ["release", "upload"]) for call in gh.calls)


def test_r7_existing_tag_on_another_commit_is_fatal(tmp_path):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "assets": []})
    original = gh.__call__

    def run(args):
        if args[0] == "api" and "/git/ref/tags/" in args[1]:
            return subprocess.CompletedProcess(args, 0, "refs/tags/v9.9.9\n", "")
        if args[0] == "api":
            return subprocess.CompletedProcess(args, 0, OLD_SHA + "\n", "")
        return original(args)

    with pytest.raises(gr.ReleaseError, match="tag"):
        gr.publish_release(artifact, gh=run)


def test_r7_malformed_tag_target_is_fatal(tmp_path):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "assets": []})
    original = gh.__call__

    def run(args):
        if args[0] == "api" and "/git/ref/tags/" in args[1]:
            return subprocess.CompletedProcess(args, 0, "refs/tags/v9.9.9\n", "")
        if args[0] == "api":
            return subprocess.CompletedProcess(args, 0, "not-a-sha\n", "")
        return original(args)

    with pytest.raises(gr.ReleaseError, match="полным commit SHA"):
        gr.publish_release(artifact, gh=run)


def test_r7_new_release_rechecks_preexisting_tag_and_drafts_mismatch(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh()
    original = gh.__call__

    def run(args):
        if args[0] == "api" and "/git/ref/tags/" in args[1]:
            return subprocess.CompletedProcess(args, 0, "refs/tags/v9.9.9\n", "")
        if args[0] == "api":
            return subprocess.CompletedProcess(args, 0, OLD_SHA + "\n", "")
        return original(args)

    monkeypatch.setattr(gr, "download_and_verify", lambda *args, **kwargs: None)
    with pytest.raises(gr.ReleaseError, match="tag"):
        gr.publish_release(artifact, gh=run)
    assert not any("--draft=false" in call for call in gh.calls)      # §12 D3: не опубликован


def test_r8_r9_missing_asset_is_added_but_conflicting_or_clobber_is_not(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "isDraft": True, "assets": [{"name": "gates-9.9.9.zip"}]})
    monkeypatch.setattr(gr, "download_and_verify", lambda *args, **kwargs: None)
    gr.publish_release(artifact, gh=gh)
    assert len(gh.uploads) == 1
    assert "gates-9.9.9.zip.sha256" in " ".join(gh.uploads[0])
    assert all("--clobber" not in call for call in gh.calls)


def test_r9_existing_assets_are_verified_before_missing_upload(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "isDraft": True, "assets": [{"name": "gates-9.9.9.zip"}]})
    calls = []

    def verify(*args, **kwargs):
        calls.append((kwargs.get("verify_zip", True), kwargs.get("verify_checksum", True)))

    monkeypatch.setattr(gr, "download_and_verify", verify)
    gr.publish_release(artifact, gh=gh)
    # старый asset, весь черновик, публичный URL
    assert calls == [(True, False), (True, True), (True, True)]
    assert len(gh.uploads) == 1


def test_r9_corrupt_existing_asset_blocks_missing_upload(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "isDraft": True, "assets": [{"name": "gates-9.9.9.zip"}]})
    monkeypatch.setattr(gr, "download_and_verify", lambda *args, **kwargs:
                        (_ for _ in ()).throw(gr.ReleaseError("corrupt existing asset")))
    with pytest.raises(gr.ReleaseError, match="corrupt existing"):
        gr.publish_release(artifact, gh=gh)
    assert gh.uploads == []


def test_r45_source_failure_never_runs_managed_smoke(tmp_path, monkeypatch):
    canonical = gr.release_identity("9.9.9")["url"]
    ran = []
    monkeypatch.setattr(dv, "installed", lambda _ch: {
        "state": "installed", "version": "9.9.9", "source": canonical,
        "path": str(tmp_path), "enabled": False})
    monkeypatch.setattr(dv, "_verify_kimi_source", lambda *args:
                        (_ for _ in ()).throw(dv.ReleaseDigestError("wrong digest")))
    monkeypatch.setattr(dv, "SMOKES", (lambda _root: ran.append(1),))
    report = dv.cmd_verify(json.dumps({"channels": {"kimi": {
        "version": "9.9.9", "source": canonical, "tree": {}, "enabled": False,
        "checks": ["source", "smoke"]}}}))
    assert [p["code"] for p in report["problems"]] == ["zip-sha256"]
    assert ran == []


def test_r10_downloaded_zip_must_match_publisher_digest(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    monkeypatch.setattr(gr, "_download", lambda _url: b"substituted")
    with pytest.raises(gr.ReleaseError, match="ZIP"):
        gr.download_and_verify(artifact)


def test_r10_publisher_zip_digest_reaches_every_host_verifier(harness):
    harness.setattr(dg, "read_inventory", lambda: [
        {"id": h, "channels": ["claude", "kimi"]} for h in ("canary", "vps")])
    calls = []
    harness.setattr(dg, "verify", lambda *args: calls.append(args) or {
        "ok": True, "problems": [], "channels": {}})
    assert dg.main([]) == 0
    assert len(calls) == 2
    assert all(call[-1] == "0" * 64 for call in calls)


def test_r10_host_zip_must_match_publisher_digest(tmp_path, monkeypatch):
    data = _valid_zip()
    extracted = gr.inspect_archive(data, tmp_path / "expected", "9.9.9")
    want = {"version": "9.9.9", "source": gr.release_identity("9.9.9")["url"],
            "tree": _tree(extracted), "zip_sha256": hashlib.sha256(data).hexdigest()}
    monkeypatch.setattr(dv.ka.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(data))
    assert dv._verify_kimi_source(want) == []
    want["zip_sha256"] = "0" * 64
    with pytest.raises(dv.ReleaseDigestError, match="SHA-256"):
        dv._verify_kimi_source(want)
    monkeypatch.setattr(dv, "installed", lambda _ch: {
        "state": "installed", "version": "9.9.9", "source": want["source"],
        "path": str(extracted), "enabled": False})
    report = dv.cmd_verify(json.dumps({"channels": {"kimi": {
        **want, "enabled": False, "checks": ["source"]}}}))
    assert [problem["code"] for problem in report["problems"]] == ["zip-sha256"]


def test_r11_downloaded_tree_must_match_publisher_commit_tree(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    monkeypatch.setattr(gr, "_download", lambda _url: artifact["zip_bytes"])
    with pytest.raises(gr.ReleaseError, match="дерев"):
        gr.download_and_verify(artifact)


def test_remote_agent_source_executes_and_helper_has_file(monkeypatch, tmp_path):
    def show(*args, cwd=None):
        name = args[1].split(":scripts/", 1)[1]
        return subprocess.CompletedProcess(args, 0, (ROOT / "scripts" / name).read_text(), "")

    monkeypatch.setattr(dg.g, "_trusted_git", show)
    monkeypatch.setattr(dg, "_AGENT_SRC", None)
    dg.load_agent(SHA)
    assert "_deploy_ka.__file__ = 'kimi_acceptance.py'" in dg._AGENT_SRC
    result = subprocess.run(["python3", "-B", "-", "installed", "claude"],
                            input=dg._AGENT_SRC, capture_output=True, text=True,
                            cwd=tmp_path, env={**os.environ, "HOME": str(tmp_path),
                                               "PYTHONDONTWRITEBYTECODE": "1"})
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["channels"]["claude"]["state"] == "absent"


def test_r38_failed_release_becomes_draft_and_full_install_becomes_latest(tmp_path):
    artifact = _artifact(tmp_path)
    calls = []
    artifact["first_publication"] = True
    gr.mark_release_draft(artifact, gh=lambda args: calls.append(args) or
                          subprocess.CompletedProcess(args, 0, "", ""))
    gr.mark_release_latest(artifact, gh=lambda args: calls.append(args) or
                           subprocess.CompletedProcess(args, 0, "", ""))
    assert "--draft=true" in calls[0]
    assert "--latest" in calls[1] and "--prerelease=false" in calls[1]


def test_r1_r39_review_evidence_is_checked_before_release(harness, monkeypatch):
    events = []
    harness.setattr(dg, "check_review_evidence", lambda sha: (_ for _ in ()).throw(SystemExit(1)))
    harness.setattr(dg, "build_and_publish", lambda pin: events.append("release"))
    with pytest.raises(SystemExit):
        dg.main([])
    assert events == []


def test_r25_inventory_channels_are_explicit():
    hosts = dg.read_inventory()
    assert hosts and all(host["channels"] == ["claude", "codex"] for host in hosts)  # kimi снят: его хук
    assert set(dv.CHANNELS) == {"claude", "codex", "kimi"}
    assert dv.installed("unknown")["state"] == "undetermined"


def test_r31_local_kimi_requires_a_verified_canonical_rollback_asset(monkeypatch):
    calls = []
    monkeypatch.setattr(dg, "agent", lambda h, cmd, arg: calls.append(json.loads(arg)) or
                        {"ok": False, "problems": [{"channel": "kimi", "code": "source",
                                                    "text": "release not found"}], "channels": {}})
    why = dg.check_rollback_target("h", {"channels": {"kimi": {
        "state": "installed", "version": "1.0.0", "source": "/local/gates",
        "tree": {"scripts/x.py": "100644 " + "0" * 40}, "enabled": True}}})
    assert why and "release not found" in why
    spec = calls[0]["channels"]["kimi"]
    assert spec["source"] == gr.release_identity("1.0.0")["url"]
    assert spec["migration"] is True


def test_r35_new_install_cannot_be_sneaked_in_from_a_local_path(monkeypatch, tmp_path):
    canonical = gr.release_identity("1.0.0")["url"]
    monkeypatch.setattr(dv, "installed", lambda _ch: {
        "state": "installed", "version": "1.0.0", "source": "/local/gates",
        "path": str(tmp_path), "enabled": True, "commandCount": 5, "hookCount": 3})
    def verified_source(_want, observed):
        observed["zip_sha256"] = "0" * 64
        return []

    monkeypatch.setattr(dv, "_verify_kimi_source", verified_source)
    report = dv.cmd_verify(json.dumps({"channels": {"kimi": {
        "version": "1.0.0", "source": canonical, "checks": ["source"]}}}))
    assert not report["ok"] and report["problems"][0]["code"] == "source"


def test_r31_rollback_asset_is_checked_against_snapshot_tree_before_mutation(monkeypatch):
    calls = []
    snap = {"channels": {"kimi": {
        "state": "installed", "version": "1.0.0", "source": gr.release_identity("1.0.0")["url"],
        "tree": {"scripts/x.py": "100644 " + "0" * 40}, "enabled": True}}}
    monkeypatch.setattr(dg, "agent", lambda h, cmd, arg: calls.append((cmd, json.loads(arg))) or
                        {"ok": False, "problems": [{"channel": "kimi", "code": "source",
                                                    "text": "digest mismatch"}], "channels": {}})
    assert dg.check_rollback_target("h", snap)
    assert calls[0][0] == "verify"
    assert calls[0][1]["channels"]["kimi"]["checks"] == ["version", "tree", "source", "enabled", "smoke"]


def test_r12_kimi_api_outage_is_undetermined_not_absent(monkeypatch):
    def outage(*args):
        raise dv.ka.ApiSchemaError("schema drift")

    monkeypatch.setattr(dv, "_kimi_records", outage)
    assert dv.installed("kimi")["state"] == "undetermined"


@pytest.mark.parametrize("record", [None, "gates", {}, {"name": "gates"}, {"id": None}, {"id": ""},
                                    {"id": ["gates"]}])
def test_f7_an_unknown_record_shape_is_never_absent(tmp_path, monkeypatch, record):
    """Дрейф схемы объявил бы стоящий плагин отсутствующим, и откат удалил бы его без возврата."""
    calls = []
    monkeypatch.setattr(dv, "_kimi_call", lambda *args: calls.append(args[0]) or {
        "plugins": [{"id": "other"}, record]})
    assert dv._installed_kimi()["state"] == "undetermined"
    with pytest.raises(dv.ka.ApiSchemaError):
        dv._remove_kimi_if_present()
    assert set(calls) == {"GET"}
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins/installed.json").write_text(json.dumps({"plugins": [record]}))
    for read in (dv.ka.snapshot, dv.ka._current_record):
        with pytest.raises(dv.ka.ApiSchemaError):
            read(tmp_path)


def test_r12_live_plugin_envelope_has_no_managed_root(tmp_path, monkeypatch):
    home = tmp_path / ".kimi-code"
    managed = home / "plugins/managed/gates"
    (managed / ".kimi-plugin").mkdir(parents=True)
    (managed / ".kimi-plugin/plugin.json").write_text('{"version":"1.2.3"}')
    record = {"id": "gates", "version": "1.2.3", "enabled": True, "state": "ok",
              "source": "zip-url", "originalSource": gr.release_identity("1.2.3")["url"],
              "commandCount": 5, "hookCount": 3}
    monkeypatch.setattr(dv, "_kimi_home", lambda: home)
    monkeypatch.setattr(dv, "_kimi_call", lambda *args: {"plugins": [record]})
    info = dv.installed("kimi")
    assert info["state"] == "installed"
    assert info["path"] == str(managed) and info["source"] == record["originalSource"]
    record["root"] = str(managed / ".." / "gates")
    assert dv.installed("kimi")["state"] == "installed"
    record["root"] = "relative/gates"
    assert dv.installed("kimi")["state"] == "undetermined"
    record["root"] = str(home / "plugins/managed/other")
    assert dv.installed("kimi")["state"] == "undetermined"


def test_r13_managed_symlink_and_extra_file_are_structural_failures(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    (root / "gate.py").write_text("ok")
    tree = _tree(root)
    (root / "extra.py").write_text("shadow")
    assert any("extra.py" in problem for problem in dv.check_tree(root, tree))
    (root / "extra.py").unlink()
    (root / "gate.py").unlink()
    (root / "gate.py").symlink_to(tmp_path / "outside")
    assert dv.check_tree(root, tree)


def test_r37_post_smoke_tree_drift_is_caught(install, monkeypatch):
    monkeypatch.setattr(dv, "installed", lambda _ch: {
        "state": "installed", "version": "1.0.0", "path": str(install)})

    def mutate(_root):
        (install / "scripts" / "post-smoke.py").write_text("shadow")
        return None

    monkeypatch.setattr(dv, "SMOKES", (mutate,))
    spec = json.dumps({"channels": {"claude": {
        "version": "1.0.0", "tree": _tree(install), "checks": ["version", "tree", "smoke"]}}})
    report = dv.cmd_verify(spec)
    assert any("post-smoke.py" in problem["text"] for problem in report["problems"])


def test_r14_kimi_install_uses_canonical_url_then_enables(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(dv, "_kimi_records", lambda: [])
    monkeypatch.setattr(dv, "_kimi_call", lambda method, path, body=None:
                        calls.append((method, path, body)) or {})
    monkeypatch.setattr(dv, "_extract_release", lambda *args: tmp_path)
    monkeypatch.setattr(dv, "check_tree", lambda *args: [])
    source = gr.release_identity("1.2.3")["url"]
    out = dv.cmd_update(json.dumps({"version": "1.2.3", "source": source,
                                    "tree": {"x": "100644 " + "0" * 40},
                                    "zip_sha256": "d" * 64}))
    assert out["ok"]
    assert ("POST", "/api/v1/plugins", {"source": source}) in calls
    assert not any(isinstance(body, dict) and Path(str(body.get("source", ""))).is_absolute()
                   for _m, _p, body in calls)


def test_r48_update_checks_digest_and_tree_before_api_install(tmp_path, monkeypatch):
    source = gr.release_identity("1.2.3")["url"]
    tree = {"scripts/gate.py": "100755 " + "a" * 40}
    spec = json.dumps({"version": "1.2.3", "source": source, "tree": tree,
                       "zip_sha256": "d" * 64})
    events = []
    monkeypatch.setattr(dv, "_extract_release", lambda *args:
                        events.append(("extract", args[-1])) or tmp_path)
    monkeypatch.setattr(dv, "check_tree", lambda *args: [])
    monkeypatch.setattr(dv, "_kimi_records", lambda: [])
    monkeypatch.setattr(dv, "_kimi_call", lambda *args:
                        events.append(("api", args[1])) or {})
    out = dv.cmd_update(spec)
    assert out["ok"] and out["mutated"] is True
    assert events[0] == ("extract", "d" * 64)
    assert ("api", "/api/v1/plugins") in events

    events.clear()
    monkeypatch.setattr(dv, "check_tree", lambda *args: ["wrong tree"])
    out = dv.cmd_update(spec)
    assert not out["ok"] and out["mutated"] is False
    assert events == [("extract", "d" * 64)]
    assert out["problems"][0]["code"] == "tree"


@pytest.mark.parametrize("state", ("absent", "installed"))
def test_r47_restore_kimi_home_must_match_process_home(state, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(dv, "_kimi_home", lambda: tmp_path / "real-home")
    monkeypatch.setattr(dv, "_kimi_call", lambda *args: calls.append(args))
    monkeypatch.setattr(dv, "_extract_release", lambda *args:
                        pytest.fail("download выполнен до проверки Kimi home"))
    snap = {"state": state, "kimi_home": str(tmp_path / "other-home"),
            "version": "1.0.0", "source": gr.release_identity("1.0.0")["url"],
            "enabled": True, "zip_sha256": "d" * 64}
    out = dv.cmd_restore(json.dumps({"channel": "kimi", "snapshot": snap}))
    assert not out["ok"] and calls == []


def test_r15_claude_directory_marketplace_is_undetermined(monkeypatch, tmp_path):
    home = tmp_path / "home"
    cache = home / ".claude/plugins/cache/lenar-gates/gates/1.0.0/scripts"
    cache.mkdir(parents=True)
    (cache / "ladder_gate.py").write_text("")
    (home / ".claude/plugins").mkdir(parents=True, exist_ok=True)
    (home / ".claude/plugins/installed_plugins.json").write_text(json.dumps({"plugins": {
        "gates@lenar-gates": [{"installPath": str(cache.parent), "version": "1.0.0"}]}}))
    (home / ".claude/plugins/known_marketplaces.json").write_text(json.dumps({"lenar-gates": {
        "source": {"source": "directory", "path": "/tmp/local"}}}))
    monkeypatch.setenv("HOME", str(home))
    info = dv.installed("claude")
    assert info["state"] == "undetermined" and "GitHub" in info["why"]
    (home / ".claude/plugins/known_marketplaces.json").unlink()
    info = dv.installed("claude")
    assert info["state"] == "undetermined" and "marketplace" in info["why"]


def test_r17_r18_cli_updated_but_old_tree_is_caught(harness):
    drafts = []
    harness.setattr(dg.gr, "mark_release_draft", lambda artifact: drafts.append(artifact))
    harness.setattr(dg, "read_inventory", lambda: [{"id": "canary", "channels": ["claude", "kimi"]}])
    harness.setattr(dg, "verify", lambda *args: {"ok": False, "channels": {}, "problems": [
        {"channel": "kimi", "code": "tree", "text": "old tree"}]})
    assert dg.main([]) == 2
    assert len(drafts) == 1


def test_r20_transport_outage_after_mutation_keeps_prerelease(harness):
    drafts = []
    harness.setattr(dg.gr, "mark_release_draft", lambda artifact: drafts.append(artifact))
    harness.setattr(dg, "update", lambda *args: "ssh timeout")
    assert dg.main([]) == 2
    assert drafts == []


@pytest.mark.parametrize(("error", "code"), [
    (dv.ReleaseDigestError("wrong digest"), "zip-sha256"),
    (dv.ReleaseArchiveError("unsafe ZIP"), "source-archive"),
    (dv.InstallError("download failed"), "kimi-install"),
])
def test_r49_update_preserves_artifact_vs_transport_codes(error, code, monkeypatch):
    monkeypatch.setattr(dv, "_extract_release", lambda *args: (_ for _ in ()).throw(error))
    monkeypatch.setattr(dv, "_kimi_call", lambda *args:
                        pytest.fail("API install выполнен после отклонения release"))
    out = dv.cmd_update(json.dumps({
        "version": "9.9.9", "source": gr.release_identity("9.9.9")["url"],
        "tree": {"scripts/gate.py": "100755 " + "a" * 40}, "zip_sha256": "d" * 64}))
    assert not out["ok"]
    assert out["mutated"] is False
    assert [problem["code"] for problem in out["problems"]] == [code]


def test_kimi_update_reports_possible_mutation_once_install_started(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "_extract_release", lambda *args: tmp_path)
    monkeypatch.setattr(dv, "check_tree", lambda *args: [])
    monkeypatch.setattr(dv, "_install_kimi_release", lambda *args, **kwargs:
                        (_ for _ in ()).throw(RuntimeError("remove/install failed")))
    out = dv.cmd_update(json.dumps({
        "version": "9.9.9", "source": gr.release_identity("9.9.9")["url"],
        "tree": {"scripts/gate.py": "100755 " + "a" * 40}, "zip_sha256": "d" * 64}))
    assert not out["ok"] and out["mutated"] is True
    assert out["problems"][0]["code"] == "kimi-install"


def test_r49_artifact_failure_during_update_raises_artifact_abort(monkeypatch):
    monkeypatch.setattr(dg, "agent", lambda *args: {"ok": False, "mutated": False, "problems": [
        {"channel": "kimi", "code": "zip-sha256", "text": "wrong digest"}]})
    with pytest.raises(dg.DeployAbort) as raised:
        dg.update("canary", ["kimi"], versions={"kimi": "9.9.9"},
                  tree={"scripts/gate.py": "100755 " + "a" * 40}, zip_sha256="d" * 64)
    assert raised.value.artifact is True
    assert raised.value.mutated is False


@pytest.mark.parametrize("code,artifact", [("zip-sha256", True), ("kimi-install", False)])
def test_preinstall_kimi_failure_does_not_rollback_unchanged_host(harness, monkeypatch,
                                                                  code, artifact):
    real_update = _REAL_UPDATE
    rolled, drafts = [], []
    harness.setattr(dg, "read_inventory", lambda: [{"id": "canary", "channels": ["kimi"]}])
    harness.setattr(dg, "update", real_update)
    harness.setattr(dg, "rollback", lambda h, s: rolled.append(h) or [])
    harness.setattr(dg.gr, "mark_release_draft", lambda artifact: drafts.append(artifact))
    monkeypatch.setattr(dg, "agent", lambda *args: {
        "ok": False, "mutated": False,
        "problems": [{"channel": "kimi", "code": code, "text": "pre-install rejected"}]})

    assert dg.main([]) == 2
    assert rolled == []
    assert len(drafts) == int(artifact)


def test_preinstall_failure_on_second_host_rolls_back_only_canary(harness, monkeypatch):
    real_update = _REAL_UPDATE
    rolled = []
    harness.setattr(dg, "read_inventory", lambda: [
        {"id": "canary", "channels": ["kimi"]}, {"id": "vps", "channels": ["kimi"]}])
    harness.setattr(dg, "update", real_update)
    harness.setattr(dg, "rollback", lambda h, s: rolled.append(h) or [])

    def response(host, *args):
        return {"ok": host == "canary", "mutated": host == "canary", "problems": (
            [] if host == "canary" else [
                {"channel": "kimi", "code": "zip-sha256", "text": "wrong digest"}])}

    monkeypatch.setattr(dg, "agent", response)
    assert dg.main([]) == 2
    assert rolled == ["canary"]


@pytest.mark.parametrize("report", [
    {"ok": False, "mutated": True,
     "problems": [{"channel": "kimi", "code": "kimi-install", "text": "remove failed"}]},
    {"ok": False,
     "problems": [{"channel": "kimi", "code": "kimi-install", "text": "legacy agent"}]},
])
def test_possible_or_unknown_kimi_mutation_still_rolls_back(harness, monkeypatch, report):
    real_update = _REAL_UPDATE
    rolled = []
    harness.setattr(dg, "read_inventory", lambda: [{"id": "canary", "channels": ["kimi"]}])
    harness.setattr(dg, "update", real_update)
    harness.setattr(dg, "rollback", lambda h, s: rolled.append(h) or [])
    monkeypatch.setattr(dg, "agent", lambda *args: report)

    assert dg.main([]) == 2
    assert rolled == ["canary"]


@pytest.mark.parametrize("report", [
    None,
    {"ok": None, "mutated": True, "problems": []},
    {"ok": False, "mutated": True, "problems": None},
    {"ok": False, "mutated": True, "problems": []},
    {"ok": False, "mutated": True, "problems": [{"code": "kimi-install"}]},
    {"ok": False, "mutated": True, "problems": [{"text": "missing code"}]},
])
def test_malformed_agent_response_rolls_back_after_prior_mutation(harness, monkeypatch,
                                                                  capsys, report):
    real_update = _REAL_UPDATE
    rolled = []
    harness.setattr(dg, "read_inventory", lambda: [
        {"id": "canary", "channels": ["claude", "kimi"]}])
    harness.setattr(dg, "update", real_update)
    harness.setattr(dg, "rollback", lambda h, s: rolled.append(h) or [])
    monkeypatch.setattr(dg, "on_host", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(dg, "agent", lambda *args: report)

    assert dg.main([]) == 2
    assert rolled == ["canary"]
    assert "схема" in capsys.readouterr().err


def test_successful_kimi_mutation_survives_a_later_preinstall_failure(monkeypatch):
    responses = iter([
        {"ok": True, "mutated": True, "problems": []},
        {"ok": False, "mutated": False,
         "problems": [{"channel": "kimi", "code": "tree", "text": "wrong tree"}]},
    ])
    monkeypatch.setattr(dg, "agent", lambda *args: next(responses))

    with pytest.raises(dg.DeployAbort) as raised:
        dg.update("canary", ["kimi", "kimi"], versions={"kimi": "9.9.9"},
                  tree={"scripts/gate.py": "100755 " + "a" * 40}, zip_sha256="d" * 64)
    assert raised.value.mutated is True


def test_kimi_preinstall_failure_does_not_hide_prior_channel_mutation(harness, monkeypatch):
    real_update = _REAL_UPDATE
    rolled = []
    harness.setattr(dg, "read_inventory", lambda: [
        {"id": "canary", "channels": ["claude", "kimi"]}])
    harness.setattr(dg, "update", real_update)
    harness.setattr(dg, "rollback", lambda h, s: rolled.append(h) or [])
    monkeypatch.setattr(dg, "on_host", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(dg, "agent", lambda *args: {
        "ok": False, "mutated": False,
        "problems": [{"channel": "kimi", "code": "tree", "text": "wrong tree"}]})

    assert dg.main([]) == 2
    assert rolled == ["canary"]


@pytest.mark.parametrize("report", [
    None,
    {"ok": None, "problems": [], "channels": {}},
    {"ok": False, "problems": None, "channels": {}},
    {"ok": False, "problems": [], "channels": {}},
    {"ok": False, "problems": [{"channel": "kimi", "code": "tree"}], "channels": {}},
    {"ok": True, "problems": [], "channels": None},
    {"ok": True, "problems": [], "channels": {}},                                  # §13 R4
    {"ok": True, "problems": [], "channels": {"kimi": {"state": "absent"}}},
])
def test_malformed_verify_rolls_back_current_and_previous_hosts(harness, monkeypatch,
                                                                capsys, report):
    rolled = []
    harness.setattr(dg, "read_inventory", lambda: [
        {"id": "canary", "channels": ["kimi"]}, {"id": "vps", "channels": ["kimi"]}])
    harness.setattr(dg, "verify", _REAL_VERIFY)
    harness.setattr(dg, "rollback", lambda h, s: rolled.append(h) or [])

    def response(host, *args):
        if host == "canary":
            return _live()
        return report

    monkeypatch.setattr(dg, "agent", response)
    assert dg.main([]) == 2
    assert rolled == ["canary", "vps"]
    assert "схема" in capsys.readouterr().err


def _kimi_snapshot():
    return {"channels": {"kimi": {
        "state": "installed", "version": "1.0.0", "source": gr.release_identity("1.0.0")["url"],
        "tree": {"x": "100644 " + "0" * 40}, "enabled": True, "zip_sha256": "d" * 64}}}


@pytest.mark.parametrize("report", [
    None,
    {"ok": True, "problems": None},
    {"ok": False, "problems": [{"text": "missing code"}]},
])
def test_malformed_restore_is_an_explicit_rollback_failure(monkeypatch, report):
    monkeypatch.setattr(dg, "agent", lambda *args: report)
    problems = dg.rollback("h", _kimi_snapshot())
    assert any("схема" in problem for problem in problems)


def test_malformed_rollback_verification_is_not_success(monkeypatch):
    def response(_host, command, _arg):
        if command == "restore":
            return {"ok": True, "problems": []}
        return None

    monkeypatch.setattr(dg, "agent", response)
    problems = dg.rollback("h", _kimi_snapshot())
    assert any("схема" in problem for problem in problems)


def test_r22_rollback_requires_tree_enabled_and_smoke(monkeypatch):
    specs = []
    monkeypatch.setattr(dg, "agent", lambda h, cmd, arg:
                        specs.append((cmd, json.loads(arg))) or _live(source="https://other"))
    snap = {"channels": {"kimi": {
        "state": "installed", "version": "1.0.0", "source": gr.release_identity("1.0.0")["url"],
        "tree": {"x": "100644 " + "0" * 40}, "enabled": False, "zip_sha256": "d" * 64}}}
    assert dg.rollback("h", snap) == []
    assert [cmd for cmd, _arg in specs] == ["verify", "restore", "verify"]
    assert specs[1][1]["channel"] == "kimi"
    verification = specs[-1][1]
    assert verification["channels"]["kimi"]["checks"] == ["version", "tree", "source", "enabled", "smoke"]
    assert verification["channels"]["kimi"]["enabled"] is False
    assert verification["channels"]["kimi"]["zip_sha256"] == "d" * 64


def test_r36_preflight_pins_rollback_zip_digest(monkeypatch):
    report = {"ok": True, "problems": [], "channels": {"kimi": {
        "state": "installed", "zip_sha256": "d" * 64}}}
    monkeypatch.setattr(dg, "agent", lambda *args: report)
    snap = {"channels": {"kimi": {
        "state": "installed", "version": "1.0.0", "source": gr.release_identity("1.0.0")["url"],
        "tree": {"x": "100644 " + "0" * 40}, "enabled": True}}}
    assert dg.check_rollback_target("h", snap) is None
    assert snap["channels"]["kimi"]["zip_sha256"] == "d" * 64
    report["channels"]["kimi"] = {"state": "installed"}
    assert "digest" in dg.check_rollback_target("h", snap)


def test_r22_restore_rechecks_snapshot_digest_before_install(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(dv, "_kimi_home", lambda: tmp_path)
    monkeypatch.setattr(dv, "_extract_release", lambda source, version, dest, digest:
                        events.append(("extract", digest)) or dest)
    monkeypatch.setattr(dv, "_install_kimi_release", lambda source, enabled:
                        events.append(("install", enabled)))
    snap = {"state": "installed", "version": "1.0.0", "kimi_home": str(tmp_path),
            "source": gr.release_identity("1.0.0")["url"], "enabled": False,
            "zip_sha256": "d" * 64}
    out = dv.cmd_restore(json.dumps({"channel": "kimi", "snapshot": snap}))
    assert out["ok"] and events == [("extract", "d" * 64), ("install", False)]
    del snap["zip_sha256"]
    out = dv.cmd_restore(json.dumps({"channel": "kimi", "snapshot": snap}))
    assert not out["ok"] and events == [("extract", "d" * 64), ("install", False)]


def test_r26_subset_writes_partial_journal_and_exit_3(harness, monkeypatch, tmp_path):
    monkeypatch.setenv("GATES_HOSTS", "canary")
    assert dg.main([]) == 3
    journal = json.loads((tmp_path / "state" / "pending").read_text())
    assert journal["status"] == "partial-installed"
    assert not (tmp_path / "state" / "stable").exists()


def test_r28_r40_unknown_sessions_exit_4_without_stable(harness, tmp_path):
    harness.setattr(dg, "session_inventory", lambda hosts: {
        "enumeration": "unknown", "hosts": {h["id"]: {"enumeration": "unknown"} for h in hosts}})
    harness.setattr(dg, "activation", lambda *args: {"complete": False, "status": "reload-required"})
    assert dg.main([]) == 4
    journal = json.loads((tmp_path / "state" / "pending").read_text())
    assert journal["status"] == "installed" and journal["activation"] == "pending"
    assert not (tmp_path / "state" / "stable").exists()


def test_r27_new_api_session_does_not_close_old_tui_inventory():
    inventory = {"enumeration": "known", "sessions": [
        {"host": "h", "channel": "kimi", "id": "old-tui", "kind": "interactive"},
        {"host": "h", "channel": "kimi", "id": "new-api", "kind": "api"}]}
    report = dg.activation_status(inventory, {"h": {"sessions": [
        {"id": "new-api", "version": "1.2.3", "smoke": "passed"}]}})
    assert not report["complete"] and "old-tui" in report["pending"]


def test_r42_every_pre_mutation_id_needs_same_session_behaviour_proof():
    inventory = {"enumeration": "known", "sessions": [
        {"host": "h", "channel": "kimi", "id": "one"}, {"host": "h", "channel": "kimi", "id": "two"}]}
    report = dg.activation_status(inventory, {"h": {"sessions": [
        {"id": "one", "version": "1.2.3", "smoke": "passed"},
        {"id": "two", "closed": True}]}})
    assert not report["complete"] and report["pending"] == ["two"]


def test_r30_operator_text_is_not_activation_proof():
    inventory = {"enumeration": "known", "sessions": [{"host": "h", "channel": "kimi", "id": "one"}]}
    report = dg.activation_status(inventory, {"h": {"operator_confirmed": True, "sessions": []}})
    assert not report["complete"]


def test_r41_stable_is_removed_before_first_mutation_and_stays_removed(harness, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "stable").write_text("old")
    observed = []
    harness.setattr(dg, "session_inventory", lambda hosts: {
        "enumeration": "unknown", "hosts": {h["id"]: {} for h in hosts}})
    harness.setattr(dg, "update", lambda h, c, *args:
                    observed.append((state / "stable").exists()) or "stop")
    assert dg.main([]) == 2
    assert observed == [False] and not (state / "stable").exists()


def test_r32_release_and_api_errors_redact_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(gr, "_gh", lambda args: subprocess.CompletedProcess(
        args, 1, "", "Bearer very-secret-token"))
    with pytest.raises(gr.ReleaseError) as error:
        gr.mark_release_latest(_artifact(tmp_path))
    assert "very-secret-token" not in str(error.value)


def test_r36_real_rollback_zip_matches_snapshot_without_archive_as_extra_file(tmp_path, monkeypatch):
    data = _valid_zip()
    extracted = gr.inspect_archive(data, tmp_path / "expected", "9.9.9")
    want = {"version": "9.9.9", "source": gr.release_identity("9.9.9")["url"],
            "tree": _tree(extracted)}
    monkeypatch.setattr(dv.ka.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(data))
    assert dv._verify_kimi_source(want) == []
    want["tree"]["scripts/gate.py"] = "100755 " + "f" * 40
    assert dv._verify_kimi_source(want)


def test_r19_second_host_snapshot_failure_never_mutates_canary(harness):
    touched = []

    def snapshot(host, channels):
        if host == "vps":
            raise dg.DeployAbort("ssh timeout")
        return {"host": host, "ts": "2026-01-01T00:00:00+00:00",
                "channels": {"claude": {"state": "absent"}}}

    harness.setattr(dg, "snapshot", snapshot)
    harness.setattr(dg, "update", lambda *args: touched.append(args[0]) or None)
    assert dg.main([]) == 2
    assert touched == []


def test_r33_github_and_kimi_guards_are_fail_closed_without_explicit_mocks():
    with pytest.raises(AssertionError, match="GitHub CLI"):
        gr._gh(["release", "view", "v0.0.0-nonexistent"])
    with pytest.raises(AssertionError, match="Kimi Server API"):
        dv._kimi_server()


def test_r12_session_id_cannot_inject_an_api_path(monkeypatch):
    for invalid in ("../other", "..", ".", "a/b"):
        monkeypatch.setattr(dv, "_kimi_call", lambda *args: {
            "items": [{"id": invalid}], "has_more": False})
        report = dv.cmd_sessions("kimi")
        assert report["enumeration"] == "unknown" and report["sessions"] == []


def test_r46_fleet_session_cannot_overwrite_real_host(monkeypatch):
    monkeypatch.setattr(dg, "agent", lambda *args: {
        "enumeration": "known", "sessions": [
            {"host": "vps", "channel": "kimi", "id": "safe", "kind": "api"}]})
    inventory = dg.session_inventory([{"id": "canary", "channels": ["kimi"]}])
    assert inventory["sessions"] == [
        {"host": "canary", "channel": "kimi", "id": "safe", "kind": "api"}]


def test_r46_activate_revalidates_safe_session_id(monkeypatch):
    calls = []
    monkeypatch.setattr(dv, "_kimi_call", lambda *args: calls.append(args))
    report = dv.cmd_activate(json.dumps({"sessions": [{"channel": "kimi", "id": ".."}]}))
    assert calls == [] and report["sessions"] == [] and report["errors"]


def test_r40_live_session_items_envelope_is_enumerated(monkeypatch):
    monkeypatch.setattr(dv, "_kimi_call", lambda *args: {
        "items": [{"id": "session_live", "busy": False}], "has_more": False})
    report = dv.cmd_sessions("kimi")
    assert report == {"enumeration": "known", "sessions": [
        {"channel": "kimi", "id": "session_live", "kind": "unknown"}]}


def test_r50_kimi_inventory_survives_unsupported_channels(monkeypatch):
    monkeypatch.setattr(dv, "_kimi_call", lambda *args: {
        "items": [{"id": "kimi-live", "kind": "interactive"}], "has_more": False})
    report = dv.cmd_sessions("claude,codex,kimi")
    assert report == {"enumeration": "known", "pending_channels": ["claude", "codex"],
                      "sessions": [{"channel": "kimi", "id": "kimi-live", "kind": "interactive"}]}


def test_r50_unsupported_channels_block_complete_despite_kimi_proof(monkeypatch):
    inventory = {"enumeration": "known", "hosts": {"h": {
        "enumeration": "known", "pending_channels": ["claude", "codex"]}}, "sessions": [
            {"host": "h", "channel": "kimi", "id": "kimi-live"}]}
    calls = []
    monkeypatch.setattr(dg, "agent", lambda host, command, arg: calls.append(
        (host, command, json.loads(arg))) or {"sessions": [
            {"id": "kimi-live", "version": "0.12.0", "smoke": "passed"}]})
    report = dg.activation(inventory, [{"id": "h"}], expected_version="0.12.0")
    assert calls == [("h", "activate", {"sessions": inventory["sessions"]})]
    assert not report["complete"]
    assert report["pending"] == ["enumeration:h/claude", "enumeration:h/codex"]


def test_r16_codex_local_or_unknown_marketplace_is_rejected(monkeypatch, tmp_path):
    path = tmp_path / "codex" / "gates"
    (path / ".codex-plugin").mkdir(parents=True)
    (path / ".codex-plugin/plugin.json").write_text('{"version":"1.0.0+codex"}')
    rows = f"gates@lenar-gates  installed  1.0.0+codex  {path}\n"
    monkeypatch.setattr(dv.subprocess, "run", lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, "lenar-gates\n" + rows, ""))

    def git(_cwd, *args):
        output = "/tmp/local" if args[:2] == ("remote", "get-url") else "a" * 40
        if args[:2] == ("rev-parse", "--show-toplevel"):
            output = str(path)
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(dv, "git", git)
    info = dv.installed("codex")
    assert info["state"] == "undetermined" and "GitHub" in info["why"]


def test_r28_activation_proof_must_match_the_deployed_version():
    inventory = {"enumeration": "known", "sessions": [
        {"host": "h", "channel": "kimi", "id": "interactive"}]}
    observations = {"h": {"sessions": [
        {"id": "interactive", "version": "0.11.3", "smoke": "passed"}]}}
    report = dg.activation_status(inventory, observations, expected_version="0.12.0")
    assert not report["complete"] and report["pending"] == ["interactive"]


def test_r28_activate_invokes_documented_same_session_reload(monkeypatch):
    calls = []

    def api(method, path, body=None):
        calls.append((method, path))
        if method == "GET":
            return {"gates_version": "0.12.0", "gates_smoke": "passed"}
        return {"reloaded": True}

    monkeypatch.setattr(dv, "_kimi_call", api)
    report = dv.cmd_activate(json.dumps({"sessions": [{"channel": "kimi", "id": "live"}]}))
    assert calls == [("POST", "/api/v1/sessions/live:reload"),
                     ("GET", "/api/v1/sessions/live")]
    assert report["sessions"] == [{"id": "live", "version": "0.12.0", "smoke": "passed"}]


def test_r38_draft_retry_uses_authenticated_asset_download(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    extracted = gr.inspect_archive(artifact["zip_bytes"], tmp_path / "expected", "9.9.9")
    artifact["tree"] = _tree(extracted)
    gh = FakeGh({"tagName": "v9.9.9", "isDraft": True, "isPrerelease": False, "assets": [
        {"name": "gates-9.9.9.zip"}, {"name": "gates-9.9.9.zip.sha256"}]})
    original = gh.__call__

    def run(args):
        if args[:2] == ["release", "download"]:
            directory = Path(args[args.index("--dir") + 1])
            pattern = args[args.index("--pattern") + 1]
            source = Path(artifact["zip"] if pattern == artifact["asset"] else artifact["checksum"])
            (directory / pattern).write_bytes(source.read_bytes())
            return subprocess.CompletedProcess(args, 0, "", "")
        return original(args)

    def public(url):
        assert any("--draft=false" in call for call in gh.calls), "публичный URL до публикации"
        return Path(artifact["checksum"] if url.endswith(".sha256") else artifact["zip"]).read_bytes()

    monkeypatch.setattr(gr, "_download", public)
    monkeypatch.setattr(gr, "expected_disk_tree", lambda _root: artifact["tree"])
    gr.publish_release(artifact, gh=run)
    edits = [call for call in gh.calls if call[:2] == ["release", "edit"]]
    assert len(edits) == 1
    assert {"--draft=false", "--prerelease=true", "--latest=false"} <= set(edits[0])


def test_d7_verified_latest_release_keeps_its_status(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "isDraft": False, "isPrerelease": False, "assets": [
        {"name": "gates-9.9.9.zip"}, {"name": "gates-9.9.9.zip.sha256"}]})
    monkeypatch.setattr(gr, "download_and_verify", lambda *args, **kwargs: None)
    gr.publish_release(artifact, gh=gh)
    assert not any(call[:2] == ["release", "edit"] for call in gh.calls)


def test_r38_release_state_schema_drift_is_fatal(tmp_path, monkeypatch):
    monkeypatch.setattr(gr, "download_and_verify", lambda *args, **kwargs:
                        pytest.fail("schema drift дошёл до download"))
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "assets": []})
    original = gh.__call__

    def run(args):
        if args[:2] == ["release", "view"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(
                {"tagName": "v9.9.9", "isDraft": False, "assets": []}), "")
        return original(args)

    with pytest.raises(gr.ReleaseError, match="isPrerelease"):
        gr.publish_release(artifact, gh=run)


def test_r33_review_evidence_and_baseline_are_isolated_from_production():
    real_state = dg.g._REAL_GATE_STATE_DIR()
    assert real_state is not None
    assert not dg.g.PANEL_EVIDENCE.is_relative_to(real_state)
    assert not dg.g.GATE_BASELINE.is_relative_to(real_state)


def test_r39_panel_evidence_is_required_before_artifact_build(monkeypatch):
    monkeypatch.setattr(dg.g, "_panel_evidence_ok", lambda sha: (False, "missing panel"))
    monkeypatch.setattr(dg.ka, "build_artifact", lambda root:
                        pytest.fail("artifact built without panel evidence"))
    with pytest.raises(SystemExit):
        dg.check_review_evidence(SHA)


def test_r28_closed_status_is_not_same_session_behaviour_proof(monkeypatch):
    monkeypatch.setattr(dv, "_kimi_call", lambda method, path, body=None:
                        {"status": "closed"} if method == "GET" else {"reloaded": True})
    report = dv.cmd_activate(json.dumps({"sessions": [{"channel": "kimi", "id": "old"}]}))
    assert report["sessions"] == []
    inventory = {"enumeration": "known", "sessions": [{"host": "h", "channel": "kimi", "id": "old"}]}
    observations = {"h": {"sessions": [{"id": "old", "closed": True}]}}
    assert not dg.activation_status(inventory, observations, "0.12.0")["complete"]


def test_r32_gh_uses_scrubbed_environment(monkeypatch):
    monkeypatch.setenv("GH_HOST", "attacker.invalid")
    monkeypatch.setenv("GH_CONFIG_DIR", "/tmp/attacker")
    monkeypatch.setenv("HTTPS_PROXY", "http://attacker.invalid")
    env = gr._gh_env()
    assert env["HOME"] == os.environ["HOME"]
    assert not {"GH_HOST", "GH_CONFIG_DIR", "HTTPS_PROXY"} & set(env)


def test_r38_a_draft_that_fails_verification_stays_a_draft(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "isDraft": True, "isPrerelease": True, "assets": [
        {"name": "gates-9.9.9.zip"}, {"name": "gates-9.9.9.zip.sha256"}]})
    monkeypatch.setattr(gr, "download_and_verify", lambda *args, **kwargs:
                        (_ for _ in ()).throw(gr.ReleaseError("digest mismatch")))
    with pytest.raises(gr.ReleaseError, match="^digest mismatch$"):
        gr.publish_release(artifact, gh=gh)
    assert not any(call[:2] == ["release", "edit"] for call in gh.calls)


def test_r38_public_download_outage_keeps_prerelease(tmp_path, monkeypatch):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "isDraft": False, "isPrerelease": True, "assets": [
        {"name": "gates-9.9.9.zip"}, {"name": "gates-9.9.9.zip.sha256"}]})
    monkeypatch.setattr(gr.urllib.request, "urlopen", lambda *args, **kwargs:
                        (_ for _ in ()).throw(OSError("network down")))
    with pytest.raises(gr.ReleaseTransportError, match="network down"):
        gr.publish_release(artifact, gh=gh)
    assert not any(call[:2] == ["release", "edit"] for call in gh.calls)


def test_r38_draft_download_outage_does_not_force_another_state_change(tmp_path):
    artifact = _artifact(tmp_path)
    gh = FakeGh({"tagName": "v9.9.9", "isDraft": True, "isPrerelease": False, "assets": [
        {"name": "gates-9.9.9.zip"}, {"name": "gates-9.9.9.zip.sha256"}]})
    original = gh.__call__

    def run(args):
        if args[:2] == ["release", "download"]:
            return subprocess.CompletedProcess(args, 1, "", "network down")
        return original(args)

    with pytest.raises(gr.ReleaseTransportError, match="network down"):
        gr.publish_release(artifact, gh=run)
    assert not any(call[:2] == ["release", "edit"] for call in gh.calls)


def test_r22_disabled_rollback_does_not_require_enabled_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "installed", lambda _ch: {
        "state": "installed", "version": "1.0.0", "path": str(tmp_path),
        "enabled": False, "commandCount": 0, "hookCount": 0})
    report = dv.cmd_verify(json.dumps({"channels": {"kimi": {
        "version": "1.0.0", "enabled": False, "checks": ["enabled"]}}}))
    assert report["ok"] and report["problems"] == []


def test_r35_download_requires_exact_canonical_url_and_caps_body(monkeypatch):
    monkeypatch.setattr(gr.urllib.request, "urlopen", lambda *args, **kwargs:
                        pytest.fail("non-canonical URL reached network"))
    canonical = gr.release_identity("1.2.3")["url"]
    for source in (canonical + "?raw=1", canonical + "#x", canonical + "/extra", canonical + ".zip"):
        with pytest.raises(gr.ReleaseError):
            gr._download(source)
    monkeypatch.setattr(gr, "_MAX_DOWNLOAD_BYTES", 100, raising=False)
    monkeypatch.setattr(gr.urllib.request, "urlopen", lambda *args, **kwargs:
                        io.BytesIO(b"x" * 101))
    with pytest.raises(gr.ReleaseError, match="превышает"):
        gr._download(canonical)


def test_r40_paginated_session_inventory_is_unknown(monkeypatch):
    monkeypatch.setattr(dv, "_kimi_call", lambda *args: {
        "items": [{"id": "first"}], "has_more": True})
    assert dv.cmd_sessions("kimi")["enumeration"] == "unknown"


def test_r3_invalid_commit_timestamp_is_rejected(monkeypatch):
    monkeypatch.setattr(gr.g, "_trusted_git_bytes", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args, 0, b"not-a-time\n", b""))
    with pytest.raises(gr.ReleaseError, match="timestamp"):
        gr._archive(SHA)


# ═══ §12: публикуется только проверенный релиз ═══

class ReleaseWorld:
    """GitHub с состоянием: тег появляется при публикации, каждый шаг пишется в журнал."""

    def __init__(self, monkeypatch, *, release=None, tag=None, tag_after=SHA, tag_error=None):
        self.release, self.tag, self.tag_after = release, tag, tag_after
        self.tag_error, self.log, self.bad = tag_error, [], set()
        monkeypatch.setattr(gr, "download_and_verify", self.verify)

    def verify(self, _artifact, gh=None, draft=False, **_kw):
        step = "verify-draft" if draft else "verify-public"
        self.log.append(step)
        if step in self.bad:
            raise gr.ReleaseError("bytes")

    def __call__(self, args):
        done = lambda rc=0, out="", err="": subprocess.CompletedProcess(args, rc, out, err)
        if args[:2] == ["release", "view"]:
            return done(out=json.dumps(self.release)) if self.release else done(1, "", "release not found")
        if args[0] == "api":
            if self.tag_error:
                return done(1, "", self.tag_error)
            if not self.tag:
                return done(1, "", "gh: Not Found (HTTP 404)")
            return done(out="refs/tags/v9.9.9\n" if "/git/ref/tags/" in args[1] else self.tag + "\n")
        if args[:2] == ["release", "create"]:
            self.log.append("create-draft" if "--draft" in args else "create-public")
            self.release = {"tagName": "v9.9.9", "isDraft": True, "isPrerelease": True,
                            "targetCommitish": SHA, "assets": [
                                {"name": "gates-9.9.9.zip"}, {"name": "gates-9.9.9.zip.sha256"}]}
        if args[:2] == ["release", "upload"]:
            self.log.append("upload")
        if args[:2] == ["release", "edit"]:
            public = "--draft=false" in args
            self.log.append("publish" if public else "draft")
            self.release["isDraft"] = not public
            if public:
                self.tag = self.tag or self.tag_after
        return done()


def test_d_order_new_release_is_public_only_after_verification(tmp_path, monkeypatch):
    world = ReleaseWorld(monkeypatch)
    gr.publish_release(_artifact(tmp_path), gh=world)
    assert world.log == ["create-draft", "verify-draft", "publish", "verify-public"]


def test_d1_lost_create_response_leaves_a_draft_and_retry_publishes(tmp_path, monkeypatch):
    world = ReleaseWorld(monkeypatch)

    def lost(args):
        out = world(args)
        return subprocess.CompletedProcess(args, 1, "", "timeout") \
            if args[:2] == ["release", "create"] else out

    with pytest.raises(gr.ReleaseError, match="timeout"):
        gr.publish_release(_artifact(tmp_path), gh=lost)
    assert world.release["isDraft"] is True and "publish" not in world.log
    gr.publish_release(_artifact(tmp_path), gh=world)
    assert world.release["isDraft"] is False


def test_d2_bad_draft_is_never_published(tmp_path, monkeypatch):
    world = ReleaseWorld(monkeypatch)
    world.bad = {"verify-draft"}
    with pytest.raises(gr.ReleaseError, match="bytes"):
        gr.publish_release(_artifact(tmp_path), gh=world)
    assert "publish" not in world.log


@pytest.mark.parametrize("kw", [
    {"release": {"tagName": "v9.9.9", "isDraft": True, "isPrerelease": True,
                 "targetCommitish": OLD_SHA, "assets": []}},
    {"tag": OLD_SHA},
    {"tag_error": "gh: Bad gateway (HTTP 502)"},
    {"tag_error": "gh: Validation Failed (HTTP 422)"},
    {"tag_error": "dial tcp: i/o timeout"},
])
def test_d3_foreign_commit_or_unreadable_tag_blocks_publication(tmp_path, monkeypatch, kw):
    world = ReleaseWorld(monkeypatch, **kw)
    with pytest.raises(gr.ReleaseError):
        gr.publish_release(_artifact(tmp_path), gh=world)
    assert "publish" not in world.log


def test_d4_wrong_tag_after_publication_returns_to_draft(tmp_path, monkeypatch):
    world = ReleaseWorld(monkeypatch, tag_after=OLD_SHA)
    with pytest.raises(gr.ReleaseError, match="tag"):
        gr.publish_release(_artifact(tmp_path), gh=world)
    assert world.log[-2:] == ["publish", "draft"] and world.release["isDraft"] is True


def test_d4_a_first_publication_is_hidden_after_a_failed_public_check(tmp_path, monkeypatch):
    world = ReleaseWorld(monkeypatch)
    world.bad = {"verify-public"}
    with pytest.raises(gr.ReleaseError):
        gr.publish_release(_artifact(tmp_path), gh=world)
    assert world.log[-2:] == ["verify-public", "draft"] and world.release["isDraft"] is True


@pytest.mark.parametrize("existing", [True, False])
def test_d7_a_draft_with_an_existing_tag_is_never_published(tmp_path, monkeypatch, existing):
    """Тег значит, что релиз уже был публичным: вернуть его безопасно в draft потом нельзя."""
    draft = {**_public("gates-9.9.9.zip", "gates-9.9.9.zip.sha256"), "isDraft": True}
    world = ReleaseWorld(monkeypatch, release=draft if existing else None, tag=SHA)
    with pytest.raises(gr.ReleaseError, match="новой версией"):
        gr.publish_release(_artifact(tmp_path), gh=world)
    assert world.release["isDraft"] is True and not {"publish", "draft"} & set(world.log)


@pytest.mark.parametrize("flag", [{}, {"first_publication": False}, {"first_publication": None}])
def test_d4_draft_requires_proof_of_first_publication(tmp_path, flag):
    calls = []
    with pytest.raises(gr.ReleaseError, match="новой версией"):
        gr.mark_release_draft({**_artifact(tmp_path), **flag}, gh=calls.append)
    assert calls == []


def test_d5_public_outage_keeps_verified_prerelease(tmp_path, monkeypatch):
    world = ReleaseWorld(monkeypatch)

    def verify(_artifact, gh=None, draft=False, **_kw):
        if not draft:
            raise gr.ReleaseTransportError("network down")

    monkeypatch.setattr(gr, "download_and_verify", verify)
    with pytest.raises(gr.ReleaseTransportError):
        gr.publish_release(_artifact(tmp_path), gh=world)
    assert world.release["isDraft"] is False and "draft" not in world.log


def _incomplete_public():
    return {"tagName": "v9.9.9", "isDraft": False, "isPrerelease": True, "targetCommitish": SHA,
            "assets": [{"name": "gates-9.9.9.zip.sha256"}]}


def _public(*assets):
    return {**_incomplete_public(), "assets": [{"name": name} for name in assets]}


@pytest.mark.parametrize("release,bad", [
    (_public("gates-9.9.9.zip"), ()), (_public("gates-9.9.9.zip.sha256"), ()),
    (_public("gates-9.9.9.zip", "gates-9.9.9.zip.sha256"), {"verify-public"})])
def test_d7_a_public_release_is_neither_hidden_nor_changed(tmp_path, monkeypatch, release, bad):
    world = ReleaseWorld(monkeypatch, release=release, tag=SHA)
    world.bad = bad
    with pytest.raises(gr.ReleaseError, match="новой версией"):
        gr.publish_release(_artifact(tmp_path), gh=world)
    assert world.release["isDraft"] is False
    assert not {"draft", "upload", "publish"} & set(world.log)


def test_d7_an_incomplete_draft_is_completed_on_retry(tmp_path, monkeypatch):
    release = {**_incomplete_public(), "isDraft": True}
    world = ReleaseWorld(monkeypatch, release=release)
    fail = lambda args: subprocess.CompletedProcess(args, 1, "", "HTTP 502") \
        if args[:2] == ["release", "upload"] else world(args)
    with pytest.raises(gr.ReleaseError, match="502"):
        gr.publish_release(_artifact(tmp_path), gh=fail)
    assert world.release["isDraft"] is True
    world.log.clear()
    gr.publish_release(_artifact(tmp_path), gh=world)
    assert world.log == ["verify-draft", "upload", "verify-draft", "publish", "verify-public"]


def test_d6_lost_publish_response_is_recovered_by_a_retry(tmp_path, monkeypatch):
    world = ReleaseWorld(monkeypatch)
    seen = []

    def lost(args):
        out = world(args)
        if "--draft=false" in args and not seen:
            seen.append(1)
            return subprocess.CompletedProcess(args, 1, "", "timeout")
        return out

    with pytest.raises(gr.ReleaseError, match="timeout"):
        gr.publish_release(_artifact(tmp_path), gh=lost)
    assert "draft" not in world.log
    assert world.log.index("verify-draft") < world.log.index("publish")
    gr.publish_release(_artifact(tmp_path), gh=lost)
    assert world.release["isDraft"] is False and world.log[-1] == "verify-public"


@pytest.mark.parametrize("error", [OSError("exec"), subprocess.TimeoutExpired("gh", 1)])
def test_gh_failure_to_run_is_a_release_error(monkeypatch, error):
    seen = {}

    def run(*_a, **kw):
        seen.update(kw)
        raise error

    monkeypatch.setattr(gr.os, "access", lambda *_a: True)
    monkeypatch.setattr(gr.Path, "is_file", lambda _s: True)
    monkeypatch.setattr(gr.subprocess, "run", run)
    with pytest.raises(gr.ReleaseError, match=type(error).__name__):
        _REAL_GH(["--version"])
    assert seen["timeout"] > 0


# ═══ §13: откат не трогает неизменённый Kimi ═══

_OK = {"ok": True, "problems": [], "channels": {}}


def _proof(spec):
    """Успешный ответ настоящего агента: каждый запрошенный канал назван и в нужном состоянии."""
    if "channels" not in spec:
        return _OK
    return {"ok": True, "problems": [], "channels": {
        ch: {"state": want.get("state", "installed")} for ch, want in spec["channels"].items()}}


_CLAUDE_SNAP = {"state": "installed", "version": "1.0.0", "sha": "o" * 40}


class Host:
    """Агент хоста: пишет вызовы, отвечает по заданным правилам."""

    def __init__(self, monkeypatch, harness, *, hosts=("canary",), kimi_version="1.0.0"):
        self.calls, self.snapshots, self.rules, self.version = [], [], {}, kimi_version
        for name in ("update", "verify", "rollback"):
            harness.setattr(dg, name, _REAL[name])
        harness.setattr(dg, "expected_tree", lambda sha: {"x": "100644 " + "0" * 40})
        harness.setattr(dg, "read_inventory", lambda: [
            {"id": h, "channels": ["claude", "kimi"]} for h in hosts])
        harness.setattr(dg, "snapshot", self.snapshot)
        monkeypatch.setattr(dg, "agent", self.agent)
        monkeypatch.setattr(dg, "on_host", self.cli)
        self.drafts = []
        harness.setattr(dg.gr, "mark_release_draft", lambda a: self.drafts.append(len(self.calls)))

    def snapshot(self, host, _channels):
        info = {**_kimi_snapshot()["channels"]["kimi"], "version": self.version,
                "source": gr.release_identity(self.version)["url"]}
        return {"host": host, "ts": "2026-01-01T00:00:00+00:00",
                "channels": {"claude": dict(_CLAUDE_SNAP), "kimi": info}}

    def cli(self, host, argv, *_a):
        self.calls.append((host, "cli", "claude"))
        rule = self.rules.get((host, "cli"))
        if isinstance(rule, BaseException):
            raise rule
        return subprocess.CompletedProcess(argv, rule or 0, "", "cli failed" if rule else "")

    def agent(self, host, cmd, arg):
        spec = json.loads(arg)
        channel = spec.get("channel") or ("+".join(spec["channels"]) if "channels" in spec else "kimi")
        self.calls.append((host, cmd, channel))
        rule = self.rules.get((host, cmd, channel), self.rules.get((host, cmd), _proof))
        if callable(rule):
            rule = rule(spec)
        if isinstance(rule, BaseException):
            raise rule
        return rule

    def of(self, channel, cmd=None):
        return [c for c in self.calls if channel in c[2] and cmd in (None, c[1])]


_REAL = {"update": _REAL_UPDATE, "verify": _REAL_VERIFY, "rollback": dg.rollback}


def _live(version="1.0.0", source=None):
    return {"ok": True, "problems": [], "channels": {"kimi": {
        "state": "installed", "source": source or gr.release_identity(version)["url"]}}}


def test_c1_kimi_is_not_contacted_when_claude_failed_first(harness, monkeypatch):
    host = Host(monkeypatch, harness)
    host.rules[("canary", "cli")] = 1
    host.rules[("canary", "verify", "kimi")] = None          # даже сломанный verify не мешает
    assert dg.main([]) == 2
    assert host.of("kimi") == [] and host.of("claude", "restore")
    saved = json.loads(next(dg.STATE.glob("canary-*.json")).read_text())
    assert set(saved["channels"]) == {"claude", "kimi"}      # на диске снимок полный


def _publication(harness, first):
    publish = dg.build_and_publish
    harness.setattr(dg, "build_and_publish", lambda pin: {**publish(pin), "first_publication": first})


@pytest.mark.parametrize("first", [True, False])
def test_c4_only_a_release_first_published_now_becomes_a_draft(harness, monkeypatch, capsys, first):
    """`vps` пропущен через GATES_HOSTS и может стоять на этом релизе — драйвер его не видит."""
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    monkeypatch.setenv("GATES_HOSTS", "canary")
    _publication(harness, first)
    host.rules[("canary", "verify", "claude+kimi")] = {"ok": False, "channels": {}, "problems": [
        {"channel": "claude", "code": "tree", "text": "bad tree"}]}
    assert dg.main([]) == 2
    assert len(host.drafts) == (1 if first else 0)
    assert ("остаётся публичным" in capsys.readouterr().err) is not first


@pytest.mark.parametrize("release,tag,first", [
    (None, None, True), ({"isDraft": True}, None, True), ({"isDraft": False}, SHA, False)])
def test_c4_first_publication_is_read_from_the_release_itself(tmp_path, monkeypatch, release, tag, first):
    full = {"tagName": "v9.9.9", "isPrerelease": True, "targetCommitish": SHA,
            "assets": [{"name": "gates-9.9.9.zip"}, {"name": "gates-9.9.9.zip.sha256"}]}
    artifact = _artifact(tmp_path)
    gr.publish_release(artifact, gh=ReleaseWorld(
        monkeypatch, release={**full, **release} if release else None, tag=tag))
    assert artifact["first_publication"] is first


def test_c1a_rejected_before_install_is_not_rolled_back(harness, monkeypatch):
    host = Host(monkeypatch, harness)
    host.rules[("canary", "update")] = {"ok": False, "mutated": False, "problems": [
        {"channel": "kimi", "code": "zip-sha256", "text": "digest"}]}
    assert dg.main([]) == 2
    assert [c[1] for c in host.of("kimi")] == ["update"] and host.of("claude", "restore")


@pytest.mark.parametrize("answer", [
    None, {"error": "timeout"}, {"ok": True}, _OK, _live(source="https://other"),
    {"ok": False, "problems": [{"channel": "kimi", "code": "tree", "text": "x"}], "channels": {}},
    {**_live(), "channels": {"kimi": {"state": "absent"}}}, ValueError("decode"),
])
def test_c2_c3_kimi_is_restored_unless_proven_unchanged(monkeypatch, answer):
    seen = []

    def agent(_h, cmd, arg):
        seen.append(cmd)
        if len(seen) == 1:
            assert "source" not in json.loads(arg)["channels"]["kimi"]["checks"]   # без сети
            if isinstance(answer, Exception):
                raise answer
            return answer
        return _OK

    monkeypatch.setattr(dg, "agent", agent)
    dg.rollback("h", _kimi_snapshot())
    assert "restore" in seen


def test_c6_manual_rollback_leaves_a_matching_kimi_alone(monkeypatch):
    seen = []
    monkeypatch.setattr(dg, "agent", lambda _h, cmd, _a: seen.append(cmd) or _live())
    assert dg.rollback("h", _kimi_snapshot()) == []
    assert seen == ["verify"]


def test_c5_absent_kimi_is_still_removed(monkeypatch):
    seen = []
    monkeypatch.setattr(dg, "agent", lambda _h, cmd, arg: seen.append(cmd) or _proof(json.loads(arg)))
    assert dg.rollback("h", {"channels": {"kimi": {"state": "absent"}}}) == []
    assert seen == ["restore", "verify"]


@pytest.mark.parametrize("state", ["absent", "installed"])
@pytest.mark.parametrize("channels", [
    {}, {"claude": {"state": "installed"}}, {"kimi": None}, {"kimi": {"state": "undetermined"}}])
def test_r4_rollback_is_not_proven_by_a_report_without_the_channel(monkeypatch, state, channels):
    snap = _kimi_snapshot()
    snap["channels"]["kimi"]["state"] = state
    monkeypatch.setattr(dg, "agent", lambda *_a: {"ok": True, "problems": [], "channels": channels})
    assert any("схема" in p for p in dg.rollback("h", snap))


@pytest.mark.parametrize("channel", ["claude", "kimi"])
def test_r4_preflight_is_not_proven_by_a_report_without_the_channel(monkeypatch, channel):
    snap = {"channels": {"claude": dict(_CLAUDE_SNAP)}} if channel == "claude" else _kimi_snapshot()
    monkeypatch.setattr(dg, "expected_tree", lambda sha: {})
    monkeypatch.setattr(dg.g, "_trusted_git",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(dg, "agent", lambda *_a: _OK)
    assert "схема" in dg.check_rollback_target("h", snap)


def _same_release(host, **over):
    """На хосте уже стоит кандидат: снимок совпадает с выкатываемым релизом."""
    base = host.snapshot

    def snapshot(h, channels):
        snap = base(h, channels)
        snap["channels"]["kimi"].update({"tree": {"scripts/x.py": "100644 abc"},
                                         "zip_sha256": "0" * 64, **over})
        return snap

    return snapshot


def test_c4_kimi_already_on_the_candidate_is_verified_but_not_reinstalled(harness, monkeypatch):
    host = Host(monkeypatch, harness, kimi_version="9.9.9")
    harness.setattr(dg, "snapshot", _same_release(host))
    assert dg.main([]) == 0
    assert host.of("claude", "cli") and not host.of("kimi", "update")
    assert host.of("kimi", "verify")


def test_c4_rejected_release_stays_reachable_while_kimi_runs_it(harness, monkeypatch, capsys):
    host = Host(monkeypatch, harness, kimi_version="9.9.9")
    _publication(harness, False)
    harness.setattr(dg, "snapshot", _same_release(host))
    host.rules[("canary", "verify", "claude+kimi")] = {"ok": False, "channels": {}, "problems": [
        {"channel": "claude", "code": "tree", "text": "bad tree"}]}
    assert dg.main([]) == 2
    assert host.of("claude", "restore") and not host.of("kimi", "restore")
    assert host.drafts == [] and "остаётся публичным" in capsys.readouterr().err


@pytest.mark.parametrize("ok", [True, False])
def test_c4_nothing_to_update_keeps_the_previous_restore_target(harness, monkeypatch, capsys, ok):
    host = Host(monkeypatch, harness, kimi_version="9.9.9")
    harness.setattr(dg, "read_inventory", lambda: [{"id": "canary", "channels": ["kimi"]}])
    same = _same_release(host)

    def snapshot(h, channels):
        snap = same(h, channels)
        del snap["channels"]["claude"]
        return snap

    harness.setattr(dg, "snapshot", snapshot)
    if not ok:
        host.rules[("canary", "verify", "kimi")] = {"ok": False, "channels": {}, "problems": [
            {"channel": "kimi", "code": "smoke", "text": "x"}]}
    assert dg.main([]) == (0 if ok else 2)
    assert {c[1] for c in host.calls} == {"verify"}
    assert ("флот не тронут" in capsys.readouterr().err) is not ok
    assert not list(dg.STATE.glob("canary-*.json"))


def test_c4_untouched_canary_kimi_is_not_restored_when_the_next_host_fails(harness, monkeypatch):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"), kimi_version="9.9.9")
    _publication(harness, False)
    harness.setattr(dg, "snapshot", _same_release(host))
    host.rules[("vps", "verify", "claude+kimi")] = {"ok": False, "channels": {}, "problems": [
        {"channel": "claude", "code": "tree", "text": "bad tree"}]}
    host.rules[("canary", "verify", "kimi")] = {"error": "локальная сверка недоступна"}
    assert dg.main([]) == 2
    assert host.drafts == [] and not host.of("kimi", "restore")
    assert {c[0] for c in host.of("claude", "restore")} == {"canary", "vps"}


@pytest.mark.parametrize("error", [OSError("no gh"), UnicodeDecodeError("utf-8", b"x", 0, 1, "bad"),
                                   gr.ReleaseError("rc=1")])
def test_r3_failed_draft_marking_does_not_cancel_the_rollback(harness, monkeypatch, error):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    host.rules[("vps", "verify", "claude+kimi")] = {"ok": False, "channels": {}, "problems": [
        {"channel": "claude", "code": "tree", "text": "bad tree"}]}

    def boom(_artifact):
        raise error

    harness.setattr(dg.gr, "mark_release_draft", boom)
    assert dg.main([]) == 2
    assert {c[0] for c in host.of("claude", "restore")} == {"canary", "vps"}


@pytest.mark.parametrize("over", [
    {"tree": {"scripts/x.py": "100644 other"}}, {"zip_sha256": "1" * 64},
    {"source": "/local/gates"}, {"enabled": False}])
def test_c4_same_version_but_another_release_is_refused_before_mutation(harness, monkeypatch, over):
    host = Host(monkeypatch, harness, kimi_version="9.9.9")
    harness.setattr(dg, "snapshot", _same_release(host, **over))
    assert dg.main([]) == 2
    assert host.calls == []


@pytest.mark.parametrize("stage", ["update", "verify"])
def test_r1_unexpected_exception_still_rolls_back_the_cohort(harness, monkeypatch, stage):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    boom = UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")
    host.rules[("vps", "cli") if stage == "update" else ("vps", "verify")] = boom
    assert dg.main([]) == 2
    assert {c[0] for c in host.of("claude", "restore")} == {"canary", "vps"}


def test_r1_undecodable_cli_output_is_replaced(tmp_path):
    out = _REAL_ON_HOST("local", [sys.executable, "-c",
                                  "import sys; sys.stdout.buffer.write(b'ok \\xff')"])
    assert out.returncode == 0 and out.stdout.startswith("ok ")


def test_r2_failed_snapshot_write_rolls_back_only_previous_hosts(harness, monkeypatch):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    real = dg.os.replace

    def replace(src, dst):
        if "vps" in str(dst):
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(dg.os, "replace", replace)
    assert dg.main([]) == 2
    assert {c[0] for c in host.of("claude", "restore")} == {"canary"}
    assert not [c for c in host.calls if c[0] == "vps"]
    assert not list(dg.STATE.glob("vps-*.json"))


def test_r2_aborted_preflight_does_not_replace_the_restore_target(harness, monkeypatch):
    Host(monkeypatch, harness)
    harness.setattr(dg, "check_rollback_target", lambda *a: "цель не доказана")
    assert dg.main([]) == 2
    assert not list(dg.STATE.glob("canary-*.json"))


def test_r3_failed_restore_does_not_stop_other_channels_and_hosts(harness, monkeypatch, capsys):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    host.rules[("vps", "verify")] = {"ok": False, "channels": {}, "problems": [
        {"channel": "claude", "code": "smoke", "text": "x"}]}
    host.rules[("canary", "restore", "claude")] = ValueError("boom api_key=sk-ant-abcdefghijklmnopqrstuvwx")
    assert dg.main([]) == 2
    assert host.of("kimi", "restore") and {c[0] for c in host.of("claude", "restore")} == {"canary", "vps"}
    err = capsys.readouterr().err
    assert "canary/claude: restore: ValueError: boom" in err and "sk-ant-abc" not in err


@pytest.fixture
def stop_signals():
    """Известные обработчики: у фонового процесса SIGINT унаследован игнорируемым."""
    def handler(signum, _frame):
        raise AssertionError(f"сигнал {signum} прошёл мимо драйвера")

    old = {s: signal.signal(s, handler) for s in dg._STOP_SIGNALS}
    yield handler
    for s, prev in old.items():
        signal.signal(s, prev)


def test_r1_ignored_signal_stays_ignored(stop_signals):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)                                # nohup
    assert signal.SIGHUP not in dg._on_stop(dg._interrupt)
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN


@pytest.mark.parametrize("sig", ["SIGINT", "SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("where", ["update", "verify", "between", "draft", "rollback"])
def test_r1_stop_signal_anywhere_rolls_back_the_whole_cohort(harness, monkeypatch, stop_signals,
                                                             where, sig):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    before = [stop_signals] * len(dg._STOP_SIGNALS)
    sent = []

    def stop(*_a):
        sent.append(sig)
        signal.raise_signal(getattr(signal, sig))
        return _OK

    if where == "update":
        host.rules[("vps", "update", "kimi")] = stop
    elif where == "verify":
        host.rules[("vps", "verify", "claude+kimi")] = stop
    elif where == "between":                   # между хостами, при выводе прогресса
        monkeypatch.setattr(dg, "print", lambda text, **kw:
                            stop() if "хост 2/2" in text else None, raising=False)
    else:
        host.rules[("vps", "verify", "claude+kimi")] = {"ok": False, "channels": {}, "problems": [
            {"channel": "claude", "code": "tree", "text": "bad tree"}]}
        if where == "draft":
            harness.setattr(dg.gr, "mark_release_draft", stop)
        else:
            host.rules[("canary", "restore", "claude")] = stop
    assert dg.main([]) == 2 and sent
    mutated = {"canary"} if where == "between" else {"canary", "vps"}
    assert {c[0] for c in host.of("claude", "restore")} == mutated
    assert [signal.getsignal(s) for s in dg._STOP_SIGNALS] == before


def test_r3_closed_terminal_does_not_stop_the_rollback(harness, monkeypatch):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    host.rules[("vps", "cli")] = 1

    def closed(_text, **kw):
        if kw.get("file") is sys.stderr:
            raise BrokenPipeError

    monkeypatch.setattr(dg, "print", closed, raising=False)
    assert dg.main([]) == 2
    assert {c[0] for c in host.of("claude", "restore")} == {"canary", "vps"}


@pytest.mark.parametrize("crash", [SystemExit(1), ValueError("x")])
def test_r3_crash_of_one_host_rollback_does_not_stop_the_next(harness, monkeypatch, crash):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    host.rules[("vps", "cli")] = 1
    rolled = []

    def rollback(h, _snap):
        rolled.append(h)
        if h == "canary":
            raise crash
        return []

    harness.setattr(dg, "rollback", rollback)
    assert dg.main([]) == 2 and rolled == ["canary", "vps"]


@pytest.mark.parametrize("channels", [
    None, {}, {"claude": {"state": "installed"}}, {"claude": {"state": "installed"}, "kimi": None},
    {"claude": {"state": "installed"}, "kimi": {}},
    {"claude": {"state": "installed", "registry": "/r"}, "kimi": {"state": "installed", "kimi_home": "/k"},
     "codex": {"state": "absent", "codex_home": "/c"}},
    {"claude": {"state": "installed", "registry": "/r"}, "kimi": {"state": "absent"}},
    {"claude": {"state": "absent"}, "kimi": {"state": "absent", "kimi_home": "/k"}},
    {"claude": {"state": "installed", "registry": "/r"}, "kimi": {"state": "иное", "kimi_home": "/k"}}])
def test_r4_snapshot_must_name_exactly_the_requested_channels(monkeypatch, channels):
    monkeypatch.setattr(dg, "agent", lambda *_a: {"channels": channels})
    with pytest.raises(dg.DeployAbort, match="схема"):
        dg.snapshot("h", ["claude", "kimi"])


def test_r4_complete_snapshot_is_accepted(monkeypatch):
    infos = {"claude": {**_CLAUDE_SNAP, "registry": "/r"}, "kimi": {"state": "absent", "kimi_home": "/k"},
             "codex": {"state": "undetermined", "why": "нет CLI"}}
    monkeypatch.setattr(dg, "agent", lambda *_a: {"channels": infos})
    assert dg.snapshot("h", ["claude", "codex", "kimi"])["channels"] == infos


def test_r4_restore_addresses_match_what_restore_actually_requires():
    """Таблица адресов не должна разойтись с `cmd_restore`: без адреса он обязан отвечать no-target."""
    for (ch, state), key in dg._RESTORE_ADDRESS.items():
        snap = {"state": state, **dict.fromkeys(
            ("registry", "toplevel", "codex_home", "kimi_home"), "/нет/такого"), key: ""}
        out = dv.cmd_restore(json.dumps({"channel": ch, "snapshot": snap}))
        assert [p["code"] for p in out["problems"]] == ["no-target"], (ch, state, key)


def test_r5_failed_promotion_leaves_a_record_and_asks_for_a_retry(harness, monkeypatch, capsys):
    host = Host(monkeypatch, harness)

    def fails(_artifact):
        raise gr.ReleaseError("rc=1")

    harness.setattr(dg.gr, "mark_release_latest", fails)
    assert dg.main([]) == 4
    assert not host.of("claude", "restore") and not (dg.STATE / "stable").exists()
    assert json.loads((dg.STATE / "pending").read_text())["status"] == "installed"
    assert "Повтори make deploy" in capsys.readouterr().err


def _fleet(monkeypatch, harness, trees=None):
    """Хост с claude и codex, где `update` действительно меняет то, что вернёт следующий снимок."""
    host = Host(monkeypatch, harness)
    new = dg.pinned_identity()
    live = {"claude": dict(_CLAUDE_SNAP), "codex": {**_CLAUDE_SNAP, "version": "1.0.0+codex"}}
    ticks = iter(range(10, 60))
    harness.setattr(dg, "read_inventory", lambda: [{"id": "canary", "channels": ["claude", "codex"]}])
    harness.setattr(dg, "expected_tree", lambda sha: (trees or {}).get(sha) or (
        new["tree"] if sha == new["sha"] else {"x": "old"}))
    harness.setattr(dg, "snapshot", lambda h, _c: {
        "host": h, "ts": f"2026-01-01T00:00:{next(ticks)}+00:00", "channels": json.loads(json.dumps(live))})

    def cli(name, argv, *_a):
        ch = argv[0]
        host.calls.append((name, "cli", ch))
        live[ch].update(version=new["version"][ch], sha=new["sha"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dg, "on_host", cli)
    return host, live


def _no_latest(_artifact):
    raise gr.ReleaseError("rc=1")


def test_r5_repeated_deploy_keeps_the_original_restore_target(harness, monkeypatch):
    host, _live_now = _fleet(monkeypatch, harness)
    harness.setattr(dg, "activation", lambda *_a: {"complete": False})
    assert dg.main([]) == 4
    first = len(host.of("claude", "cli"))
    assert first and dg.main([]) == 4
    harness.setattr(dg, "activation", lambda *_a: {"complete": True})
    assert dg.main([]) == 0
    assert len(host.of("claude", "cli")) == first and len(list(dg.STATE.glob("canary-*.json"))) == 1
    restored = []
    harness.setattr(dg, "_git_out", lambda *_a: "s" * 40)
    harness.setattr(dg, "rollback", lambda _h, snap: restored.append(snap) or [])
    assert dg.main(["--restore", "canary"]) == 0
    assert {i["sha"] for i in restored[0]["channels"].values()} == {"o" * 40}


def test_r6_an_unresolved_rollout_blocks_the_next_one_until_restore(harness, monkeypatch, capsys):
    """Claude обновлён, откат не удался: повтор потерял бы A, поэтому сначала gates-restore."""
    host, live = _fleet(monkeypatch, harness)
    real = dg.on_host

    def broken(name, argv, *a):
        if argv[0] == "codex":
            raise RuntimeError("обрыв")
        return real(name, argv, *a)

    monkeypatch.setattr(dg, "on_host", broken)
    host.rules[("canary", "restore")] = {"error": "хост недоступен"}
    harness.setattr(dg, "_git_out", lambda *_a: "s" * 40)
    assert dg.main([]) == 2 and live["claude"]["sha"] == "s" * 40
    monkeypatch.setattr(dg, "on_host", real)
    host.calls.clear()
    with pytest.raises(SystemExit):
        dg.main([])
    assert host.calls == [] and "make gates-restore HOST=canary" in capsys.readouterr().err
    assert dg.main(["--restore", "canary"]) == 1 and dg._restore_record("canary")["unresolved"]
    host.rules.clear()
    assert dg.main(["--restore", "canary"]) == 0
    assert host.of("claude", "restore") and host.of("codex", "restore")
    assert dg.main([]) == 0


@pytest.mark.parametrize("outcome", ["installed", "rolled-back", "unchanged"])
def test_r6_a_proven_outcome_leaves_no_mark(harness, monkeypatch, outcome):
    host = Host(monkeypatch, harness)
    seen = []
    harness.setattr(dg, "_channels_to_update", lambda *_a: ["kimi"])

    def update(spec):
        seen.append(dg._restore_record("canary")["unresolved"])
        return {"ok": False, "mutated": False, "problems": [{"code": "download", "text": "x"}]} \
            if outcome == "unchanged" else _OK

    host.rules[("canary", "update", "kimi")] = update
    if outcome == "rolled-back":
        host.rules[("canary", "verify", "claude+kimi")] = {"ok": False, "channels": {}, "problems": [
            {"channel": "kimi", "code": "smoke", "text": "x"}]}
    assert dg.main([]) == (0 if outcome == "installed" else 2)
    assert seen == [True] and not dg._restore_record("canary")["unresolved"]


def test_r6_a_partial_manual_restore_blocks_the_next_rollout(harness, monkeypatch):
    host, _live_now = _fleet(monkeypatch, harness)
    harness.setattr(dg, "_git_out", lambda *_a: "s" * 40)
    assert dg.main([]) == 0
    host.rules[("canary", "restore", "codex")] = {"error": "обрыв"}
    assert dg.main(["--restore", "canary"]) == 1
    with pytest.raises(SystemExit):
        dg.main([])
    host.rules.clear()
    host.calls.clear()
    assert dg.main(["--restore", "canary"]) == 0
    assert host.of("claude", "restore") and host.of("codex", "restore")


_A, _B = "canary-2027.json", "canary-2026.json"


def _record(snapshot, unresolved=True, previous=None):
    return {"snapshot": snapshot, "unresolved": unresolved, "previous": previous}


@pytest.mark.parametrize("record,restored,after", [
    (_record(_B, True, _A), "B", _A), (_record(_B, False, _B), "B", _B), (None, "A", _A),
    (_record("vps-2026.json"), None, None), (_record("../" + _B), None, None), (_record(None), None, None),
    (_record(_B, True, "vps-2026.json"), None, None), (_record(_B, "да"), None, None), ({}, None, None),
    ([], None, None)])
def test_r6_restore_takes_exactly_the_recorded_snapshot(harness, record, restored, after):
    """Часы перевели назад: снимок оборванной выкатки (B) сортируется раньше прошлого (A)."""
    for name, host, version in ((_A, "canary", "A"), (_B, "canary", "B"), ("vps-2026.json", "vps", "C")):
        dg._write_state(name, {"host": host, "channels": {}, "v": version})
    if record is not None:
        dg._write_state("canary.target", record)
    before = (dg.STATE / "canary.target").read_text() if record is not None else None
    got = []
    harness.setattr(dg, "_git_out", lambda *_a: "s" * 40)
    harness.setattr(dg, "rollback", lambda _h, snap: got.append(snap["v"]) or [])
    if restored is None:
        with pytest.raises(SystemExit):
            dg.main(["--restore", "canary"])
        assert got == [] and (dg.STATE / "canary.target").read_text() == before
    else:
        assert dg.main(["--restore", "canary"]) == 0 and got == [restored]
        assert {k: v for k, v in dg._restore_record("canary").items() if k != "ts"} == _record(after, False, after)


@pytest.mark.parametrize("failure", ["record", "update", "verify", "rollback"])
def test_r6_a_failed_rollout_keeps_the_previous_target(harness, monkeypatch, failure):
    """A → B удалась, B → C нет: `gates-restore` по-прежнему возвращает A, а не стоящую B."""
    host, live = _fleet(monkeypatch, harness)
    assert dg.main([]) == 0
    first = dg._restore_record("canary")["snapshot"]
    for info in live.values():                                            # хост на B, выкатываем C
        info.update(version="5.0.0", sha="b" * 40)
    real = dg._write_state
    if failure == "record":
        def write(name, record):
            if name.endswith(".target") and record["unresolved"]:
                raise OSError("диск полон")
            real(name, record)
        harness.setattr(dg, "_write_state", write)
    elif failure == "update":
        harness.setattr(dg, "update", lambda *_a: (_ for _ in ()).throw(dg.DeployAbort("x", mutated=False)))
    else:
        host.rules[("canary", "verify", "claude+codex")] = {"ok": False, "channels": {}, "problems": [
            {"channel": "codex", "code": "smoke", "text": "x"}]}
        harness.setattr(dg, "rollback", lambda *_a: ["обрыв"] if failure == "rollback" else [])
    assert dg.main([]) == 2
    harness.setattr(dg, "_write_state", real)
    if failure == "rollback":                                             # вернуть B руками
        harness.setattr(dg, "_git_out", lambda *_a: "s" * 40)
        harness.setattr(dg, "rollback", lambda *_a: [])
        assert dg._restore_record("canary")["snapshot"] != first and dg.main(["--restore", "canary"]) == 0
    assert len(list(dg.STATE.glob("canary-*.json"))) == 2
    record = dg._restore_record("canary")
    assert record["snapshot"] == first and record["unresolved"] is False


@pytest.mark.parametrize("step", [2, 4, 6])
def test_r6_no_mutation_until_the_record_is_durable(harness, monkeypatch, step):
    """Прежняя цель, снимок, открытая запись: каталог не синхронизирован — `update` не вызывается."""
    host, _live_now = _fleet(monkeypatch, harness)
    monkeypatch.setattr(dg, "_make_state", lambda: dg.STATE.mkdir(parents=True, exist_ok=True))
    real, kinds = os.fsync, []

    def fsync(fd):
        kinds.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        if len(kinds) == step:
            raise OSError("диск")
        real(fd)

    monkeypatch.setattr(dg.os, "fsync", fsync)
    assert dg.main([]) == 2 and not host.of("claude", "cli")
    assert kinds[:step] == [False, True] * (step // 2)


def test_r6_state_directories_are_durable_even_after_a_failed_start(harness, monkeypatch, tmp_path):
    monkeypatch.setattr(dg, "STATE", tmp_path / "a" / "b")
    monkeypatch.setattr(dg, "LOCK", tmp_path / "a" / "b" / "lock")
    host, _live_now = _fleet(monkeypatch, harness)
    synced = []

    def broken(path):
        raise OSError("диск")

    monkeypatch.setattr(dg, "_sync_dir", broken)
    with pytest.raises(OSError):
        dg.main([])
    assert not host.of("claude", "cli") and dg.STATE.is_dir()
    monkeypatch.setattr(dg, "_sync_dir", synced.append)          # каталоги уже видны, но не устойчивы
    assert dg.main([]) == 0
    assert synced[:2] == [tmp_path / "a", tmp_path]
    assert all(p.stat().st_uid == os.getuid() for p in synced)


@pytest.mark.parametrize("complete,code", [(True, 0), (False, 4)])
def test_r5_an_unwritten_record_does_not_roll_back_a_verified_fleet(harness, monkeypatch, capsys,
                                                                   complete, code):
    host, _live_now = _fleet(monkeypatch, harness)
    harness.setattr(dg, "activation", lambda *_a: {"complete": complete})
    real, failed = dg._write_state, []

    def write(name, record):
        if name == "pending" and not failed:
            failed.append(name)
            raise OSError("диск")
        real(name, record)

    harness.setattr(dg, "_write_state", write)
    assert dg.main([]) == code and not host.of("claude", "restore")
    assert "но не записан" in capsys.readouterr().err
    assert (dg.STATE / ("stable" if complete else "pending")).exists()
    assert dg._restore_record("canary")["unresolved"] is False


@pytest.mark.parametrize("legacy", ["canary-2025.json", None])
def test_r6_a_crash_before_the_record_keeps_the_legacy_target(harness, monkeypatch, legacy):
    """Первая выкатка после старого формата: обрыв между снимком и записью цели."""
    host, _live_now = _fleet(monkeypatch, harness)
    if legacy:
        dg._write_state(legacy, {"host": "canary", "channels": {}})
    real = dg._set_target

    def killed(name, snapshot_name, *, unresolved, **kw):
        if unresolved:
            raise KeyboardInterrupt
        real(name, snapshot_name, unresolved=unresolved, **kw)

    harness.setattr(dg, "_set_target", killed)
    assert dg.main([]) == 2 and not host.of("claude", "cli")
    assert len(list(dg.STATE.glob("canary-2026*.json"))) == 1
    assert dg._restore_record("canary")["snapshot"] == legacy


@pytest.mark.parametrize("ok", [True, False])
def test_r6_an_outcome_that_cannot_be_recorded_changes_nothing_else(harness, monkeypatch, capsys, ok):
    host = Host(monkeypatch, harness, hosts=("canary", "vps"))
    real = dg._write_state

    def write(name, record):
        if name.endswith(".target") and dg._restore_record(name[:-7])["unresolved"]:   # завершение
            raise OSError("диск полон")
        real(name, record)

    harness.setattr(dg, "_write_state", write)
    if not ok:
        host.rules[("vps", "verify", "claude+kimi")] = {"ok": False, "channels": {}, "problems": [
            {"channel": "kimi", "code": "smoke", "text": "x"}]}
    assert dg.main([]) == (0 if ok else 2)
    assert {c[0] for c in host.of("claude", "restore")} == (set() if ok else {"canary", "vps"})
    assert "завершение не записано" in capsys.readouterr().err
    assert dg._restore_record("canary")["unresolved"]


@pytest.mark.parametrize("ok", [True, False])
def test_r7_no_release_without_kimi_in_the_rollout(harness, monkeypatch, capsys, ok):
    """Публичный ZIP с непроверенным хуком Kimi достался бы любому, кто ставит его по инструкции."""
    host, _live_now = _fleet(monkeypatch, harness)
    touched = []
    for name in ("build_release_artifact", "publish_release", "mark_release_latest", "mark_release_draft"):
        harness.setattr(dg.gr, name, lambda *_a, _n=name: touched.append(_n))
    harness.setattr(dg, "build_and_publish", lambda _pin: touched.append("publish"))
    if not ok:
        host.rules[("canary", "verify", "claude+codex")] = {"ok": False, "channels": {}, "problems": [
            {"channel": "codex", "code": "tree", "text": "x"}]}
    assert dg.main([]) == (0 if ok else 2) and touched == []
    assert "остаётся публичным" not in capsys.readouterr().err
    if ok:
        assert json.loads((dg.STATE / "stable").read_text())["release"] is None


def test_r5_only_the_outdated_channel_is_updated_and_rolled_back(harness, monkeypatch):
    host, live = _fleet(monkeypatch, harness)
    live["claude"].update(version="9.9.9", sha="s" * 40)
    host.rules[("canary", "verify", "claude+codex")] = {"ok": False, "channels": {}, "problems": [
        {"channel": "codex", "code": "smoke", "text": "x"}]}
    assert dg.main([]) == 2
    assert not host.of("claude", "cli") and host.of("codex", "cli")
    assert not host.of("claude", "restore") and host.of("codex", "restore")
    host.calls.clear()
    live["codex"].update(version="1.0.0+codex", sha="o" * 40)
    host.rules.clear()
    harness.setattr(dg, "_git_out", lambda *_a: "s" * 40)
    assert dg.main([]) == 0 and dg.main(["--restore", "canary"]) == 0
    assert not host.of("claude", "restore") and host.of("codex", "restore")


def test_r5_a_stop_right_after_the_record_does_not_roll_back(harness, monkeypatch, stop_signals):
    host = Host(monkeypatch, harness)
    real = dg.os.replace

    def replace(src, dst):
        real(src, dst)
        if str(dst).endswith("pending"):
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(dg.os, "replace", replace)
    assert dg.main([]) == 0
    assert not host.of("claude", "restore")
    assert signal.getsignal(signal.SIGINT) is stop_signals


@pytest.mark.parametrize("same_tree", [True, False])
def test_r5_the_candidate_is_recognised_by_its_tree(harness, monkeypatch, same_tree):
    """Коммит без правок поставки меняет sha, но не дерево; та же версия с другим деревом — не кандидат."""
    tree = dg.pinned_identity()["tree"] if same_tree else {"x": "other"}
    host, live = _fleet(monkeypatch, harness, trees={"d" * 40: tree})
    live["claude"].update(version="9.9.9", sha="d" * 40)
    assert dg.main([]) == 0
    assert bool(host.of("claude", "cli")) is not same_tree


@pytest.mark.parametrize("name", ["write", "replace"])
def test_r5_failed_second_record_keeps_the_first(harness, monkeypatch, capsys, name):
    Host(monkeypatch, harness)
    monkeypatch.setattr(dg, "_make_state", lambda: dg.STATE.mkdir(parents=True, exist_ok=True))
    harness.setattr(dg.gr, "mark_release_latest", _no_latest)
    real, seen = dg.os.fsync if name == "write" else dg.os.replace, []

    def second_fails(*args):
        if name == "write" or str(args[1]).endswith("pending"):
            seen.append(args)
            if len(seen) == (11 if name == "write" else 2):       # шестая запись; на каждую два fsync
                raise OSError("диск полон")
        return real(*args)

    monkeypatch.setattr(dg.os, "fsync" if name == "write" else "replace", second_fails)
    assert dg.main([]) == 4
    record = json.loads((dg.STATE / "pending").read_text())
    assert record["status"] == "installed" and "activation" not in record
    assert "сведения об активации не записаны" in capsys.readouterr().err


def test_r5_interrupted_finalization_leaves_a_record(harness, monkeypatch):
    Host(monkeypatch, harness)
    harness.setattr(dg.gr, "mark_release_latest", lambda _a: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        dg.main([])
    except KeyboardInterrupt:
        pass
    assert json.loads((dg.STATE / "pending").read_text())["status"] == "installed"


@pytest.fixture()
def kimi_home(tmp_path):
    """Установка Kimi в поддельном HOME. Меняется ровно одно — точка home, вычисляемая через
    getpwuid; манифест, пины digest, native_hook, resolver и гейт настоящие."""
    home = tmp_path / "home"
    root = home / ".kimi-code/plugins/managed/gates"
    shutil.copytree(ROOT / "plugins/gates", root, ignore=shutil.ignore_patterns("__pycache__"))
    boot = home / ".local/lib/claude-gates"
    boot.mkdir(parents=True)
    expr, here = "pwd.getpwuid(os.getuid()).pw_dir", json.dumps(str(home))
    pin = lambda text: hashlib.sha256(text.encode()).hexdigest()
    resolver_path = root / "templates/githooks/kimi_install.py"
    resolver = resolver_path.read_text()
    old_boot, old_native = pin(resolver), pin((root / "scripts/native_hook.py").read_text())
    resolver = resolver.replace(f"Path({expr})", f"Path({here})").replace(
        expr, here.replace('"', '\\"'))
    native = (root / "scripts/native_hook.py").read_text().replace(expr, here).replace(
        old_boot, pin(resolver))
    manifest_path = root / ".kimi-plugin/plugin.json"
    manifest = json.loads(manifest_path.read_text())
    for hook in manifest["hooks"]:
        hook["command"] = hook["command"].replace(expr, here).replace(old_native, pin(native))
    manifest_path.write_text(json.dumps(manifest))
    (root / "scripts/native_hook.py").write_text(native)
    resolver_path.write_text(resolver)
    (boot / "kimi_install.py").write_text(resolver)
    (boot / "native_hook.py").write_text(native)
    (home / ".kimi-code/plugins/installed.json").write_text(json.dumps({"version": 1, "plugins": [
        {"id": "gates", "root": str(root), "enabled": True, "state": "ok"}]}))
    for path in (home, *home.rglob("*")):
        path.chmod(path.stat().st_mode & ~0o022)
    return home


@pytest.mark.xfail(strict=True, reason="хук Kimi сломан: docs/2026-12-30-kimi-hook-payload-design.md; "
                                       "исправление обязано вернуть kimi в deploy-hosts.yaml")
def test_kimi_smoke_passes_on_a_healthy_chain(kimi_home):
    assert dv.smoke_kimi_hook(kimi_home / ".kimi-code/plugins/managed/gates") is None


def test_kimi_smoke_refuses_to_certify_the_current_broken_hook(kimi_home):
    assert "docs/x.md: rc=2" in dv.smoke_kimi_hook(kimi_home / ".kimi-code/plugins/managed/gates")


@pytest.mark.parametrize("damage", ["no-bootstrap", "tampered-hook", "tampered-resolver", "disabled",
                                    "no-op-hook", "no-hook"])
def test_kimi_smoke_catches_a_broken_native_chain(kimi_home, damage):
    root = kimi_home / ".kimi-code/plugins/managed/gates"
    boot = kimi_home / ".local/lib/claude-gates"
    manifest = root / ".kimi-plugin/plugin.json"
    if damage == "no-bootstrap":
        shutil.rmtree(boot)
    elif damage == "tampered-hook":
        (boot / "native_hook.py").write_text("raise SystemExit(0)\n")
    elif damage == "tampered-resolver":
        (boot / "kimi_install.py").write_text("raise SystemExit(0)\n")
    elif damage == "disabled":
        registry = kimi_home / ".kimi-code/plugins/installed.json"
        registry.write_text(registry.read_text().replace("true", "false"))
    else:
        data = json.loads(manifest.read_text())
        if damage == "no-op-hook":
            data["hooks"][0]["command"] = "/usr/bin/true codex_review_gate.py gate-edit"
        else:
            data["hooks"] = data["hooks"][1:]
        manifest.write_text(json.dumps(data))
    why = dv.smoke_kimi_hook(root)
    assert why and ("app/x.py" if damage == "no-op-hook" else
                    "0 хуков" if damage == "no-hook" else "docs/x.md") in why


@pytest.mark.parametrize("channel,enabled,runs", [("kimi", True, 1), ("kimi", False, 0), ("claude", True, 0)])
def test_kimi_smoke_runs_only_for_an_enabled_kimi(install, monkeypatch, channel, enabled, runs):
    ran = []
    monkeypatch.setattr(dv, "SMOKES", ())
    monkeypatch.setattr(dv, "KIMI_SMOKES", (lambda _root: ran.append(1) or "сломан",))
    monkeypatch.setattr(dv, "installed", lambda _ch: {
        "state": "installed", "version": "1", "path": str(install), "enabled": enabled,
        "commandCount": 5, "hookCount": 3})
    report = dv.cmd_verify(json.dumps({"channels": {channel: {"version": "1", "checks": ["smoke"]}}}))
    assert len(ran) == runs and report["ok"] is (runs == 0)
