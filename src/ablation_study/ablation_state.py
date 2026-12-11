if __name__ == "__main__": raise RuntimeError("Don't run this directly as the main entry point.")
import os
import sys
import json
import time
import tempfile
from typing import Dict, Optional, Any

#
# add src/ to sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import ablation_config
from ablation_config import (
    generate_all_configs, get_all_fold_keys, get_fold_specimens,
)


def _state_file() -> str:
    return ablation_config.STATE_FILE


def _other_regime_state_file(state_file: str) -> str:
    """Toggle the '_poisson' suffix to get the state file of the other regime."""
    if state_file.endswith("_poisson.json"):
        return state_file[: -len("_poisson.json")] + ".json"
    return state_file[: -len(".json")] + "_poisson.json"


def resolve_state_path(path: Optional[str]) -> Optional[str]:
    """Resolve a path from the state file. If relative, resolve relative to the directory of STATE_FILE."""
    if path is not None and not os.path.isabs(path):
        return os.path.normpath(os.path.join(os.path.dirname(_state_file()), path))
    return path



# __ file lock (atomic create, NFS-safe) _________________________________

class StateLock:
    """Exclusive lock via atomic file creation."""
    def __init__(self, timeout: float = 30.0):
        self._lock_file = os.path.join(os.path.dirname(_state_file()), ".ablation_state.lock")
        os.makedirs(os.path.dirname(self._lock_file), exist_ok=True)
        self._timeout = timeout

    def __enter__(self):
        deadline = time.time() + self._timeout
        while True:
            try:
                fd = os.open(self._lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                break
            except FileExistsError:
                # stale lock? check age and break if too old.
                try:
                    age = time.time() - os.path.getmtime(self._lock_file)
                except OSError:
                    age = 0
                if age > 300:  # stale threshold
                    try:
                        os.remove(self._lock_file)
                        print(f"[StateLock] Removed stale lock (age={age:.0f}s)")
                    except OSError:
                        pass
                if time.time() > deadline:
                    raise TimeoutError(f"Could not acquire state lock within {self._timeout}s")
                time.sleep(0.5)
        return self

    def __exit__(self, *_):
        try:
            os.remove(self._lock_file)
        except OSError:
            pass

# status constants
PENDING = "pending"
IN_PROGRESS = "in_progress"
COMPLETED = "completed"

# phase keys
PH_PRETRAIN = "pretrain"
PH_FINETUNE = "finetune"
PH_EVAL_PRETRAIN = "eval_pretrain"
PH_EVAL_FINETUNE = "eval_finetune"

ALL_PHASES = [PH_PRETRAIN, PH_FINETUNE, PH_EVAL_PRETRAIN, PH_EVAL_FINETUNE]


def _run_id(config_id: str, fold_key: str) -> str:
    return f"{config_id}__{fold_key}"


def init_state(force: bool = False) -> Dict[str, Any]:
    """Initialise the current regime, reusing completed training from the other."""
    state_file = _state_file()
    if os.path.exists(state_file) and not force:
        return load_state()

    os.makedirs(ablation_config.ABLATION_ROOT, exist_ok=True)
    os.makedirs(ablation_config.RUNS_DIR, exist_ok=True)

    configs = generate_all_configs()
    fold_keys = get_all_fold_keys()

    runs: Dict[str, Any] = {}
    for cfg in configs:
        for fk in fold_keys:
            rid = _run_id(cfg["id"], fk)
            runs[rid] = {
                "config_id": cfg["id"],
                "fold_key": fk,
                "eval_specimens": get_fold_specimens(fk),
                "config": cfg,
                "pretrain":        {"status": PENDING, "checkpoint": None, "epochs_done": 0, "started_at": None, "finished_at": None},
                "finetune":        {"status": PENDING, "checkpoint": None, "epochs_done": 0, "started_at": None, "finished_at": None},
                "eval_pretrain":   {"status": PENDING, "results_csv": None, "started_at": None, "finished_at": None},
                "eval_finetune":   {"status": PENDING, "results_csv": None, "started_at": None, "finished_at": None},
            }

    other_state_file = _other_regime_state_file(state_file)
    if os.path.exists(other_state_file):
        with open(other_state_file, "r") as f:
            other_runs = json.load(f).get("runs", {})
        for rid, run in runs.items():
            o = other_runs.get(rid)
            if o is None:
                continue
            for ph in (PH_PRETRAIN, PH_FINETUNE):
                if o[ph]["status"] == COMPLETED:
                    run[ph] = dict(o[ph])

    state = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "total_runs": len(runs),
        "runs": runs,
    }
    save_state(state)
    return state


def load_state() -> Dict[str, Any]:
    """Load the state file, initialising if necessary."""
    state_file = _state_file()
    if not os.path.exists(state_file):
        return init_state()
    with open(state_file, "r") as f:
        return json.load(f)


def save_state(state: Dict[str, Any]) -> None:
    """Atomically write the state file (write-then-rename)."""
    state_file = _state_file()
    os.makedirs(os.path.dirname(state_file), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(state_file), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp_path, state_file)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _set_phase_status(state: Dict, rid: str, phase: str, status: str, **extra) -> None:
    """Update a single phase of a single run."""
    run = state["runs"][rid]
    run[phase]["status"] = status
    run[phase].update(extra)
    if status == IN_PROGRESS and run[phase].get("started_at") is None:
        run[phase]["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    if status == COMPLETED:
        run[phase]["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    save_state(state)


def mark_pretrain_started(state: Dict, rid: str) -> None:
    _set_phase_status(state, rid, PH_PRETRAIN, IN_PROGRESS)


def mark_pretrain_completed(state: Dict, rid: str, checkpoint: str) -> None:
    _set_phase_status(state, rid, PH_PRETRAIN, COMPLETED, checkpoint=checkpoint)


def mark_finetune_started(state: Dict, rid: str) -> None:
    _set_phase_status(state, rid, PH_FINETUNE, IN_PROGRESS)


def mark_finetune_completed(state: Dict, rid: str, checkpoint: str) -> None:
    _set_phase_status(state, rid, PH_FINETUNE, COMPLETED, checkpoint=checkpoint)


def mark_eval_started(state: Dict, rid: str, phase: str) -> None:
    assert phase in (PH_EVAL_PRETRAIN, PH_EVAL_FINETUNE)
    _set_phase_status(state, rid, phase, IN_PROGRESS)


def mark_eval_completed(state: Dict, rid: str, phase: str, results_csv: str) -> None:
    assert phase in (PH_EVAL_PRETRAIN, PH_EVAL_FINETUNE)
    _set_phase_status(state, rid, phase, COMPLETED, results_csv=results_csv)


# __ task selection _______________________________________________________

def get_next_pending_pretrain(state: Dict) -> Optional[Dict]:
    """Find the next run whose pretrain is pending (not in-progress)."""
    for rid, run in state["runs"].items():
        if run["pretrain"]["status"] == PENDING:
            return {"rid": rid, **run}
    return None


def get_next_pending_finetune(state: Dict) -> Optional[Dict]:
    """Find the next run whose pretrain is done but finetune is pending."""
    for rid, run in state["runs"].items():
        if run["pretrain"]["status"] == COMPLETED and run["finetune"]["status"] == PENDING:
            return {"rid": rid, **run}
    return None


def get_next_pending_eval(state: Dict) -> Optional[Dict]:
    """Find the next run needing evaluation (pretrain or finetune eval)."""
    # eval_pretrain: pretrain done, eval_pretrain pending
    for rid, run in state["runs"].items():
        if run["pretrain"]["status"] == COMPLETED and run["eval_pretrain"]["status"] == PENDING:
            return {"rid": rid, "phase": PH_EVAL_PRETRAIN, **run}
    # eval_finetune: finetune done, eval_finetune pending
    for rid, run in state["runs"].items():
        if run["finetune"]["status"] == COMPLETED and run["eval_finetune"]["status"] == PENDING:
            return {"rid": rid, "phase": PH_EVAL_FINETUNE, **run}
    return None


def get_progress_summary(state: Dict) -> Dict[str, int]:
    counts = {ph: {"pending": 0, "in_progress": 0, "completed": 0} for ph in ALL_PHASES}
    for run in state["runs"].values():
        for ph in ALL_PHASES:
            counts[ph][run[ph]["status"]] += 1
    return counts


def print_progress(state: Dict) -> None:
    counts = get_progress_summary(state)
    print("\n=== Ablation Pipeline Progress ===")
    for ph in ALL_PHASES:
        c = counts[ph]
        total = c["pending"] + c["in_progress"] + c["completed"]
        print(f"  {ph:20s}  {c['completed']}/{total} done  ({c['in_progress']} in-progress, {c['pending']} pending)")
    print()


# __ stale task recovery ___________________________________________________

STALE_HOURS = {
    PH_PRETRAIN: 50.0,
    PH_FINETUNE: 50.0,
    PH_EVAL_PRETRAIN: 6.0,
    PH_EVAL_FINETUNE: 6.0,
}


def _reset_stale(state: Dict, phase: str) -> None:
    cutoff = time.time() - STALE_HOURS[phase] * 3600
    changed = False
    for run in state["runs"].values():
        ph = run[phase]
        if ph["status"] != IN_PROGRESS or ph["started_at"] is None:
            continue
        t = time.mktime(time.strptime(ph["started_at"], "%Y-%m-%dT%H:%M:%S"))
        if t < cutoff:
            print(f"[state] {run['config_id']} | {run['fold_key']} | {phase}: "
                  f"stale in_progress since {ph['started_at']}, resetting to pending")
            ph["status"] = PENDING
            ph["started_at"] = None
            changed = True
    if changed:
        save_state(state)


# __ atomic claim functions _______________________________________________

def claim_next_pretrain() -> Optional[Dict]:
    """Atomically find and claim the next pending pretrain task."""
    with StateLock():
        state = load_state()
        _reset_stale(state, PH_PRETRAIN)
        task = get_next_pending_pretrain(state)
        if task is None:
            return None
        rid = task["rid"]
        mark_pretrain_started(state, rid)
        return task


def claim_next_finetune() -> Optional[Dict]:
    """Atomically find and claim the next pending finetune task."""
    with StateLock():
        state = load_state()
        _reset_stale(state, PH_PRETRAIN)
        _reset_stale(state, PH_FINETUNE)
        task = get_next_pending_finetune(state)
        if task is None:
            return None
        rid = task["rid"]
        mark_finetune_started(state, rid)
        return task


def claim_next_eval() -> Optional[Dict]:
    """Atomically find and claim the next pending eval task."""
    with StateLock():
        state = load_state()
        _reset_stale(state, PH_EVAL_PRETRAIN)
        _reset_stale(state, PH_EVAL_FINETUNE)
        task = get_next_pending_eval(state)
        if task is None:
            return None
        rid = task["rid"]
        phase = task["phase"]
        if state["runs"][rid][phase]["status"] == PENDING:
            mark_eval_started(state, rid, phase)
        return task
