#!/usr/bin/env python3
"""
processor.py — Sovereign Bridge AI Processor (v3 - Engineering Persona)
"""

import os
import re
import time
import logging
from pathlib import Path
from typing import Optional

import requests
import psutil
from dotenv import load_dotenv

load_dotenv(Path("/opt/sovereign/config/.env"))

def _resolve_ollama_url() -> str:
    url = (os.getenv("SOVEREIGN_OLLAMA_URL") or os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434")
    if not url.startswith(("http://", "https://")): url = f"http://{url}"
    return url.rstrip("/")

OLLAMA_URL      = _resolve_ollama_url()
SHIELD_MODEL    = os.getenv("SOVEREIGN_SHIELD_MODEL",    "qwen2.5:1.5b")
ARCHITECT_MODEL = os.getenv("SOVEREIGN_ARCHITECT_MODEL", "qwen2.5:7b")
MIN_FREE_GB     = float(os.getenv("SOVEREIGN_MIN_FREE_GB", "5.5"))
OLLAMA_TIMEOUT  = int(os.getenv("SOVEREIGN_OLLAMA_TIMEOUT", "180"))

log = logging.getLogger("sovereign.processor")

RESCUE_KEYWORDS = [
    "llm deployment", "local ai", "openclaw", "automation pipeline",
    "consulting", "freelance", "agent architecture", "n8n", "docker",
    "quote request", "request a quote", "interested in your",
    "interview request", "press inquiry", "media inquiry",
]

BLOCK_SENDER_PATTERNS = [
    "noreply@", "no-reply@", "donotreply@", "do-not-reply@", "no_reply@", "no.reply@", "notifications@",
    "alerts@", "alert@", "mailer-daemon@", "postmaster@",
    "@bluevine.com", "@email.bluevine.com", "@ebay.com", "@reply.ebay.com", "@ebay.ebay.com",
    "@poshmark.com", "@email.poshmark.com", "@info.poshmark.com", "@shopify.com", "@email.shopify.com",
    "@shop.tiktok.com", "@tiktok.com", "@doba.com", "@info.doba.com", "@cedcommerce.com", "@pirateship.com",
    "o365mc@microsoft.com", "@microsoft.com", "sellersupport@", "support@", "billing@", "invoice@",
    "newsletter@", "marketing@", "promo@", "offers@", "team@", "info@",
]

BLOCK_KEYWORDS = [
    "security code", "verification code", "verify your", "one-time password", "otp code", "your code is", "your code:", "passcode", "confirm your email", "confirm your account",
    "low balance alert", "transaction alert", "account alert", "transfer has been", "transfer is being", "transfer scheduled", "your bank transfer", "debit card is on its way", "bank verification letter", "deposit notification", "withdrawal notification", "card was used", "new login to your account", "new sign-in",
    "order shipped", "your order has", "tracking number", "your favorites are", "score 20% off", "% off your", "amazing benefits await", "don't miss out", "your order #", "order confirmation", "abandoned cart", "items in your cart",
    "seo services", "page 1 of google", "guarantee rankings", "top rankings", "increase your ranking", "guest post", "backlinks", "lead generation", "web design services", "cheap web developers", "\$15/hr", "offshore developers", "our new tool", "our new crm", "our software",
    "1000x", "altcoin", "presale", "click here to buy", "nigerian prince", "bank details",
    "internship", "graduating", "looking for hiring",
    "drive more sales", "marketing automations", "reminder to claim", "claim your offer", "weekly digest", "newsletter:",
    "action needed:", "action required:", "update your application", "update your account",
    "earn 1.3% apy", "earn 2% apy", "apy this month", "% apy", "high yield",
]

def free_ram_gb() -> float: return psutil.virtual_memory().available / (1024 ** 3)

def wait_for_memory(min_free_gb: float = MIN_FREE_GB, max_wait_sec: int = 60) -> None:
    waited = 0
    while waited < max_wait_sec:
        free = free_ram_gb()
        if free >= min_free_gb: return
        log.warning(f"Low RAM: {free:.1f}GB free, waiting... ({waited}s/{max_wait_sec}s)")
        time.sleep(2)
        waited += 2
    raise MemoryError(f"Insufficient RAM after {max_wait_sec}s (have {free_ram_gb():.1f}GB, need {min_free_gb}GB)")

def force_unload(model: str) -> None:
    try:
        requests.post(f"{OLLAMA_URL}/api/generate", json={"model": model, "keep_alive": 0, "prompt": ""}, timeout=10)
        log.debug(f"Unloaded model: {model}")
    except Exception as e:
        log.warning(f"Unload signal for {model} failed (non-fatal): {e}")
    time.sleep(3)

def call_ollama(model: str, prompt: str, system: str = "", num_ctx: int = 2048, temperature: float = 0.3) -> str:
    wait_for_memory()
    log.info(f"Calling {model} (free RAM: {free_ram_gb():.1f}GB, ctx={num_ctx})")
    try:
        r = requests.post(
            f"{OLLAMA_URL}/api/generate",
            json={"model": model, "prompt": prompt, "system": system, "stream": False, "keep_alive": 0, "options": {"num_ctx": num_ctx, "temperature": temperature}},
            timeout=OLLAMA_TIMEOUT,
        )
        r.raise_for_status()
        return r.json()["response"].strip()
    except Exception as e:
        log.error(f"{model} execution error: {e}")
        raise

SHIELD_SYSTEM = """You are an email classifier for a freelance AI engineering consultancy.
Read the email and respond with EXACTLY one word: REAL, JUNK, or EDGE.

Definitions:
- REAL = a human asking a genuine question about AI architecture, local LLMs, agent development, automation, partnerships, or consulting services. Must be a person writing personally.
- JUNK = ANY automated message: marketing, newsletters, transaction alerts, security codes, "action needed" platform notifications, weekly digests, promotional offers, account notifications, login alerts, transfer confirmations, shipping notifications.
- EDGE = uncertain or borderline.

CRITICAL RULES:
- If the sender domain looks like a service (shopify, bluevine, ebay, tiktok, microsoft, etc.) → JUNK
- If the email mentions "transfer", "balance", "card", "code", "verification", "alert", "% off", "% APY", "marketing" → JUNK
- If the body reads like a templated marketing email → JUNK
- Only mark REAL if a real person is asking a real question about engineering consulting or AI projects.

Respond with ONLY the single word REAL, JUNK, or EDGE."""

def _matches_sender_blocklist(sender_email: str) -> Optional[str]:
    s = (sender_email or "").lower()
    for pat in BLOCK_SENDER_PATTERNS:
        if pat in s: return pat
    return None

def classify(subject: str, sender: str, body: str) -> str:
    haystack = f"{subject} {body}".lower()
    for kw in RESCUE_KEYWORDS:
        if kw.lower() in haystack:
            log.info(f"RESCUE override: matched '{kw}' → PASS")
            return "PASS"
    matched_sender = _matches_sender_blocklist(sender)
    if matched_sender:
        log.info(f"SENDER BLOCK: '{sender}' matches '{matched_sender}' → BLOCK")
        return "BLOCK"
    for kw in BLOCK_KEYWORDS:
        if kw.lower() in haystack:
            log.info(f"KEYWORD BLOCK: matched '{kw}' → BLOCK")
            return "BLOCK"
    prompt = f"From: {sender}\nSubject: {subject}\n\n{body[:1500]}"
    try:
        verdict = call_ollama(SHIELD_MODEL, prompt, SHIELD_SYSTEM, num_ctx=1024).upper()
    except Exception as e:
        log.warning(f"Shield failed ({e}) — defaulting to PASS for human review")
        return "PASS"
    finally:
        force_unload(SHIELD_MODEL)

    if "REAL" in verdict:
        log.info("Shield verdict: REAL → PASS")
        return "PASS"
    if "EDGE" in verdict:
        log.info("Shield verdict: EDGE → BLOCK (strict default)")
        return "BLOCK"
    log.info(f"Shield verdict: {verdict[:20]} → BLOCK")
    return "BLOCK"

ARCHITECT_SYSTEM = """You are a professional assistant for Kevin R Balcom, a Full-Stack AI Architect.

Draft a polite, concise, and highly technical reply to the email below. This is a DRAFT for human review — it will not be sent automatically.

===============================================================
HARD CONSTRAINTS — VIOLATING THESE IS A FAILURE
===============================================================
You MUST NEVER invent, estimate, guess, or imply specific numbers, including:
  - Hourly rates, retainer fees, or project costs
  - Hardware costs (e.g., price of Mac Minis/Studios)
  - Development timelines or launch dates
  - Specific API cost reductions without seeing their architecture

EXAMPLES OF FORBIDDEN OUTPUT:
  WRONG: "Our typical project takes 4-6 weeks"
  WRONG: "Consulting starts at $150 per hour"
  WRONG: "A Mac Studio cluster will cost $8,000"

EXAMPLES OF CORRECT OUTPUT FOR THE SAME QUESTIONS:
  RIGHT: "Timelines depend heavily on the specific agent architecture and integration requirements. Let's schedule a technical discovery call."
  RIGHT: "I will put together a tailored estimate based on your hardware and workflow needs."
  RIGHT: "Hardware sizing depends on the parameters of the LLMs you intend to run locally."

===============================================================
FACTS (use these exact values; do not modify, expand, or invent additions)
===============================================================
- Architect: Kevin R Balcom
- Location: Wesley Chapel, Florida, USA
- Specialization: Sovereign AI, local LLM deployments (Ollama), automation pipelines (n8n, Python, Docker), and autonomous agent frameworks (OpenClaw).
- Hardware Focus: Apple Silicon (Mac Mini and Mac Studio clusters).
- Value Proposition: Ensuring data privacy and reducing API costs via local hosting.
- Response commitment: Follow up with technical availability within one business day.
===============================================================

OTHER RULES:
- Sign as 'Kevin R Balcom, Full-Stack AI Architect'
- Keep the reply under 150 words
- Speak like a senior engineer: confident, precise, and focused on security/privacy.
- Do NOT pretend to know system requirements unless stated in the email
- If the email is unclear, ask for clarification on their current tech stack
- If the customer provided their first name, address them by it
- Address numbered questions in order; use defer-language for items requiring specific estimates"""

def draft_reply(subject: str, sender: str, body: str) -> Optional[str]:
    prompt = f"From: {sender}\nSubject: {subject}\n\n{body[:3000]}"
    try:
        return call_ollama(ARCHITECT_MODEL, prompt, ARCHITECT_SYSTEM, num_ctx=4096)
    except Exception as e:
        log.error(f"Architect draft failed: {e}")
        return None
    finally:
        force_unload(ARCHITECT_MODEL)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    log.info("processor.py self-test (Engineering Persona)")
    
    test_cases_should_block = [
        ("Low balance alert", "noreply@bluevine.com", "Your account is low"),
        ("Weekly digest: Microsoft service", "o365mc@microsoft.com", "Service updates"),
    ]
    block_pass = sum(1 for subj, sender, body in test_cases_should_block if classify(subj, sender, body) == "BLOCK")

    test_cases_should_pass = [
        ("Local LLM question", "cto@startup.com", "Can you help us set up Ollama on a Mac Studio cluster?"),
        ("Automation pipeline", "jane.doe@gmail.com", "Hi! I need an n8n expert to connect my CRM to a custom Claude agent."),
        ("Press inquiry", "writer@magazine.com", "I'd like to feature your OpenClaw work in an article about local AI."),
    ]
    pass_pass = sum(1 for subj, sender, body in test_cases_should_pass if classify(subj, sender, body) == "PASS")

    log.info(f"Self-Test Complete. Block: {block_pass}/{len(test_cases_should_block)}. Pass: {pass_pass}/{len(test_cases_should_pass)}")
