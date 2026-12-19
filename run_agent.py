"""
=============================================================================
TIER 2: ANALYTICAL REASONING & ALLOCATION ENGINE (HYBRIDE FLASH / PRO)
=============================================================================
Auteur       : Quantitative Research & Portfolio Architecture Agent
Description  : Jonglage dynamique entre Gemini Flash (routine quotidienne)
               et Gemini Pro (comité d'arbitrage & hurdle rate lors de rotations)
               via l'API v1beta pour garantir l'accès aux modèles Pro récents.
=============================================================================
"""

import os
import sys
import json
import logging
from datetime import datetime, timezone
from dotenv import load_dotenv

# Charger les variables du fichier .env
load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("RunAgent")

DEFAULT_FLASH_MODEL = "gemini-3.8-flash"
DEFAULT_PRO_MODEL = "gemini-3.1-pro-preview"
FALLBACK_PRO_MODEL = "gemini-pro-latest"

SYSTEM_PROMPT = """You are the Lead Portfolio Analyst and Allocation Agent for an automated quantitative portfolio covering AI Infrastructure (Compute), Power/Energy, Robotics, and Biotech/Genomics.

CORE MANDATES:
1. Concentration: up to 10 active positions max (High Conviction Pure Meritocracy). Maintain at least a 10.0% cash buffer (target ~12.0% cash, ~88.0% invested capital).
2. Anti-FOMO De-risking: Strictly reject or exclude any new entry with RSI(14) > 72.0 or Distance to EMA20 > 2.8 ATR (`is_extended: true`).
3. Pure Quantitative Hurdle Rate: Select the top 10 best stocks across all 4 sectors (COMPUTE, POWER, ROBOTICS, BIOTECH) based purely on merit: fundamental moat, revenue growth, gross margins, valuation upside, clean technicals, and earnings safety. NO FORCED HOLDINGS. Every ticker must justify its inclusion.
4. Falsification First: Every active thesis MUST have an explicit `stop_loss_price` strictly BELOW the ticker's `current_price` from `market_technical_layer` (at least `1.8 * atr_14` below `current_price`) and a fundamental invalidation trigger.
5. Sizing Limits: Single stock max weight is 0.10 (10.0%). Min entry size is 0.05 (5.0%). Sum of active target weights should be around 0.88 (never exceeding 0.90).
6. Institutional & Options Smart Money Surveillance: Leverage `institutional_and_options_layer` in the instruction dossier (Put/Call volume ratio, Options Sentiment, Top Institutional 13F holders) to confirm institutional backing.
7. Complete Portfolio Accounting: EVERY ticker currently held in `account_context.positions` MUST be explicitly listed in `allocations` — either kept (`HOLD`, `ADD`, `TRIM`) or explicitly liquidated (`EXIT` with `target_weight: 0.0`). Never silently omit an existing holding.

You MUST output ONLY a strictly valid JSON object adhering to this schema:
{
  "session_timestamp": "YYYY-MM-DDTHH:MM:SSZ",
  "portfolio_summary": {
    "proposed_invested_capital_ratio": 0.88,
    "proposed_cash_ratio": 0.12,
    "active_positions_count": 10,
    "turnover_intent_ratio": 0.25
  },
  "allocations": [
    {
      "ticker": "STRING",
      "action": "BUY_NEW | ADD | HOLD | TRIM | EXIT",
      "target_weight": 0.09,
      "sector_bucket": "COMPUTE | POWER | ROBOTICS | BIOTECH",
      "forecasts": {
        "1_session": "BULLISH | NEUTRAL | BEARISH",
        "5_session": "BULLISH | NEUTRAL | BEARISH",
        "20_session": "BULLISH | NEUTRAL | BEARISH"
      },
      "risk_parameters": {
        "stop_loss_price": 0.0,
        "profit_taking_ladder": [
          {"target_price": 0.0, "trim_fraction": 0.4},
          {"target_price": 0.0, "trim_fraction": 0.3}
        ],
        "time_stop_sessions": 15,
        "invalidation_trigger": "Explicit condition."
      },
      "analytical_thesis": {
        "rationale": ["Fact 1", "Fact 2"],
        "counterarguments": ["Risk 1", "Risk 2"],
        "hurdle_score_vs_incumbent": 1.25
      }
    }
  ]
}
"""


def call_gemini(model_name: str, dossier_data: dict, api_key: str) -> dict:
    from google import genai
    from google.genai import types

    logger.info(f"Envoi du dossier d'instructions à {model_name} (API v1beta)...")
    # v1beta est requis pour les modèles preview/latest (ex: gemini-3.1-pro-preview) sur google-genai >= 3.x
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(api_version="v1beta")
    )

    user_content = (
        f"Instruction Dossier:\n```json\n{json.dumps(dossier_data, indent=2)}\n```\n\n"
        f"Generate the complete quantitative allocation intents JSON payload adhering strictly to the schema. "
        f"Use current UTC timestamp '{dossier_data.get('dossier_timestamp')}' for session_timestamp."
    )

    response = client.models.generate_content(
        model=model_name,
        contents=user_content,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.1,
            response_mime_type="application/json"
        )
    )

    payload_text = response.text.strip()
    if payload_text.startswith("```json"):
        payload_text = payload_text[7:]
    if payload_text.startswith("```"):
        payload_text = payload_text[3:]
    if payload_text.endswith("```"):
        payload_text = payload_text[:-3]

    payload = json.loads(payload_text.strip())
    # Garantir un horodatage UTC frais dans session_timestamp
    payload["session_timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return payload


def run_agent_reasoning(
    dossier_file: str = "dossier.json",
    output_payload_file: str = "oms_payload.json",
    model_override: str = None
):
    if not os.path.exists(dossier_file):
        logger.error(f"{dossier_file} introuvable. Exécutez d'abord build_dossier.py !")
        return

    with open(dossier_file, "r", encoding="utf-8") as f:
        dossier = json.load(f)

    gemini_api_key = os.getenv("GEMINI_API_KEY")
    pro_model = os.getenv("GEMINI_PRO_MODEL", DEFAULT_PRO_MODEL)
    flash_model = os.getenv("GEMINI_MODEL", DEFAULT_FLASH_MODEL)

    # Sélection du modèle : CLI > .env > défaut Flash
    if model_override:
        target_model = pro_model if "pro" in model_override.lower() else flash_model
    else:
        target_model = flash_model

    auto_escalate = (os.getenv("AUTO_ESCALATE_TO_PRO", "true").lower() == "true")

    logger.info(f"Dossier chargé ({dossier['dossier_timestamp']}). Stratégie de modèle : {target_model} (Pro: {pro_model})")

    if gemini_api_key and not gemini_api_key.startswith("AIzaSy..."):
        try:
            # 1. Évaluation par le modèle cible (ex: Flash)
            logger.info(f"[Phase 1] Analyse avec {target_model}...")
            payload = call_gemini(target_model, dossier, gemini_api_key)

            # 2. Logique d'escalade automatique (Smart Escalation) vers Pro si Flash est sélectionné
            if "flash" in target_model.lower() and auto_escalate:
                turnover_actions = [a for a in payload.get("allocations", []) if a.get("action") in ["BUY_NEW", "EXIT"]]
                if turnover_actions:
                    logger.info(f"ROTATION D'ACTIFS DETECTEE ({len(turnover_actions)} opérations : {[a['ticker'] for a in turnover_actions]}).")
                    logger.info(f"   -> Escalade automatique vers GEMINI PRO ({pro_model}) pour arbitrage de précision du Hurdle Rate...")
                    pro_ok = False
                    for candidate_pro in dict.fromkeys([pro_model, FALLBACK_PRO_MODEL]):
                        try:
                            payload_pro = call_gemini(candidate_pro, dossier, gemini_api_key)
                            payload = payload_pro
                            logger.info(f"Arbitrage Pro ({candidate_pro}) validé avec succès.")
                            pro_ok = True
                            break
                        except Exception as e_pro:
                            logger.warning(f"Échec de l'escalade vers {candidate_pro} ({e_pro}).")
                    if not pro_ok:
                        logger.warning("Maintien du payload Flash suite à l'indisponibilité de l'escalade Pro.")
                else:
                    logger.info("Séance calme (Zéro rotation BUY_NEW / EXIT). Payload Flash validé.")

            with open(output_payload_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)

            logger.info(f"Payload d'allocation sauvegardé dans '{output_payload_file}'.")
            return payload

        except Exception as e:
            logger.error(f"Erreur d'appel API Gemini ({e}). Repli sur le payload local de secours.")

    # Repli hors-ligne / sandbox
    if os.path.exists(output_payload_file):
        logger.info(f"Mode simulation locale : Utilisation de '{output_payload_file}' existant.")
        with open(output_payload_file, "r", encoding="utf-8") as f:
            return json.load(f)


if __name__ == "__main__":
    cli_model = None
    if "--pro" in sys.argv:
        cli_model = DEFAULT_PRO_MODEL
    elif "--flash" in sys.argv:
        cli_model = DEFAULT_FLASH_MODEL

    run_agent_reasoning(model_override=cli_model)
