"""Grist-named Telegram notifications using the existing count-only contract."""
from __future__ import annotations

import json

from finpay_pipeline.cell_notifications import notification_messages, send_notifications


def notify_from_environment(environment: dict) -> dict:
    summary = json.loads(environment.get("SUMMARY_JSON", "{}"))
    messages = notification_messages(
        environment["EXECUTION_STATE"],
        cluster_id=environment["CLUSTER_ID"],
        start_date=environment["START_DATE"],
        end_date=environment["END_DATE"],
        execution_id=environment["EXECUTION_ID"],
        flow_id=environment["FLOW_ID"],
        write_gsheet=environment.get("WRITE_GRIST", "false").lower() == "true",
        summary=summary,
    )
    messages = [
        message.replace("four-tab Sheets publication", "four-report Grist publication")
               .replace("Sheets publication disabled", "Grist publication disabled")
               .replace("Unusual worksheet", "Unusual report")
        for message in messages
    ]
    if not messages:
        return {"sent": 0}
    return send_notifications(
        messages, environment.get("TELEGRAM_BOT_TOKEN"), environment.get("TELEGRAM_CHAT_ID"),
    )
