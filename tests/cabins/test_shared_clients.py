"""Shared pool client transport without a real SSH server or cloud account."""

import io
import json
import shlex
import subprocess

from motel.cabins import cli
from motel.cabins.pool import exclusive_pool
from motel.cabins.shared import SSH


def invoke(tmp_path, argv, runner):
    out, err = io.StringIO(), io.StringIO()
    rc = cli.main(argv, cwd=str(tmp_path), root=str(tmp_path / "cabins"), runner=runner, out=out, err=err)
    return rc, out.getvalue(), err.getvalue()


def test_mac_run_uploads_git_manifest_and_forwards_command_safely(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[0] == "git":
            output = b"src/a b.txt\0--option.txt\0"
        elif argv[:len(SSH)] == list(SSH) and argv[-1].startswith("mktemp "):
            output = b"/tmp/motel-pool.aB01234567\n"
        else:
            output = b""
        return subprocess.CompletedProcess(argv, 17 if "exec" in argv[-1] else 0, stdout=output)

    for name in ("src/a b.txt", "--option.txt"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    payload = 'literal ; $(touch /tmp/example) "\''
    argv = ["run", "--pool", "ci", "--controller", "cabin-controller", "--for", "1h",
            "--json", "--", "printf", "%s", payload]
    assert invoke(tmp_path, argv, runner)[0] == 17
    git, setup, sync, run, cleanup = calls
    assert git[0][0] == "git"
    assert setup[0][-2] == "cabin-controller"
    assert sync[1]["input"] == b"src/a b.txt\0--option.txt\0"
    assert "--safe-links" in sync[0]
    assert shlex.split(run[0][-1])[5:] == [
        "motel", "cabin", "run", "--pool", "ci", "--exclusive", "--for=1h",
        "--json", "--", "printf", "%s", payload,
    ]
    assert shlex.split(cleanup[0][-1]) == ["rm", "-rf", "--", "/tmp/motel-pool.aB01234567"]


def test_controller_status_transport_and_unreachable_fail_closed(tmp_path):
    calls = []

    def disconnected(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 255)

    rc, out, _ = invoke(tmp_path, ["pool", "ls", "--controller", "cabin-controller", "ci", "--json"], disconnected)
    assert rc == 5
    assert "SSH connection" in json.loads(out)["error"]
    assert calls == [[*SSH, "--", "cabin-controller", "motel cabin pool ls ci --json"]]


def test_invalid_alias_cannot_be_used_as_ssh_option(tmp_path):
    def never(*args, **kwargs):
        raise AssertionError("ran a command for an invalid alias")

    rc, out, _ = invoke(tmp_path, ["pool", "ls", "--controller=-oProbe", "--json"], never)
    assert rc == 2
    assert "Host alias" in json.loads(out)["error"]


def test_invalid_remote_stage_path_stops_before_upload(tmp_path):
    (tmp_path / "file").touch()
    calls = []

    def bad_stage(argv, **kwargs):
        calls.append(argv)
        response = b"file\0" if argv[0] == "git" else b"/etc\n"
        return subprocess.CompletedProcess(argv, 0, stdout=response)

    rc, out, _ = invoke(tmp_path, ["run", "--pool", "ci", "--controller", "cabin-controller",
                                  "--json", "--", "true"], bad_stage)
    assert rc == 5
    assert "private staging" in json.loads(out)["error"]
    assert len(calls) == 2


def test_exclusive_pool_refuses_second_submission_before_desk(tmp_path):
    def never(*args, **kwargs):
        raise AssertionError("busy pool attempted to allocate")

    with exclusive_pool(str(tmp_path / "pools"), "ci"):
        rc, out, _ = invoke(tmp_path, ["run", "--pool", "ci", "--exclusive", "--json", "--", "true"], never)
    assert rc == 4
    assert "already running" in json.loads(out)["error"]
