import os
import json
import random
import logging
import pyodbc
import azure.functions as func

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

STAGES = [
    (1, "Order Confirmed", "CloudCart UK Order Processing"),
    (2, "Picked & Packed at UK Warehouse", "Cardiff National Fulfillment Centre (CF10)"),
    (3, "In Transit - Regional Sortation", "Midlands Super Hub (Coventry)"),
    (4, "Out for Delivery with Courier", "Local Royal Mail Delivery Office"),
    (5, "Delivered - Signed by Recipient", "Customer Delivery Address (UK)"),
]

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
        order_ref = body.get("order_ref")
        action = body.get("action", "init")

        if not order_ref:
            return func.HttpResponse(
                json.dumps({"error": "order_ref is required"}),
                status_code=400,
                mimetype="application/json",
            )

        with get_db_connection() as conn:
            cursor = conn.cursor()

            if action == "init":
                tracking_number = f"RM-{random.randint(100000000, 999999999)}-GB"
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
                    """,
                    (tracking_number, status_txt, location_txt, order_ref),
                )
                conn.commit()

                return func.HttpResponse(
                    json.dumps({
                        "ok": True,
                        "order_ref": order_ref,
                        "tracking_number": tracking_number,
                        "stage": 2,
                        "status": status_txt,
                    }),
                    status_code=200,
                    mimetype="application/json",
                )

            if action == "advance":
                cursor.execute(
                    "SELECT tracking_stage FROM Orders WHERE order_ref = ?",
                    (order_ref,),
                )
                row = cursor.fetchone()
                if not row:
                    return func.HttpResponse(
                        json.dumps({"error": "Order not found"}),
                        status_code=404,
                        mimetype="application/json",
                    )

                current_stage = row[0] or 1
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

                return func.HttpResponse(
                    json.dumps({
                        "ok": True,
                        "order_ref": order_ref,
                        "stage": next_stage,
                        "status": status_txt,
                        "location": location_txt,
                    }),
                    status_code=200,
                    mimetype="application/json",
                )

            return func.HttpResponse(
                json.dumps({"error": "Invalid action"}),
                status_code=400,
                mimetype="application/json",
            )

    except Exception as exc:
        logging.exception("Python Fulfillment Function Error")
        return func.HttpResponse(
            json.dumps({"error": str(exc)}),
            status_code=500,
            mimetype="application/json",
        )


# 2. Timer Trigger: Runs every 5 minutes to automatically advance active UK parcels
@app.timer_trigger(schedule="0 */5 * * * *", arg_name="mytimer", run_on_startup=False)
def auto_progress_deliveries(mytimer: func.TimerRequest) -> None:
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT order_ref, tracking_stage FROM Orders WHERE tracking_stage < 5"
            )
            active_orders = cursor.fetchall()

            for order_ref, current_stage in active_orders:
                next_stage = min(5, (current_stage or 1) + 1)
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
            logging.info(f"Progressed {len(active_orders)} active UK deliveries.")
    except Exception:
        logging.exception("Timer delivery progression failed")
