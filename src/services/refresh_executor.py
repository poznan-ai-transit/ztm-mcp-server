from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context


def refresh_executor(**kwargs) -> ProcessPoolExecutor:
    """Start workers with a fresh interpreter, even when called from a thread."""
    return ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn"), **kwargs)
