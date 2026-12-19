import os
import json
import math
import logging
from typing import Dict, Any, List

logger = logging.getLogger("RiskEngineOMS")


class RiskEngineOMS:
    """
    Deterministic Risk Engine & Order Management System (OMS)
    Bridges Antigravity Allocation Payloads and Broker Execution (IBKR / Alpaca).
    Uses live prices from dossier.json / Alpaca portfolio_state (with yfinance fallback).
    """

    def __init__(
        self,
        portfolio_state_file: str = "portfolio_state.json",
        allocation_payload_file: str = "oms_payload.json",
        dossier_file: str = "dossier.json",
        broker: str = "ALPACA",  # "ALPACA" or "IBKR"
        execution_mode: str = "SYNTHETIC_MOC",  # "SYNTHETIC_MOC" (15:55 Market) or "NATIVE_MOC"
        max_consolidated_ai_cap: float = 0.70,  # Max combined Compute + Power (e.g. 70%)
        max_single_position_weight: float = 0.10,  # Single-stock hard cap (10%)
        max_total_invested_ratio: float = 0.90,  # Minimum 10% cash buffer hard cap
        rebalance_drift_threshold: float = 0.0075  # 0.75% drift buffer to avoid churn on HOLD
    ):
        with open(portfolio_state_file, "r", encoding="utf-8") as f:
            self.portfolio_state = json.load(f)

        with open(allocation_payload_file, "r", encoding="utf-8") as f:
            self.allocation_payload = json.load(f)

        self.dossier_file = dossier_file
        self.broker = broker.upper()
        self.execution_mode = execution_mode.upper()
        self.max_consolidated_ai_cap = max_consolidated_ai_cap
        self.max_single_position_weight = max_single_position_weight
        self.max_total_invested_ratio = max_total_invested_ratio
        self.rebalance_drift_threshold = rebalance_drift_threshold

        self.equity = float(self.portfolio_state["total_equity"])
        self.current_positions = self.portfolio_state.get("positions", {})
        self.allocations = self.allocation_payload.get("allocations", [])
        self.alerts: List[Dict[str, Any]] = []
        self.order_tickets: List[Dict[str, Any]] = []
        self._live_price_map = self._build_live_price_map()

    def _build_live_price_map(self) -> Dict[str, float]:
        """
        Construit la table de prix frais en priorité depuis :
        1. dossier.json (couche technique du jour pour tous les tickers du screener)
        2. portfolio_state.json (prix live Alpaca pour les positions détenues)
        """
        price_map: Dict[str, float] = {}

        if self.dossier_file and os.path.exists(self.dossier_file):
            try:
                with open(self.dossier_file, "r", encoding="utf-8") as df:
                    dossier = json.load(df)
                for sec_tickers in dossier.get("candidate_universe", {}).values():
                    for sym, info in sec_tickers.items():
                        px = info.get("market_technical_layer", {}).get("current_price")
                        if px and float(px) > 0:
                            price_map[sym] = float(px)
            except Exception as e:
                logger.warning(f"Impossible de lire les prix depuis {self.dossier_file}: {e}")

        # Les prix live Alpaca sur les positions ouvertes ont priorité car temps réel
        for sym, pos_info in self.current_positions.items():
            px = pos_info.get("current_price")
            if px and float(px) > 0:
                price_map[sym] = float(px)

        return price_map

    def _resolve_price(self, ticker: str) -> float:
        """Récupère le prix live d'un ticker, avec repli yfinance temps réel si absent."""
        px = self._live_price_map.get(ticker, 0.0)
        if px > 0:
            return px

        try:
            import yfinance as yf
            t = yf.Ticker(ticker)
            fast_px = getattr(t.fast_info, "last_price", None)
            if fast_px and float(fast_px) > 0:
                px = round(float(fast_px), 4)
                self._live_price_map[ticker] = px
                return px
            hist = t.history(period="5d", interval="1d")
            if not hist.empty:
                px = round(float(hist["Close"].iloc[-1]), 4)
                if px > 0:
                    self._live_price_map[ticker] = px
                    return px
        except Exception as e:
            logger.warning(f"Échec du repli yfinance pour le prix de {ticker}: {e}")

        return 0.0

    def check_sector_risk_gate(self) -> Dict[str, float]:
        """
        Control 2: Evaluates consolidated sector / factor exposure.
        Enforces maximum consolidated CapEx exposure (Compute + Power).
        """
        sector_weights = {"COMPUTE": 0.0, "POWER": 0.0, "ROBOTICS": 0.0, "BIOTECH": 0.0}
        for item in self.allocations:
            if item.get("action") in ["BUY_NEW", "ADD", "HOLD", "TRIM"]:
                sec = item.get("sector_bucket", "UNKNOWN")
                if sec in sector_weights:
                    sector_weights[sec] += float(item.get("target_weight", 0.0))

        consolidated_ai = sector_weights["COMPUTE"] + sector_weights["POWER"]
        report = {
            "compute_weight": round(sector_weights["COMPUTE"], 4),
            "power_weight": round(sector_weights["POWER"], 4),
            "robotics_weight": round(sector_weights["ROBOTICS"], 4),
            "biotech_weight": round(sector_weights["BIOTECH"], 4),
            "consolidated_ai_datacenter": round(consolidated_ai, 4),
            "cap_limit": self.max_consolidated_ai_cap,
            "status": "PASS" if consolidated_ai <= self.max_consolidated_ai_cap else "WARNING_OVER_CAP"
        }

        if consolidated_ai > self.max_consolidated_ai_cap:
            self.alerts.append({
                "type": "SECTOR_CONCENTRATION_WARNING",
                "message": f"Consolidated Compute + Power exposure is {consolidated_ai*100:.1f}%, exceeding configured cap of {self.max_consolidated_ai_cap*100:.1f}%."
            })

        return report

    def generate_orders(self) -> List[Dict[str, Any]]:
        """
        Controls 1 & 3: Calculates net order deltas using live prices, enforces
        single-stock and cash-buffer caps, liquidates unlisted orphan incumbents,
        and formats broker-specific order tickets.
        """
        self.order_tickets = []

        # Normalisation déterministe des poids cibles (plafond 10% par titre & buffer cash >= 10%)
        normalized_allocs = []
        active_weight_sum = 0.0
        for alloc in self.allocations:
            item = dict(alloc)
            action = item.get("action", "HOLD")
            tw = float(item.get("target_weight", 0.0))
            if action == "EXIT":
                tw = 0.0
            else:
                if tw > self.max_single_position_weight:
                    self.alerts.append({
                        "type": "SINGLE_STOCK_CAP_CLAMP",
                        "message": f"{item['ticker']} target_weight {tw*100:.1f}% clamped to {self.max_single_position_weight*100:.1f}%."
                    })
                    tw = self.max_single_position_weight
                active_weight_sum += tw
            item["target_weight"] = tw
            normalized_allocs.append(item)

        if active_weight_sum > self.max_total_invested_ratio and active_weight_sum > 0:
            scale = 0.88 / active_weight_sum
            self.alerts.append({
                "type": "CASH_BUFFER_RESCALE",
                "message": f"Total target weight {active_weight_sum*100:.1f}% exceeded {self.max_total_invested_ratio*100:.1f}% cap; rescaled proportionally to 88.0%."
            })
            for item in normalized_allocs:
                if item.get("action") != "EXIT":
                    item["target_weight"] = round(item["target_weight"] * scale, 4)

        mentioned_tickers = set()

        for alloc in normalized_allocs:
            ticker = alloc["ticker"]
            action = alloc["action"]
            target_weight = float(alloc["target_weight"])
            mentioned_tickers.add(ticker)

            # Current state
            pos_info = self.current_positions.get(ticker, {})
            current_shares = float(pos_info.get("shares", 0.0))
            current_price = self._resolve_price(ticker)

            if current_price <= 0:
                self.alerts.append({
                    "type": "MISSING_PRICE_SKIP",
                    "message": f"Prix introuvable pour {ticker} (action {action}) : ordre ignoré par sécurité."
                })
                continue

            target_notional = target_weight * self.equity
            current_notional = current_shares * current_price
            current_weight = current_notional / self.equity if self.equity > 0 else 0.0

            # 1. HOLD Idempotency
            if action == "HOLD":
                weight_drift = abs(target_weight - current_weight)
                if weight_drift < self.rebalance_drift_threshold:
                    # Suppress order execution: no churn
                    continue

            # 2. Complete Liquidations (EXIT)
            if action == "EXIT":
                if current_shares > 0.0001:
                    ticket = self._build_ticket(
                        ticker=ticker,
                        side="SELL",
                        shares=current_shares,
                        price=current_price,
                        action_origin="EXIT",
                        note="Full position liquidation"
                    )
                    self.order_tickets.append(ticket)
                continue

            # 3. New Buys, Adds, Trims
            target_shares = target_notional / current_price
            delta_shares = target_shares - current_shares

            # Check if order is economically significant (> $10)
            if abs(delta_shares * current_price) < 10.0:
                continue

            if delta_shares > 0:
                side = "BUY"
                qty = delta_shares
            else:
                side = "SELL"
                qty = abs(delta_shares)

            ticket = self._build_ticket(
                ticker=ticker,
                side=side,
                shares=qty,
                price=current_price,
                action_origin=action,
                note=f"Weight shift {current_weight*100:.2f}% -> {target_weight*100:.2f}%"
            )
            self.order_tickets.append(ticket)

        # 4. Sécurité anti-positions zombies : liquider toute position détenue omise par le LLM
        for held_sym, pos_info in self.current_positions.items():
            held_shares = float(pos_info.get("shares", 0.0))
            if held_sym not in mentioned_tickers and held_shares > 0.0001:
                px = self._resolve_price(held_sym)
                self.alerts.append({
                    "type": "IMPLICIT_EXIT_ORPHAN",
                    "message": f"Position détenue {held_sym} absente du payload cible -> liquidation automatique (EXIT)."
                })
                if px > 0:
                    ticket = self._build_ticket(
                        ticker=held_sym,
                        side="SELL",
                        shares=held_shares,
                        price=px,
                        action_origin="EXIT",
                        note="Implicit EXIT: incumbent omitted from target allocations"
                    )
                    self.order_tickets.append(ticket)

        return self.order_tickets

    def _build_ticket(self, ticker: str, side: str, shares: float, price: float, action_origin: str, note: str) -> Dict[str, Any]:
        """
        Formats order ticket with broker-specific fractional & execution rules.
        """
        is_fractional = (shares % 1 != 0)
        order_type = "MOC"
        routing_notes = []

        if self.broker == "ALPACA":
            rounded_shares = round(shares, 4)
            order_type = "MARKET"
            routing_notes.append("Alpaca fractional API compatible")

        elif self.broker == "IBKR":
            if self.execution_mode == "NATIVE_MOC":
                if is_fractional:
                    rounded_shares = round(shares)
                    routing_notes.append(f"Rounded from {shares:.4f} to whole share {rounded_shares} for native MOC")
                    if rounded_shares == 0:
                        rounded_shares = 1 if side == "BUY" else 0
                        routing_notes.append("Floor adjusted to 1 whole share")
                else:
                    rounded_shares = shares
            else:
                rounded_shares = round(shares, 4)
                order_type = "MARKET_CLOSE_WINDOW_1555"
                routing_notes.append("Routed via IBKR fractional Market Order at 15:55 EST (Synthetic MOC)")
        else:
            rounded_shares = round(shares, 4)
            order_type = "MARKET"

        return {
            "symbol": ticker,
            "side": side,
            "action_origin": action_origin,
            "requested_shares": round(shares, 4),
            "executed_shares": rounded_shares,
            "estimated_price": round(price, 2),
            "estimated_notional_usd": round(rounded_shares * price, 2),
            "order_type": order_type,
            "routing": " | ".join(routing_notes),
            "notes": note
        }

    def run_full_pre_trade_audit(self) -> Dict[str, Any]:
        sector_audit = self.check_sector_risk_gate()
        orders = self.generate_orders()

        total_buy_notional = sum(o["estimated_notional_usd"] for o in orders if o["side"] == "BUY")
        total_sell_notional = sum(o["estimated_notional_usd"] for o in orders if o["side"] == "SELL")
        net_flow = total_buy_notional - total_sell_notional

        return {
            "account_equity": self.equity,
            "sector_audit": sector_audit,
            "total_orders_generated": len(orders),
            "total_buy_notional_usd": round(total_buy_notional, 2),
            "total_sell_notional_usd": round(total_sell_notional, 2),
            "net_capital_flow_usd": round(net_flow, 2),
            "alerts": self.alerts,
            "order_tickets": orders
        }


if __name__ == "__main__":
    print("=== TEST: ALPACA EXECUTION (LIVE PRICES FROM DOSSIER / ALPACA) ===")
    oms_alpaca = RiskEngineOMS(broker="ALPACA", execution_mode="SYNTHETIC_MOC")
    audit_alpaca = oms_alpaca.run_full_pre_trade_audit()
    print(f"Orders count: {audit_alpaca['total_orders_generated']}")
    print(f"Total BUY notional: ${audit_alpaca['total_buy_notional_usd']:,.2f}")
    print(f"Total SELL notional: ${audit_alpaca['total_sell_notional_usd']:,.2f}")
    print(f"Net flow: ${audit_alpaca['net_capital_flow_usd']:,.2f}")
    if audit_alpaca["alerts"]:
        print("Alerts:", audit_alpaca["alerts"])
    for o in audit_alpaca["order_tickets"]:
        print(f"  [{o['action_origin']:7s}] {o['side']:4s} {o['executed_shares']:>8.4f} {o['symbol']:<5s} (~${o['estimated_notional_usd']:>8,.2f} @ {o['estimated_price']:.2f}$) | {o['notes']}")
