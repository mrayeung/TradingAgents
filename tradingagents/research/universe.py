"""Master research universe.

``config/universe.csv`` is the default list the numeric screen and the batch
portfolio manager read. Columns are exactly ``ticker,tab,cluster,status,basket``.
Basket ``2`` (or status ``Basket 2``) is the speculative sleeve: the screen
treats it as the catalyst basket, and the batch ranker applies the
speculative-sleeve cap. ``cluster`` is the batch manager's cluster key
(at most ``max_names_per_cluster`` names, default 2).
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

COLUMNS = ("ticker", "tab", "cluster", "status", "basket")

_BASKET_2 = {"2", "basket 2", "basket_2"}

# Universe tab → numeric_screen.sector_overrides key. Tabs that are not
# listed keep the industrial / technology gates (screen_sector is None).
_TAB_TO_SECTOR = {
    "financials": "financials",
    "utilities": "utilities",
    "real estate": "reits",
    "commodities": "commodities",
}


def screen_sector_for(tab: str, cluster: str) -> str | None:
    """Map a universe tab and cluster onto a sector override.

    Energy is industrial except the Midstream cluster, which uses the
    midstream leverage cap. Every other tab is either one override or the
    default industrial gates.
    """
    tab_key = (tab or "").strip().lower()
    cluster_key = (cluster or "").strip().lower()
    if cluster_key == "midstream" or tab_key == "midstream":
        return "midstream"
    return _TAB_TO_SECTOR.get(tab_key)


def is_royalty_cluster(cluster: str) -> bool:
    text = (cluster or "").strip().lower()
    return "royalt" in text or text.startswith("stream")


# Operating-lease debt. Cluster text is the universe's own label.
# "Crypto / retail trading" is financials and is excluded by tab.
# MGM is a casino filed under Sports betting, so the ticker is listed too.
_OPERATING_LEASE_CLUSTERS = {
    "off-price",
    "home improvement",
    "auto parts",
    "specialty retail",
    "restaurants",
    "travel",
}
_OPERATING_LEASE_TICKERS = {"MGM"}
_OPERATING_LEASE_WORDS = ("retail", "restaurant", "hotel", "casino")


def include_operating_leases_for(ticker: str, tab: str, cluster: str) -> bool:
    """Casinos, retail, restaurants, and hotels keep operating leases in debt."""
    if (tab or "").strip().lower() == "financials":
        return False
    if (ticker or "").strip().upper() in _OPERATING_LEASE_TICKERS:
        return True
    cluster_key = (cluster or "").strip().lower()
    if cluster_key in _OPERATING_LEASE_CLUSTERS:
        return True
    return any(word in cluster_key for word in _OPERATING_LEASE_WORDS)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def universe_candidates(config: dict | None = None) -> list[Path]:
    """Places a master list may live: configured path, CWD, then the repo copy."""
    configured = (config or {}).get("universe_file")
    found: list[Path] = []
    if configured:
        raw = Path(configured)
        if raw.is_absolute():
            found.append(raw)
        else:
            found.append(Path.cwd() / raw)
            found.append(_repo_root() / raw)
    else:
        found.append(Path.cwd() / "config" / "universe.csv")
        found.append(_repo_root() / "config" / "universe.csv")
    return found


def universe_path(config: dict | None = None) -> Path:
    """Resolve ``config/universe.csv``. Missing files raise; there is no empty fallback."""
    looked = []
    for path in universe_candidates(config):
        looked.append(str(path))
        if path.exists():
            return path.resolve()
    raise FileNotFoundError(
        "config/universe.csv was not found. Looked in: "
        + "; ".join(looked)
        + ". Refusing to screen without the master list."
    )


@dataclass(frozen=True)
class UniverseRow:
    ticker: str
    tab: str
    cluster: str
    status: str
    basket: str

    def is_speculative(self) -> bool:
        basket = self.basket.strip().lower().replace("_", " ")
        status = self.status.strip().lower().replace("_", " ")
        return basket in {"2", "basket 2"} or status == "basket 2"

    def screen_basket(self) -> str | None:
        """Catalyst-lane id for the numeric screen, or None for basket 1."""
        if self.is_speculative():
            return "basket_2"
        return None

    def screen_sector(self) -> str | None:
        """Sector override for the numeric screen, or None for the industrial gates.

        ``None`` is the default path (technology, industrials, healthcare,
        staples, discretionary, catalysts, nuclear, and energy outside
        midstream). Those names keep the SBC-adjusted FCF, conversion, ROIC,
        and net-debt gates.
        """
        return screen_sector_for(self.tab, self.cluster)

    def is_not_investable(self) -> bool:
        """Sheet status ``Not investable`` stays out of pass, fail, and data gaps."""
        return self.status.strip().lower() == "not investable"

    def is_royalty_name(self) -> bool:
        """Commodities royalty / stream clusters pass the price-taker rule."""
        return is_royalty_cluster(self.cluster)

    def as_dict(self) -> dict[str, str]:
        return {
            "ticker": self.ticker,
            "tab": self.tab,
            "cluster": self.cluster,
            "status": self.status,
            "basket": self.basket,
        }


def _row_from_mapping(raw: dict[str, str]) -> UniverseRow:
    missing = [name for name in COLUMNS if name not in raw]
    if missing:
        raise ValueError(
            "universe.csv must have columns "
            + ",".join(COLUMNS)
            + f"; missing {', '.join(missing)}"
        )
    ticker = raw["ticker"].strip().upper()
    if not ticker:
        raise ValueError("universe.csv row is missing a ticker")
    return UniverseRow(
        ticker=ticker,
        tab=raw["tab"].strip(),
        cluster=raw["cluster"].strip() or "unclustered",
        status=raw["status"].strip(),
        basket=str(raw["basket"]).strip(),
    )


def load_universe(path: str | Path | None = None, config: dict | None = None) -> list[UniverseRow]:
    """Read the master list. A missing file raises ``FileNotFoundError``."""
    csv_path = Path(path) if path else universe_path(config)
    if not csv_path.exists():
        raise FileNotFoundError(
            f"{csv_path} was not found. Refusing to screen without the master list."
        )
    with csv_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        header = tuple(reader.fieldnames or ())
        if header != COLUMNS:
            raise ValueError(
                "universe.csv columns must be "
                + ",".join(COLUMNS)
                + f"; got {','.join(header)}"
            )
        return [_row_from_mapping(row) for row in reader if (row.get("ticker") or "").strip()]


def append_universe_row(
    path: str | Path,
    *,
    ticker: str,
    tab: str,
    cluster: str,
    status: str,
    basket: str,
) -> UniverseRow:
    """Append one row. Creates the file with the header when it is new.

    An existing ticker is left in place and the returned row is the one
    already on disk, so a one-off retry does not duplicate the name.
    """
    csv_path = Path(path)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    row = UniverseRow(
        ticker=ticker.strip().upper(),
        tab=tab.strip(),
        cluster=cluster.strip() or "unclustered",
        status=status.strip() or "Candidate",
        basket=str(basket).strip() or "1",
    )
    existing = load_universe(csv_path) if csv_path.exists() else []
    for prior in existing:
        if prior.ticker == row.ticker:
            return prior
    new_file = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        if new_file:
            writer.writeheader()
        writer.writerow(row.as_dict())
    return row


def resolve_universe_inputs(
    tickers: list[str] | None,
    baskets: dict[str, str] | None,
    config: dict | None,
    extra_rows: list[UniverseRow] | None = None,
) -> tuple[list[str], dict[str, str], dict[str, UniverseRow]]:
    """Fill tickers and catalyst baskets from the master list.

    Explicit ``baskets`` win. Extra rows (a one-off name) win over the file
    for the same ticker. When ``tickers`` is empty the file is the universe.
    """
    file_rows = load_universe(config=config)
    by_ticker = {row.ticker: row for row in file_rows}
    for row in extra_rows or []:
        by_ticker[row.ticker] = row
    chosen = [ticker.strip().upper() for ticker in tickers] if tickers else [row.ticker for row in file_rows]
    # One-off names that are not in the file yet still belong in the run.
    for row in extra_rows or []:
        if row.ticker not in chosen:
            chosen.append(row.ticker)
    resolved_baskets = {key.upper(): value for key, value in (baskets or {}).items()}
    for ticker in chosen:
        meta = by_ticker.get(ticker)
        if meta is None or ticker in resolved_baskets:
            continue
        screen_basket = meta.screen_basket()
        if screen_basket:
            resolved_baskets[ticker] = screen_basket
    return chosen, resolved_baskets, by_ticker
