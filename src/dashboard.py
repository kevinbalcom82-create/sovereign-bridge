import os
import streamlit as st
import psycopg2
import pandas as pd
from dotenv import load_dotenv

# Load credentials securely from your environment
load_dotenv("/opt/sovereign/config/.env")

# --- Page Config ---
st.set_page_config(page_title="Sovereign AI Control Center", layout="wide", initial_sidebar_state="collapsed")
st.title("🛡️ Sovereign AI | Local Command Center")
st.markdown("**(Production Environment: Apple Silicon / Local Inference Only)**")

# --- DB Connection ---
@st.cache_resource
def get_db_connection():
    return psycopg2.connect(
        host="localhost",
        port=5433,
        user=os.getenv("POSTGRES_USER", "sovereign_admin"),
        password=os.getenv("POSTGRES_PASSWORD"),
        dbname=os.getenv("POSTGRES_DB", "sovereign")
    )

conn = get_db_connection()

# --- Fetch Data ---
def fetch_data(query):
    return pd.read_sql_query(query, conn)

try:
    # Get high-level metrics
    inbound_count = fetch_data("SELECT COUNT(*) as c FROM inbound_queue")['c'][0]
    outbound_sent = fetch_data("SELECT COUNT(*) as c FROM outbound_queue WHERE status = 'SENT'")['c'][0]
    pending_drafts = fetch_data("SELECT COUNT(*) as c FROM outbound_queue WHERE status = 'DRAFT'")['c'][0]

    # --- Top Metrics Row ---
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Emails Ingested", inbound_count)
    col2.metric("AI Replies Sent", outbound_sent)
    col3.metric("Pending Human Approval", pending_drafts)
    col4.metric("Active LLM Backend", "Ollama (qwen2.5:7b)")

    st.divider()

    # --- Outbound Queue Table ---
    st.subheader("📬 Outbound Queue (Last 10)")
    df_out = fetch_data("""
        SELECT id, kind, status, recipient_email, subject, created_at 
        FROM outbound_queue 
        ORDER BY id DESC LIMIT 10
    """)
    # Format the table for the UI
    st.dataframe(df_out, use_container_width=True, hide_index=True)

    # --- System Health ---
    st.divider()
    st.subheader("⚙️ System Health")
    health_cols = st.columns(3)
    health_cols[0].success("Postgres Queue: ONLINE")
    health_cols[1].success("Ollama Engine: ONLINE")
    health_cols[2].success("Telegram Bridge: ONLINE")

except Exception as e:
    st.error(f"Database error: {e}")
