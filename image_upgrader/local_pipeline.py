"""Bounded local image computation; never touches browsers, SQLite or GUI objects."""
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from dataclasses import dataclass

import imagehash
import numpy as np
from PIL import Image

from .core import fingerprint
from .matching import CandidateAssessment, normalized
from .image_io import original_ratio


@dataclass
class Features:
    ratio: float
    phash: object
    dhash: object
    rgb: object


class LocalPipeline:
    def __init__(self, metrics, enabled=True):
        self.metrics, self.enabled = metrics, enabled
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='image-local')
        self.jobs = OrderedDict()
        self.fingerprints = {}

    def _compute(self, path):
        with self.metrics.measure('local_compute'):
            with normalized(path) as image:
                return Features(original_ratio(image), imagehash.phash(image), imagehash.dhash(image),
                                np.asarray(image.resize((128,128),Image.Resampling.LANCZOS),dtype=np.float32))

    def _fingerprint(self, path):
        # Size and mtime identify an unchanged file between comparisons; a real
        # content change (as in playback or re-download) gets a fresh hash.
        key = str(path)
        try:
            stat = path.stat()
            signature = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            return fingerprint(path)
        cached = self.fingerprints.get(key)
        if cached and cached[0] == signature:
            return cached[1]
        value = fingerprint(path)
        self.fingerprints[key] = (signature, value)
        return value

    def prefetch(self, path):
        if not self.enabled:
            return
        self._job(path, only_if_room=True)

    def _job(self, path, only_if_room=False):
        key = (str(path),self._fingerprint(path))
        if key in self.jobs:
            self.jobs.move_to_end(key)
            self.metrics.add('feature_hit',count=1)
            return self.jobs[key]
        if only_if_room and sum(not f.done() for f in self.jobs.values()) >= 4:
            return None
        job = self.executor.submit(self._compute,path)
        self.jobs[key] = job
        while len(self.jobs)>64:
            _, old = self.jobs.popitem(last=False)
            old.cancel()
        return job

    def assess(self, first, second, group=False):
        a, b = self._job(first).result(), self._job(second).result()
        ratio = abs(b.ratio/a.ratio-1)
        phash, dhash = int(a.phash-b.phash), int(a.dhash-b.dhash)
        error = float(np.abs(a.rgb-b.rgb).mean()/255)
        bound, pixels = (4,.03) if group else (6,.05)
        return CandidateAssessment(phash,dhash,ratio,error,ratio<=.01+1e-12 and phash<=bound and dhash<=bound and error<=pixels)

    def close(self):
        self.executor.shutdown(wait=True,cancel_futures=True)
