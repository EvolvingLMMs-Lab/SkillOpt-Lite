"""Crash-consistent checkpoint helpers for the training loop."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skillopt.utils import skill_hash

try:
    import fcntl
except ImportError:  # pragma: no cover - SkillOpt's supported runners are POSIX.
    fcntl = None


_STEP_DIR_RE = re.compile(r"^step_(\d+)$")
_SKILL_RE = re.compile(r"^(?:best_)?skill_v(\d+)\.md$")
_EPOCH_RE = re.compile(r"^epoch_(\d+)$")
_VERSION_RE = re.compile(r"(?:step_|skill_v|operation_)(\d+)")


@contextmanager
def exclusive_run_lock(out_root: str):
    """Reject concurrent trainers targeting the same checkpoint directory."""
    if fcntl is None:
        raise RuntimeError("Strict checkpoint locking requires a POSIX filesystem")
    root = Path(out_root)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".training.lock"
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"Another trainer is already using checkpoint directory: {root}"
            ) from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()}\n")
        handle.flush()
        os.fsync(handle.fileno())
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        # Some filesystems do not support fsync on directories.
        pass


def atomic_write_text(path: str | Path, content: str) -> None:
    """Durably replace *path* without exposing a partially written file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
        _fsync_dir(target.parent)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def atomic_write_json(path: str | Path, value: Any) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def atomic_write_jsonl(path: str | Path, rows: list[dict]) -> None:
    content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    atomic_write_text(path, content)


def append_jsonl_durable(path: str | Path, row: dict) -> None:
    """Append one durable JSONL record without rewriting the existing log.

    A crash may leave only the final line incomplete; recovery ignores malformed
    lines and atomically compacts/deduplicates the log in ``_truncate_lr_history``.
    The trainer's exclusive writer lock prevents concurrent append interleaving.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existed = target.exists()
    payload = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("Unable to append JSONL record")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    if not existed:
        _fsync_dir(target.parent)


def load_json(path: str | Path) -> Any | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


@dataclass(frozen=True)
class RecoveryResult:
    last_completed_step: int
    history: list[dict]
    runtime_state: dict | None
    rolled_back: bool
    removed: tuple[str, ...]


def _same_record(history_record: dict, step_record: dict) -> bool:
    return history_record == step_record


def _valid_step(root: Path, step: int, history_record: dict) -> bool:
    record_path = root / "steps" / f"step_{step:04d}" / "step_record.json"
    skill_path = root / "skills" / f"skill_v{step:04d}.md"
    step_record = load_json(record_path)
    if not isinstance(step_record, dict) or not _same_record(history_record, step_record):
        return False
    if step_record.get("step") != step or not skill_path.is_file():
        return False
    if not str(step_record.get("action", "")).startswith("skip_no_"):
        digest = load_json(record_path.parent / "trajectory_digest.json")
        if not isinstance(digest, dict) or digest.get("step") != step:
            return False
    try:
        content = skill_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    expected_hash = step_record.get("committed_skill_hash")
    if expected_hash and expected_hash != skill_hash(content):
        return False
    commit_id = step_record.get("commit_id")
    best_snapshot = root / "skills" / f"best_skill_v{step:04d}.md"
    if commit_id:
        if not best_snapshot.is_file():
            return False
        try:
            best_content = best_snapshot.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if step_record.get("committed_best_skill_hash") != skill_hash(best_content):
            return False
    return True


def _runtime_matches_step(root: Path, runtime: dict, step: int, record: dict) -> bool:
    current_path = root / "skills" / f"skill_v{step:04d}.md"
    best_path = root / "skills" / f"best_skill_v{step:04d}.md"
    runtime_current = Path(str(runtime.get("current_skill_path", "")))
    runtime_best = Path(str(runtime.get("best_skill_path", "")))
    try:
        if runtime_current.resolve() != current_path.resolve():
            return False
        current_content = current_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if runtime.get("current_skill_hash") and runtime["current_skill_hash"] != skill_hash(current_content):
        return False
    if record.get("commit_id"):
        try:
            if runtime_best.resolve() != best_path.resolve():
                return False
            best_content = best_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if runtime.get("best_skill_hash") != skill_hash(best_content):
            return False
    for key in ("current_score", "current_origin", "best_score", "best_step", "best_origin"):
        if key in record and runtime.get(key) != record.get(key):
            return False
    return True


def _step_from_value(value: Any) -> int | None:
    if isinstance(value, dict):
        for key in ("step", "global_step", "version"):
            try:
                if key in value:
                    return int(value[key])
            except (TypeError, ValueError):
                pass
        value = value.get("id", "")
    match = _VERSION_RE.search(str(value))
    return int(match.group(1)) if match else None


def _prune_version_graph(path: Path, last_step: int) -> bool:
    graph = load_json(path)
    if not isinstance(graph, dict) or "nodes" not in graph:
        return False
    nodes = graph["nodes"]
    kept_ids: set[str] = set()
    changed = False
    if isinstance(nodes, list):
        kept = []
        for node in nodes:
            step = _step_from_value(node)
            if step is not None and step > last_step:
                changed = True
                continue
            kept.append(node)
            if isinstance(node, dict) and "id" in node:
                kept_ids.add(str(node["id"]))
        graph["nodes"] = kept
    elif isinstance(nodes, dict):
        kept_nodes = {}
        for node_id, node in nodes.items():
            step = _step_from_value(node)
            if step is None:
                step = _step_from_value(node_id)
            if step is not None and step > last_step:
                changed = True
                continue
            kept_nodes[node_id] = node
            kept_ids.add(str(node_id))
        graph["nodes"] = kept_nodes
    if changed and isinstance(graph.get("edges"), list):
        graph["edges"] = (
            [
                edge for edge in graph["edges"]
                if not isinstance(edge, dict)
                or (
                    str(edge.get("source", edge.get("from", ""))) in kept_ids
                    and str(edge.get("target", edge.get("to", ""))) in kept_ids
                )
            ]
            if kept_ids
            else []
        )
    if changed:
        atomic_write_json(path, graph)
    return changed


def _remove_path(path: Path, removed: list[str], root: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
    try:
        removed.append(str(path.relative_to(root)))
    except ValueError:
        removed.append(str(path))


def _clean_numbered_artifacts(tree_root: Path, last_step: int, removed: list[str], report_root: Path) -> None:
    steps_dir = tree_root / "steps"
    if steps_dir.is_dir():
        for path in steps_dir.iterdir():
            match = _STEP_DIR_RE.match(path.name)
            if match and int(match.group(1)) > last_step:
                _remove_path(path, removed, report_root)
    skills_dir = tree_root / "skills"
    if skills_dir.is_dir():
        for path in skills_dir.iterdir():
            match = _SKILL_RE.match(path.name)
            if match and int(match.group(1)) > last_step:
                _remove_path(path, removed, report_root)
    for dirname in ("operations", "operation"):
        op_dir = tree_root / dirname
        if not op_dir.is_dir():
            continue
        for path in op_dir.iterdir():
            step = _step_from_value(path.name)
            if step is not None and step > last_step:
                _remove_path(path, removed, report_root)


def _clean_epoch_artifacts(root: Path, last_step: int, steps_per_epoch: int, removed: list[str]) -> None:
    if steps_per_epoch <= 0:
        return
    completed_epochs = last_step // steps_per_epoch
    # When N is inside an epoch, that epoch's post-processing cannot be committed yet.
    first_invalid_epoch = completed_epochs + 1
    for dirname in ("slow_update", "meta_skill"):
        parent = root / dirname
        if not parent.is_dir():
            continue
        for path in parent.iterdir():
            match = _EPOCH_RE.match(path.name)
            if match and int(match.group(1)) >= first_invalid_epoch:
                _remove_path(path, removed, root)
                continue
            if not match or not path.is_dir():
                continue
            marker_name = "slow_result.json" if dirname == "slow_update" else "meta_skill_result.json"
            marker = path / marker_name
            if not marker.exists() or not isinstance(load_json(marker), dict):
                _remove_path(path, removed, root)


def _truncate_lr_history(root: Path, last_step: int) -> None:
    path = root / "lr_history.jsonl"
    if not path.exists():
        return
    rows: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    seen_steps: set[int] = set()
    for line in lines:
        try:
            row = json.loads(line)
            step = int(row["step"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
        if step <= last_step and step not in seen_steps:
            rows.append(row)
            seen_steps.add(step)
    atomic_write_jsonl(path, rows)


def _truncate_aux_history(tree_root: Path, last_step: int) -> None:
    path = tree_root / "history.json"
    if not path.exists():
        return
    history = load_json(path)
    if not isinstance(history, list):
        atomic_write_json(path, [])
        return
    kept = []
    for row in history:
        try:
            step = int(row["step"])
        except (KeyError, TypeError, ValueError):
            continue
        if step <= last_step:
            kept.append(row)
    atomic_write_json(path, kept)


def _remove_ahead_runtime(tree_root: Path, last_step: int, removed: list[str], report_root: Path) -> None:
    path = tree_root / "runtime_state.json"
    if not path.exists():
        return
    state = load_json(path)
    try:
        step = int(state["last_completed_step"])
    except (TypeError, KeyError, ValueError):
        step = last_step + 1
    if step > last_step:
        _remove_path(path, removed, report_root)


def recover_checkpoint(
    out_root: str,
    *,
    steps_per_epoch: int,
    run_fingerprint: str | None = None,
) -> RecoveryResult:
    """Find the last jointly committed step and remove every later artifact."""
    root = Path(out_root)
    raw_history = load_json(root / "history.json")
    history = raw_history if isinstance(raw_history, list) else []
    runtime = load_json(root / "runtime_state.json")
    runtime = runtime if isinstance(runtime, dict) else None
    if (
        runtime
        and runtime.get("run_fingerprint")
        and run_fingerprint
        and runtime["run_fingerprint"] != run_fingerprint
    ):
        raise ValueError(
            "Checkpoint configuration/initial-skill fingerprint does not match "
            "this run; use a different out_root or restore the original recipe."
        )
    try:
        declared_step = max(0, int(runtime.get("last_completed_step", 0))) if runtime else 0
    except (TypeError, ValueError):
        declared_step = 0

    baseline_invalid = False
    if runtime is not None and declared_step == 0:
        skill_zero = root / "skills" / "skill_v0000.md"
        try:
            zero_content = skill_zero.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            baseline_invalid = True
        else:
            expected = runtime.get("current_skill_hash")
            if expected and expected != skill_hash(zero_content):
                baseline_invalid = True

    by_step: dict[int, dict] = {}
    for record in history:
        if not isinstance(record, dict):
            continue
        try:
            step = int(record["step"])
        except (KeyError, TypeError, ValueError):
            continue
        if step > 0 and step not in by_step:
            by_step[step] = record

    last_step = 0
    for step in range(1, declared_step + 1):
        record = by_step.get(step)
        if record is None or not _valid_step(root, step, record):
            break
        last_step = step

    # The runtime marker must match the generation of its final record.
    if last_step == declared_step and last_step > 0:
        record = by_step[last_step]
        runtime_commit = runtime.get("commit_id") if runtime else None
        record_commit = record.get("commit_id")
        if (
            (bool(runtime_commit or record_commit) and runtime_commit != record_commit)
            or not _runtime_matches_step(root, runtime or {}, last_step, record)
        ):
            last_step -= 1

    clean_history = [by_step[step] for step in range(1, last_step + 1)]
    removed: list[str] = []
    _clean_numbered_artifacts(root, last_step, removed, root)
    version_root = root / "version_graph"
    if version_root.is_dir():
        _clean_numbered_artifacts(version_root, last_step, removed, root)
    for branches_parent in (root / "branches", root / "version_graph" / "branches"):
        if branches_parent.is_dir():
            for branch_root in branches_parent.iterdir():
                if branch_root.is_dir():
                    _clean_numbered_artifacts(branch_root, last_step, removed, root)
                    _truncate_aux_history(branch_root, last_step)
                    _truncate_lr_history(branch_root, last_step)
                    _remove_ahead_runtime(branch_root, last_step, removed, root)
    _clean_epoch_artifacts(root, last_step, steps_per_epoch, removed)
    _truncate_lr_history(root, last_step)
    for graph_path in (root / "version_graph.json", root / "version_graph" / "graph.json"):
        if graph_path.exists() and _prune_version_graph(graph_path, last_step):
            removed.append(str(graph_path.relative_to(root)) + " (pruned)")

    rolled_back = (
        baseline_invalid
        or last_step != declared_step
        or clean_history != history
        or bool(removed)
    )
    if history or (root / "history.json").exists():
        atomic_write_json(root / "history.json", clean_history)

    recovered_runtime: dict | None = runtime
    if rolled_back:
        if last_step > 0:
            record = clean_history[-1]
            skill_path = root / "skills" / f"skill_v{last_step:04d}.md"
            best_path = root / "skills" / f"best_skill_v{last_step:04d}.md"
            if not best_path.exists():
                best_path = root / "best_skill.md"
            best_content = best_path.read_text(encoding="utf-8") if best_path.exists() else skill_path.read_text(encoding="utf-8")
            recovered_runtime = {
                "schema_version": 2,
                "run_fingerprint": run_fingerprint or (runtime or {}).get("run_fingerprint"),
                "last_completed_step": last_step,
                "commit_id": record.get("commit_id"),
                "current_skill_path": str(skill_path),
                "current_skill_hash": skill_hash(skill_path.read_text(encoding="utf-8")),
                "current_score": record.get("current_score", -1.0),
                "current_origin": record.get("current_origin", f"step_{last_step:04d}"),
                "best_skill_path": str(best_path),
                "best_skill_hash": skill_hash(best_content),
                "best_score": record.get("best_score", record.get("current_score", -1.0)),
                "best_step": record.get("best_step", last_step),
                "best_origin": record.get("best_origin", record.get("current_origin", f"step_{last_step:04d}")),
            }
            atomic_write_text(root / "best_skill.md", best_content)
            atomic_write_json(root / "runtime_state.json", recovered_runtime)
        else:
            recovered_runtime = None
            (root / "runtime_state.json").unlink(missing_ok=True)
            (root / "best_skill.md").unlink(missing_ok=True)

    return RecoveryResult(last_step, clean_history, recovered_runtime, rolled_back, tuple(removed))


def commit_step(
    out_root: str,
    *,
    step: int,
    step_record: dict,
    history: list[dict],
    current_skill: str,
    best_skill: str,
    runtime_fields: dict,
) -> dict:
    """Commit one step; ``runtime_state.json`` is always replaced last."""
    root = Path(out_root)
    commit_id = uuid.uuid4().hex
    record = dict(step_record)
    record.update({
        "step": step,
        "commit_id": commit_id,
        "committed_skill_hash": skill_hash(current_skill),
        "committed_best_skill_hash": skill_hash(best_skill),
    })
    committed_history = [dict(row) for row in history if int(row.get("step", -1)) < step]
    committed_history.append(record)

    current_path = root / "skills" / f"skill_v{step:04d}.md"
    best_snapshot_path = root / "skills" / f"best_skill_v{step:04d}.md"
    atomic_write_text(current_path, current_skill)
    atomic_write_text(best_snapshot_path, best_skill)
    atomic_write_text(root / "best_skill.md", best_skill)
    atomic_write_json(root / "steps" / f"step_{step:04d}" / "step_record.json", record)
    atomic_write_json(root / "history.json", committed_history)

    runtime = {
        "schema_version": 2,
        "last_completed_step": step,
        "commit_id": commit_id,
        "current_skill_path": str(current_path),
        "current_skill_hash": skill_hash(current_skill),
        "best_skill_path": str(best_snapshot_path),
        "best_skill_hash": skill_hash(best_skill),
        **runtime_fields,
    }
    atomic_write_json(root / "runtime_state.json", runtime)
    history[:] = committed_history
    step_record.clear()
    step_record.update(record)
    return runtime
