# CloudCart Fulfillment Microservice (Azure Functions – Python)

Serverless event-driven logistics and parcel tracking microservice for **CloudCart UK**, built on **Azure Functions (Python 3.11)** and **Azure SQL**.

## Triggers
- **`process_order` (HTTP POST):** Invoked at checkout (`action: "init"`) to generate a Royal Mail Tracked 24 consignment ID (`RM-XXXXXXXXX-GB`) and on courier scan events (`action: "advance"`).
- **`auto_progress_deliveries` (CRON Timer `0 */5 * * * *`):** Automatically advances active UK shipments across regional distribution hubs every 5 minutes.
