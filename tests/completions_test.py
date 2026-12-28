#!/usr/bin/env python3
"""
Unit tests for Completions: when it trusts events and when it asks Syncthing.
Uses a fake API, needs nothing but Python. Usage: tests/completions_test.py
"""

import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import syncthing_exporter as exporter

F, D, E = "folder", "device", "other-device"
SHARES = {(F, D), (F, E)}


def completion(need: int) -> dict[str, Any]:
    return {"completion": 100 if need == 0 else 50, "needBytes": need, "needItems": 0,
            "needDeletes": 0, "remoteState": "valid"}


class FakeSyncthing:
    """Answers the two calls Completions makes. `need` is what D and E need."""

    def __init__(self) -> None:
        self.need = 0
        self.start_time = "first start"
        self.events: list[dict[str, Any]] = []
        self.fail_events = False
        self.asked: list[str] = []

    def publish(self, need: int, device: str = D) -> None:
        self.need = need
        self.events.append({"id": len(self.events) + 1,
                            "data": {**completion(need), "folder": F, "device": device}})

    def get(self, path: str, **params: str) -> Any:
        if path == "/rest/events":
            if self.fail_events:
                raise OSError("no events")
            return [e for e in self.events if e["id"] > int(params["since"])]
        self.asked.append(params["device"])
        return completion(self.need)


class CompletionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.syncthing = FakeSyncthing()
        self.now = 1000.0
        self.connected = {D: True, E: True}
        self.shares = set(SHARES)
        self.completions = self.make(refresh=3600)
        self.collect()
        self.syncthing.asked.clear()

    def make(self, refresh: float) -> exporter.Completions:
        return exporter.Completions(exporter.Api(self.syncthing.get), refresh, lambda: self.now)

    def collect(self) -> dict[str, int]:
        """One collection; bytes needed per device."""
        self.completions.update(self.syncthing.start_time, dict(self.connected), self.shares)
        return {did: self.completions.get(fid, did)["needBytes"]
                for fid, did in sorted(self.shares)}

    def test_asks_nothing_when_nothing_happened(self) -> None:
        self.assertEqual(self.collect(), {D: 0, E: 0})
        self.assertEqual(self.syncthing.asked, [])

    def test_takes_the_latest_event(self) -> None:
        self.syncthing.publish(5)
        self.syncthing.publish(7)
        self.assertEqual(self.collect(), {D: 7, E: 0})
        self.assertEqual(self.collect(), {D: 7, E: 0})
        self.assertEqual(self.syncthing.asked, [])

    def test_asks_about_a_device_that_connects_or_disconnects(self) -> None:
        for connected in (False, True):
            self.syncthing.asked.clear()
            self.connected[D] = connected
            self.collect()
            self.collect()
            self.assertEqual(self.syncthing.asked, [D])

    def test_asks_again_after_a_restart(self) -> None:
        self.syncthing.publish(5)
        self.collect()
        self.syncthing.start_time, self.syncthing.events = "second start", []
        self.syncthing.need = 3
        self.assertEqual(self.collect(), {D: 3, E: 3})
        self.syncthing.publish(4)  # ID 1 again
        self.assertEqual(self.collect(), {D: 4, E: 3})
        self.assertEqual(self.syncthing.asked, [D, E])

    def test_asks_again_after_missed_events(self) -> None:
        for need in (1, 2, 3):
            self.syncthing.publish(need)
        del self.syncthing.events[0]
        self.assertEqual(self.collect(), {D: 3, E: 3})
        self.assertEqual(self.syncthing.asked, [D, E])
        self.collect()
        self.assertEqual(self.syncthing.asked, [D, E])

    def test_asks_every_time_while_events_fail(self) -> None:
        self.syncthing.fail_events = True
        self.collect()
        self.collect()
        self.assertEqual(self.syncthing.asked, [D, E] * 2)
        self.syncthing.fail_events = False
        self.collect()
        self.collect()
        self.assertEqual(self.syncthing.asked, [D, E] * 3)

    def test_asks_every_time_without_a_start_time(self) -> None:
        self.completions.update(None, self.connected, self.shares)
        self.completions.get(F, D)
        self.completions.update(None, self.connected, self.shares)
        self.completions.get(F, D)
        self.assertEqual(self.syncthing.asked, [D, D])

    def test_refreshes_regularly(self) -> None:
        self.now += 3599
        self.collect()
        self.assertEqual(self.syncthing.asked, [])
        self.now += 1
        self.collect()
        self.collect()
        self.assertEqual(self.syncthing.asked, [D, E])

    def test_asks_again_when_a_share_comes_back(self) -> None:
        self.shares = {(F, E)}
        self.collect()
        self.shares = set(SHARES)
        self.collect()
        self.assertEqual(self.syncthing.asked, [D])

    def test_refresh_interval_0_always_asks(self) -> None:
        self.completions = self.make(refresh=0)
        self.collect()
        self.collect()
        self.assertEqual(self.syncthing.asked, [D, E] * 2)

    def test_answer_overtaken_by_another_scrape_is_not_kept(self) -> None:
        self.connected[D] = False
        self.completions.update(self.syncthing.start_time, dict(self.connected), self.shares)
        original = self.syncthing.get

        def overlapping(path: str, **params: str) -> Any:
            answer = original(path, **params)
            if path == "/rest/db/completion":
                self.syncthing.publish(9)
                self.completions.update(
                    self.syncthing.start_time, dict(self.connected), self.shares)
            return answer
        self.completions._api = exporter.Api(overlapping)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.completions.get(F, D)["needBytes"], 0)
        self.assertEqual(self.completions.get(F, D)["needBytes"], 9)


class CollectorTest(unittest.TestCase):
    def test_a_failure_while_rendering_keeps_the_last_result(self) -> None:
        results = [[exporter.sample("syncthing_up", 1)], [exporter.sample("not_in_help", 1)]]
        collector = exporter.Collector(lambda: results.pop(0), 60)
        collector.run_once()
        first = collector.latest(0)
        collector.run_once()  # render raises KeyError for the unknown metric
        self.assertIsNotNone(first)
        self.assertEqual(collector.latest(0), first)


if __name__ == "__main__":
    unittest.main()
