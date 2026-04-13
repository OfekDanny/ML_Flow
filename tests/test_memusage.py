"""Tests for scrapy.extensions.memusage.MemoryUsage"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from scrapy import signals
from scrapy.exceptions import NotConfigured
from scrapy.extensions.memusage import MemoryUsage
from scrapy.utils.test import get_crawler


def _make_crawler(settings=None):
    """Return a crawler configured to enable the MemoryUsage extension."""
    base = {
        "MEMUSAGE_ENABLED": True,
        "MEMUSAGE_LIMIT_MB": 0,
        "MEMUSAGE_WARNING_MB": 0,
        "MEMUSAGE_CHECK_INTERVAL_SECONDS": 60.0,
    }
    if settings:
        base.update(settings)
    return get_crawler(settings_dict=base)


class TestMemoryUsageInit:
    def test_raises_not_configured_when_disabled(self):
        crawler = get_crawler(settings_dict={"MEMUSAGE_ENABLED": False})
        with pytest.raises(NotConfigured):
            MemoryUsage(crawler)

    def test_raises_not_configured_on_missing_resource_module(self):
        crawler = _make_crawler()
        with patch("scrapy.extensions.memusage.import_module", side_effect=ImportError):
            with pytest.raises(NotConfigured):
                MemoryUsage(crawler)

    def test_from_crawler(self):
        crawler = _make_crawler()
        with patch("scrapy.extensions.memusage.import_module"):
            ext = MemoryUsage.from_crawler(crawler)
        assert ext.crawler is crawler

    def test_signals_connected(self):
        crawler = _make_crawler()
        connected = []
        original_connect = crawler.signals.connect

        def track_connect(handler, signal):
            connected.append(signal)
            return original_connect(handler, signal=signal)

        with patch.object(crawler.signals, "connect", side_effect=track_connect):
            with patch("scrapy.extensions.memusage.import_module"):
                MemoryUsage(crawler)

        assert signals.engine_started in connected
        assert signals.engine_stopped in connected


class TestGetVirtualSize:
    def test_returns_integer(self):
        crawler = _make_crawler()
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_resource.getrusage.return_value.ru_maxrss = 1024
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)

        import sys

        if sys.platform == "darwin":
            assert ext.get_virtual_size() == 1024
        else:
            assert ext.get_virtual_size() == 1024 * 1024


class TestCheckWarning:
    def _make_ext(self, warning_mb=100):
        crawler = _make_crawler({"MEMUSAGE_WARNING_MB": warning_mb})
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()
        return ext, crawler

    def test_warning_not_triggered_below_threshold(self):
        ext, crawler = self._make_ext(warning_mb=100)
        # 50 MB < 100 MB threshold
        with patch.object(ext, "get_virtual_size", return_value=50 * 1024 * 1024):
            ext._check_warning()
        crawler.stats.set_value.assert_not_called()
        assert not ext.warned

    def test_warning_triggered_above_threshold(self):
        ext, crawler = self._make_ext(warning_mb=100)
        signals_sent = []
        crawler.signals.send_catch_log = lambda signal, **kwargs: signals_sent.append(signal)

        # 150 MB > 100 MB threshold
        with patch.object(ext, "get_virtual_size", return_value=150 * 1024 * 1024):
            ext._check_warning()

        crawler.stats.set_value.assert_called_once_with("memusage/warning_reached", 1)
        assert signals.memusage_warning_reached in signals_sent
        assert ext.warned is True

    def test_warning_triggered_only_once(self):
        ext, crawler = self._make_ext(warning_mb=100)
        signals_sent = []
        crawler.signals.send_catch_log = lambda signal, **kwargs: signals_sent.append(signal)

        with patch.object(ext, "get_virtual_size", return_value=150 * 1024 * 1024):
            ext._check_warning()
            ext._check_warning()  # second call should be a no-op

        assert crawler.stats.set_value.call_count == 1
        assert len(signals_sent) == 1

    def test_warning_logs_at_warning_level(self, caplog):
        ext, crawler = self._make_ext(warning_mb=100)
        crawler.signals.send_catch_log = MagicMock()

        with caplog.at_level(logging.WARNING, logger="scrapy.extensions.memusage"):
            with patch.object(ext, "get_virtual_size", return_value=150 * 1024 * 1024):
                ext._check_warning()

        assert any("Memory usage reached" in r.message for r in caplog.records)


class TestCheckLimit:
    def _make_ext(self, limit_mb=100):
        crawler = _make_crawler({"MEMUSAGE_LIMIT_MB": limit_mb})
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()
        crawler.engine = MagicMock()
        crawler.engine.spider = MagicMock()  # spider is running
        return ext, crawler

    def test_limit_not_triggered_below_threshold(self):
        ext, crawler = self._make_ext(limit_mb=100)

        with patch.object(ext, "get_virtual_size", return_value=50 * 1024 * 1024):
            ext._check_limit()

        crawler.stats.set_value.assert_not_called()

    def test_limit_triggered_above_threshold(self):
        ext, crawler = self._make_ext(limit_mb=100)

        with patch("scrapy.extensions.memusage._schedule_coro") as mock_schedule:
            with patch.object(ext, "get_virtual_size", return_value=150 * 1024 * 1024):
                ext._check_limit()

        crawler.stats.set_value.assert_called_once_with("memusage/limit_reached", 1)
        mock_schedule.assert_called_once()

    def test_limit_calls_close_spider_when_spider_running(self):
        ext, crawler = self._make_ext(limit_mb=100)
        crawler.engine.spider = MagicMock()  # spider is present

        close_spider_coro = MagicMock()
        crawler.engine.close_spider_async = MagicMock(return_value=close_spider_coro)

        with patch("scrapy.extensions.memusage._schedule_coro") as mock_schedule:
            with patch.object(ext, "get_virtual_size", return_value=200 * 1024 * 1024):
                ext._check_limit()

        crawler.engine.close_spider_async.assert_called_once_with(reason="memusage_exceeded")
        mock_schedule.assert_called_once_with(close_spider_coro)

    def test_limit_calls_stop_async_when_no_spider(self):
        ext, crawler = self._make_ext(limit_mb=100)
        crawler.engine.spider = None  # no spider running

        stop_coro = MagicMock()
        crawler.stop_async = MagicMock(return_value=stop_coro)

        with patch("scrapy.extensions.memusage._schedule_coro") as mock_schedule:
            with patch.object(ext, "get_virtual_size", return_value=200 * 1024 * 1024):
                ext._check_limit()

        crawler.stop_async.assert_called_once()
        mock_schedule.assert_called_once_with(stop_coro)

    def test_limit_logs_error_above_threshold(self, caplog):
        ext, crawler = self._make_ext(limit_mb=100)

        with caplog.at_level(logging.ERROR, logger="scrapy.extensions.memusage"):
            with patch("scrapy.extensions.memusage._schedule_coro"):
                with patch.object(ext, "get_virtual_size", return_value=150 * 1024 * 1024):
                    ext._check_limit()

        assert any("Shutting down Scrapy" in r.message for r in caplog.records)

    def test_below_limit_logs_info(self, caplog):
        ext, crawler = self._make_ext(limit_mb=100)

        with caplog.at_level(logging.INFO, logger="scrapy.extensions.memusage"):
            with patch.object(ext, "get_virtual_size", return_value=50 * 1024 * 1024):
                ext._check_limit()

        assert any("Peak memory usage" in r.message for r in caplog.records)


class TestUpdate:
    def test_update_sets_max_stat(self):
        crawler = _make_crawler()
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()

        with patch.object(ext, "get_virtual_size", return_value=200 * 1024 * 1024):
            ext.update()

        crawler.stats.max_value.assert_called_once_with("memusage/max", 200 * 1024 * 1024)


class TestEngineStartedStopped:
    def test_engine_started_sets_startup_stat(self):
        crawler = _make_crawler()
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()

        with patch("scrapy.extensions.memusage.create_looping_call") as mock_lc:
            mock_task = MagicMock()
            mock_lc.return_value = mock_task
            with patch.object(ext, "get_virtual_size", return_value=100 * 1024 * 1024):
                ext.engine_started()

        crawler.stats.set_value.assert_called_once_with("memusage/startup", 100 * 1024 * 1024)

    def test_engine_started_creates_update_task(self):
        crawler = _make_crawler()
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()

        tasks_started = []

        def mock_create_looping_call(func):
            task = MagicMock()
            task.start = lambda interval, now=False: tasks_started.append(func)
            return task

        with patch("scrapy.extensions.memusage.create_looping_call", side_effect=mock_create_looping_call):
            with patch.object(ext, "get_virtual_size", return_value=50 * 1024 * 1024):
                ext.engine_started()

        assert ext.update in tasks_started

    def test_engine_started_creates_limit_task_when_limit_set(self):
        crawler = _make_crawler({"MEMUSAGE_LIMIT_MB": 512})
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()

        tasks_started = []

        def mock_create_looping_call(func):
            task = MagicMock()
            task.start = lambda interval, now=False: tasks_started.append(func)
            return task

        with patch("scrapy.extensions.memusage.create_looping_call", side_effect=mock_create_looping_call):
            with patch.object(ext, "get_virtual_size", return_value=50 * 1024 * 1024):
                ext.engine_started()

        assert ext._check_limit in tasks_started

    def test_engine_started_creates_warning_task_when_warning_set(self):
        crawler = _make_crawler({"MEMUSAGE_WARNING_MB": 256})
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()

        tasks_started = []

        def mock_create_looping_call(func):
            task = MagicMock()
            task.start = lambda interval, now=False: tasks_started.append(func)
            return task

        with patch("scrapy.extensions.memusage.create_looping_call", side_effect=mock_create_looping_call):
            with patch.object(ext, "get_virtual_size", return_value=50 * 1024 * 1024):
                ext.engine_started()

        assert ext._check_warning in tasks_started

    def test_engine_stopped_stops_running_tasks(self):
        crawler = _make_crawler()
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()

        mock_task = MagicMock()
        mock_task.running = True
        ext.tasks = [mock_task]

        ext.engine_stopped()

        mock_task.stop.assert_called_once()

    def test_engine_stopped_skips_non_running_tasks(self):
        crawler = _make_crawler()
        with patch("scrapy.extensions.memusage.import_module") as mock_import:
            mock_resource = MagicMock()
            mock_import.return_value = mock_resource
            ext = MemoryUsage(crawler)
        crawler.stats = MagicMock()

        mock_task = MagicMock()
        mock_task.running = False
        ext.tasks = [mock_task]

        ext.engine_stopped()

        mock_task.stop.assert_not_called()
