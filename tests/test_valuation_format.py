"""Every formatted field in get_valuation_metrics against known yfinance inputs."""

import pytest

from tradingagents.dataflows.valuation import format_current_multiples


@pytest.mark.unit
def test_every_formatted_field_matches_known_inputs():
    info = {
        "longName": "Example Co",
        "sector": "Technology",
        "industry": "Software",
        "marketCap": 3_400_000_000_000,
        "enterpriseValue": 3_500_000_000_000,
        "currentPrice": 190.5,
        "trailingPE": 30.2,
        "forwardPE": 28.1,
        "enterpriseToEbitda": 22.4,
        "enterpriseToRevenue": 8.5,
        "priceToSalesTrailingTwelveMonths": 9.1,
        "priceToBook": 45.2,
        "pegRatio": 2.15,
        # yfinance already returns these in percent units.
        "dividendYield": 0.44,
        "debtToEquity": 150.5,
        "beta": 1.2,
        # Decimal fractions.
        "revenueGrowth": 0.08,
        "earningsGrowth": 0.12,
        "grossMargins": 0.46,
        "ebitdaMargins": 0.35,
        "profitMargins": 0.25,
        "returnOnEquity": 1.50,
        "returnOnAssets": 0.30,
        "freeCashflow": 100_000_000_000,
    }
    text = format_current_multiples("AAPL", info)
    expected = {
        "Trailing P/E": "30.2x",
        "Forward P/E": "28.1x",
        "EV / EBITDA": "22.4x",
        "EV / Revenue": "8.5x",
        "Price / Sales (TTM)": "9.1x",
        "Price / Book": "45.2x",
        "PEG Ratio": "2.15x",
        "Dividend Yield": "0.44%",
        "Beta": "1.20",
        "Revenue Growth (YoY)": "8.0%",
        "Earnings Growth (YoY)": "12.0%",
        "Gross Margin": "46.0%",
        "EBITDA Margin": "35.0%",
        "Net Profit Margin": "25.0%",
        "Return on Equity": "150.0%",
        "Return on Assets": "30.0%",
        "Debt / Equity": "1.5x",
        "Free Cash Flow": "$100.0B",
        "Market Cap": "$3.4T",
        "Enterprise Value": "$3.5T",
        "Current Price": "$190.50",
    }
    for label, value in expected.items():
        assert f"{label}" in text
        assert value in text
    assert "44.0%" not in text
    assert "150.5x" not in text
    assert "15050.0%" not in text
