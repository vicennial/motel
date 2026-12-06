"""Run pooled cabin commands on a trusted controller Unix account over OpenSSH."""

from __future__ import annotations

import re
import shlex
import subprocess

from motel.cabins.errors import Fail, Usage

SSH = (
    "/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
    "-o", "PermitLocalCommand=no", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
)
# These are OpenSSH Host aliases. The operator sets HostName, User and the pinned host key.
HOST_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
STAGING_PATH = re.compile(r"/tmp/motel-pool\.[A-Za-z0-9]{10}")
HINT = "check the controller's OpenSSH alias and run motel cabin pool ls there"


def _ssh(alias: str, *argv: str) -> list[str]:
    return [*SSH, "--", alias, shlex.join(argv)]


def _result(returncode: int) -> int:
    if returncode == 255:
        raise Fail("SSH connection to the cabin controller failed", HINT)
    # Popen reports signals as negative exit codes.
    return 128 - returncode if returncode < 0 else returncode


def controller_pool(cli, alias: str, args, files=None) -> int:
    """Forward a pooled run, list or drain via an explicitly selected SSH alias."""
    if not HOST_ALIAS.fullmatch(alias):
        raise Usage("controller must be an OpenSSH Host alias")
    if args.verb == "run":
        if not args.pool or not args.command or args.cabin or args.keep or args.task:
            raise Usage("--controller requires run --pool NAME -- CMD (omit --task, --cabin and --keep)")
    # Rebuild parsed options so a controller invocation cannot recurse, and preserve command argv verbatim.
    forwarded = ["motel", "cabin"]
    if args.verb == "pool":
        forwarded.extend(["pool", args.pool_verb])
        if args.pool_name:
            forwarded.append(args.pool_name)
        if args.json:
            forwarded.append("--json")
        return _result(cli._run_transport(_ssh(alias, *forwarded)).returncode)

    forwarded.extend(["run", "--pool", args.pool, "--exclusive"])
    for option, value in (("--type", args.server_type), ("--for", args.ttl), ("--disk", args.disk),
                          ("--image", args.image)):
        if value is not None:
            forwarded.append(f"{option}={value}")
    if args.json:
        forwarded.append("--json")
    forwarded.extend(["--", *args.command])
    if not files:
        raise Usage("the controller needs a Git worktree with at least one file")
    manifest = b"".join(name.encode("utf-8", "surrogateescape") + b"\0" for name in files)
    setup = cli.runner(_ssh(alias, "mktemp", "-d", "/tmp/motel-pool.XXXXXXXXXX"),
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=False)
    directory = (setup.stdout or b"").decode("ascii", errors="replace").strip()
    if setup.returncode or not STAGING_PATH.fullmatch(directory):
        raise Fail("could not create a private staging directory on the controller", HINT)
    try:
        # --files-from with -a does not recurse into listed directory entries.
        rsync = ["/usr/bin/rsync", "-a", "--safe-links", "--from0", "--files-from=-",
                 "-e", shlex.join(SSH), "./", f"{alias}:{directory}/"]
        if cli._run_transport(rsync, input=manifest, cwd=cli.cwd).returncode:
            raise Fail("could not sync the worktree to the controller", HINT)
        # Reconstruct the transferred file inventory without inheriting the controller's Git filters,
        # global ignores, or templates. Every received file was selected on the source machine.
        remote = (
            'cd "$1" && '
            'export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null && '
            'git init -q --template= && git add -f -A && shift && exec "$@"'
        )
        return _result(cli._run_transport(_ssh(alias, "sh", "-c", remote, "motel-controller",
                                              directory, *forwarded)).returncode)
    finally:
        try:
            cleanup = cli._run_transport(_ssh(alias, "rm", "-rf", "--", directory))
            if cleanup.returncode:
                cli.say(f"controller staging cleanup failed for {directory}")
        except OSError:
            cli.say(f"controller staging cleanup failed for {directory}")
