"""Contract specs, roll schedules, stitched continuous series, and curve features (spec v3.2)."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

MONTH_CODES = "FGHJKMNQUVXZ"  # Jan..Dec
ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class ContractSpec:
    root: str
    sector: str  # energy | metals | grains | livestock | softs | equities | fx | rates
    point_value: float  # USD per 1.0 move in the quoted price
    tick: float
    cycle: str  # traded/rolled months, as month codes
    ltd_rule: str  # see last_trade_date()
    fnd_rule: str | None  # see first_notice_date(); None = no FND before LTD
    micro: str | None = None  # micro root, if listed
    micro_point_value: float | None = None
    name: str = ""
    cnbc_root: str = ""
    cftc_code: str = ""
    iv_index: str | None = None  # OVX / GVZ / VIX where listed
    etf_proxy: str | None = None  # liquid ETF option-skew & flow proxy
    skew_sign: int = 1  # s_c in §3.3 (+1 supply/haven fear, -1 growth fear)
    impulse_up: float = 1.0  # w_up in §3.1
    impulse_dn: float = 0.5  # w_dn in §3.1
    seasonal_iv: bool = False  # §3.1: NG and grains adjust log(IV30) by PIT month norm
    initial_margin: float = 5_000.0  # USD per full contract (illustrative CME/ICE schedule)
    micro_margin: float | None = None
    cfd_margin_rate: float = 0.10  # CFD initial margin fraction (0.05 = 20:1 Gold; 0.10 = 10:1 others)
    cfd_spread_bps_calm: float = 8.0  # Full OTC bid-ask spread in bps during Calm regime
    cfd_financing_markup_ann: float = 0.030  # Annualised dealer overnight funding markup (3.0% p.a. undated CFDs)
    cfd_min_lot: float = 0.001  # Minimum fractional CFD step (exec-contract units)
    daily_limit: float | None = None  # Exchange daily price limit in quote units (grains/livestock)
    asset_class: Literal["commodity", "equities", "fx", "rates"] = "commodity"
    signal_mode: Literal["carry_trend", "trend_only"] = "carry_trend"
    exchange: str = "CME"  # NYMEX | COMEX | CBOT | CME | NYBOT
    quote_format: Literal["decimal", "cbot_8th", "cbot_32nd"] = "decimal"
    databento_dataset: str = "GLBX.MDP3"
    barchart_root: str = ""  # override when Barchart differs from CME root (e.g. 6E -> E6, RTY -> QR)

    @property
    def tick_value(self) -> float:
        return self.tick * self.point_value

    def exec_symbol(self, prefer_micro: bool = True) -> str:
        return self.micro if (prefer_micro and self.micro) else self.root

    def exec_point_value(self, prefer_micro: bool = True) -> float:
        if prefer_micro and self.micro and self.micro_point_value is not None:
            return self.micro_point_value
        return self.point_value

    def exec_margin(self, prefer_micro: bool = True) -> float:
        if prefer_micro and self.micro and self.micro_margin is not None:
            return self.micro_margin
        return self.initial_margin

    @property
    def cfd_max_leverage(self) -> float:
        return 1.0 / self.cfd_margin_rate if self.cfd_margin_rate > 0.0 else 1.0

    @property
    def provider_symbol(self) -> str:
        """CNBC continuous front-month symbol (e.g. @CL.1, @C.1)."""
        return f"@{self.cnbc_root or self.root}.1"

    def margin_for_price(
        self, price: float, prefer_micro: bool = True, margin_model: str = "cfd"
    ) -> float:
        """Initial margin per exec contract under CFD percentage margin (5% Gold / 10% others) or CME schedule."""
        if margin_model == "cfd" and math.isfinite(price) and price > 0.0:
            return self.cfd_margin_rate * price * self.exec_point_value(prefer_micro)
        return self.exec_margin(prefer_micro)

    def exec_tick_value(self, prefer_micro: bool = True) -> float:
        return self.tick * self.exec_point_value(prefer_micro)


def exec_contract_code(spec: ContractSpec, held: str, prefer_micro: bool = True) -> str:
    """Held month in the EXEC symbol: CLF27 -> MCLF27 when micros are used (same listed months)."""
    sym = spec.exec_symbol(prefer_micro)
    if held and sym != spec.root and held.startswith(spec.root):
        return sym + held[len(spec.root) :]
    return held


SPECS: dict[str, ContractSpec] = {
    "CL": ContractSpec(
        "CL",
        "energy",
        1_000,
        0.01,
        "FGHJKMNQUVXZ",
        "cl",
        None,
        "MCL",
        100,
        name="WTI Crude Oil",
        cnbc_root="CL",
        cftc_code="067651",
        iv_index="OVX",
        etf_proxy="USO",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=False,
        initial_margin=6_600.0,
        micro_margin=660.0,
        cfd_spread_bps_calm=4.5,
        exchange="NYMEX",
    ),
    "NG": ContractSpec(
        "NG",
        "energy",
        10_000,
        0.001,
        "FGHJKMNQUVXZ",
        "ng",
        None,
        None,
        None,
        name="Henry Hub Natural Gas",
        cnbc_root="NG",
        cftc_code="023651",
        iv_index=None,
        etf_proxy="UNG",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=4_500.0,
        cfd_spread_bps_calm=18.0,
        exchange="NYMEX",
    ),
    "RB": ContractSpec(
        "RB",
        "energy",
        42_000,
        0.0001,
        "FGHJKMNQUVXZ",
        "rb_ho",
        None,
        name="NYMEX RBOB Gasoline",
        cnbc_root="RB",
        cftc_code="111659",
        etf_proxy="UGA",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=6_800.0,
        cfd_spread_bps_calm=7.0,
        exchange="NYMEX",
    ),
    "HO": ContractSpec(
        "HO",
        "energy",
        42_000,
        0.0001,
        "FGHJKMNQUVXZ",
        "rb_ho",
        None,
        name="NYMEX ULSD Heating Oil",
        cnbc_root="HO",
        cftc_code="022651",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=7_200.0,
        cfd_spread_bps_calm=7.0,
        exchange="NYMEX",
    ),
    "GC": ContractSpec(
        "GC",
        "metals",
        100,
        0.10,
        "GJMQVZ",
        "metal",
        "prior_month_last",
        "MGC",
        10,
        name="COMEX Gold",
        cnbc_root="GC",
        cftc_code="088691",
        iv_index="GVZ",
        etf_proxy="GLD",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=1.0,
        seasonal_iv=False,
        initial_margin=11_500.0,
        micro_margin=1_150.0,
        cfd_margin_rate=0.05,  # Gold (CFDs): 20:1 (20x) -> 5% margin
        cfd_spread_bps_calm=2.0,
        exchange="COMEX",
    ),
    "SI": ContractSpec(
        "SI",
        "metals",
        5_000,
        0.005,
        "HKNUZ",
        "metal",
        "prior_month_last",
        "SIL",
        1_000,
        name="COMEX Silver",
        cnbc_root="SI",
        cftc_code="084691",
        iv_index=None,
        etf_proxy="SLV",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=1.0,
        seasonal_iv=False,
        initial_margin=14_500.0,
        micro_margin=2_900.0,
        cfd_spread_bps_calm=8.0,
        exchange="COMEX",
    ),
    "HG": ContractSpec(
        "HG",
        "metals",
        25_000,
        0.0005,
        "HKNUZ",
        "metal",
        "prior_month_last",
        "MHG",
        2_500,
        name="COMEX Copper",
        cnbc_root="HG",
        cftc_code="085692",
        iv_index=None,
        etf_proxy=None,
        skew_sign=-1,
        impulse_up=0.5,
        impulse_dn=1.0,
        seasonal_iv=False,
        initial_margin=7_500.0,
        micro_margin=750.0,
        cfd_spread_bps_calm=7.5,
        exchange="COMEX",
    ),
    "PL": ContractSpec(
        "PL",
        "metals",
        50,
        0.10,
        "FJNV",
        "metal",
        "prior_month_last",
        name="NYMEX Platinum",
        cnbc_root="PL",
        cftc_code="076651",
        etf_proxy="PPLT",
        skew_sign=-1,
        impulse_up=0.8,
        impulse_dn=1.0,
        initial_margin=3_600.0,
        cfd_spread_bps_calm=10.0,
        exchange="NYMEX",
    ),
    "ZC": ContractSpec(
        "ZC",
        "grains",
        50,
        0.25,
        "HKNUZ",
        "grain",
        "prior_month_last",
        None,
        None,
        name="CBOT Corn",
        cnbc_root="C",
        cftc_code="002602",
        iv_index=None,
        etf_proxy=None,
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=1_650.0,
        cfd_spread_bps_calm=15.0,
        daily_limit=35.0,
        exchange="CBOT",
        quote_format="cbot_8th",
    ),
    "ZS": ContractSpec(
        "ZS",
        "grains",
        50,
        0.25,
        "FHKNX",
        "grain",
        "prior_month_last",
        None,
        None,
        name="CBOT Soybeans",
        cnbc_root="S",
        cftc_code="005602",
        iv_index=None,
        etf_proxy=None,
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=2_850.0,
        cfd_spread_bps_calm=14.0,
        daily_limit=85.0,
        exchange="CBOT",
        quote_format="cbot_8th",
    ),
    "ZW": ContractSpec(
        "ZW",
        "grains",
        50,
        0.25,
        "HKNUZ",
        "grain",
        "prior_month_last",
        None,
        None,
        name="CBOT SRW Wheat",
        cnbc_root="W",
        cftc_code="001602",
        iv_index=None,
        etf_proxy=None,
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=2_250.0,
        cfd_spread_bps_calm=16.0,
        daily_limit=45.0,
        exchange="CBOT",
        quote_format="cbot_8th",
    ),
    "ZM": ContractSpec(
        "ZM",
        "grains",
        100,
        0.10,
        "FHKNQUVZ",
        "grain",
        "prior_month_last",
        name="CBOT Soybean Meal",
        cnbc_root="SM",
        cftc_code="026603",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=2_200.0,
        cfd_spread_bps_calm=15.0,
        daily_limit=30.0,
        exchange="CBOT",
        quote_format="decimal",
    ),
    "ZL": ContractSpec(
        "ZL",
        "grains",
        600,
        0.01,
        "FHKNQUVZ",
        "grain",
        "prior_month_last",
        name="CBOT Soybean Oil",
        cnbc_root="BO",
        cftc_code="007601",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=2_100.0,
        cfd_spread_bps_calm=14.0,
        daily_limit=4.0,
        exchange="CBOT",
        quote_format="decimal",
    ),
    "KE": ContractSpec(
        "KE",
        "grains",
        50,
        0.25,
        "HKNUZ",
        "grain",
        "prior_month_last",
        name="CBOT KC HRW Wheat",
        cnbc_root="KW",
        cftc_code="001612",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=2_400.0,
        cfd_spread_bps_calm=16.0,
        daily_limit=45.0,
        exchange="CBOT",
        quote_format="cbot_8th",
    ),
    # ---- Livestock (CME) ----
    "LE": ContractSpec(
        "LE",
        "livestock",
        400,
        0.025,
        "GJMQVZ",
        "livestock_le",
        "first_monday_month",
        name="CME Live Cattle",
        cnbc_root="LC",
        cftc_code="057642",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.8,
        seasonal_iv=True,
        initial_margin=2_300.0,
        cfd_spread_bps_calm=12.0,
        daily_limit=6.75,
        exchange="CME",
    ),
    "GF": ContractSpec(
        "GF",
        "livestock",
        500,
        0.025,
        "FHJKQUVX",
        "livestock_gf",
        None,
        name="CME Feeder Cattle",
        cnbc_root="FC",
        cftc_code="061641",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.8,
        seasonal_iv=True,
        initial_margin=3_800.0,
        cfd_spread_bps_calm=14.0,
        daily_limit=8.25,
        exchange="CME",
    ),
    "HE": ContractSpec(
        "HE",
        "livestock",
        400,
        0.025,
        "GJKMNQVZ",
        "livestock_he",
        None,
        name="CME Lean Hogs",
        cnbc_root="LH",
        cftc_code="054642",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.8,
        seasonal_iv=True,
        initial_margin=1_850.0,
        cfd_spread_bps_calm=14.0,
        daily_limit=3.75,
        exchange="CME",
    ),
    # ---- Equity Indices (CME / CBOT — trend_only, liquid Micros) ----
    "ES": ContractSpec(
        "ES",
        "equities",
        50,
        0.25,
        "HMUZ",
        "eq_index",
        None,
        "MES",
        5,
        name="E-mini S&P 500",
        cnbc_root="ES",
        cftc_code="13874A",
        iv_index="VIX",
        etf_proxy="SPY",
        skew_sign=-1,
        impulse_up=0.5,
        impulse_dn=1.0,
        initial_margin=15_500.0,
        micro_margin=1_550.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=1.5,
        asset_class="equities",
        signal_mode="trend_only",
        exchange="CME",
    ),
    "NQ": ContractSpec(
        "NQ",
        "equities",
        20,
        0.25,
        "HMUZ",
        "eq_index",
        None,
        "MNQ",
        2,
        name="E-mini Nasdaq 100",
        cnbc_root="NQ",
        cftc_code="209742",
        etf_proxy="QQQ",
        skew_sign=-1,
        impulse_up=0.5,
        impulse_dn=1.0,
        initial_margin=21_000.0,
        micro_margin=2_100.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=2.0,
        asset_class="equities",
        signal_mode="trend_only",
        exchange="CME",
    ),
    "RTY": ContractSpec(
        "RTY",
        "equities",
        50,
        0.10,
        "HMUZ",
        "eq_index",
        None,
        "M2K",
        5,
        name="E-mini Russell 2000",
        cnbc_root="RTY",
        cftc_code="239742",
        etf_proxy="IWM",
        skew_sign=-1,
        impulse_up=0.5,
        impulse_dn=1.0,
        initial_margin=7_500.0,
        micro_margin=750.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=3.0,
        asset_class="equities",
        signal_mode="trend_only",
        exchange="CME",
        barchart_root="QR",
    ),
    "YM": ContractSpec(
        "YM",
        "equities",
        5,
        1.0,
        "HMUZ",
        "eq_index",
        None,
        "MYM",
        0.5,
        name="E-mini Dow Jones",
        cnbc_root="YM",
        cftc_code="124603",
        etf_proxy="DIA",
        skew_sign=-1,
        impulse_up=0.5,
        impulse_dn=1.0,
        initial_margin=11_000.0,
        micro_margin=1_100.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=2.0,
        asset_class="equities",
        signal_mode="trend_only",
        exchange="CBOT",
    ),
    # ---- FX Futures (CME — trend_only, liquid Micros) ----
    "6E": ContractSpec(
        "6E",
        "fx",
        125_000,
        0.00005,
        "HMUZ",
        "imm_fx",
        None,
        "M6E",
        12_500,
        name="CME Euro FX",
        cnbc_root="URO",
        cftc_code="099741",
        etf_proxy="FXE",
        skew_sign=-1,
        impulse_up=0.8,
        impulse_dn=0.8,
        initial_margin=2_600.0,
        micro_margin=260.0,
        cfd_margin_rate=0.033,
        cfd_spread_bps_calm=1.2,
        asset_class="fx",
        signal_mode="trend_only",
        exchange="CME",
        barchart_root="E6",
    ),
    "6J": ContractSpec(
        "6J",
        "fx",
        12_500_000,
        0.0000005,
        "HMUZ",
        "imm_fx",
        None,
        "M6J",
        1_250_000,
        name="CME Japanese Yen",
        cnbc_root="JY",
        cftc_code="097741",
        etf_proxy="FXY",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.8,
        initial_margin=3_200.0,
        micro_margin=320.0,
        cfd_margin_rate=0.033,
        cfd_spread_bps_calm=1.5,
        asset_class="fx",
        signal_mode="trend_only",
        exchange="CME",
        barchart_root="J6",
    ),
    "6B": ContractSpec(
        "6B",
        "fx",
        62_500,
        0.0001,
        "HMUZ",
        "imm_fx",
        None,
        "M6B",
        6_250,
        name="CME British Pound",
        cnbc_root="BP",
        cftc_code="096742",
        etf_proxy="FXB",
        skew_sign=-1,
        impulse_up=0.8,
        impulse_dn=1.0,
        initial_margin=2_400.0,
        micro_margin=240.0,
        cfd_margin_rate=0.033,
        cfd_spread_bps_calm=1.8,
        asset_class="fx",
        signal_mode="trend_only",
        exchange="CME",
        barchart_root="B6",
    ),
    "6A": ContractSpec(
        "6A",
        "fx",
        100_000,
        0.00005,
        "HMUZ",
        "imm_fx",
        None,
        "M6A",
        10_000,
        name="CME Australian Dollar",
        cnbc_root="AD",
        cftc_code="232741",
        etf_proxy="FXA",
        skew_sign=-1,
        impulse_up=0.5,
        impulse_dn=1.0,
        initial_margin=1_900.0,
        micro_margin=190.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=2.0,
        asset_class="fx",
        signal_mode="trend_only",
        exchange="CME",
        barchart_root="A6",
    ),
    "6C": ContractSpec(
        "6C",
        "fx",
        100_000,
        0.00005,
        "HMUZ",
        "imm_fx",
        None,
        "M6C",
        10_000,
        name="CME Canadian Dollar",
        cnbc_root="CD",
        cftc_code="090741",
        etf_proxy="FXC",
        skew_sign=-1,
        impulse_up=0.5,
        impulse_dn=1.0,
        initial_margin=1_400.0,
        micro_margin=140.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=2.0,
        asset_class="fx",
        signal_mode="trend_only",
        exchange="CME",
        barchart_root="D6",
    ),
    "6S": ContractSpec(
        "6S",
        "fx",
        125_000,
        0.00005,
        "HMUZ",
        "imm_fx",
        None,
        "M6S",
        12_500,
        name="CME Swiss Franc",
        cnbc_root="SF",
        cftc_code="092741",
        etf_proxy="FXF",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.8,
        initial_margin=4_200.0,
        micro_margin=420.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=2.0,
        asset_class="fx",
        signal_mode="trend_only",
        exchange="CME",
        barchart_root="S6",
    ),
    # ---- US Treasury Rates (CBOT — trend_only, 32nds quoting) ----
    "ZT": ContractSpec(
        "ZT",
        "rates",
        2_000,
        1.0 / 128.0,
        "HMUZ",
        "ust_short",
        "prior_month_last",
        name="CBOT 2-Year US T-Note",
        cnbc_root="TU",
        cftc_code="042601",
        etf_proxy="SHY",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=1.0,
        initial_margin=1_350.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=1.5,
        asset_class="rates",
        signal_mode="trend_only",
        exchange="CBOT",
        quote_format="cbot_32nd",
    ),
    "ZF": ContractSpec(
        "ZF",
        "rates",
        1_000,
        1.0 / 128.0,
        "HMUZ",
        "ust_short",
        "prior_month_last",
        name="CBOT 5-Year US T-Note",
        cnbc_root="FV",
        cftc_code="044601",
        etf_proxy="IEI",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=1.0,
        initial_margin=1_450.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=1.5,
        asset_class="rates",
        signal_mode="trend_only",
        exchange="CBOT",
        quote_format="cbot_32nd",
    ),
    "ZN": ContractSpec(
        "ZN",
        "rates",
        1_000,
        1.0 / 64.0,
        "HMUZ",
        "ust_long",
        "prior_month_last",
        name="CBOT 10-Year US T-Note",
        cnbc_root="TY",
        cftc_code="043602",
        etf_proxy="IEF",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=1.0,
        initial_margin=2_150.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=1.8,
        asset_class="rates",
        signal_mode="trend_only",
        exchange="CBOT",
        quote_format="cbot_32nd",
    ),
    "ZB": ContractSpec(
        "ZB",
        "rates",
        1_000,
        1.0 / 32.0,
        "HMUZ",
        "ust_long",
        "prior_month_last",
        name="CBOT 30-Year US T-Bond",
        cnbc_root="US",
        cftc_code="020601",
        etf_proxy="TLT",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=1.0,
        initial_margin=4_100.0,
        cfd_margin_rate=0.05,
        cfd_spread_bps_calm=2.5,
        asset_class="rates",
        signal_mode="trend_only",
        exchange="CBOT",
        quote_format="cbot_32nd",
    ),
    # ---- Tier-2 ICE US Softs (IFUS.IMPACT / NYBOT) ----
    "SB": ContractSpec(
        "SB",
        "softs",
        1_120,
        0.01,
        "HKNV",
        "soft_sb",
        None,
        name="ICE Sugar No. 11",
        cnbc_root="SB",
        cftc_code="080732",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=1_800.0,
        cfd_spread_bps_calm=15.0,
        exchange="NYBOT",
        databento_dataset="IFUS.IMPACT",
    ),
    "KC": ContractSpec(
        "KC",
        "softs",
        375,
        0.05,
        "HKNUZ",
        "soft_kc_cc_ct",
        "prior_month_7bd",
        name="ICE Coffee C",
        cnbc_root="KC",
        cftc_code="083731",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=6_200.0,
        cfd_spread_bps_calm=16.0,
        exchange="NYBOT",
        databento_dataset="IFUS.IMPACT",
    ),
    "CC": ContractSpec(
        "CC",
        "softs",
        10,
        1.0,
        "HKNUZ",
        "soft_kc_cc_ct",
        "prior_month_7bd",
        name="ICE Cocoa",
        cnbc_root="CC",
        cftc_code="073732",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=9_500.0,
        cfd_spread_bps_calm=18.0,
        exchange="NYBOT",
        databento_dataset="IFUS.IMPACT",
    ),
    "CT": ContractSpec(
        "CT",
        "softs",
        500,
        0.01,
        "HKNVZ",
        "soft_kc_cc_ct",
        "prior_month_7bd",
        name="ICE Cotton No. 2",
        cnbc_root="CT",
        cftc_code="033661",
        skew_sign=1,
        impulse_up=1.0,
        impulse_dn=0.5,
        seasonal_iv=True,
        initial_margin=2_600.0,
        cfd_spread_bps_calm=14.0,
        exchange="NYBOT",
        databento_dataset="IFUS.IMPACT",
    ),
}

CORE_8_ROOTS: tuple[str, ...] = ("CL", "GC", "NG", "SI", "HG", "ZC", "ZS", "ZW")
COMMODITY_17_ROOTS: tuple[str, ...] = (
    "CL", "NG", "RB", "HO",
    "GC", "SI", "HG", "PL",
    "ZC", "ZS", "ZW", "ZM", "ZL", "KE",
    "LE", "GF", "HE",
)
FINANCIAL_14_ROOTS: tuple[str, ...] = (
    "ES", "NQ", "RTY", "YM",
    "6E", "6J", "6B", "6A", "6C", "6S",
    "ZT", "ZF", "ZN", "ZB",
)
CME_31_ROOTS: tuple[str, ...] = (*COMMODITY_17_ROOTS, *FINANCIAL_14_ROOTS)
ICE_SOFTS_4_ROOTS: tuple[str, ...] = ("SB", "KC", "CC", "CT")
ALL_35_ROOTS: tuple[str, ...] = (*CME_31_ROOTS, *ICE_SOFTS_4_ROOTS)

UNIVERSE_GROUPS: dict[str, tuple[str, ...]] = {
    "core8": CORE_8_ROOTS,
    "commodities17": COMMODITY_17_ROOTS,
    "financials14": FINANCIAL_14_ROOTS,
    "cme31": CME_31_ROOTS,
    "all35": ALL_35_ROOTS,
}

# Backwards-compatible default 8-root commodity universe (extended universes opt in via MSA_UNIVERSE / --universe).
UNIVERSE_ORDER: tuple[str, ...] = CORE_8_ROOTS


# ---- US exchange holiday & session helpers ------------------------------------------------


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm for Easter Sunday."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month, day = divmod(h + ell - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    return d + timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = _last_day(year, month)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def us_market_holidays(year: int) -> frozenset[date]:
    """Full-close US exchange holidays for ``year`` (CME/NYSE holiday schedule)."""
    hols = {
        _observed(date(year, 1, 1)),  # New Year's Day
        _nth_weekday(year, 1, 0, 3),  # MLK Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed(date(year, 12, 25)),  # Christmas
    }
    if year >= 2022:
        hols.add(_observed(date(year, 6, 19)))  # Juneteenth
    # Next year's Jan 1 observed on Dec 31 if Jan 1 falls on Saturday
    nxt_ny = _observed(date(year + 1, 1, 1))
    if nxt_ny.year == year:
        hols.add(nxt_ny)
    return frozenset(h for h in hols if h.year == year)


def holidays_for_range(start_year: int, end_year: int) -> frozenset[date]:
    out: set[date] = set()
    for y in range(start_year, end_year + 1):
        out.update(us_market_holidays(y))
    return frozenset(out)


def globex_session_active(spec: ContractSpec, ts_utc: datetime, hol: frozenset[date] = frozenset()) -> bool:
    """True when ``spec``'s CME/CBOT futures session is open at ``ts_utc``."""
    et = ts_utc.astimezone(ET)
    wd = et.weekday()  # Mon=0 .. Sun=6
    mins = et.hour * 60 + et.minute
    if wd == 5:  # Saturday: always closed
        return False
    if wd == 6:  # Sunday: opens 18:00 ET (energy/metals/equities/fx/rates) or 20:00 ET (grains); livestock/softs Mon
        if spec.sector in ("livestock", "softs"):
            return False
        open_min = 20 * 60 if spec.sector == "grains" else 18 * 60
        next_day = et.date() + timedelta(days=1)
        return mins >= open_min and next_day not in hol
    if wd == 4 and mins > 17 * 60:  # Friday after 17:00 ET close
        return False
    # Trade date in CME convention rolls at 18:00 ET
    trade_date = et.date() + timedelta(days=1) if mins >= 18 * 60 else et.date()
    if trade_date in hol:
        return False
    if spec.sector == "grains":
        # CBOT grains: 20:00-08:45 ET overnight + 09:30-14:20 ET day session
        return mins >= 20 * 60 or mins <= (8 * 60 + 45) or (9 * 60 + 30 <= mins <= 14 * 60 + 20)
    if spec.sector == "livestock":
        # CME livestock electronic day session: 09:30-14:05 ET Mon-Fri
        return 9 * 60 + 30 <= mins <= 14 * 60 + 5
    if spec.sector == "softs":
        # ICE US softs electronic session: 03:30-14:20 ET Mon-Fri
        return 3 * 60 + 30 <= mins <= 14 * 60 + 20
    # NYMEX / COMEX / CME Equities / FX / CBOT Rates Globex: 18:00-17:00 ET (daily maintenance halt 17:00-18:00 ET)
    return not (17 * 60 < mins < 18 * 60)


# ---- business-day helpers ----------------------------------------------------------------


def is_bday(d: date, holidays: frozenset[date] = frozenset()) -> bool:
    return d.weekday() < 5 and d not in holidays


def add_bdays(d: date, n: int, holidays: frozenset[date] = frozenset()) -> date:
    step = 1 if n >= 0 else -1
    while n != 0:
        d += timedelta(days=step)
        if is_bday(d, holidays):
            n -= step
    return d


def prev_or_same_bday(d: date, holidays: frozenset[date] = frozenset()) -> date:
    while not is_bday(d, holidays):
        d -= timedelta(days=1)
    return d


def _month_add(y: int, m: int, k: int) -> tuple[int, int]:
    i = y * 12 + (m - 1) + k
    return i // 12, i % 12 + 1


def _last_day(y: int, m: int) -> date:
    ny, nm = _month_add(y, m, 1)
    return date(ny, nm, 1) - timedelta(days=1)


# ---- expiry & roll calendar (spec v3.2 Appendix B) ----------------------------------------


def last_trade_date(spec: ContractSpec, y: int, m: int, hol: frozenset[date] = frozenset()) -> date:
    py, pm = _month_add(y, m, -1)
    if spec.ltd_rule == "cl":
        return add_bdays(prev_or_same_bday(date(py, pm, 25), hol), -3, hol)
    if spec.ltd_rule == "ng":
        return add_bdays(date(y, m, 1), -3, hol)
    if spec.ltd_rule == "rb_ho":
        return prev_or_same_bday(_last_day(py, pm), hol)
    if spec.ltd_rule == "metal":
        return add_bdays(prev_or_same_bday(_last_day(y, m), hol), -2, hol)
    if spec.ltd_rule == "grain":
        return add_bdays(date(y, m, 15), -1, hol)
    if spec.ltd_rule == "livestock_le":
        return prev_or_same_bday(_last_day(y, m), hol)
    if spec.ltd_rule == "livestock_gf":
        return prev_or_same_bday(_last_weekday(y, m, 3), hol)  # last Thursday of contract month
    if spec.ltd_rule == "livestock_he":
        return add_bdays(date(y, m, 1) - timedelta(days=1), 10, hol)  # 10th business day of delivery month
    if spec.ltd_rule == "eq_index":
        return prev_or_same_bday(_nth_weekday(y, m, 4, 3), hol)  # 3rd Friday of quarterly month
    if spec.ltd_rule == "imm_fx":
        return add_bdays(_nth_weekday(y, m, 2, 3), -2, hol)  # 2 business days prior to 3rd Wednesday
    if spec.ltd_rule == "ust_short":
        return prev_or_same_bday(_last_day(y, m), hol)  # ZT/ZF: last business day of contract month
    if spec.ltd_rule == "ust_long":
        return add_bdays(prev_or_same_bday(_last_day(y, m), hol), -7, hol)  # ZN/ZB: 7th bday prior to last bday
    if spec.ltd_rule == "soft_sb":
        return prev_or_same_bday(_last_day(py, pm), hol)  # Sugar #11: last bday of prior month
    if spec.ltd_rule == "soft_kc_cc_ct":
        return add_bdays(prev_or_same_bday(_last_day(y, m), hol), -8, hol)
    raise ValueError(spec.ltd_rule)


def first_notice_date(spec: ContractSpec, y: int, m: int, hol: frozenset[date] = frozenset()) -> date | None:
    if spec.fnd_rule is None:
        return None
    if spec.fnd_rule == "prior_month_last":
        py, pm = _month_add(y, m, -1)
        return prev_or_same_bday(_last_day(py, pm), hol)
    if spec.fnd_rule == "first_monday_month":
        return prev_or_same_bday(_nth_weekday(y, m, 0, 1), hol)
    if spec.fnd_rule == "prior_month_7bd":
        py, pm = _month_add(y, m, -1)
        return add_bdays(prev_or_same_bday(_last_day(py, pm), hol), -6, hol)
    raise ValueError(spec.fnd_rule)


def roll_date(
    spec: ContractSpec,
    y: int,
    m: int,
    buffer_bdays: int = 5,
    hol: frozenset[date] = frozenset(),
) -> date:
    """Roll ``buffer_bdays`` business days before the EARLIER of FND and LTD."""
    ltd = last_trade_date(spec, y, m, hol)
    fnd = first_notice_date(spec, y, m, hol)
    return add_bdays(min(ltd, fnd) if fnd else ltd, -buffer_bdays, hol)


def cycle_contracts(
    spec: ContractSpec,
    d: date,
    count: int = 3,
    buffer_bdays: int = 5,
    hol: frozenset[date] = frozenset(),
) -> list[tuple[int, int]]:
    """First ``count`` cycle contracts whose roll date is strictly after ``d``."""
    out: list[tuple[int, int]] = []
    y, m = d.year, d.month
    for k in range(0, 48):
        cy, cm = _month_add(y, m, k)
        if MONTH_CODES[cm - 1] in spec.cycle and roll_date(spec, cy, cm, buffer_bdays, hol) > d:
            out.append((cy, cm))
            if len(out) == count:
                return out
    raise RuntimeError(f"insufficient cycle contracts found for {spec.root} at {d}")


def held_contract(
    spec: ContractSpec,
    d: date,
    buffer_bdays: int = 5,
    hol: frozenset[date] = frozenset(),
) -> tuple[int, int]:
    """The contract the book holds at the close of day ``d``."""
    return cycle_contracts(spec, d, count=1, buffer_bdays=buffer_bdays, hol=hol)[0]


def contract_code(spec: ContractSpec, y: int, m: int) -> str:
    return f"{spec.root}{MONTH_CODES[m - 1]}{y % 100:02d}"


def provider_contract_code(spec: ContractSpec, y: int, m: int) -> str:
    """CNBC Harmony contract symbol (grains omit the Z prefix: CH27, SH27, WH27)."""
    prefix = spec.cnbc_root or spec.root
    return f"{prefix}{MONTH_CODES[m - 1]}{y % 100:02d}"


def time_to_expiry_years(spec: ContractSpec, y: int, m: int, as_of: date, hol: frozenset[date] = frozenset()) -> float:
    ltd = last_trade_date(spec, y, m, hol)
    return max((ltd - as_of).days / 365.25, 1.0 / 365.25)


def in_roll_window(
    spec: ContractSpec,
    d: date,
    buffer_bdays: int = 5,
    hol: frozenset[date] = frozenset(),
) -> bool:
    """True on [roll_date - 1 bday, roll_date + 1 bday] of the active/expiring contract."""
    y, m = d.year, d.month
    for k in (-1, 0, 1, 2, 3):
        cy, cm = _month_add(y, m, k)
        if MONTH_CODES[cm - 1] not in spec.cycle:
            continue
        rd = roll_date(spec, cy, cm, buffer_bdays, hol)
        lo = add_bdays(rd, -1, hol)
        hi = add_bdays(rd, 1, hol)
        if lo <= d <= hi:
            return True
    return False


# ---- roll-correct continuous series -------------------------------------------------------


def stitch(
    spec: ContractSpec,
    prices: dict[tuple[int, int], dict[date, float]],
    days: Iterable[date],
    buffer_bdays: int = 5,
    price_floor: float = 1e-6,
    hol: frozenset[date] = frozenset(),
) -> list[dict]:
    """Roll-correct continuous series from individual contract prices (spec v3.2 Appendix B)."""
    sorted_days = sorted(days)
    rows: list[dict] = []
    cum = 0.0
    for t0, t1 in zip(sorted_days, sorted_days[1:], strict=False):
        h = held_contract(spec, t0, buffer_bdays, hol)
        p0, p1 = prices[h][t0], prices[h][t1]
        pnl = p1 - p0
        ret = (p1 / p0 - 1.0) if p0 > price_floor else math.nan
        cum += pnl
        rows.append(
            {
                "date": t1,
                "held": contract_code(spec, *h),
                "pnl_pts": pnl,
                "ret": ret,
                "cum_pts": cum,
                "rolled": held_contract(spec, t1, buffer_bdays, hol) != h,
            }
        )
    if rows:
        last_h = held_contract(spec, sorted_days[-1], buffer_bdays, hol)
        offset = prices[last_h][sorted_days[-1]] - rows[-1]["cum_pts"]
        for r in rows:
            r["panama"] = r["cum_pts"] + offset
    return rows


# ---- curve & physical features ------------------------------------------------------------


def roll_yield(f_near: float, f_far: float, tau_near: float, tau_far: float) -> float:
    """Annualised log roll yield; > 0 = backwardation (near above far)."""
    if not (f_near > 0 and f_far > 0 and tau_far > tau_near >= 0):
        return math.nan
    return (math.log(f_near) - math.log(f_far)) / (tau_far - tau_near)


def implied_lease_rate(r_usd: float, f_near: float, f_far: float, tau_near: float, tau_far: float) -> float:
    """Gold/silver implied lease rate = USD rate - futures-implied carry."""
    if not (f_near > 0 and f_far > 0 and tau_far > tau_near >= 0):
        return math.nan
    return r_usd - math.log(f_far / f_near) / (tau_far - tau_near)


def crack_321(cl_usd_bbl: float, rb_usd_gal: float, ho_usd_gal: float) -> float:
    """3-2-1 crack spread in USD/bbl: (2 * RBOB * 42 + 1 * HO * 42 - 3 * WTI) / 3."""
    return (2.0 * rb_usd_gal * 42.0 + ho_usd_gal * 42.0 - 3.0 * cl_usd_bbl) / 3.0


def seasonal_norm(
    history: Iterable[tuple[date, date, int, float]],
    as_of: date,
    key: int,
    years: int = 5,
    min_years: int = 3,
) -> tuple[float, float, int] | None:
    """Point-in-time seasonal norm over strictly prior calendar years available by ``as_of``.

    ``min_years`` counts DISTINCT prior calendar years (not observations): history is appended daily, so counting
    rows let three adjacent days "satisfy" a three-year norm. Observations within 60 days of ``as_of`` are ignored so
    a cross-year front month (e.g. held in Dec of Y-1 and Jan of Y) cannot be normalised against its own last weeks.
    """
    rows = [
        (od, v)
        for od, ad, k, v in history
        if k == key
        and as_of.year - years <= od.year <= as_of.year - 1
        and ad <= as_of
        and (as_of - od).days >= 60
        and math.isfinite(v)
    ]
    if len({od.year for od, _ in rows}) < min_years:
        return None
    vals = [v for _, v in rows]
    mu = sum(vals) / len(vals)
    sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)) if len(vals) > 1 else 0.0
    return mu, sd, len(vals)


def round_to_tick(price: float, tick: float) -> float:
    if tick <= 0 or not math.isfinite(price):
        return price
    return round(round(price / tick) * tick, 8)


def settlement_utc(spec: ContractSpec, trading_day: date) -> datetime:
    """Official daily settlement UTC timestamp by sector (ET)."""
    if spec.sector == "grains":
        hh, mm = 14, 15
    elif spec.sector == "energy":
        hh, mm = 14, 30
    elif spec.sector == "livestock":
        hh, mm = 14, 5
    elif spec.sector == "equities":
        hh, mm = 16, 0
    elif spec.sector in ("fx", "rates"):
        hh, mm = 15, 0
    elif spec.sector == "softs":
        hh, mm = 14, 0
    else:
        hh, mm = 13, 30  # metals
    return datetime(trading_day.year, trading_day.month, trading_day.day, hh, mm, tzinfo=ET).astimezone(UTC)
