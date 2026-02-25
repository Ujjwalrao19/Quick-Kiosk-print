from flask import Flask, request, jsonify, send_from_directory, render_template
import sqlite3
import os
from werkzeug.utils import secure_filename
from werkzeug.exceptions import HTTPException
import serial
import time
import json
import socket
from datetime import datetime
import threading
import serial.tools.list_ports
import subprocess
import razorpay
import hmac
import hashlib
from flask import render_template, request, jsonify

from flask import session, redirect, url_for


def load_env_from_file(path):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR)
load_env_from_file(os.path.join(PROJECT_ROOT, ".env"))
load_env_from_file(os.path.join(BASE_DIR, ".env"))

IS_VERCEL = os.environ.get("VERCEL") == "1"
ENABLE_HARDWARE = os.environ.get("ENABLE_HARDWARE", "0" if IS_VERCEL else "1") == "1"

app = Flask(
    __name__,
    template_folder="../frontend",
    static_folder="../frontend/static"
)
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")

client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)) if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET else None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, "database.db")
paper_count = 300

app.secret_key = os.environ.get("FLASK_SECRET_KEY", "change_me_in_env")
import serial.tools.list_ports

arduino = None
monitor_state = "unknown"
pending_signal = None
pending_since = 0.0
last_wake_at = 0.0

SIGNAL_STABLE_SECONDS = 1.2
SLEEP_GRACE_SECONDS = 8.0


def parse_pages_count(page_range):
    """
    Parse page range strings like:
    - "all"
    - "5"
    - "1-3"
    - "1-3,5,7-9"
    Returns total number of pages selected.
    """
    if page_range is None:
        return 1

    text = str(page_range).strip().lower()
    if text == "" or text == "all":
        return 1

    total = 0
    for part in text.split(","):
        chunk = part.strip()
        if not chunk:
            continue

        if "-" in chunk:
            pieces = chunk.split("-")
            if len(pieces) != 2:
                raise ValueError("Invalid page range format")
            start = int(pieces[0].strip())
            end = int(pieces[1].strip())
            if start <= 0 or end <= 0 or end < start:
                raise ValueError("Invalid page numbers")
            total += (end - start + 1)
        else:
            page_no = int(chunk)
            if page_no <= 0:
                raise ValueError("Invalid page number")
            total += 1

    if total <= 0:
        raise ValueError("No valid pages selected")
    return total

# ===============================
# CONNECT ARDUINO
# ===============================

def connect_arduino():
    global arduino
    
    ports = serial.tools.list_ports.comports()
    
    for port in ports:
        print("Found Port:", port.device, "-", port.description)

        if "Arduino" in port.description or "CH340" in port.description:
            try:
                arduino = serial.Serial(port.device, 9600, timeout=1)
                time.sleep(2)
                print("Connected to", port.device)
                return
            except Exception as e:
                print("Connection failed:", e)

    print("Arduino not connected")
# ===============================
# LISTEN TO ARDUINO
# ===============================

def listen_to_arduino():
    global arduino, monitor_state, last_wake_at

    while True:
        try:
            if arduino is None:
                connect_arduino()
                time.sleep(1)
                continue

            if arduino and arduino.in_waiting:
                data = arduino.readline().decode(errors="ignore").strip().upper()
                print("Received:", data)

                now = time.time()

                if data == "WAKE":
                    if monitor_state != "on":
                        print("System Waking Up")
                        subprocess.call(
                            [
                                r"C:\Users\Ujjwal\OneDrive\Desktop\project 27\backend\nircmd.exe",
                                "monitor",
                                "on",
                            ]
                        )
                        monitor_state = "on"
                        last_wake_at = now

                elif data == "SLEEP":
                    # Prevent immediate sleep after wake
                    if (now - last_wake_at) > 5:
                        if monitor_state != "off":
                            print("System Sleeping")
                            subprocess.call(
                                [
                                    r"C:\Users\Ujjwal\OneDrive\Desktop\project 27\backend\nircmd.exe",
                                    "monitor",
                                    "off",
                                ]
                            )
                            monitor_state = "off"

        except Exception as e:
            print("Serial Error:", e)
            arduino = None
            connect_arduino()

        time.sleep(0.1)
# ===============================
# START SYSTEM
# ===============================

if ENABLE_HARDWARE:
    connect_arduino()
    threading.Thread(target=listen_to_arduino, daemon=True).start()

# ===============================
# ADMIN + PRICING CONFIG
# ===============================

PRICE_PER_PAGE_BW = 2
PRICE_PER_PAGE_COLOR = 5
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "1234")

admin_data = {"daily_record": {}}

print_queue = []
is_printing = False

def save_admin_data():
    with open("admin_data.json", "w") as f:
        json.dump(admin_data, f)

def load_admin_data():
    global admin_data
    try:
        with open("admin_data.json", "r") as f:
            admin_data = json.load(f)
    except:
        admin_data = {"daily_record": {}}

def send_print_command():
    if arduino:
        arduino.write(b"PRINT\n")
    else:
        print("Arduino not available")
    
def check_arduino_response():
    if arduino and arduino.in_waiting:
        return arduino.readline().decode(errors="ignore").strip()
    return None

def process_queue():
    global is_printing

    if is_printing:
        return

    is_printing = True

    try:
        while print_queue:
            current_job = print_queue.pop(0)
            print("[PRINT] Starting print job:", current_job)

            conn = sqlite3.connect(DB_FILE)
            c = conn.cursor()
            c.execute("UPDATE jobs SET status=? WHERE id=?", ("printing", current_job))
            c.execute("SELECT filepath FROM jobs WHERE id=?", (current_job,))
            job = c.fetchone()
            conn.commit()
            conn.close()

            if not job or not job[0]:
                conn = sqlite3.connect(DB_FILE)
                c = conn.cursor()
                c.execute("UPDATE jobs SET status=? WHERE id=?", ("print_failed", current_job))
                conn.commit()
                conn.close()
                continue

            file_path = job[0]

            try:
                os.startfile(file_path, "print")
                print("File sent to printer:", file_path)

                # Give the print spooler time to accept the job.
                time.sleep(5)

                if os.path.exists(file_path):
                    os.remove(file_path)
                    print("File deleted after printing:", file_path)

                conn = sqlite3.connect(DB_FILE)
                c = conn.cursor()
                c.execute("UPDATE jobs SET status=? WHERE id=?", ("printed", current_job))
                conn.commit()
                conn.close()

            except Exception as e:
                print("Printer error:", e)
                conn = sqlite3.connect(DB_FILE)
                c = conn.cursor()
                c.execute("UPDATE jobs SET status=? WHERE id=?", ("print_failed", current_job))
                conn.commit()
                conn.close()
    finally:
        is_printing = False


def enqueue_print_job(job_id):
    if job_id in print_queue:
        return
    print_queue.append(job_id)
    threading.Thread(target=process_queue, daemon=True).start()

# Paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, "database.db")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# ---------- Database Setup ----------
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()

    # Users table
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            phone TEXT UNIQUE,
            email TEXT
        )
    """)

    # Jobs table (with page 4 options fields)
    c.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            filename TEXT,
            filepath TEXT,
            status TEXT,
            color_mode TEXT,
            copies INTEGER,
            pages_type TEXT,
            page_range TEXT,
            pages INTEGER DEFAULT 0,
            duplex INTEGER DEFAULT 0,
            amount REAL DEFAULT 0
        )
    """)

    # Lightweight migration for older databases missing newer columns
    c.execute("PRAGMA table_info(jobs)")
    existing_cols = {row[1] for row in c.fetchall()}
    required_cols = {
        "pages": "INTEGER DEFAULT 0",
        "duplex": "INTEGER DEFAULT 0",
        "amount": "REAL DEFAULT 0",
        "razorpay_order_id": "TEXT",
        "razorpay_payment_id": "TEXT",
    }
    for col_name, col_def in required_cols.items():
        if col_name not in existing_cols:
            c.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

    c.execute("""
        CREATE TABLE IF NOT EXISTS printer_status (
            id INTEGER PRIMARY KEY,
            remaining_pages INTEGER
        )
    """)
    c.execute("SELECT 1 FROM printer_status WHERE id = 1")
    if not c.fetchone():
        c.execute("INSERT INTO printer_status (id, remaining_pages) VALUES (1, 300)")

    conn.commit()
    conn.close()

init_db()


def get_lan_ip():
    """Best-effort non-loopback IPv4 detection for QR/mobile access."""
    candidates = []

    # Method 1: outbound route probe
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            candidates.append(ip)
    except Exception:
        pass
    finally:
        sock.close()

    # Method 2: host interface enumeration
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                candidates.append(ip)
    except Exception:
        pass

    # Prefer private LAN ranges commonly reachable from phones
    for ip in candidates:
        if ip.startswith("192.168.") or ip.startswith("10.") or ip.startswith("172."):
            return ip

    if candidates:
        return candidates[0]

    return "127.0.0.1"

# ---------- Serve Frontend Pages ----------

@app.route("/")
def home():
    return send_from_directory("../frontend", "index.html")

@app.route("/register")
def register_page():
    return send_from_directory("../frontend", "register.html")

@app.route("/upload")
def upload_page():
    return send_from_directory("../frontend", "upload.html")

@app.route("/options")
def options_page():
    return send_from_directory("../frontend", "options.html")

@app.route("/kiosk")
def kiosk_page():
    return send_from_directory("../frontend", "kiosk.html")

@app.route("/api/server_info")
def server_info():
    public_base_url = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    lan_ip = get_lan_ip()

    if public_base_url:
        register_url = f"{public_base_url}/register"
    else:
        register_url = f"http://{lan_ip}:5000/register"

    return jsonify({
        "host": lan_ip,
        "port": 5000,
        "register_url": register_url
    })

@app.route("/admin")
def admin():

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login"))

    today = datetime.now().strftime("%Y-%m-%d")

    today_pages = 0
    today_jobs = 0

    if today in admin_data["daily_record"]:
        today_pages = admin_data["daily_record"][today]["total_pages"]
        today_jobs = admin_data["daily_record"][today]["total_jobs"]

    price_per_page = 10
    today_revenue = today_pages * price_per_page

    # ðŸ”¥ FETCH ALL USERS
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    c.execute("SELECT * FROM users ORDER BY id DESC")
    users = c.fetchall()

    conn.close()

    return render_template("admin.html",
                           daily_record=admin_data["daily_record"],
                           today_pages=today_pages,
                           today_jobs=today_jobs,
                           today_revenue=today_revenue,
                           price_per_page=price_per_page,
                           users=users
                           )
    
@app.route("/printing")
@app.route("/printing/<int:job_id>")
def printing_page(job_id=None):
    return render_template("printing.html")

# ---------- APIs ----------

# Register API
@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.json
    name = data.get("name")
    phone = data.get("phone")
    email = data.get("email")

    if not name or not phone:
        return jsonify({"success": False})

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()

    # Check if user already exists
    c.execute("SELECT id FROM users WHERE phone = ?", (phone,))
    row = c.fetchone()

    if row:
        user_id = row[0]
    else:
        c.execute(
            "INSERT INTO users (name, phone, email) VALUES (?, ?, ?)",
            (name, phone, email)
        )
        conn.commit()
        user_id = c.lastrowid

    conn.close()

    return jsonify({"success": True, "user_id": user_id})


# Upload API
# Upload API (FIXED)
@app.route("/api/upload", methods=["POST"])
def api_upload():

    try:

        if "file" not in request.files:
            return jsonify({
                "success": False,
                "error": "No file received"
            })

        file = request.files["file"]

        # user_id optional for kiosk demo
        user_id = request.form.get("user_id")

        if file.filename == "":
            return jsonify({
                "success": False,
                "error": "Empty filename"
            })

        filename = secure_filename(file.filename)

        filepath = os.path.join(UPLOAD_FOLDER, filename)

        # rename if file exists
        base, ext = os.path.splitext(filename)
        counter = 1

        while os.path.exists(filepath):
            filename = f"{base}_{counter}{ext}"
            filepath = os.path.join(UPLOAD_FOLDER, filename)
            counter += 1

        file.save(filepath)

        conn = sqlite3.connect(DB_FILE)
        c = conn.cursor()

        c.execute("""
            INSERT INTO jobs (user_id, filename, filepath, status)
            VALUES (?, ?, ?, ?)
        """, (
            user_id if user_id else None,
            filename,
            filepath,
            "uploaded"
        ))

        conn.commit()

        job_id = c.lastrowid

        conn.close()

        print("Upload success:", job_id)

        return jsonify({
            "success": True,
            "job_id": job_id
        })

    except Exception as e:

        print("Upload error:", e)

        return jsonify({
            "success": False,
            "error": str(e)
        })



# Save Options API (Page 4)
@app.route("/api/options", methods=["POST"])
def api_options():
    data = request.json or {}

    job_id = data.get("job_id")
    color_mode = data.get("color_mode")
    copies = int(data.get("copies", 1))
    pages_type = data.get("pages_type")
    page_range = data.get("page_range")
    duplex = int(data.get("duplex", 0))  # 1 = duplex, 0 = single

    if not job_id:
        return jsonify({"success": False, "error": "Missing job_id"}), 400

    if copies <= 0:
        return jsonify({"success": False, "error": "Invalid copies"}), 400

    try:
        pages_to_print = parse_pages_count(page_range)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400

    total_pages = pages_to_print * copies

    # CALCULATE AMOUNT
    # ===============================
    if color_mode == "color":
        amount = total_pages * PRICE_PER_PAGE_COLOR
    else:
        amount = total_pages * PRICE_PER_PAGE_BW

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("""
        UPDATE jobs
        SET color_mode=?,
            copies=?,
            pages_type=?,
            page_range=?,
            pages=?,
            duplex=?,
            amount=?,
            status=?
        WHERE id=?
    """, (
        color_mode,
        copies,
        pages_type,
        page_range,
        pages_to_print,
        duplex,
        amount,
        "options_selected",
        job_id
    ))
    conn.commit()
    conn.close()

    return jsonify({"success": True})


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    if isinstance(e, HTTPException):
        return e
    # Keep API responses machine-readable instead of HTML 500 page.
    if request.path.startswith("/api/") or request.path in ["/create_order", "/payment-success", "/verify_payment"]:
        print("Unhandled API error:", e)
        return jsonify({"success": False, "error": "Internal server error"}), 500
    return "Internal Server Error", 500



@app.route("/status")
def get_status():

    job_id = request.args.get("job_id")

    if not job_id:
        return jsonify({"status": "idle"})

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT status FROM jobs WHERE id=?", (job_id,))
    row = c.fetchone()
    conn.close()

    if row:
        return jsonify({"status": row[0]})
    else:
        return jsonify({"status": "unknown"})
    
@app.route("/api/payment_details")
def payment_details():

    job_id = request.args.get("job_id")

    if not job_id:
        return jsonify({"success": False})

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()

    c.execute("SELECT amount FROM jobs WHERE id=?", (job_id,))
    row = c.fetchone()
    conn.close()

    if row:
        return jsonify({
            "success": True,
            "amount": row[0]
        })
    else:
        return jsonify({"success": False})
    
@app.route("/verify_payment", methods=["POST"])
def verify_payment():
    conn = None
    try:
        data = request.json or {}

        order_id = data.get("razorpay_order_id")
        payment_id = data.get("razorpay_payment_id")
        signature = data.get("razorpay_signature")
        job_id = data.get("job_id")

        # âœ… Check required fields
        if not all([order_id, payment_id, signature, job_id]):
            return jsonify({"success": False, "error": "Missing payment details"}), 400

        # âœ… Generate signature securely
        generated_signature = hmac.new(
            RAZORPAY_KEY_SECRET.encode(),
            f"{order_id}|{payment_id}".encode(),
            hashlib.sha256
        ).hexdigest()

        if generated_signature != signature:
            return jsonify({"success": False, "error": "Invalid signature"}), 400

        conn = sqlite3.connect(DB_FILE)
        c = conn.cursor()

        # âœ… Check job exists
        c.execute("SELECT status FROM jobs WHERE id=?", (job_id,))
        row = c.fetchone()

        if not row:
            return jsonify({"success": False, "error": "Job not found"}), 404

        # âœ… Prevent double payment update
        if row[0] == "paid":
            return jsonify({"success": True, "message": "Already paid"})

        # âœ… Update payment details
        c.execute("""
            UPDATE jobs 
            SET status=?, 
                razorpay_order_id=?, 
                razorpay_payment_id=? 
            WHERE id=?
        """, ("paid", order_id, payment_id, job_id))

        conn.commit()

        return jsonify({"success": True})

    except Exception as e:
        print("Payment verification error:", e)
        return jsonify({"success": False, "error": "Server error during verification"}), 500

    finally:
        if conn:
            conn.close()
    
@app.route("/payment")
def payment_page_query():
    job_id = request.args.get("job_id", type=int)
    if not job_id:
        return "Missing job_id", 400
    return redirect(url_for("payment_page", job_id=job_id))

@app.route("/payment/<int:job_id>")
def payment_page(job_id):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT amount FROM jobs WHERE id=?", (job_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        return "Invalid Job ID"

    amount = row[0]

    return render_template("payment.html",
                           job_id=job_id,
                           amount=amount,
                           razorpay_key=RAZORPAY_KEY_ID)

@app.route("/print/<int:job_id>")
def start_print(job_id):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT status FROM jobs WHERE id=?", (job_id,))
    row = c.fetchone()

    if not row:
        conn.close()
        return "Invalid Job ID", 404

    if row[0] not in ("paid", "printing", "printed"):
        conn.close()
        return "Payment not completed for this job", 400

    if row[0] != "printed":
        c.execute("UPDATE jobs SET status=? WHERE id=?", ("printing", job_id))
        conn.commit()
        enqueue_print_job(job_id)

    conn.close()
    return redirect(url_for("printing_page", job_id=job_id))

@app.route("/payment-success", methods=["POST"])
def payment_success():

    data = request.get_json() or {}

    required_keys = ["razorpay_order_id", "razorpay_payment_id", "razorpay_signature"]
    if not all(data.get(key) for key in required_keys):
        return jsonify({"success": False, "error": "Missing payment fields"}), 400

    if not client:
        return jsonify({"success": False, "error": "Payment gateway not configured"}), 500

    try:
        client.utility.verify_payment_signature(data)
        return jsonify({"success": True})
    except Exception as e:
        print("Payment signature verification failed:", e)
        return jsonify({"success": False, "error": "Invalid payment signature"}), 400
    
@app.route("/create_order", methods=["POST"])
def create_order():
    conn = None
    try:
        if not client:
            return jsonify({"success": False, "error": "Payment gateway not configured"}), 500

        data = request.json or {}
        job_id = data.get("job_id")
        if not job_id:
            return jsonify({"success": False, "error": "Missing job_id"}), 400

        conn = sqlite3.connect(DB_FILE)
        c = conn.cursor()
        c.execute("SELECT amount FROM jobs WHERE id=?", (job_id,))
        row = c.fetchone()
        if not row:
            return jsonify({"success": False, "error": "Job not found"}), 404

        amount = row[0]
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "Invalid amount format"}), 400

        if amount <= 0:
            return jsonify({"success": False, "error": "Invalid amount"}), 400

        order = client.order.create({
            "amount": int(round(amount * 100)),
            "currency": "INR",
            "payment_capture": 1,
            "notes": {"job_id": str(job_id)}
        })

        c.execute("UPDATE jobs SET status=? WHERE id=?", ("waiting_payment", job_id))
        conn.commit()

        # âœ… IMPORTANT CHANGE HERE
        return jsonify({
            "success": True,
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"]
        })

    except Exception as e:
        print("Unhandled /create_order error:", e)
        return jsonify({"success": False, "error": "Server error during order creation"}), 500

    finally:
        if conn:
            conn.close()
            
@app.route("/api/job_status")
def job_status():
    job_id = request.args.get("job_id")

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT status FROM jobs WHERE id=?", (job_id,))
    job = c.fetchone()
    conn.close()

    if job:
        return jsonify({"status": job[0]})
    else:
        return jsonify({"status": "unknown"})
    
@app.route("/api/page_status")
def page_status():
    try:
        conn = sqlite3.connect(DB_FILE)
        c = conn.cursor()

        c.execute("SELECT remaining_pages FROM printer_status WHERE id = 1")
        result = c.fetchone()

        conn.close()

        if result:
            return jsonify({"remaining_pages": result[0]})
        else:
            return jsonify({"remaining_pages": 0})

    except Exception as e:
        return jsonify({"remaining_pages": 0})
@app.route("/admin_login", methods=["GET", "POST"])
def admin_login():

    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")

        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            session["admin_logged_in"] = True
            return redirect(url_for("admin"))
        else:
            return render_template("admin_login.html", error="Invalid credentials")

    return render_template("admin_login.html")




# ---------- Run Server ----------
if __name__ == "__main__":
    
    load_admin_data()
    app.run(host="0.0.0.0", port=5000, debug=False)






