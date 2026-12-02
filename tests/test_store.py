import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from proactive_agent.store import ACTIVE_LIMIT, DAY, IDEA_LIMIT, Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.store = Store(self.directory)
        self.addCleanup(self.store.close)

    def test_active_limit_does_not_erase_responsibilities(self):
        for n in range(ACTIVE_LIMIT + 1):
            self.store.create_item(f"请求 {n}", is_user_responsibility=True, now=0)
        urgent = self.store.create_item("临近截止", is_user_responsibility=True, deadline=30, now=1)
        self.assertEqual(self.store.item(urgent)["attention"], "active")
        status = self.store.status()
        self.assertEqual(len(status["active"]), ACTIVE_LIMIT)
        self.assertEqual(len(status["responsibilities"]), ACTIVE_LIMIT + 2)
        self.assertTrue(all(r["goal"] == "open" for r in status["waiting"]))

    def test_user_pause_and_cancel_win_across_connections(self):
        ident = self.store.create_item("关注编译器", is_user_responsibility=True)
        with Store(self.directory) as worker:
            generation = worker.get("generation")
            self.store.control("pause_item", ident)
            self.assertGreater(worker.get("generation"), generation)
            self.assertFalse(worker.activate(ident, 1))
            with self.assertRaisesRegex(ValueError, "paused"):
                worker.append_note(ident, "late finding")
            self.store.control("resume_item", ident)
            worker.append_note(ident, "checked upstream")
            self.store.control("cancel", ident)
            self.assertFalse(worker.activate(ident, 3))
            with self.assertRaisesRegex(ValueError, "cancelled"):
                worker.append_note(ident, "stale note")
            self.assertIn("checked upstream", worker.read_note(ident))
            self.assertNotIn("stale note", worker.read_note(ident))
            self.assertEqual(worker.status()["responsibilities"], [])

    def test_only_user_may_close_responsibility(self):
        responsibility = self.store.create_item("交办", is_user_responsibility=True)
        for goal in ("done", "abandoned", "impossible"):
            with self.assertRaisesRegex(ValueError, "user decision"):
                self.store.close_exploration(responsibility, goal)
        self.store.control("complete", responsibility)
        exploration = self.store.create_item("探索")
        self.store.close_exploration(exploration, "abandoned")
        self.assertEqual(self.store.item(exploration)["goal"], "abandoned")

    def test_rephrased_exploration_inherits_backoff_and_cancellation(self):
        ident = self.store.find_or_create_exploration("编译器", tags=["LLVM", "SSA"])
        self.store.db.execute("UPDATE items SET backoff=0.25 WHERE id=?", (ident,))
        with Store(self.directory) as worker:
            self.assertEqual(worker.find_or_create_exploration("同一个议题", tags=["ssa", "llvm"]), ident)
            self.assertEqual(worker.item(ident)["backoff"], 0.25)
            self.store.control("cancel", ident)
            with self.assertRaisesRegex(ValueError, "closed or paused"):
                worker.find_or_create_exploration("再次研究", tags=["llvm", "ssa"])
            with self.assertRaisesRegex(ValueError, "closed or paused"):
                worker.find_or_create_exploration("编译器", tags=["different"])
            self.assertNotEqual(worker.find_or_create_exploration("独立方向"), ident)

    def test_keyword_identity_survives_new_tags_and_prior_duplicates(self):
        ident = self.store.find_or_create_exploration("bench E17", keywords=["E17"], tags=["bench"])
        self.store.db.execute("UPDATE items SET backoff=0.25 WHERE id=?", (ident,))
        self.store.create_item("old duplicate", keywords=["e17"], tags=["review"])
        self.assertEqual(self.store.find_or_create_exploration("rename", keywords=["e17"], tags=["review"]), ident)
        self.store.control("cancel", ident)
        with self.assertRaisesRegex(ValueError, "closed or paused"):
            self.store.find_or_create_exploration("third name", keywords=["E17"])
        self.assertNotEqual(self.store.find_or_create_exploration("separate", keywords=["E18"]), ident)

    def test_late_compaction_preserves_fresh_evidence_and_restart_keeps_notes(self):
        ident = self.store.create_item("复现实验")
        self.store.append_note(ident, "失败尝试：参数 X，结果 Y")
        reviewed = self.store.read_note(ident)
        self.store.append_note(ident, "新反例 Z")
        self.assertFalse(self.store.replace_note(ident, reviewed, "过时总结"))
        with Store(self.directory) as reopened:
            current = reopened.read_note(ident)
            self.assertIn("失败尝试", current)
            self.assertIn("新反例", current)
            self.assertTrue(reopened.replace_note(ident, current, "已排除 X；反例 Z"))

    def test_ideas_are_bounded_deduplicated_and_recalled_without_new_pressure(self):
        self.store.create_item("语言", keywords=["Compiler"], tags=["SSA"])
        for i in range(IDEA_LIMIT + 2):
            self.store.add_idea(f"想法 {i}", now=i)
        latest = self.store.add_idea("新编译器", tags=["ssa"], now=100)
        self.assertEqual(self.store.add_idea("新编译器", now=102), latest)
        self.assertEqual(len(self.store.ideas()), IDEA_LIMIT)
        first = {r["id"] for r in self.store.recall_ideas(DAY)}
        second = {r["id"] for r in self.store.recall_ideas(DAY + 1)}
        self.assertIn(latest, first)
        self.assertFalse(first & second)
        self.assertEqual(len(self.store.status()["active"]), 1)
        self.assertEqual(self.store.item(1)["phasic"], 0)

    def test_partial_worker_transaction_rolls_back(self):
        with self.assertRaises(ValueError), self.store.transaction():
            self.store.create_item("rolled back")
            self.store.add_idea("rolled back")
            self.store.control("cancel", 999)
        self.assertEqual(self.store.ideas(), [])
        self.assertEqual(self.store.events_since(0), [])
        self.assertEqual(self.store.status()["active"], [])

    def test_concurrent_creation_obeys_slot_limit(self):
        barrier = threading.Barrier(3)
        errors = []
        def create_items():
            try:
                with Store(self.directory) as store:
                    barrier.wait(timeout=3)
                    for i in range(5):
                        store.create_item(str(i))
            except Exception as exc:
                errors.append(exc)
        workers = [threading.Thread(target=create_items) for _ in range(3)]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join()
        self.assertEqual(errors, [])
        status = self.store.status()
        self.assertEqual(len(status["active"]), ACTIVE_LIMIT)
        self.assertEqual(len(status["waiting"]), 15 - ACTIVE_LIMIT)
