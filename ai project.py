from flask import Flask, request, jsonify
from flask_cors import CORS
import sqlite3
import time

app = Flask(__name__)
CORS(app)

DB = "prototype.db"
THRESHOLD_AMOUNT = 10000        # ₹10,000 auto shadow threshold
INITIAL_BALANCE  = 124850.0     # ₹1,24,850 starting balance


# ───────────────────────── DB helpers ─────────────────────────────

def get_db():
    return sqlite3.connect(DB)


def init_db():
    con = get_db()
    cur = con.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS transactions(
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user        TEXT,
        recipient   TEXT,
        amount      REAL,
        mode        TEXT,
        status      TEXT,
        created_at  INTEGER
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS vault(
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        transaction_id  INTEGER,
        amount          REAL,
        state           TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS approvals(
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        transaction_id  INTEGER,
        user            TEXT,
        status          TEXT
    )
    """)

    # Balance table — single row keyed to "main"
    cur.execute("""
    CREATE TABLE IF NOT EXISTS balance(
        id      INTEGER PRIMARY KEY,
        key     TEXT UNIQUE,
        amount  REAL
    )
    """)
    # Seed balance only if not present
    cur.execute("""
    INSERT OR IGNORE INTO balance(key, amount) VALUES ('main', ?)
    """, (INITIAL_BALANCE,))

    con.commit()
    con.close()


def _get_balance(cur):
    row = cur.execute("SELECT amount FROM balance WHERE key='main'").fetchone()
    return round(row[0], 2) if row else INITIAL_BALANCE


# ───────────────────────── Health ─────────────────────────────────

@app.route("/", methods=["GET"])
def home():
    con = get_db(); cur = con.cursor()
    bal = _get_balance(cur); con.close()
    return jsonify({
        "status":    "Shadow Vault prototype running",
        "threshold": THRESHOLD_AMOUNT,
        "balance":   bal,
        "version":   "3.0"
    })


# ───────────────────────── Balance ────────────────────────────────

@app.route("/balance", methods=["GET"])
def get_balance():
    con = get_db(); cur = con.cursor()
    bal = _get_balance(cur); con.close()
    return jsonify({"balance": bal})


@app.route("/balance/reset", methods=["POST"])
def reset_balance():
    """Dev helper — resets balance to the initial value."""
    con = get_db(); cur = con.cursor()
    cur.execute("UPDATE balance SET amount=? WHERE key='main'", (INITIAL_BALANCE,))
    con.commit(); con.close()
    return jsonify({"balance": INITIAL_BALANCE, "reset": True})


# ───────────────────────── Create transaction ─────────────────────
#
#  Risk scoring (server-side, not trusted from UI):
#    • risk_score = count of True signals among the 3 boolean flags
#    • Shadow mode triggers if risk_score >= 2  OR  amount > THRESHOLD
#
#  Balance behaviour:
#    • NORMAL  → deduct immediately, money is gone
#    • SHADOW  → hold (no deduction yet); deduct if approved, refund if rejected
#
# ──────────────────────────────────────────────────────────────────

@app.route("/transaction", methods=["POST"])
def create_transaction():

    data = request.get_json()
    if not data:
        return jsonify({"error": "JSON body required"}), 400

    required = [
        "user", "recipient", "amount",
        "is_sim_recent", "is_new_device", "is_new_recipient"
    ]
    for k in required:
        if k not in data:
            return jsonify({"error": f"Missing field: {k}"}), 400

    user             = str(data["user"]).strip()
    recipient        = str(data["recipient"]).strip()
    amount           = float(data["amount"])
    is_sim_recent    = bool(data["is_sim_recent"])
    is_new_device    = bool(data["is_new_device"])
    is_new_recipient = bool(data["is_new_recipient"])

    # ── Risk engine ─────────────────────────────────────────────
    conditions          = [is_sim_recent, is_new_device, is_new_recipient]
    risk_score          = sum(1 for x in conditions if x)
    threshold_triggered = amount > THRESHOLD_AMOUNT
    shadow              = (risk_score >= 2) or threshold_triggered
    mode                = "SHADOW" if shadow else "NORMAL"
    status              = "HELD"   if shadow else "SUCCESS"

    con = get_db(); cur = con.cursor()
    current_balance = _get_balance(cur)

    if amount > current_balance:
        con.close()
        return jsonify({"error": "Insufficient balance"}), 400

    # ── Persist transaction ──────────────────────────────────────
    cur.execute("""
        INSERT INTO transactions(user, recipient, amount, mode, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (user, recipient, amount, mode, status, int(time.time())))
    tx_id = cur.lastrowid

    if shadow:
        # Money is held — DO NOT deduct yet
        cur.execute("INSERT INTO vault(transaction_id, amount, state) VALUES (?, ?, ?)",
                    (tx_id, amount, "HELD"))
        cur.execute("INSERT INTO approvals(transaction_id, user, status) VALUES (?, ?, ?)",
                    (tx_id, user, "PENDING"))
        new_balance = current_balance   # unchanged until approval
    else:
        # Normal transfer — deduct immediately
        new_balance = round(current_balance - amount, 2)
        cur.execute("UPDATE balance SET amount=? WHERE key='main'", (new_balance,))

    con.commit(); con.close()

    return jsonify({
        "transaction_id":      tx_id,
        "mode":                mode,
        "status":              status,
        "risk_score":          risk_score,
        "threshold_triggered": threshold_triggered,
        "balance":             new_balance      # always return current balance
    })


# ───────────────────────── List pending approvals ─────────────────

@app.route("/approvals", methods=["GET"])
def list_approvals():
    con = get_db(); cur = con.cursor()
    rows = cur.execute("""
        SELECT a.transaction_id, t.user, t.recipient, t.amount, t.status
        FROM   approvals a
        JOIN   transactions t ON a.transaction_id = t.id
        WHERE  a.status = 'PENDING'
        ORDER  BY a.id DESC
    """).fetchall()
    bal = _get_balance(cur)
    con.close()
    return jsonify({
        "balance": bal,
        "items": [
            {"transaction_id": r[0], "user": r[1],
             "recipient": r[2], "amount": r[3], "status": r[4]}
            for r in rows
        ]
    })


# ───────────────────────── Approve / Reject ───────────────────────

@app.route("/approve", methods=["POST"])
def approve_transaction():

    data = request.get_json()
    if not data or "transaction_id" not in data or "decision" not in data:
        return jsonify({"error": "transaction_id and decision required"}), 400

    tx_id    = int(data["transaction_id"])
    decision = str(data["decision"]).upper()

    if decision not in ("YES", "NO"):
        return jsonify({"error": "decision must be YES or NO"}), 400

    con = get_db(); cur = con.cursor()

    row = cur.execute(
        "SELECT status FROM approvals WHERE transaction_id=?", (tx_id,)
    ).fetchone()

    if not row:
        con.close(); return jsonify({"error": "No approval request found"}), 404
    if row[0] != "PENDING":
        con.close(); return jsonify({"error": "Already processed"}), 400

    tx = cur.execute(
        "SELECT amount FROM transactions WHERE id=?", (tx_id,)
    ).fetchone()
    amount          = tx[0]
    current_balance = _get_balance(cur)

    if decision == "YES":
        # Legitimate — deduct money, release vault
        new_balance = round(current_balance - amount, 2)
        cur.execute("UPDATE balance       SET amount=?          WHERE key='main'",     (new_balance,))
        cur.execute("UPDATE approvals     SET status='APPROVED' WHERE transaction_id=?", (tx_id,))
        cur.execute("UPDATE vault         SET state='RELEASED'  WHERE transaction_id=?", (tx_id,))
        cur.execute("UPDATE transactions  SET status='SUCCESS'  WHERE id=?",             (tx_id,))
        result = "released"
    else:
        # Fraud — money was never deducted, just unhold it
        new_balance = current_balance   # no change needed — amount was never deducted
        cur.execute("UPDATE approvals     SET status='REJECTED'  WHERE transaction_id=?", (tx_id,))
        cur.execute("UPDATE vault         SET state='REVERTED'   WHERE transaction_id=?", (tx_id,))
        cur.execute("UPDATE transactions  SET status='CANCELLED' WHERE id=?",             (tx_id,))
        result = "reverted"

    con.commit(); con.close()
    return jsonify({"result": result, "balance": new_balance})


# ───────────────────────── Vault ledger ───────────────────────────

@app.route("/vault", methods=["GET"])
def vault_ledger():
    con = get_db(); cur = con.cursor()
    rows = cur.execute("""
        SELECT v.id, v.transaction_id, t.user, t.recipient, v.amount, v.state, t.created_at
        FROM   vault v
        JOIN   transactions t ON v.transaction_id = t.id
        ORDER  BY v.id DESC LIMIT 50
    """).fetchall()
    bal = _get_balance(cur)
    con.close()
    return jsonify({
        "balance": bal,
        "items": [
            {"vault_id": r[0], "transaction_id": r[1], "user": r[2],
             "recipient": r[3], "amount": r[4], "state": r[5], "created_at": r[6]}
            for r in rows
        ]
    })


# ───────────────────────── Main ───────────────────────────────────

if __name__ == "__main__":
    init_db()
    print("=" * 54)
    print("  Shadow Vault API  –  v3.0")
    print(f"  Threshold  : ₹{THRESHOLD_AMOUNT:,}")
    print(f"  Init Bal   : ₹{INITIAL_BALANCE:,.2f}")
    print("  Endpoints  :")
    print("    GET  /              health + balance")
    print("    GET  /balance       current balance")
    print("    POST /balance/reset reset to initial")
    print("    POST /transaction   create & route")
    print("    GET  /approvals     pending (+ balance)")
    print("    POST /approve       release or revert (+ balance)")
    print("    GET  /vault         full vault ledger")
    print("=" * 54)
    app.run(host="127.0.0.1", port=5000, debug=True)