import csv
import io
import logging
import os
from multiprocessing import get_context
from threading import Event, Thread
from zipfile import ZipFile

import pytest
from google.transit.gtfs_realtime_pb2 import FeedMessage

from services.refresh_executor import RefreshStopped, RefreshWorker
from services.ztm_realtime_delays import (
    GTFSRealtimeError,
    ZTMRealtimeDelays,
    _init_realtime,
    _realtime_entries,
)
from services.ztm_schedule_repository import ScheduleRepository
from services.ztm_service import ZTMService, _load_static_schedules
from services.ztm_service_alerts import ZTMServiceAlerts, _load_alerts


def _trip_feed(self):
    return FeedMessage(header={"gtfs_realtime_version": "2.0"})


def _missing_positions(self):
    raise GTFSRealtimeError("positions unavailable")


def _alerts_feed(self):
    feed = _trip_feed(self)
    entity = feed.entity.add(id="test-alert")
    entity.alert.header_text.translation.add(text="Test alert")
    entity.alert.informed_entity.add(route_id="R1")
    return feed


def _missing_catalog(self):
    raise OSError("catalog unavailable")


def _use_local_feeds():
    ZTMService.fetch_vehicle_catalog = _missing_catalog
    ZTMServiceAlerts.fetch_feed = _alerts_feed


def _setup_realtime(entries):
    ZTMRealtimeDelays.fetch_feed = _trip_feed
    ZTMRealtimeDelays.fetch_vehicle_positions = _missing_positions
    _init_realtime(entries)


def test_spawned_refresh_workers_use_controlled_feeds(tmp_path, sample_gtfs, caplog):
    path = tmp_path / "schedule.zip"
    with ZipFile(path, "w") as archive:
        for name, rows in sample_gtfs.items():
            stream = io.StringIO()
            if rows:
                writer = csv.DictWriter(
                    stream, fieldnames=list(dict.fromkeys(key for row in rows for key in row))
                )
                writer.writeheader()
                writer.writerows(rows)
            archive.writestr(f"{name}.txt", stream.getvalue())

    caplog.set_level(logging.INFO, logger="server")
    stop = Event()
    with RefreshWorker(stop, initializer=_use_local_feeds) as worker:
        assert worker.run(os.getpid) != os.getpid()
        entries, catalog = worker.run(_load_static_schedules, None, path, ())
        assert entries[0].schedule.get_stop("S1") is not None
        assert catalog is None
        assert len(worker.run(_load_alerts).alerts) == 1

    realtime = ZTMRealtimeDelays(ScheduleRepository(entries))
    with RefreshWorker(
        stop, initializer=_setup_realtime, initargs=(_realtime_entries(entries),)
    ) as worker:
        snapshot = realtime.refresh(executor=worker)
        assert realtime.snapshot is snapshot
        assert not snapshot.trips

        worker.run(_fail_realtime_fetch)
        with pytest.raises(RuntimeError, match="positions unavailable"):
            realtime.refresh(executor=worker)
        assert realtime.snapshot is snapshot

    assert "OSError: catalog unavailable" in caplog.text
    assert "continuing with trip updates only" in caplog.text


def _fail_realtime_fetch():
    ZTMRealtimeDelays.fetch_feed = _missing_positions


def _block_worker(ready):
    global _worker_ready
    _worker_ready = ready


def _long_refresh():
    _worker_ready.set()
    Event().wait(30)


def test_stop_interrupts_an_active_worker():
    ready = get_context("spawn").Event()
    stop = Event()
    with RefreshWorker(stop, initializer=_block_worker, initargs=(ready,)) as worker:
        pid = worker.process.pid

        def request_stop():
            ready.wait(timeout=5)
            stop.set()

        thread = Thread(target=request_stop)
        thread.start()
        try:
            with pytest.raises(RefreshStopped):
                worker.run(_long_refresh)
            assert ready.is_set()
        finally:
            thread.join()
    assert pid not in {child.pid for child in get_context("spawn").active_children()}
