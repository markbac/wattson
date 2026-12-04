import json
import subprocess
import sys

from wattson import __version__, version

SHA = "0bbe3ad" + "a" * 33


def test_commit_is_read_from_head_a_branch_or_packed_refs(tmp_path):
    assert version.commit_of(tmp_path) is None
    (tmp_path / "HEAD").write_text(SHA + "\n")
    assert version.commit_of(tmp_path) == SHA
    (tmp_path / "HEAD").write_text("ref: refs/heads/main\n")
    assert version.commit_of(tmp_path) is None
    (tmp_path / "packed-refs").write_text(f"# pack-refs\n{'b' * 40} refs/heads/not/main\n{SHA} refs/heads/main\n")
    assert version.commit_of(tmp_path) == SHA
    branch = tmp_path / "refs" / "heads" / "main"
    branch.parent.mkdir(parents=True)
    branch.write_text("c" * 40 + "\n")
    assert version.commit_of(tmp_path) == "c" * 40


def test_build_record_round_trip(tmp_path):
    (tmp_path / "HEAD").write_text(SHA)
    record = tmp_path / "_build.json"
    subprocess.run([sys.executable, "-m", "wattson.version", str(tmp_path), str(record)], check=True)
    a = version.about(record)
    assert (a["version"], a["commit"]) == (__version__, "0bbe3ad")
    assert a["url"].endswith("/commit/" + SHA) and a["built"].endswith("+00:00")


def test_lines(monkeypatch):
    monkeypatch.setattr(version, "about", lambda: {"version": "1.2.3", "commit": None, "built": None})
    assert (version.short(), version.line()) == ("1.2.3", "Wattson 1.2.3")
    built = {"version": "1.2.3", "commit": "0bbe3ad", "built": "2026-12-04T15:40:07+00:00"}
    monkeypatch.setattr(version, "about", lambda: built)
    assert version.line() == "Wattson 1.2.3 (0bbe3ad), built 2026-12-04 15:40 UTC"


def test_without_a_record_only_the_version_is_known(tmp_path):
    missing = version.about(tmp_path / "none.json")
    assert missing == {"version": __version__, "commit": None, "url": None, "built": None}
    (tmp_path / "bad.json").write_text(json.dumps({}))
    assert version.about(tmp_path / "bad.json")["commit"] is None
