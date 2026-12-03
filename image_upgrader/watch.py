"""Stable-file discovery independent from the UI and processing queues."""
import os
import time
from pathlib import Path
from threading import Event, Thread

from .core import EXTENSIONS, BACKUP_DIR


class StableDirectoryWatch:
    def __init__(self, root, stable_seconds=4, clock=time.monotonic):
        self.root, self.stable_seconds, self.clock = Path(root).resolve(), stable_seconds, clock
        self.known, self.changed, self.initialized = {}, {}, False

    def snapshot(self):
        found = {}
        for folder, directories, files in os.walk(self.root,followlinks=False):
            parent=Path(folder)
            def visible(path):
                try:
                    return not path.name.startswith('.') and not path.is_symlink() and not (getattr(path.stat(),'st_file_attributes',0)&(2|0x400))
                except OSError:
                    return False
            directories[:] = [name for name in directories if name != BACKUP_DIR and visible(parent/name)]
            for name in files:
                path=parent/name
                if path.suffix.lower() in EXTENSIONS and visible(path):
                    try:
                        stat=path.stat()
                        found[str(path)]=(stat.st_size,stat.st_mtime_ns)
                    except OSError:
                        pass
        return found

    def poll(self):
        current, now = self.snapshot(), self.clock()
        if not self.initialized:
            self.known, self.initialized = current, True
            return []
        ready=[]
        for path, signature in current.items():
            if self.known.get(path)==signature:
                self.changed.pop(path,None)
                continue
            previous=self.changed.get(path)
            if not previous or previous[0]!=signature:
                self.changed[path]=(signature,now)
            elif signature[0] and now-previous[1]>=self.stable_seconds:
                ready.append((path,signature))
                self.known[path]=signature
                self.changed.pop(path,None)
        for path in set(self.known)-set(current):
            self.known.pop(path,None)
        for path in set(self.changed)-set(current):
            self.changed.pop(path,None)
        return ready


class WatchService:
    def __init__(self, root, emit, error):
        self.watch, self.emit, self.error = StableDirectoryWatch(root), emit, error
        self.stop_event=Event()
        self.thread=Thread(target=self.run,name='image-directory-watch',daemon=True)

    def start(self):
        self.watch.poll()  # Establish a baseline before enabling the UI switch.
        self.thread.start()

    def run(self):
        while not self.stop_event.wait(2):
            try:
                ready=self.watch.poll()
                if self.stop_event.is_set():return
                if ready:
                    self.emit(ready)
            except Exception as exc:
                # A watcher failure must not silently kill the background thread.
                if not self.stop_event.is_set():self.error(f'目录监控暂时失败，将稍后重试：{exc}')

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=2.5)
