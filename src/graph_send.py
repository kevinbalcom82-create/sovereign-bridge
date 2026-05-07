#!/usr/bin/env python3
"""
graph_send.py — Cold outbound email sender via MS Graph /sendMail

Companion to dispatcher.py. While dispatcher.py handles REPLIES
(inbound to outbound), this module handles NEW EMAIL THREADS
(cold outbound prospecting).

Reuses oauth_helper.graph_request for auth + 401 retry.
"""
import os
import logging
from typing import Optional
from oauth_helper import graph_request

log = logging.getLogger("sovereign.graph_send")

SENDER_PRIMARY  = os.getenv("MS_PRIMARY_EMAIL")
SENDER_OUTBOUND = os.getenv("MS_ALIAS_INFO") or SENDER_PRIMARY


def send_cold_email(
    to_email: str,
    subject: str,
    body_html: str,
    from_email: Optional[str] = None,
    save_to_sent: bool = True,
) -> tuple:
    """Send a NEW (non-reply) email via MS Graph.
    
    Returns (success: bool, message: str)
    """
    sender = from_email or SENDER_OUTBOUND

    payload = {
        "message": {
            "subject": subject,
            "body": {
                "contentType": "HTML",
                "content": body_html,
            },
            "toRecipients": [
                {"emailAddress": {"address": to_email}}
            ],
        },
        "saveToSentItems": "true" if save_to_sent else "false",
    }

    log.info(f"Sending cold email: from={sender} to={to_email} subj={subject[:50]}")

    r = graph_request(
        "POST",
        f"/users/{sender}/sendMail",
        json_body=payload,
        timeout=30,
    )

    if r.status_code == 202:
        log.info("  Sent successfully (202 Accepted)")
        return (True, "OK")
    else:
        err = f"Graph returned {r.status_code}: {r.text[:300]}"
        log.error(f"  Send failed: {err}")
        return (False, err)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    log.info("Self-test: sending to MS_PRIMARY_EMAIL")
    ok, msg = send_cold_email(
        to_email=SENDER_PRIMARY,
        subject="graph_send.py self-test",
        body_html="<p>If you received this, <b>graph_send.py</b> is working.</p>",
    )
    log.info(f"Result: ok={ok}, msg={msg}")
