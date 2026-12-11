"""A failed lookup of a room's data (EIO, ...) must never be read as "absent": no checkout, purge or floor deletion."""

import errno
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from helpers import Fixture


class RoomLookupErrorTest(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.addCleanup(self.fx.close)
        self.room = self.fx.checkin(10, hours=6)
        self.floor = self.fx.ctx.store.floor(self.room["floor"])
        self.live = self.fx.rooms.room_path(self.floor, self.room["id"])
        self.trash = self.fx.rooms.trash_path(self.floor, self.room["id"])
        Path(self.live, "sentinel").write_text("keep")

    def eio_on(self, target):
        real = os.lstat

        def lstat(path, *a, **kw):
            if os.fspath(path) == target:
                raise OSError(errno.EIO, "Input/output error", path)
            return real(path, *a, **kw)
        return mock.patch("os.lstat", lstat)

    def state(self):
        return self.fx.ctx.store.room(self.room["id"])["state"]

    def assert_floor_kept(self, passes=4):
        for _ in range(passes):
            self.fx.later(hours=1)
            self.fx.rooms.reap(True)
        self.assertFalse(self.fx.provider.ops("delete"))

    def test_checkout_fails_closed_on_eio_for_the_live_directory(self):
        self.fx.sysops.busy[self.live] = ["4242 writer"]
        with self.eio_on(self.live):
            code, out, _ = self.fx.desk("checkout", self.room["id"], "--json")
        self.assertEqual(code, 5)
        doc = json.loads(out)
        self.assertFalse(doc["ok"])
        self.assertEqual(self.state(), "active")
        self.assertEqual(Path(self.live, "sentinel").read_text(), "keep")

    def test_checkout_fails_closed_on_eio_for_the_trash_directory(self):
        with self.eio_on(self.trash):
            code, out, _ = self.fx.desk("checkout", self.room["id"], "--json")
        self.assertEqual(code, 5)
        self.assertFalse(json.loads(out)["ok"])
        self.assertEqual(self.state(), "active")
        self.assertEqual(Path(self.live, "sentinel").read_text(), "keep")

    def test_housekeeping_records_eio_and_keeps_the_room_and_floor(self):
        for target in (self.live, self.trash):
            with self.subTest(target=target):
                self.fx.later(hours=13)  # past checkout and grace
                with self.eio_on(target):
                    report = self.fx.rooms.reap(True)
                self.assertTrue(any(self.room["id"] in e for e in report["errors"]), report)
                self.assertIn(self.state(), ("active", "grace"))
                self.assertEqual(Path(self.live, "sentinel").read_text(), "keep")
                self.assertFalse(self.fx.provider.ops("delete"))

    def test_purge_fails_closed_on_eio_for_the_trash_directory(self):
        self.fx.rooms.checkout(self.fx.caller, self.room["id"], False)
        self.assertTrue(os.path.isdir(self.trash))
        self.fx.later(hours=25)
        with self.eio_on(self.trash):
            report = self.fx.rooms.reap(True)
        self.assertTrue(any(self.room["id"] in e for e in report["errors"]), report)
        self.assertEqual(self.state(), "lost-and-found")
        self.assertEqual(Path(self.trash, "sentinel").read_text(), "keep")
        self.assertFalse(self.fx.provider.ops("delete"))

    def test_lost_record_with_data_still_live_is_not_purged(self):
        room = self.fx.ctx.store.room(self.room["id"])
        room.update(state="lost-and-found", trashed_at=room["created"], trash_reason="checkout")
        self.fx.ctx.store.save_room(room)
        self.fx.later(hours=25)
        report = self.fx.rooms.reap(True)
        self.assertTrue(any(self.room["id"] in r for r in report["refused"] + report["errors"]), report)
        self.assertEqual(self.state(), "lost-and-found")
        self.assertEqual(Path(self.live, "sentinel").read_text(), "keep")
        self.assert_floor_kept()
        self.assertEqual(self.state(), "lost-and-found")

    def test_lost_record_whose_data_is_really_gone_is_still_purged(self):
        self.fx.rooms.checkout(self.fx.caller, self.room["id"], False)
        os.rename(self.trash, self.trash + ".x")  # simulate data vanished; keep the tree tidy for cleanup
        self.fx.later(hours=25)
        self.fx.rooms.reap(True)
        self.assertEqual(self.state(), "purged")


if __name__ == "__main__":
    unittest.main()
