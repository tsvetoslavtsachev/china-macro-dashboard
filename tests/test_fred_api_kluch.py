"""ПРОЦЕСМ4: петте FRED серии през официалното API с ключ, когато FRED_API_KEY е в средата.

Без мрежа: requests.get в sources.fred_csv се подменя. Ключът тук е измислен.
"""
from __future__ import annotations

import logging

import pandas as pd
import pytest
import requests

import sources.fred_csv as fc

FAKE_KEY = "testkey0000fake0000notreal0000xx"

FRED_CSV_TEXT = (
    "observation_date,QCNN628BIS\n"
    "2024-01-01,100.0\n2024-04-01,101.0\n2024-07-01,.\n2024-10-01,99.0\n"
    "2025-01-01,110.0\n2025-04-01,100.0\n2025-07-01,102.0\n"
)

FRED_API_JSON = {
    "realtime_start": "2026-12-01", "units": "lin", "file_type": "json",
    "observations": [
        {"realtime_start": "2026-12-01", "realtime_end": "2026-12-01", "date": d, "value": v}
        for d, v in [("2024-01-01", "100.0"), ("2024-04-01", "101.0"), ("2024-07-01", "."),
                     ("2024-10-01", "99.0"), ("2025-01-01", "110.0"), ("2025-04-01", "100.0"),
                     ("2025-07-01", "102.0")]
    ],
}


class _Resp:
    def __init__(self, status=200, text="", payload=None, url=""):
        self.status_code = status
        self.text = text
        self._payload = payload
        self.url = url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} Client Error: Bad Request for url: {self.url}")

    def json(self):
        return self._payload


def _fake_get(calls):
    def get(url, params=None, headers=None, timeout=None):
        calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        if url == fc.FRED_API_URL:
            return _Resp(payload=FRED_API_JSON)
        if url == fc.FRED_CSV_URL:
            return _Resp(text=FRED_CSV_TEXT)
        raise AssertionError(f"неочакван адрес {url}")
    return get


def _adapter(tmp_path):
    return fc.FredCsvAdapter(cache_path="c.json", base_dir=tmp_path, retry_backoff=[])


# (а) с ключ → API-то, същата форма като CSV пътя
def test_with_key_calls_api_and_same_shape(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fc.requests, "get", _fake_get(calls))

    monkeypatch.delenv("FRED_API_KEY", raising=False)
    s_csv = _adapter(tmp_path / "csv").fetch("CN_BIS_PROPERTY_YOY", "QCNN628BIS@qend@yoy", "quarterly")
    assert [c["url"] for c in calls] == [fc.FRED_CSV_URL]

    calls.clear()
    monkeypatch.setenv("FRED_API_KEY", FAKE_KEY)
    s_api = _adapter(tmp_path / "api").fetch("CN_BIS_PROPERTY_YOY", "QCNN628BIS@qend@yoy", "quarterly")
    assert [c["url"] for c in calls] == [fc.FRED_API_URL]
    p = calls[0]["params"]
    assert p["series_id"] == "QCNN628BIS" and p["file_type"] == "json" and p["api_key"] == FAKE_KEY
    # родна честота и мерна единица, както fredgraph.csv по подразбиране
    assert not {"frequency", "aggregation_method", "units"} & set(p)
    assert calls[0]["timeout"] == 30

    assert not s_api.empty
    pd.testing.assert_series_equal(s_api, s_csv)


def test_parse_identical_for_both_paths():
    via_api = fc.parse_fred_csv(fc.observations_json_to_csv(FRED_API_JSON, "QCNN628BIS"))
    via_csv = fc.parse_fred_csv(FRED_CSV_TEXT)
    pd.testing.assert_series_equal(via_api, via_csv)
    assert pd.Timestamp("2024-07-01") not in via_api.index   # "." се пропуска и по двата пътя


# (б) без ключ (или празен) → старият път
@pytest.mark.parametrize("val", [None, "", "   "])
def test_without_key_uses_fredgraph(tmp_path, monkeypatch, val):
    calls = []
    monkeypatch.setattr(fc.requests, "get", _fake_get(calls))
    if val is None:
        monkeypatch.delenv("FRED_API_KEY", raising=False)
    else:
        monkeypatch.setenv("FRED_API_KEY", val)
    s = _adapter(tmp_path).fetch("CN_REER", "RBCNBIS", "monthly")
    assert [c["url"] for c in calls] == [fc.FRED_CSV_URL]
    assert calls[0]["params"] == {"id": "RBCNBIS"} and not s.empty


# (в) паднала заявка: ключът не излиза в грешка, лог, маркер или кеш; серията пак пада
@pytest.mark.parametrize("kind", ["http400", "http500", "timeout", "conn", "other"])
def test_key_never_leaks_on_failure(tmp_path, monkeypatch, caplog, kind):
    monkeypatch.setenv("FRED_API_KEY", FAKE_KEY)
    full_url = f"{fc.FRED_API_URL}?series_id=RBCNBIS&api_key={FAKE_KEY}&file_type=json"

    def get(url, params=None, headers=None, timeout=None):
        if kind == "http400":
            return _Resp(status=400, url=full_url)
        if kind == "http500":
            return _Resp(status=500, url=full_url)
        if kind == "timeout":
            raise requests.exceptions.ReadTimeout(f"Read timed out. url: {full_url}")
        if kind == "conn":
            raise requests.exceptions.ConnectionError(f"Max retries exceeded with url: {full_url}")
        raise requests.exceptions.ChunkedEncodingError(f"broken: {full_url}")

    monkeypatch.setattr(fc.requests, "get", get)

    a = _adapter(tmp_path)
    with pytest.raises(RuntimeError) as ei:
        a._download("RBCNBIS")
    assert FAKE_KEY not in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__

    caplog.set_level(logging.DEBUG)
    s = a.fetch("CN_REER", "RBCNBIS", "monthly")
    assert s.empty and "CN_REER" in a._fetch_failures            # падането не е омекотено
    assert FAKE_KEY not in caplog.text
    a.save_cache()
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert FAKE_KEY not in f.read_text(encoding="utf-8", errors="ignore")


def test_api_error_classification_unchanged(monkeypatch):
    from sources._base import classify_fetch_error
    assert classify_fetch_error(RuntimeError("FRED API X: HTTP 400: Bad Request")) == "permanent"
    assert classify_fetch_error(RuntimeError("FRED API X: HTTP 500: boom")) == "transient"
    assert classify_fetch_error(RuntimeError("FRED API X: timed out: x")) == "transient"


def test_key_not_kept_on_adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", FAKE_KEY)
    a = _adapter(tmp_path)
    assert FAKE_KEY not in repr(vars(a))
