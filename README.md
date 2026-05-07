# 🛡️ Sovereign Bridge

**An edge-native, privacy-first AI automation system built for Apple Silicon.**

Sovereign Bridge is an asynchronous email ingestion and drafting pipeline powered entirely by local Large Language Models. It is designed for legal, compliance, and real estate professionals who require strict data sovereignty and cannot risk routing sensitive client data through cloud APIs (OpenAI, Anthropic, etc.).

## 🏗️ Architecture Overview

The system runs completely offline on a local host (e.g., Mac Mini M2/M3/M4) utilizing Unified Memory for fast LLM inference.

* **Inference Engine:** `Ollama` (Local execution of Llama 3.1, Qwen, etc.)
* **Queue & State:** `PostgreSQL` (Containerized via Docker)
* **Orchestration:** 5 distinct Python daemons managed by macOS `launchd`
* **Transport:** Microsoft Graph API (App-only OAuth)
* **Control Plane:** Telegram Bot API (Human-in-the-loop approval)
* **Telemetry:** Pure Python `Streamlit` dashboard

## 🚀 Key Features
1. **Zero Data Leakage:** Case files and inbound prospect data never leave the hardware.
2. **Crash-Resilient:** State is handled asynchronously in Postgres. If the system reboots, daemons gracefully resume processing.
3. **Human-in-the-Loop:** Drafts are pushed to a secure Telegram bot. No outbound action is taken without explicit human approval (Approve/Edit/Reject).

## 💻 Tech Stack
`Python 3` | `Postgres 16` | `Ollama` | `Streamlit` | `MS Graph` | `Docker`

---
*Note: This repository contains the structural code for the Sovereign AI pipeline. Deployment requires specific local hardware tuning and OAuth provisioning.*
