from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import skillopt.engine.checkpoint as checkpoint


class CheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.history: list[dict] = []

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def commit(self, step: int, skill: str | None = None) -> None:
        checkpoint.commit_step(
            str(self.root),
            step=step,
            step_record={
                "step": step,
                "epoch": 1,
                "step_in_epoch": step - 1,
                "action": "skip_no_patches",
                "current_score": step / 10,
                "best_score": step / 10,
                "best_step": step,
                "current_origin": f"step_{step:04d}",
                "best_origin": f"step_{step:04d}",
            },
            history=self.history,
            current_skill=skill or f"skill {step}",
            best_skill=skill or f"skill {step}",
            runtime_fields={
                "current_score": step / 10,
                "current_origin": f"step_{step:04d}",
                "best_score": step / 10,
                "best_step": step,
                "best_origin": f"step_{step:04d}",
            },
        )

    def test_consistent_checkpoint_resumes_after_last_step(self) -> None:
        self.commit(1)
        self.commit(2)

        result = checkpoint.recover_checkpoint(str(self.root), steps_per_epoch=4)

        self.assertEqual(result.last_completed_step, 2)
        self.assertFalse(result.rolled_back)
        self.assertEqual([row["step"] for row in result.history], [1, 2])

    def test_runtime_is_final_marker_and_partial_next_step_is_removed(self) -> None:
        self.commit(1)
        old_runtime = (self.root / "runtime_state.json").read_text()
        real_atomic_write_json = checkpoint.atomic_write_json

        def fail_runtime(path, value):
            if Path(path).name == "runtime_state.json":
                raise OSError("simulated crash before commit marker")
            return real_atomic_write_json(path, value)

        with patch.object(checkpoint, "atomic_write_json", side_effect=fail_runtime):
            with self.assertRaises(OSError):
                self.commit(2)

        self.assertEqual((self.root / "runtime_state.json").read_text(), old_runtime)
        result = checkpoint.recover_checkpoint(str(self.root), steps_per_epoch=4)

        self.assertEqual(result.last_completed_step, 1)
        self.assertFalse((self.root / "steps" / "step_0002").exists())
        self.assertFalse((self.root / "skills" / "skill_v0002.md").exists())
        self.assertEqual([row["step"] for row in result.history], [1])

    def test_crash_at_every_commit_write_recovers_one_complete_generation(self) -> None:
        # commit_step performs six atomic replacements, with runtime_state last.
        for fail_at in range(1, 7):
            with self.subTest(fail_at=fail_at):
                with tempfile.TemporaryDirectory() as tempdir:
                    root = Path(tempdir)
                    history: list[dict] = []

                    def commit(step: int) -> None:
                        checkpoint.commit_step(
                            str(root),
                            step=step,
                            step_record={
                                "step": step,
                                "epoch": 1,
                                "step_in_epoch": step - 1,
                                "action": "skip_no_patches",
                                "current_score": step / 10,
                                "best_score": step / 10,
                                "best_step": step,
                                "current_origin": f"step_{step:04d}",
                                "best_origin": f"step_{step:04d}",
                            },
                            history=history,
                            current_skill=f"skill {step}",
                            best_skill=f"skill {step}",
                            runtime_fields={
                                "current_score": step / 10,
                                "current_origin": f"step_{step:04d}",
                                "best_score": step / 10,
                                "best_step": step,
                                "best_origin": f"step_{step:04d}",
                            },
                        )

                    commit(1)
                    real_atomic_write_text = checkpoint.atomic_write_text
                    write_count = 0

                    def maybe_fail(writer):
                        def wrapped(path, value):
                            nonlocal write_count
                            write_count += 1
                            if write_count == fail_at:
                                raise OSError(f"crash at write {fail_at}")
                            return writer(path, value)

                        return wrapped

                    with patch.object(
                        checkpoint,
                        "atomic_write_text",
                        side_effect=maybe_fail(real_atomic_write_text),
                    ):
                        with self.assertRaises(OSError):
                            commit(2)

                    result = checkpoint.recover_checkpoint(str(root), steps_per_epoch=4)
                    self.assertEqual(result.last_completed_step, 1)
                    self.assertEqual([row["step"] for row in result.history], [1])
                    runtime = json.loads((root / "runtime_state.json").read_text())
                    self.assertEqual(runtime["last_completed_step"], 1)
                    self.assertFalse((root / "steps" / "step_0002").exists())

    def test_corrupt_committed_skill_rolls_back_to_previous_step(self) -> None:
        self.commit(1)
        self.commit(2)
        (self.root / "skills" / "skill_v0002.md").write_text("corrupt")

        result = checkpoint.recover_checkpoint(str(self.root), steps_per_epoch=4)

        self.assertEqual(result.last_completed_step, 1)
        runtime = json.loads((self.root / "runtime_state.json").read_text())
        self.assertEqual(runtime["last_completed_step"], 1)
        self.assertEqual((self.root / "best_skill.md").read_text(), "skill 1")

    def test_runtime_record_mismatch_rolls_back(self) -> None:
        self.commit(1)
        self.commit(2)
        runtime_path = self.root / "runtime_state.json"
        runtime = json.loads(runtime_path.read_text())
        runtime["current_score"] = 999
        checkpoint.atomic_write_json(runtime_path, runtime)

        result = checkpoint.recover_checkpoint(str(self.root), steps_per_epoch=4)

        self.assertEqual(result.last_completed_step, 1)
        self.assertEqual(json.loads(runtime_path.read_text())["last_completed_step"], 1)

    def test_recovered_runtime_preserves_run_fingerprint(self) -> None:
        self.commit(1)
        self.commit(2)
        runtime_path = self.root / "runtime_state.json"
        runtime = json.loads(runtime_path.read_text())
        runtime["run_fingerprint"] = "recipe-a"
        checkpoint.atomic_write_json(runtime_path, runtime)
        (self.root / "skills" / "skill_v0002.md").write_text("corrupt")

        result = checkpoint.recover_checkpoint(
            str(self.root),
            steps_per_epoch=4,
            run_fingerprint="recipe-a",
        )

        self.assertEqual(result.last_completed_step, 1)
        recovered = json.loads(runtime_path.read_text())
        self.assertEqual(recovered["run_fingerprint"], "recipe-a")

    def test_commit_forces_record_step_to_match_path(self) -> None:
        checkpoint.commit_step(
            str(self.root),
            step=1,
            step_record={
                "step": 999,
                "action": "skip_no_patches",
                "current_score": 0.1,
                "best_score": 0.1,
                "best_step": 1,
            },
            history=self.history,
            current_skill="skill 1",
            best_skill="skill 1",
            runtime_fields={
                "current_score": 0.1,
                "best_score": 0.1,
                "best_step": 1,
            },
        )

        record_path = self.root / "steps" / "step_0001" / "step_record.json"
        record = json.loads(record_path.read_text())
        self.assertEqual(record["step"], 1)
        self.assertEqual(self.history[-1]["step"], 1)

    def test_lr_history_append_is_compacted_and_deduplicated_on_recovery(self) -> None:
        self.commit(1)
        self.commit(2)
        path = self.root / "lr_history.jsonl"
        checkpoint.append_jsonl_durable(path, {"step": 1, "lr": 4})
        checkpoint.append_jsonl_durable(path, {"step": 2, "lr": 3})
        checkpoint.append_jsonl_durable(path, {"step": 2, "lr": 99})
        with open(path, "ab") as handle:
            handle.write(b'{"step": 3')

        checkpoint.recover_checkpoint(str(self.root), steps_per_epoch=4)

        rows = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(rows, [{"step": 1, "lr": 4}, {"step": 2, "lr": 3}])

    def test_corrupt_baseline_marker_is_discarded(self) -> None:
        (self.root / "skills").mkdir()
        checkpoint.atomic_write_text(self.root / "skills" / "skill_v0000.md", "broken")
        checkpoint.atomic_write_json(
            self.root / "runtime_state.json",
            {
                "last_completed_step": 0,
                "current_skill_hash": "not-the-real-hash",
            },
        )

        result = checkpoint.recover_checkpoint(str(self.root), steps_per_epoch=4)

        self.assertTrue(result.rolled_back)
        self.assertIsNone(result.runtime_state)
        self.assertFalse((self.root / "runtime_state.json").exists())

    def test_changed_run_fingerprint_is_rejected(self) -> None:
        self.commit(1)
        runtime_path = self.root / "runtime_state.json"
        runtime = json.loads(runtime_path.read_text())
        runtime["run_fingerprint"] = "recipe-a"
        checkpoint.atomic_write_json(runtime_path, runtime)

        with self.assertRaisesRegex(ValueError, "fingerprint"):
            checkpoint.recover_checkpoint(
                str(self.root),
                steps_per_epoch=4,
                run_fingerprint="recipe-b",
            )

    def test_concurrent_writer_is_rejected(self) -> None:
        with checkpoint.exclusive_run_lock(str(self.root)):
            with self.assertRaisesRegex(RuntimeError, "already using"):
                with checkpoint.exclusive_run_lock(str(self.root)):
                    pass

    def test_cleanup_truncates_lr_branches_and_version_graph(self) -> None:
        self.commit(1)
        checkpoint.atomic_write_jsonl(
            self.root / "lr_history.jsonl",
            [{"step": 1}, {"step": 2}, {"step": 2}],
        )
        (self.root / "steps" / "step_0002").mkdir(parents=True)
        (self.root / "skills" / "skill_v0002.md").write_text("partial")
        branch = self.root / "branches" / "candidate_a"
        (branch / "steps" / "step_0002").mkdir(parents=True)
        (branch / "skills").mkdir(parents=True)
        (branch / "skills" / "skill_v0002.md").write_text("partial")
        checkpoint.atomic_write_json(branch / "history.json", [{"step": 1}, {"step": 2}])
        checkpoint.atomic_write_json(
            self.root / "version_graph.json",
            {
                "nodes": [
                    {"id": "step_0001", "step": 1},
                    {"id": "step_0002", "step": 2},
                ],
                "edges": [{"source": "step_0001", "target": "step_0002"}],
            },
        )

        checkpoint.recover_checkpoint(str(self.root), steps_per_epoch=4)

        lr_rows = [json.loads(line) for line in (self.root / "lr_history.jsonl").read_text().splitlines()]
        self.assertEqual(lr_rows, [{"step": 1}])
        self.assertFalse((branch / "steps" / "step_0002").exists())
        self.assertFalse((branch / "skills" / "skill_v0002.md").exists())
        self.assertEqual(json.loads((branch / "history.json").read_text()), [{"step": 1}])
        graph = json.loads((self.root / "version_graph.json").read_text())
        self.assertEqual([node["step"] for node in graph["nodes"]], [1])
        self.assertEqual(graph["edges"], [])


if __name__ == "__main__":
    unittest.main()
