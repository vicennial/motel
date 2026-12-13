"""Operator-defined cabin recipes, using the same controller, image API and ssh fakes as tour bakes."""

import io
import json
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cabin_fakes import World, fake_keygen, make_config, pubkey
from test_desk import TOML, Env
from test_pool import PoolRunner, Proc, run_cli

from helpers import BASE_TOML, Fixture
from motel import installer
from motel.cabins import cli, desk
from motel.cabins.config import BakeRecipe, CabinPaths, load_cleanup_config, parse_section
from motel.cabins.errors import ApiError, Busy, ConfigError, Guarded, NotFound, PolicyRefused, Unavailable, Usage
from motel.cabins.provider import IMAGE_NAME_RE
from motel.cabins.util import parse_iso
from motel.tours import bake
from tours_guest.test_bake import ImageHetzner, Runner

SCRIPT = "/etc/motel/build.sh"
RECIPE = f'\n[cabins.recipes.build]\nscript = "{SCRIPT}"\n'


def test_recipe_defaults_and_limits():
    assert parse_section({}).recipes == {}
    cfg = make_config(recipes={"build": {"script": SCRIPT}})
    assert cfg.recipes["build"] == BakeRecipe("build", SCRIPT, None, 2, timedelta(hours=1))
    for ttl, count in (("15m", 1), ("4h", 10)):
        cfg = make_config(recipes={"a" * 24: {"script": SCRIPT, "server_type": "cpx52", "ttl": ttl, "max_snapshots": count}})
        assert cfg.recipes["a" * 24].max_snapshots == count
    assert parse_section({"recipes": {"x": {"script": SCRIPT, "server_type": "other"}}}).recipes["x"].server_type == "other"


@pytest.mark.parametrize("name", ["", "a" * 25, "Upper", "../file", "a b", "a_b", "-a", "123", "0", "é", "x\n"])
def test_recipe_name_checked_in_config_and_at_bake(name):
    with pytest.raises(ConfigError):
        make_config(recipes={name: {"script": SCRIPT}})
    with pytest.raises(Usage):
        bake.bake_recipe(None, name)


@pytest.mark.parametrize("recipes", [
    [], "wrong", {"build": 1}, {"build": {}},
    *[{"build": {"script": SCRIPT, **bad}} for bad in (
        {"unknown": True}, {"script": 2}, {"script": "setup"}, {"script": "/etc/../setup"},
        {"script": "/etc//setup"}, {"server_type": 1}, {"server_type": "Ab"}, {"server_type": "cpx99"},
        {"max_snapshots": True}, {"max_snapshots": 1.5}, {"max_snapshots": 0}, {"max_snapshots": 11},
        {"ttl": 1}, {"ttl": "14m"}, {"ttl": "241m"}, {"ttl": "one hour"},
    )],
])
def test_bad_recipes_are_config_errors(recipes):
    with pytest.raises(ConfigError, match="recipe"):
        make_config(recipes=recipes)


def test_cleanup_still_loads_after_a_recipe_typo(tmp_path):
    cfg = tmp_path / "motel.toml"
    cfg.write_text(TOML + 'token_file = "/etc/motel/custom"\n' + RECIPE + "max_snapshots = false\n")
    clean = load_cleanup_config(str(cfg))
    assert not clean.enabled and clean.recipes == {}
    assert clean.token_file == "/etc/motel/custom" and "alice" in clean.allow_users


@pytest.fixture
def world(tmp_path):
    path = tmp_path / "build.sh"
    path.write_text("echo ready\n")
    recipe = {"script": str(path), "server_type": "cpx52", "ttl": "45m"}
    w = World(str(tmp_path), cfg=make_config(recipes={"build": recipe, "other": recipe}))
    w.hz = ImageHetzner(w.clock)
    return w


def refresh(w, name="build", **kwargs):
    return bake.bake_recipe(w.controller(), name, strict=False, run=Runner(w, **kwargs), keygen=fake_keygen)


def test_disabled_unknown_and_concurrent_bakes_make_no_provider_calls(world):
    with pytest.raises(NotFound):
        refresh(world, "unknown")
    with world.store.recipe_lock("build"), pytest.raises(Busy):
        refresh(world)
    world.cfg = replace(world.cfg, enabled=False)
    with pytest.raises(PolicyRefused):
        refresh(world)
    assert world.hz.reads == world.hz.writes == []


@pytest.mark.parametrize("kind", ["missing", "link", "user", "group", "world", "changed"])
def test_strict_checks_path_and_open_file_before_provider_calls(world, kind, monkeypatch):
    path = Path(world.cfg.recipes["build"].script)
    if kind == "missing":
        path.unlink()
    elif kind == "link":
        path.rename(path.with_suffix(".real"))
        path.symlink_to(path.with_suffix(".real"))
    else:
        path.chmod({"group": 0o664, "world": 0o646}.get(kind, 0o644))
        info = path.stat()
        original = os.lstat
        fake = SimpleNamespace(st_mode=info.st_mode, st_uid=123 if kind == "user" else 0)
        monkeypatch.setattr(os, "lstat", lambda p, **kw: fake if p == str(path) else original(p, **kw))
        if kind == "changed":
            fstat = os.fstat

            def changed(fd):
                st = fstat(fd)
                return SimpleNamespace(st_mode=st.st_mode, st_uid=123) if os.path.samestat(st, info) else st

            monkeypatch.setattr(os, "fstat", changed)
    with pytest.raises(Guarded):
        bake.bake_recipe(world.controller(), "build", run=Runner(world), keygen=fake_keygen)
    assert world.hz.reads == world.hz.writes == []


@pytest.mark.parametrize("kind", ["empty", "large", "directory", "link"])
def test_script_checks_even_in_a_prefixed_install(world, kind):
    path = Path(world.cfg.recipes["build"].script)
    if kind == "empty":
        path.write_text(" \n")
    elif kind == "large":
        path.write_bytes(b"a" * (bake.MAX_SCRIPT_BYTES + 1))
    elif kind == "directory":
        path.unlink()
        path.mkdir()
    else:
        path.rename(path.with_suffix(".real"))
        path.symlink_to(path.with_suffix(".real"))
    with pytest.raises(Usage):
        refresh(world)
    assert not world.hz.writes


def test_bake_records_recipe_locally_and_rotates_only_its_own_images(world):
    ctl = world.controller()
    first = refresh(world)
    assert first == {"schema": "motel/cabin-bake/v1", "id": first["id"], "name": "build-20261108-120000",
                     "recipe": "build", "lease": first["lease"], "created": "2026-11-08T12:30:00Z",
                     "image_size_gb": 1.5, "disk_size_gb": 40, "pruned": []}
    rec = world.store.load(first["lease"])
    assert rec["state"] == "released" and rec["offer"]["server_type"] == "cpx52"
    assert parse_iso(rec["expires_at"]) - parse_iso(rec["created_at"]) == timedelta(minutes=45)
    image = world.hz.images[first["id"]]
    assert "recipe" not in image["labels"]
    other = refresh(world, "other")
    manual = bake.bake(ctl, world.cfg.recipes["build"].script, "build-manual", run=Runner(world), keygen=fake_keygen)
    stray = world.hz.add_foreign_image(**dict(image["labels"], **{"image-name": "build-stray"}))
    second = refresh(world)
    assert second["pruned"] == []
    third = refresh(world)
    assert third["pruned"] == [first["id"]]
    assert set(world.hz.images) == {other["id"], manual["id"], stray, second["id"], third["id"]}
    records = json.loads((Path(world.store.root) / bake.IMAGES_FILE).read_text())
    assert records["intents"] == {} and str(first["id"]) not in records["images"]
    assert records["images"][str(third["id"])]["recipe"] == "build"
    assert "recipe" not in records["images"][str(manual["id"])]
    rows = {r["id"]: r for r in bake.user_images(ctl)}
    assert rows[third["id"]]["recipe"] == "build" and "recipe" not in rows[manual["id"]] and stray not in rows


def test_temporary_bake_cabin_cannot_be_extended_by_its_caller(world):
    runner = Runner(world)

    def try_extension(argv, stdin, timeout):
        if not runner.calls:
            [lease] = world.store.all()
            assert lease["expires_at"] == lease["lifetime_ends_at"]
            with pytest.raises(PolicyRefused, match="maximum lifetime"):
                world.controller().extend(lease["lease_id"], timedelta(hours=2))
        return runner(argv, stdin, timeout)

    bake.bake_recipe(world.controller(), "build", strict=False, run=try_extension, keygen=fake_keygen)
    normal = world.checkin()
    assert world.controller().extend(normal["lease_id"], timedelta(hours=3))["expires_at"] > normal["expires_at"]


@pytest.mark.parametrize("name", ["build", "a" * 24, "build-"])
def test_same_second_collisions_preserve_timestamp_and_recipe(world, name):
    recipe = replace(world.cfg.recipes["build"], name=name, max_snapshots=3)
    world.cfg = replace(world.cfg, recipes={name: recipe})
    versions = []
    for _ in range(3):
        world.clock.now = world.clock.start
        versions.append(refresh(world, name))
    names = [v["name"] for v in versions]
    assert all(IMAGE_NAME_RE.fullmatch(n) for n in names)
    assert names == [name + "-20261108-120000", name[:22] + "-20261108-120000-2", name[:22] + "-20261108-120000-3"]
    world.cfg = replace(world.cfg, recipes={})    # recorded snapshots remain usable after the recipe is retired
    assert bake.resolve_image(world.controller(), name)["id"] == versions[-1]["id"]


@pytest.mark.parametrize(("failure", "error"), [
    ("setup", bake.BakeError), ("credentials", bake.BakeRefused), ("unavailable", Unavailable), ("timeout", Unavailable),
])
def test_failed_bake_never_prunes(world, failure, error, monkeypatch):
    existing = [refresh(world)["id"] for _ in range(2)]
    # Even if the operator has just lowered retention, failure must leave every earlier version intact.
    world.cfg = replace(world.cfg, recipes={"build": replace(world.cfg.recipes["build"], max_snapshots=1)})
    kwargs = {}
    if failure == "setup":
        kwargs["setup"] = (1, b"private output")
    elif failure == "credentials":
        kwargs["finalize"] = (bake.SCAN_EXIT, b"CREDENTIAL private output")
    elif failure == "unavailable":
        world.hz.image_final_status = "unavailable"
    else:
        world.hz.image_polls_until_available = 10
        monkeypatch.setattr(bake, "IMAGE_TIMEOUT_S", 1)
    with pytest.raises(error) as caught:
        refresh(world, **kwargs)
    assert "private output" not in str(caught.value)
    assert list(world.hz.images) == existing and not world.hz.servers
    assert not any(m == "DELETE" and p in {f"/images/{i}" for i in existing} for m, p, _ in world.hz.writes)


def test_transient_prune_error_keeps_new_image_and_next_success_retries(world):
    one, two = refresh(world), refresh(world)
    world.hz.fail["DELETE", f"/images/{one['id']}"] = [ApiError(503)]
    three = refresh(world)
    assert three["pruned"] == [] and three["prune_errors"][0]["id"] == one["id"]
    assert bake.resolve_image(world.controller(), "build")["id"] == three["id"]
    four = refresh(world)
    assert four["pruned"] == [two["id"], one["id"]] and "prune_errors" not in four


@pytest.mark.parametrize("listing", ["overlap", "stale", "unavailable"])
def test_rotation_handles_changing_provider_inventory(world, monkeypatch, listing):
    first = refresh(world)
    world.cfg = replace(world.cfg, recipes={"build": replace(world.cfg.recipes["build"], max_snapshots=1)})
    ctl = world.controller()
    original = ctl.hz.list_images

    def changed():
        rows = original()
        if len(rows) == 1:
            return rows
        old, new = rows
        if listing == "overlap":
            return [new, new, old]
        if listing == "stale":
            return [old]
        raise ApiError(503)

    monkeypatch.setattr(ctl.hz, "list_images", changed)
    result = bake.bake_recipe(ctl, "build", strict=False, run=Runner(world), keygen=fake_keygen)
    assert result["id"] in world.hz.images
    if listing == "overlap":
        assert result["pruned"] == [first["id"]]
    else:
        assert result["pruned"] == [] and result["prune_errors"] and first["id"] in world.hz.images


def test_exact_name_and_id_precede_newest_available_recipe(world):
    first, second = refresh(world), refresh(world)
    ctl = world.controller()
    assert bake.resolve_image(ctl, "build")["id"] == second["id"]
    assert bake.resolve_image(ctl, str(first["id"]))["id"] == first["id"]
    assert bake.resolve_image(ctl, first["name"])["id"] == first["id"]
    world.hz.images[first["id"]]["created"] = "2026-11-09T12:30:00Z"
    assert bake.resolve_image(ctl, "build")["id"] == first["id"]
    world.hz.images[first["id"]]["status"] = "creating"
    assert bake.resolve_image(ctl, "build")["id"] == second["id"]
    exact = bake.bake(ctl, world.cfg.recipes["build"].script, "build", run=Runner(world), keygen=fake_keygen)
    assert bake.resolve_image(ctl, "build")["id"] == exact["id"]
    world.hz.images[second["id"]]["labels"]["image-name"] = "build"
    with pytest.raises(PolicyRefused, match="more than one"):
        bake.resolve_image(ctl, "build")


def test_sudoers_only_grants_bake_with_arguments_when_enabled():
    assert desk.USER_VERBS == installer.CABIN_USER_VERBS and "bake" in desk.USER_VERBS
    assert "bake" not in installer.CABIN_CLEANUP_VERBS
    commands = installer.render_sudoers(["alice"], cabins=True).split("NOPASSWD:")[1]
    assert [line.strip(" ,\\") for line in commands.splitlines() if "cabin bake" in line] == [installer.DESK + " cabin bake *"]
    for mode in (installer.CABINS_CLEANUP, installer.CABINS_OFF):
        assert "cabin bake" not in installer.render_sudoers(["alice"], cabins=mode)


@pytest.mark.parametrize("args", [[], ["../build"], ["123"], ["build", "--script", "/tmp/file"],
                                  ["build", "--type", "cpx32"], ["build", "--for", "1h"], ["build", "extra"]])
def test_client_and_desk_reject_arbitrary_arguments(tmp_path, args):
    env = Env(tmp_path)
    assert env.call("bake", *args, "--json")[0] == 2
    assert cli.main(["bake", *args, "--json"], runner=lambda *a, **k: pytest.fail("unexpected sudo")) == 2
    assert not env.w.hz.writes


def test_desk_and_cli_refresh_then_check_in_with_recipe(tmp_path, monkeypatch):
    env = Env(tmp_path)
    Path(env.paths.config_file).write_text(TOML + RECIPE + "max_snapshots = 1\n")
    Path(env.paths.real(SCRIPT)).write_text("echo ready\n")
    env.w.hz = ImageHetzner(env.w.clock)
    runner = Runner(env.w)
    monkeypatch.setattr(bake, "run_capped", runner)
    assert env.call("bake", "build", "--json", uid=1001, name="mallory")[0] == 3
    assert env.call("bake", "unknown", "--json")[0] == 7
    assert not env.w.hz.writes

    def sudo(argv, **kwargs):
        assert argv[3:] == ["cabin", "bake", "build", "--json"]
        rc, output, _ = env.call(*argv[4:])
        return Proc(rc, output.encode())

    out = io.StringIO()
    assert cli.main(["bake", "build", "--json"], runner=sudo, out=out) == 0
    first = json.loads(out.getvalue())
    assert first["recipe"] == "build" and runner.calls[0][1] == b"echo ready\n"
    out = io.StringIO()
    assert cli.main(["bake", "build"], runner=sudo, out=out) == 0
    rc, output, _ = env.call("images", "--json")
    [latest] = json.loads(output)["images"]
    assert rc == 0 and latest["recipe"] == "build"
    for text in (latest["name"], f"id {latest['id']}", "recipe build", "1.5 GB", f"pruned: {first['id']}"):
        assert text in out.getvalue()
    env.w.hz.images[latest["id"]]["architecture"] = "x86"
    rc, out, _ = env.call("checkin", "--image", "build", "--task", "job", "--client-key", pubkey("U"), "--json")
    assert rc == 0 and json.loads(out)["cabin"]["offer"]["image_id"] == latest["id"]
    Path(env.paths.config_file).write_text(TOML.replace("true", "false") + RECIPE)
    assert env.call("bake", "build", "--json")[0] == 3


def test_both_doctors_report_missing_and_valid_scripts(tmp_path):
    env = Env(tmp_path)
    Path(env.paths.config_file).write_text(TOML + RECIPE)
    fx = Fixture(toml=BASE_TOML + "\n[cabins]\nenabled = false\n" + RECIPE)
    try:
        for call, paths in ((env.call, env.paths), (fx.desk, fx.paths)):
            def script_ok(call=call):
                checks = json.loads(call("doctor", "--json")[1])["checks"]
                return next(c["ok"] for c in checks if c["check"] == "cabin recipe build script")
            assert not script_ok()
            Path(paths.real(SCRIPT)).write_text("echo ready\n")
            assert script_ok()
    finally:
        fx.close()


def test_doctor_checks_ownership_in_strict_mode(world):
    script = Path(world.cfg.recipes["build"].script)
    script.chmod(0o666)
    checks = desk.recipe_checks(CabinPaths(), world.cfg)
    assert len(checks) == 2 and not any(c["ok"] for c in checks)


def test_pool_reuses_only_current_recipe_snapshot(tmp_path):
    class RecipeRunner(PoolRunner):
        current = 4711

        def __call__(self, argv, **kw):
            if argv[0] == "/usr/bin/sudo":
                if argv[4] == "images":
                    images = [{"id": i, "name": f"build-{i}", "recipe": "build"} for i in range(4711, self.current + 1)]
                    return Proc(0, json.dumps({"ok": True, "images": images}).encode())
                if argv[4] == "checkin":
                    assert argv[argv.index("--image") + 1] == "build"
                    argv = [str(self.current) if a == "build" else a for a in argv]
            return super().__call__(argv, **kw)

    runner = RecipeRunner(baked_images={"build-4711": 4711, "build-4712": 4712})

    def run():
        rc, out, err, _ = run_cli(tmp_path, ["run", "--pool", "ci", "--image", "build", "--json", "--", "true"], runner)
        assert rc == 0, err
        return json.loads(out.strip().splitlines()[-1])

    first = run()
    assert not first["pool_hit"] and run()["pool_hit"]
    runner.current += 1
    second = run()
    assert not second["pool_hit"] and second["cabin"] != first["cabin"] and second["image"] == "build-4712"
    assert run()["pool_hit"]
