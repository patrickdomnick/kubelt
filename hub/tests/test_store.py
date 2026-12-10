from kublet_hub.config import parse
from kublet_hub.store import HISTORY, Store


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_history_window_and_cap(tmp_path):
    clock = Clock()
    store = Store(tmp_path / "s.db", parse({}, {}), history_seconds=60, clock=clock)
    store.publish("t", "x", 1)
    clock.t += 10
    store.publish("t", "x", 2)  # same window: replaces the newest point
    assert store.metrics["x"].history == [2]
    for i in range(100):
        clock.t += 60
        store.publish("t", "x", i)
    hist = store.metrics["x"].history
    assert len(hist) == HISTORY and hist[-1] == 99 and hist[0] == 40


def test_survives_restart(tmp_path):
    cfg = parse({}, {})
    store = Store(tmp_path / "s.db", cfg, history_seconds=0)
    store.publish("t", "temp", 21.456, unit="°C", label="Temp")
    store.publish("t", "temp", 22)
    store.publish_list("t", "todo", "Todo", ["a", {"text": "b", "status": "alert"}])
    store.publish_group("t", "g", "Group", ["temp"])
    store.close()

    again = Store(tmp_path / "s.db", cfg)
    assert again.metric_doc("temp") == {
        "label": "Temp", "value": 22, "unit": "°C", "status": "ok", "history": [21.46, 22],
    }
    assert again.list_doc("todo")["items"][1] == {"text": "b", "status": "alert"}
    assert again.tiles_doc("g")["tiles"][0]["value"] == 22


def test_thresholds_above_below_and_glob(tmp_path):
    cfg = parse({"metrics": {
        "gh.n": {"warn": 5, "alert": 20, "label": "GitHub"},
        "nas.*.free_pct": {"warn": 20, "alert": 10, "below": True},
    }}, {})
    store = Store(":memory:", cfg)
    for value, expected in ((1, "ok"), (5, "warn"), (25, "alert")):
        store.publish("t", "gh.n", value)
        assert store.metric_doc("gh.n")["status"] == expected
    assert store.metric_doc("gh.n")["label"] == "GitHub"
    for value, expected in ((50, "ok"), (15, "warn"), (8, "alert")):
        store.publish("t", "nas.volume1.free_pct", value)
        assert store.metric_doc("nas.volume1.free_pct")["status"] == expected
    # a source-reported status wins when it is worse
    store.publish("t", "gh.n", 1, status="alert")
    assert store.metric_doc("gh.n")["status"] == "alert"


def test_text_metric_and_limits(tmp_path):
    cfg = parse({"groups": {"five": {"title": "Five", "metrics": ["a", "b", "c", "d", "e"]}},
                 "lists": {"l": {"title": "Renamed"}}}, {})
    store = Store(":memory:", cfg)
    store.publish("t", "a", None, text="degraded", status="alert")
    doc = store.metric_doc("a")
    assert doc["value"] is None and doc["text"] == "degraded" and doc["history"] == []
    tiles = store.tiles_doc("five")
    assert tiles["title"] == "Five" and len(tiles["tiles"]) == 4
    assert tiles["tiles"][0] == {"label": "a", "value": "degraded", "unit": "", "status": "alert"}
    store.publish_list("t", "l", "Orig", [str(i) for i in range(9)])
    lst = store.list_doc("l")
    assert lst["title"] == "Renamed" and len(lst["items"]) == 6 and lst["more"] == 3
