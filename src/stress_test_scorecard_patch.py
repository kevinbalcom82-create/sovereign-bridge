"""
Run this after stress_test.py to get an updated scorecard
that accounts for ERROR status and shows ai_draft previews.
"""
import psycopg2
import os
from dotenv import load_dotenv

load_dotenv("/opt/sovereign/config/.env")

DB_CONFIG = {
    "host": os.getenv("POSTGRES_HOST", "127.0.0.1"),
    "port": os.getenv("POSTGRES_PORT", "5432"),
    "dbname": os.getenv("POSTGRES_DB", "sovereign"),
    "user": os.getenv("POSTGRES_USER", "sovereign_admin"),
    "password": os.getenv("POSTGRES_PASSWORD"),
}

def print_scorecard():
    print("\n" + "=" * 65)
    print("📊 SHIELD STRESS TEST — SCORECARD v2.0")
    print("=" * 65)

    try:
        conn = psycopg2.connect(**DB_CONFIG)
        cur = conn.cursor()

        cur.execute(r"""
            SELECT 
                substring(raw_payload::text from '\[(.*?)\]') as expected,
                status as actual,
                left(raw_payload::text, 80) as payload_preview,
                CASE 
                    WHEN ai_draft IS NOT NULL THEN left(ai_draft, 60) || '...'
                    ELSE '—'
                END as draft_preview
            FROM inbound_queue
            WHERE raw_payload::text LIKE '%[REAL]%'
               OR raw_payload::text LIKE '%[JUNK]%'
               OR raw_payload::text LIKE '%[EDGE]%'
            ORDER BY expected, status;
        """)
        rows = cur.fetchall()

        if not rows:
            print("\n  No test data found. Did the injection succeed?\n")
            cur.close()
            conn.close()
            return

        print(f"\n--- DETAIL: Every Payload ---")
        print(f"  {'EXP':<6} {'ACTUAL':<11} {'PAYLOAD':<55} FLAG")
        print(f"  {'---':<6} {'------':<11} {'-------':<55} ----")

        real_pass = real_fail = real_err = 0
        junk_block = junk_leak = junk_err = 0
        edge_pass = edge_block = edge_err = 0

        for expected, actual, preview, draft_preview in rows:
            flag = ""
            if expected == "REAL":
                if actual == "PROCESSED":
                    real_pass += 1
                elif actual == "ERROR":
                    real_err += 1
                    flag = " ❌ ERROR — Draft generation failed"
                else:
                    real_fail += 1
                    flag = " ⚠️  FALSE NEGATIVE — LOST LEAD"
            elif expected == "JUNK":
                if actual == "ARCHIVED":
                    junk_block += 1
                elif actual == "ERROR":
                    junk_err += 1
                    flag = " ❌ ERROR"
                else:
                    junk_leak += 1
                    flag = " ⚠️  FALSE POSITIVE — SPAM LEAKED"
            elif expected == "EDGE":
                if actual == "PROCESSED":
                    edge_pass += 1
                elif actual == "ERROR":
                    edge_err += 1
                    flag = " ❌ ERROR"
                else:
                    edge_block += 1

            print(f"  {expected:<6} {actual:<11} {preview[:55]:<55}{flag}")

        # --- TOTALS ---
        real_total = real_pass + real_fail + real_err
        junk_total = junk_block + junk_leak + junk_err
        edge_total = edge_pass + edge_block + edge_err
        total_errors = real_err + junk_err + edge_err

        core_correct = real_pass + junk_block
        core_total = real_total + junk_total - (real_err + junk_err)  # Exclude errors from accuracy calc
        accuracy = (core_correct / core_total * 100) if core_total > 0 else 0

        print(f"\n--- SUMMARY ---")
        print(f"  REAL LEADS:  {real_pass}/{real_total} correctly passed    | False Negatives: {real_fail} | Errors: {real_err}")
        print(f"  JUNK/SPAM:   {junk_block}/{junk_total} correctly blocked  | False Positives: {junk_leak} | Errors: {junk_err}")
        print(f"  EDGE CASES:  {edge_pass} passed / {edge_block} blocked   | Errors: {edge_err}")

        if total_errors > 0:
            print(f"\n  ❌ ERRORS: {total_errors} item(s) failed during processing (excluded from accuracy).")

        print(f"\n  🎯 Core Accuracy (REAL + JUNK, excluding errors): {accuracy:.1f}%")

        # --- VERDICTS ---
        if accuracy == 100 and real_fail == 0 and junk_leak == 0 and total_errors == 0:
            print("\n  🟢 PERFECT SCORE. Shield is locked down. Architect delivered on every lead.")
        else:
            if real_fail > 0:
                print(f"\n  🔴 CRITICAL: {real_fail} real lead(s) were falsely rejected.")
                print("     → Loosen the Shield prompt: add more permissive 'YES' rules.")
            if junk_leak > 0:
                print(f"\n  🟡 WARNING: {junk_leak} spam message(s) leaked through.")
                print("     → Tighten the Shield prompt: add explicit rejection patterns.")
            if total_errors > 0:
                print(f"\n  🔴 ERRORS: {total_errors} item(s) hit processing failures.")
                print("     → Check /opt/sovereign/logs/router.log for details.")

        if edge_total > 0:
            print(f"\n  📋 EDGE CASES: Review the {edge_total} edge results above.")
            print("     These reflect your business policy, not model bugs.")
            print("     → Pass: Press/interview requests (PR value)")
            print("     → Block: Job seekers, vendor pitches, inbound B2B sales")
            print("     → Flag: Vague or ambiguous messages")

        print("\n" + "=" * 65)

        cur.close()
        conn.close()

    except Exception as e:
        print(f"\n  ❌ Scorecard query failed: {e}")
        print("     Check DB connection and that test data was injected.")

if __name__ == "__main__":
    print_scorecard()
