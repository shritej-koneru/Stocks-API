"""Offline regression tests. Run: python -m pytest tests"""
import os
import tempfile
from types import SimpleNamespace

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db".replace("\\", "/")
os.environ["ENVIRONMENT"] = "production"

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

import api
import database
from services.cache_manager import cache_manager
from services.indicators import indicator_service
from services.scraper_service import scraper_service
from services.scrapers import get_scraper


class FakeYahoo:
    """Stands in for the yfinance module (the network boundary)."""

    def __init__(self):
        self.closes = {"RELIANCE.NS": 100.0, "RELIANCE.BO": 200.0}

    def Ticker(self, symbol):
        base = self.closes.get(symbol)

        def history(start, end):
            if base is None:
                return pd.DataFrame()
            prices = [base + i for i in range(20)]
            return pd.DataFrame(
                {"Open": [p - 1 for p in prices], "High": [p + 2 for p in prices],
                 "Low": [p - 2 for p in prices], "Close": prices, "Volume": [1000] * 20},
                index=pd.date_range("2026-01-01", periods=20, freq="D", tz="Asia/Kolkata"),
            )

        info = {"currentPrice": base, "regularMarketChange": 0.0,
                "regularMarketChangePercent": 0.0} if base else {}
        return SimpleNamespace(history=history, info=info)


@pytest.fixture(autouse=True)
def clean():
    database.Base.metadata.drop_all(database.engine)
    database.init_db()
    cache_manager.clear_all()
    api.app.state.limiter.reset()
    get_scraper("yahoo")._yf = FakeYahoo()


@pytest.fixture
def db():
    session = database.SessionLocal()
    yield session
    session.close()


client = TestClient(api.app)


def test_same_symbol_can_be_saved_on_two_exchanges(db):
    a = scraper_service.get_or_create_stock(db, "RELIANCE", "NSE")
    b = scraper_service.get_or_create_stock(db, "RELIANCE", "BSE")
    assert a.id != b.id


def test_init_db_migrates_old_unique_symbol_index(monkeypatch):
    old = create_engine(f"sqlite:///{tempfile.mkdtemp()}/old.db".replace("\\", "/"))
    database.Base.metadata.create_all(old)
    with old.begin() as c:  # recreate the schema shipped before the fix
        c.execute(text("DROP INDEX ix_stocks_symbol"))
        c.execute(text("DROP INDEX idx_symbol_exchange"))
        c.execute(text("CREATE UNIQUE INDEX ix_stocks_symbol ON stocks (symbol)"))
        c.execute(text("CREATE INDEX idx_symbol_exchange ON stocks (symbol, exchange)"))
        c.execute(text("INSERT INTO stocks (symbol, exchange) VALUES ('RELIANCE', 'NSE')"))
    monkeypatch.setattr(database, "engine", old)

    database.init_db()
    database.init_db()  # must be safe to run on every startup

    unique = {i["name"]: bool(i["unique"]) for i in inspect(old).get_indexes("stocks")}
    assert unique["ix_stocks_symbol"] is False
    assert unique["idx_symbol_exchange"] is True
    with old.begin() as c:
        c.execute(text("INSERT INTO stocks (symbol, exchange) VALUES ('RELIANCE', 'BSE')"))
        assert c.execute(text("SELECT COUNT(*) FROM stocks")).scalar() == 2


def test_history_is_yahoo_daily_candles(db):
    result = scraper_service.get_historical_data(db, "RELIANCE", "NSE", 30)
    assert result["count"] == 20
    assert result["data"][0] == {"t": "2026-01-01T00:00:00Z", "o": 99.0, "h": 102.0,
                                 "l": 98.0, "c": 100.0, "v": 1000}


def test_history_is_cached_per_exchange(db):
    nse = scraper_service.get_historical_data(db, "RELIANCE", "NSE", 30)
    bse = scraper_service.get_historical_data(db, "RELIANCE", "BSE", 30)
    assert (nse["data"][0]["c"], bse["data"][0]["c"]) == (100.0, 200.0)


def test_unknown_symbol_history_is_404_and_not_cached(db):
    response = client.get("/api/v1/stocks/NOPE/history?exchange=NSE")
    assert response.status_code == 404
    get_scraper("yahoo")._yf.closes["NOPE.NS"] = 5.0
    assert client.get("/api/v1/stocks/NOPE/history?exchange=NSE").status_code == 200


def test_quote_polls_do_not_affect_indicators(db):
    for _ in range(3):
        cache_manager.current_price_cache.clear()
        scraper_service.fetch_and_store_quote(db, "RELIANCE", "NSE", "yahoo", False)
    result = indicator_service.get_indicator(db, "RELIANCE", "NSE", "sma", 14)
    assert len(result["data"]) == 7  # 20 daily closes, not 3 polls
    assert result["data"][-1]["value"] == 112.5


def test_indicators_do_not_mix_exchanges(db):
    nse = indicator_service.get_indicator(db, "RELIANCE", "NSE", "sma", 14)
    bse = indicator_service.get_indicator(db, "RELIANCE", "BSE", "sma", 14)
    assert bse["exchange"] == "BSE"
    assert bse["data"][-1]["value"] == nse["data"][-1]["value"] + 100


def test_legacy_not_found_stays_404(monkeypatch):
    monkeypatch.setattr(api, "get_stock_price", lambda t, e: {"error": "Invalid ticker"})
    assert client.get("/stock/NOPE/NASDAQ").status_code == 404


def test_v1_routes_are_rate_limited():
    url = "/api/v1/stocks/RELIANCE/history?exchange=NSE"
    codes = [client.get(url).status_code for _ in range(61)]
    assert codes[:60] == [200] * 60
    assert codes[60] == 429


def test_health_is_not_rate_limited():
    assert {client.get("/health").status_code for _ in range(70)} == {200}


@pytest.mark.parametrize("origin", ["https://my-app.vercel.app", "https://my-app.onrender.com",
                                    "http://localhost:5173"])
def test_production_cors_allows_intended_origins(origin):
    response = client.get("/health", headers={"Origin": origin})
    assert response.headers.get("access-control-allow-origin") == origin
    # no cookies or auth exist, so shared hosting domains must not get credentials
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize("origin", ["https://evil.example", "https://x.vercel.app.evil.example"])
def test_production_cors_rejects_other_origins(origin):
    response = client.get("/health", headers={"Origin": origin})
    assert "access-control-allow-origin" not in response.headers


def test_docker_image_runs_in_production_mode():
    with open("Dockerfile", encoding="utf-8") as f:
        assert "ENV ENVIRONMENT=production" in f.read()


def test_google_profile_without_company_name_fails_so_yahoo_is_used(monkeypatch):
    from types import SimpleNamespace
    from services.scrapers.google_scraper import GoogleFinanceScraper

    scraper = GoogleFinanceScraper()
    page = SimpleNamespace(text="<html><h1>Finance</h1></html>")
    monkeypatch.setattr(scraper, "_make_request", lambda *a, **k: page)

    assert scraper.get_stock_profile("AAPL", "NASDAQ") is None


def test_dashboard_page_is_served():
    from fastapi.testclient import TestClient
    from api import app

    response = TestClient(app).get("/dashboard")

    assert response.status_code == 200
    assert "Stocks-API Dashboard" in response.text


def test_yahoo_quote_uses_chart_data_when_info_is_blocked():
    import pandas as pd
    from services.scrapers.yahoo_scraper import YahooFinanceScraper

    class Ticker:
        history_metadata = {"longName": "Apple Inc.", "currency": "USD"}

        @property
        def info(self):
            raise RuntimeError("401 Invalid Crumb")

        def history(self, **kwargs):
            return pd.DataFrame({"Close": [100.0, 110.0], "Volume": [5, 7]})

    scraper = YahooFinanceScraper()
    scraper._yf = type("YF", (), {"Ticker": staticmethod(lambda symbol: Ticker())})
    quote = scraper.get_stock_quote("AAPL", "NASDAQ")
    assert (quote["price"], quote["previous_close"], quote["change"], quote["volume"]) == (110.0, 100.0, 10.0, 7)
    assert scraper.get_stock_profile("AAPL", "NASDAQ")["name"] == "Apple Inc."
