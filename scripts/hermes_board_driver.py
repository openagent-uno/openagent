"""Private subprocess bridge to an unmodified, local Hermes Kanban dispatcher.

The parent supplies the bounded model worker using dispatch_once's spawn_fn.
Input and output are one JSON value per line. Only use isolated fixture homes.
"""

import json
import os
from pathlib import Path


def emit(value):
    print("BOARD " + json.dumps(value), flush=True)


def main():
    home = Path(os.environ["HERMES_HOME"])
    if home.exists() or home.parent != Path.home():
        raise ValueError("Requires a new isolated home")
    home.mkdir()
    from hermes_cli import kanban_db as board
    from hermes_cli import kanban_db_connect as db
    from hermes_cli import kanban_db_dispatch as dispatch

    tasks = json.loads(input())
    with db.connect_closing() as conn:
        ids = []
        for t in tasks:
            ids.append(
                board.create_task(
                    conn,
                    title=t["instruction"][:150],
                    body=t["instruction"],
                    assignee="default",
                    workspace_kind="scratch",
                    parents=[ids[i] for i in t["needs"]],
                )
            )
        state = ["work"] * len(ids)
        for _ in range(32):
            wave = []

            def spawn(task, workspace, *, board=None, batch=wave):
                batch.append(task)

            outcome = dispatch.dispatch_once(
                conn,
                spawn_fn=spawn,
                max_spawn=3,
                max_in_progress=3,
                max_in_progress_per_profile=3,
                reconcile_orphans=False,
            )
            if len(outcome.spawned) != len(wave):
                raise RuntimeError("Spawn count mismatch")
            if not wave:
                break
            for card in wave:
                i = ids.index(card.id)
                args = {"expected_run_id": card.current_run_id}
                if not all(
                    board.get_task(conn, ids[j]).status == "done"
                    for j in tasks[i]["needs"]
                ):
                    raise RuntimeError("Unfinished parent")
                emit({"index": i, "lane": state[i], "run": card.current_run_id})
                action, value = json.loads(input())
                if action == "review":
                    ok = board.request_review(
                        conn, card.id, summary=value, reviewer="default", **args
                    )
                    state[i] = "review"
                elif action == "complete":
                    ok = board.complete_task(conn, card.id, result=value, **args)
                    state[i] = "done"
                elif action == "retry":
                    ok, _ = board.request_changes(conn, card.id, reason=value, **args)
                    state[i] = "work"
                elif action == "block":
                    ok = board.block_task(conn, card.id, reason=value, **args)
                    state[i] = "blocked"
                else:
                    raise ValueError("Unknown board operation")
                if not ok:
                    raise RuntimeError(f"Failed {action} on {i}")
        emit({"states": [board.get_task(conn, k).status for k in ids]})


if __name__ == "__main__":
    main()
