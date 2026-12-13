"""Run at most two independent units, retaining the order of the inputs."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import ContextVar, copy_context
from threading import Event, Lock

from .db import transaction


_started = ContextVar('unit_dispatch_started', default=None)
_guard = ContextVar('unit_dispatch_guard', default=None)


def pause_requested(db, rid):
    return bool(db.execute("""SELECT 1 FROM continuous_run c, json_each(c.cursor,'$.ownedRuns') r
        WHERE c.pause_requested AND c.state IN ('running','paused') AND r.value=? LIMIT 1""",
                           (rid,)).fetchone())


def requeue_paused(wb, rid):
    """The continuous queue retains ownership until the director resumes it."""
    with transaction(wb.db_path) as db:
        if db.execute("UPDATE run SET status='queued' WHERE id=? AND status='running'", (rid,)).rowcount:
            db.execute("UPDATE task SET state='queued' WHERE id=(SELECT task_id FROM run WHERE id=?)",
                       (rid,))
    return []


def check_dispatch(db):
    guard = _guard.get()
    if guard is not None:
        callback, stopped = guard
        callback(db, stopped)


def notify_dispatch():
    """Let the next unit prepare once its predecessor reaches the executor."""
    event = _started.get()
    if event is not None:
        event.set()


def ordered_pair_map(items, worker, *, ordered_start=False, before_dispatch=None):
    """Stop admitting new work on error, then drain in-flight receipts before raising."""
    items = list(items)
    results = [None] * len(items)
    stopped = Event()
    errors = []
    lock = Lock()

    def execute(index, started):
        _started.set(started)
        _guard.set((before_dispatch, stopped) if before_dispatch else None)
        try:
            if not stopped.is_set():
                results[index] = worker(items[index], stopped)
        except BaseException as error:
            with lock:
                errors.append(error)
                stopped.set()
        finally:
            # Reused checkpoints and input failures never reach the executor.
            notify_dispatch()

    pending = set()
    index = 0
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='unit') as pool:
        while pending or index < len(items):
            while index < len(items) and len(pending) < 2 and not stopped.is_set():
                started = Event() if ordered_start else None
                pending.add(pool.submit(copy_context().run, execute, index, started))
                index += 1
                if started is not None:
                    started.wait()
            if not pending or stopped.is_set():
                break
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                future.result()
    if errors:
        raise errors[0]
    return results
