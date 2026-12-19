"""
=============================================================================
MIDDAY RISK SENTINEL & POSITION HEALTH CHECK
=============================================================================
Auteur       : Quantitative Risk Architecture Agent
Description  : Interroge les positions ouvertes sur Alpaca Paper Trading
               en milieu de séance (12h15 ET / 18h15 Paris), calcule les
               P&L temps réel, valide la fraîcheur et cohérence des Stop-Loss
               (avec repli dynamique ATR si absent ou obsolète), et coupe
               immédiatement toute ligne qui franchit réellement son stop.
=============================================================================
"""

import os
import sys
import json
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("MiddaySentinel")

MAX_PAYLOAD_AGE_DAYS = 5


def compute_dynamic_atr_stop(symbol: str, entry_px: float) -> float:
    """
    Calcule un hard stop-loss de sécurité dynamique basé sur l'ATR(14)
    (2.2x ATR sous le prix d'entrée, plafonné à -10% max sous l'entrée)
    lorsque le payload OMS ne contient pas de stop valide pour une position.
    """
    try:
        import yfinance as yf
        df = yf.Ticker(symbol).history(period="45d", interval="1d")
        if df is not None and len(df) >= 16:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = [c[0] for c in df.columns]
            high = df["High"]
            low = df["Low"]
            close = df["Close"]
            prev_close = close.shift(1)
            tr = pd.concat([
                high - low,
                (high - prev_close).abs(),
                (low - prev_close).abs()
            ], axis=1).max(axis=1)
            atr14 = float(tr.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean().iloc[-1])
            if np.isfinite(atr14) and atr14 > 0:
                atr_stop = entry_px - (2.2 * atr14)
                floor_stop = entry_px * 0.90
                return round(max(atr_stop, floor_stop), 2)
    except Exception as e:
        logger.debug(f"Repli ATR indisponible pour {symbol}: {e}")

    # Repli absolu -10% sous prix d'entrée si yfinance échoue
    return round(entry_px * 0.90, 2)


def is_stop_price_sane(stop_px: float, entry_px: float, curr_px: float) -> bool:
    """
    Vérifie qu'un stop-loss issu de oms_payload.json n'est pas corrompu/obsolète
    (par exemple ancien prix pré-split ou d'il y a plusieurs semaines).
    """
    if stop_px <= 0 or entry_px <= 0 or curr_px <= 0:
        return False
    # Un stop ne peut pas être > 25% au-dessus du cours actuel (signe d'un prix figé/obsolète)
    if stop_px > curr_px * 1.25:
        return False
    # Si la position est en profit par rapport à l'entrée, un stop > 2% au-dessus de l'entrée
    # qui déclencherait immédiatement un breach est incohérent (stop obsolète)
    if curr_px >= entry_px and stop_px >= curr_px and stop_px > entry_px * 1.02:
        return False
    return True


def run_midday_check(payload_file: str = "oms_payload.json", auto_exit_on_stop: bool = True):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    from alpaca.trading.client import TradingClient

    api_key = os.getenv("APCA_API_KEY_ID")
    api_secret = os.getenv("APCA_API_SECRET_KEY")

    if not api_key or not api_secret:
        logger.error("Clés API Alpaca absentes dans l'environnement !")
        return

    client = TradingClient(api_key, api_secret, paper=True)
    account = client.get_account()
    positions = client.get_all_positions()

    total_equity = float(account.equity)
    cash_balance = float(account.cash)

    logger.info(f"Connexion Alpaca : Capital = ${total_equity:,.2f} | Cash = ${cash_balance:,.2f}")
    logger.info(f"Positions ouvertes : {len(positions)} lignes actives")

    # Charger et vérifier la fraîcheur du payload OMS
    risk_map = {}
    payload_is_fresh = False
    if os.path.exists(payload_file):
        try:
            with open(payload_file, "r", encoding="utf-8") as f:
                oms_data = json.load(f)
            ts_str = oms_data.get("session_timestamp", "")
            if ts_str:
                ts_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                age_days = (datetime.now(timezone.utc) - ts_dt).total_seconds() / 86400.0
                if age_days <= MAX_PAYLOAD_AGE_DAYS:
                    payload_is_fresh = True
                    for alloc in oms_data.get("allocations", []):
                        risk_map[alloc["ticker"]] = alloc.get("risk_parameters", {})
                    logger.info(f"Payload OMS chargé ({ts_str}, âge: {age_days:.1f}j) : {len(risk_map)} plans de risque.")
                else:
                    logger.warning(
                        f"Payload OMS '{payload_file}' obsolète ({ts_str}, âge: {age_days:.1f}j > {MAX_PAYLOAD_AGE_DAYS}j). "
                        f"Bascule sur les stop-loss dynamiques ATR."
                    )
        except Exception as e:
            logger.warning(f"Impossible de lire {payload_file}: {e}. Bascule sur stops ATR dynamiques.")

    report_lines = []
    total_unrealized_pl = 0.0
    alerts = []
    actions_taken = []

    for p in positions:
        sym = p.symbol
        qty = float(p.qty)
        entry_px = float(p.avg_entry_price)
        curr_px = float(p.current_price)
        pl_usd = float(p.unrealized_pl)
        pl_pct = float(p.unrealized_plpc) * 100.0
        total_unrealized_pl += pl_usd

        rp = risk_map.get(sym, {}) if payload_is_fresh else {}
        raw_stop_px = float(rp.get("stop_loss_price", 0.0) or 0.0)

        if is_stop_price_sane(raw_stop_px, entry_px, curr_px):
            stop_px = raw_stop_px
            stop_source = "OMS"
        else:
            if raw_stop_px > 0:
                logger.warning(
                    f"Stop OMS incohérent ignoré pour {sym} (Stop={raw_stop_px:.2f}$, Entrée={entry_px:.2f}$, Cours={curr_px:.2f}$)."
                )
            stop_px = compute_dynamic_atr_stop(sym, entry_px)
            stop_source = "ATR"

        dist_to_stop_pct = ((curr_px - stop_px) / curr_px * 100.0) if (curr_px > 0 and stop_px > 0) else None

        tp_ladder = rp.get("profit_taking_ladder", [])
        tp1 = float(tp_ladder[0]["target_price"]) if len(tp_ladder) > 0 else 0.0
        if tp1 > 0 and tp1 <= entry_px * 0.95:
            tp1 = 0.0  # Ignorer un TP obsolète inférieur au prix d'entrée

        status = "SAFE"
        if stop_px > 0 and curr_px <= stop_px:
            status = "STOP_BREACHED"
            alerts.append(f"[ALERTE STOP/{stop_source}] {sym} a touché son stop-loss à {curr_px:.2f}$ (Stop: {stop_px:.2f}$)")
            if auto_exit_on_stop:
                try:
                    logger.warning(f"Exécution immédiate d'une clôture EXIT d'urgence pour {sym} ({qty} actions)...")
                    res = client.close_position(sym)
                    actions_taken.append({
                        "symbol": sym,
                        "action": "EMERGENCY_STOP_EXIT",
                        "order_id": str(res.id),
                        "shares": qty,
                        "price": curr_px,
                        "stop_source": stop_source
                    })
                    status = "STOPPED_OUT_EXECUTED"
                except Exception as e:
                    logger.error(f"Erreur d'envoi de l'ordre d'urgence pour {sym}: {e}")
        elif dist_to_stop_pct is not None and dist_to_stop_pct < 2.5:
            status = "NEAR_STOP_WARNING"
            alerts.append(f"[ATTENTION] {sym} est proche de son stop-loss (Marge: {dist_to_stop_pct:.1f}%)")
        elif tp1 > 0 and curr_px >= tp1:
            status = "TARGET_1_HIT"
            alerts.append(f"[TAKE PROFIT] {sym} a atteint son Take-Profit 1 à {curr_px:.2f}$ (Cible: {tp1:.2f}$)")

        report_lines.append({
            "symbol": sym,
            "shares": round(qty, 4),
            "entry_price": round(entry_px, 2),
            "current_price": round(curr_px, 2),
            "unrealized_pl_usd": round(pl_usd, 2),
            "unrealized_pl_pct": round(pl_pct, 2),
            "stop_loss_price": round(stop_px, 2),
            "stop_source": stop_source,
            "margin_to_stop_pct": round(dist_to_stop_pct, 1) if dist_to_stop_pct is not None else None,
            "take_profit_1": round(tp1, 2),
            "status": status
        })

    # Affichage console
    ny_tz = ZoneInfo("America/New_York")
    now_ny = datetime.now(ny_tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    print("\n================================================================================")
    print(f"RAPPORT MIDDAY SENTINEL - HEURE NEW YORK : {now_ny}")
    print(f"Total Equity : ${total_equity:,.2f} | Cash : ${cash_balance:,.2f} | P&L Global : {total_unrealized_pl:+,.2f}$")
    print("================================================================================")
    print(f"{'SYM':<5} | {'PRIX':>7} | {'ENTRÉE':>7} | {'P&L ($)':>9} | {'P&L (%)':>7} | {'STOP':>7} | {'SRC':<3} | {'MARGE':>7} | {'STATUT':<15}")
    print("--------------------------------------------------------------------------------")
    for r in report_lines:
        marge_str = f"{r['margin_to_stop_pct']:+5.1f}%" if r["margin_to_stop_pct"] is not None else "N/A"
        print(
            f"{r['symbol']:<5} | {r['current_price']:>7.2f} | {r['entry_price']:>7.2f} | "
            f"{r['unrealized_pl_usd']:>+8.2f}$ | {r['unrealized_pl_pct']:>+6.2f}% | "
            f"{r['stop_loss_price']:>7.2f} | {r['stop_source']:<3} | {marge_str:>7} | {r['status']:<15}"
        )
    print("================================================================================\n")

    summary_result = {
        "check_timestamp": datetime.now(timezone.utc).isoformat(),
        "wall_street_time": now_ny,
        "payload_fresh": payload_is_fresh,
        "total_equity": total_equity,
        "cash_balance": cash_balance,
        "total_unrealized_pl_usd": round(total_unrealized_pl, 2),
        "positions_count": len(positions),
        "alerts": alerts,
        "actions_taken": actions_taken,
        "positions": report_lines
    }

    with open("midday_report.json", "w", encoding="utf-8") as f:
        json.dump(summary_result, f, indent=2)

    # Écriture dans le GitHub Actions Step Summary si dans CI
    github_summary_file = os.getenv("GITHUB_STEP_SUMMARY")
    if github_summary_file:
        with open(github_summary_file, "a", encoding="utf-8") as gf:
            gf.write(f"### 🛡️ Midday Risk Sentinel Report ({now_ny})\n\n")
            gf.write(f"- **Total Equity** : `${total_equity:,.2f}`\n")
            gf.write(f"- **Cash Réserve** : `${cash_balance:,.2f}`\n")
            gf.write(f"- **P&L Non-Réalisé Net** : `{total_unrealized_pl:+,.2f}$`\n\n")
            gf.write("| Symbole | Cours | Entrée | P&L ($) | P&L (%) | Stop-Loss | Source | Marge Stop | Statut |\n")
            gf.write("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |\n")
            for r in report_lines:
                marge_s = f"{r['margin_to_stop_pct']:+.1f}%" if r["margin_to_stop_pct"] is not None else "N/A"
                badge = "🟢 SAFE" if r["status"] == "SAFE" else ("🔴 " + r["status"])
                gf.write(
                    f"| **{r['symbol']}** | {r['current_price']:.2f}$ | {r['entry_price']:.2f}$ | "
                    f"{r['unrealized_pl_usd']:+.2f}$ | {r['unrealized_pl_pct']:+.2f}% | "
                    f"{r['stop_loss_price']:.2f}$ | `{r['stop_source']}` | {marge_s} | {badge} |\n"
                )
            if alerts:
                gf.write("\n#### ⚠️ Alertes Détectées\n")
                for a in alerts:
                    gf.write(f"- {a}\n")

    # Notification WhatsApp sortante (si Twilio configuré et actif)
    try:
        from whatsapp_bot import send_whatsapp_push_notification
        pnl_sign = "+" if total_unrealized_pl >= 0 else ""
        if alerts:
            msg = (
                f"🚨 *ALERTE RISQUE FINBOT (Midday)*\n\n"
                f"• PnL : {pnl_sign}{total_unrealized_pl:,.2f} $\n"
                f"• Alertes : {len(alerts)}\n"
                + "\n".join([f"⚠️ {a}" for a in alerts])
            )
        else:
            msg = (
                f"🛡️ *FINBOT : Check Mi-Séance Sûr*\n\n"
                f"• Total Equity : {total_equity:,.2f} $\n"
                f"• Cash : {cash_balance:,.2f} $\n"
                f"• PnL latent : {pnl_sign}{total_unrealized_pl:,.2f} $\n"
                f"Toutes les {len(report_lines)} positions respectent leurs stop-loss."
            )
        send_whatsapp_push_notification(msg)
    except Exception as e:
        logger.debug(f"Notification WhatsApp passée: {e}")


if __name__ == "__main__":
    dry_run = "--dry-run" in sys.argv
    run_midday_check(auto_exit_on_stop=not dry_run)
