"""Bounded cross-name and same-file lock checks."""

import signal
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from solet_manager.paths import ManagerPaths
from solet_manager.state_io import instance_lock


def main() -> None:
    signal.alarm(10)
    with TemporaryDirectory() as folder:
        root = Path(folder)
        paths = ManagerPaths(root, root, root)
        started = Event()
        paths.registry_path.write_text("")

        def update(name: str) -> None:
            with instance_lock(paths.lock_path(name)):
                started.set()
                with instance_lock(paths.registry_lock_path):
                    old = paths.registry_path.read_text()
                    paths.registry_path.write_text(old + name)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with instance_lock(paths.registry_lock_path):
                task = pool.submit(update, "other")
                assert started.wait(2)
                assert not task.done()
                paths.registry_path.write_text("first")
            task.result(timeout=3)
        update("registry")
        assert paths.registry_path.read_text() == "firstotherregistry"
    signal.alarm(0)


if __name__ == "__main__":
    main()
