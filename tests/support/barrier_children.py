import gc
from multiprocessing import resource_tracker

BARRIER_TIMEOUT = 60


def reap(procs):
    for p in procs:
        if p.is_alive():
            p.terminate()
    for p in procs:
        p.join()


def stop_resource_tracker():
    gc.collect()
    resource_tracker._resource_tracker._stop()
