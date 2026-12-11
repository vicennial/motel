"""A writer reaching a room through a bind mount outside the floor keeps checkout and housekeeping out (exit 4)."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from helpers import Fixture
from motel.rooms import Caller
from motel.sysops import scan_holders

ROOT_CALLER = Caller(0, 0, "root")


class BindMountWriterTest(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.addCleanup(self.fx.close)
        self.room = self.fx.checkin(10, hours=1)
        self.other = self.fx.checkin(10, hours=1)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.proc = self.base / "proc"
        self.fx.sysops.holders = lambda path, floor_mp=None: scan_holders(str(self.proc), path, floor_mp)

    def writer(self, room: dict) -> Path:
        """pid 4242 holds room/out/data.bin open through a bind mount of room/out at an external path."""
        room_dir = Path(room["path"])
        mp = room_dir.parent.parent
        (room_dir / "out").mkdir()
        sentinel = room_dir / "out" / "data.bin"
        sentinel.write_text("keep")
        ext = self.base / "ext"
        os.symlink(room_dir / "out", ext)  # an alias that resolves to the room's own inode, as a bind mount does
        st = os.stat(mp)
        mm = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
        (self.proc / "self").mkdir(parents=True)
        (self.proc / "self" / "mountinfo").write_text(f"31 1 {mm} / {mp} rw - ext4 /dev/x rw\n")
        d = self.proc / "4242"
        (d / "fd").mkdir(parents=True)
        (d / "fdinfo").mkdir()
        os.symlink(ext / "data.bin", d / "fd" / "3")
        (d / "fdinfo" / "3").write_text("pos:\t0\nflags:\t02\nmnt_id:\t32\n")
        (d / "comm").write_text("writer\n")
        rel = os.path.relpath(room_dir, mp)
        (d / "mountinfo").write_text(f"31 1 {mm} / {mp} rw - ext4 /dev/x rw\n"
                                     f"32 1 {mm} /{rel}/out {ext} rw - ext4 /dev/x rw\n")
        return sentinel

    def test_checkout_is_refused_while_a_bound_writer_is_open(self):
        sentinel = self.writer(self.room)
        code, out, _ = self.fx.desk("checkout", self.room["id"], "--now", "--json")
        self.assertEqual(code, 4, out)
        self.assertTrue(sentinel.is_file())
        self.assertEqual(sentinel.read_text(), "keep")
        self.assertEqual(self.fx.rooms.status(self.fx.caller, self.room["id"])["state"], "active")

    def test_housekeeping_records_a_refusal_and_keeps_the_files(self):
        sentinel = self.writer(self.room)
        self.fx.later(hours=1 + 6 + 1)  # past the grace period
        code, out, _ = self.fx.desk("reap", "--apply", "--json", caller=ROOT_CALLER)
        report = json.loads(out)
        self.assertTrue(any(self.room["id"] in r and "in use" in r for r in report["refused"]), report)
        self.assertIn("refused_since", self.fx.ctx.store.room(self.room["id"]))
        self.assertEqual(sentinel.read_text(), "keep")

    def test_a_writer_in_a_sibling_room_does_not_hold_this_one(self):
        self.writer(self.other)
        code, out, _ = self.fx.desk("checkout", self.room["id"], "--now", "--json")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(self.room["path"]))


if __name__ == "__main__":
    unittest.main()
