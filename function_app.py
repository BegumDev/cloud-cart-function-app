import json
import logging
import os
import re
import secrets
from contextlib import closing

import azure.functions as func
import pyodbc

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

STAGES = [
    (1, "Order Confirmed", "CloudCart UK Order Processing"),
    (2, "Picked & Packed at UK Warehouse", "Cardiff National Fulfillment Centre (CF10)"),
    (3, "In Transit - Regional Sortation", "Midlands Super Hub (Coventry)"),
    (4, "Out for Delivery with Courier", "Local Royal Mail Delivery Office"),
    (5, "Delivered - Signed by Recipient", "Customer Delivery Address (UK)"),
]

ORDER_REF_RE = re.compile(r"^[A-Za-z0-9-]{4,40}$")
VALID_ACTIONS = {"init", "advance"}


def json_response(payload: dict, status_code: int = 200) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps(payload),
        status_code=status_code,
        mimetype="application/json",
    )


def generate_tracking_number() -> str:
    return f"RM-{secrets.randbelow(900_000_000) + 100_000_000}-GB"


def get_db_connection():
    conn_str = (
        "DRIVER={ODBC Driver 18 for SQL Server};"
        f"SERVER={os.environ['DB_SERVER']};"
        f"DATABASE={os.environ['DB_NAME']};"
        f"UID={os.environ['DB_USER']};"
        f"PWD={os.environ['DB_PASS']};"
        "Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30;"
    )
    return pyodbc.connect(conn_str)


# 1. HTTP Trigger: Called on checkout ('init') or live courier scan ('advance')
@app.route(route="processOrder", methods=["POST"])
def process_order(req: func.HttpRequest) -> func.HttpResponse:
    try:
        body = req.get_json()
    except ValueError:
        return json_response({"error": "Invalid JSON body"}, 400)

    if not isinstance(body, dict):
        return json_response({"error": "JSON object expected"}, 400)

    raw_order_ref = body.get("order_ref")
    action = body.get("action", "init")

    if not isinstance(raw_order_ref, str) or not ORDER_REF_RE.fullmatch(raw_order_ref.strip()):
        return json_response({"error": "Valid order_ref is required"}, 400)
    order_ref = raw_order_ref.strip()

    if not isinstance(action, str) or action not in VALID_ACTIONS:
        return json_response({"error": "Invalid action"}, 400)

    try:
        with closing(get_db_connection()) as conn:
            cursor = conn.cursor()

            if action == "init":
                cursor.execute(
                    "SELECT tracking_number, tracking_stage, status FROM Orders WHERE order_ref = ?",
                    (order_ref,),
                )
                row = cursor.fetchone()
                if not row:
                    return json_response({"error": "Order not found"}, 404)

                existing_tracking, existing_stage, existing_status = row[0], row[1], row[2]
                if existing_tracking:
                    return json_response({
                        "ok": True,
                        "order_ref": order_ref,
                        "tracking_number": existing_tracking,
                        "stage": max(1, int(existing_stage or 1)),
                        "status": existing_status or STAGES[0][1],
                        "already_initialized": True,
                    }, 200)

                tracking_number = generate_tracking_number()
                _, status_txt, location_txt = STAGES[1]

                cursor.execute(
                    """
                    UPDATE Orders
                    SET tracking_number = ?,
                        courier_name = 'Royal Mail Tracked 24',
                        tracking_stage = 2,
                        status = ?,
                        last_scan_location = ?,
                        last_scan_at = GETUTCDATE()
                    WHERE order_ref = ?
                      AND (tracking_number IS NULL OR tracking_number = '')
                    """,
                    (tracking_number, status_txt, location_txt, order_ref),
                )
                if cursor.rowcount == 0:
                    conn.rollback()
                    cursor.execute(
                        "SELECT tracking_number, tracking_stage, status FROM Orders WHERE order_ref = ?",
                        (order_ref,),
                    )
                    refreshed = cursor.fetchone()
                    if not refreshed:
                        return json_response({"error": "Order not found"}, 404)
                    return json_response({
                        "ok": True,
                        "order_ref": order_ref,
                        "tracking_number": refreshed[0],
                        "stage": max(1, int(refreshed[1] or 1)),
                        "status": refreshed[2] or STAGES[0][1],
                        "already_initialized": True,
                    }, 200)

                conn.commit()
                return json_response({
                    "ok": True,
                    "order_ref": order_ref,
                    "tracking_number": tracking_number,
                    "stage": 2,
                    "status": status_txt,
                }, 200)

            # action == "advance"
            cursor.execute(
                "SELECT tracking_stage, status, last_scan_location FROM Orders WHERE order_ref = ?",
                (order_ref,),
            )
            row = cursor.fetchone()
            if not row:
                return json_response({"error": "Order not found"}, 404)

            current_stage = max(1, int(row[0] or 1))
            if current_stage >= 5:
                return json_response({
                    "ok": True,
                    "order_ref": order_ref,
                    "stage": 5,
                    "status": row[1] or STAGES[4][1],
                    "location": row[2] or STAGES[4][2],
                }, 200)

            next_stage = min(5, current_stage + 1)
            _, status_txt, location_txt = STAGES[next_stage - 1]

            cursor.execute(
                """
                UPDATE Orders
                SET tracking_stage = ?,
                    status = ?,
                    last_scan_location = ?,
                    last_scan_at = GETUTCDATE()
                WHERE order_ref = ?
                """,
                (next_stage, status_txt, location_txt, order_ref),
            )
            conn.commit()

            return json_response({
                "ok": True,
                "order_ref": order_ref,
                "stage": next_stage,
                "status": status_txt,
                "location": location_txt,
            }, 200)

    except Exception:
        logging.exception("Python Fulfillment Function Error")
        return json_response({"error": "Internal server error"}, 500)


# 2. Timer Trigger: Runs every 5 minutes to automatically advance active UK parcels
@app.timer_trigger(schedule="0 */5 * * * *", arg_name="mytimer", run_on_startup=False)
def auto_progress_deliveries(mytimer: func.TimerRequest) -> None:
    try:
        with closing(get_db_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT order_ref, tracking_stage FROM Orders WHERE COALESCE(tracking_stage, 1) < 5"
            )
            active_orders = cursor.fetchall()

            for order_ref, current_stage in active_orders:
                safe_current = max(1, int(current_stage or 1))
                next_stage = min(5, safe_current + 1)
                _, status_txt, location_txt = STAGES[next_stage - 1]
                cursor.execute(
                    """
                    UPDATE Orders
                    SET tracking_stage = ?,
                        status = ?,
                        last_scan_location = ?,
                        last_scan_at = GETUTCDATE()
                    WHERE order_ref = ?
                    """,
                    (next_stage, status_txt, location_txt, order_ref),
                )
            conn.commit()
            logging.info("Progressed %d active UK deliveries.", len(active_orders))
    except Exception:
        logging.exception("Timer delivery progression failed")
