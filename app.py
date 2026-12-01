from flask import Flask, render_template, request, redirect, url_for, flash, Response, session, g, has_app_context
import json
import os
import time
import threading
import hashlib
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
import calendar
import urllib.parse
import re
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from authlib.integrations.flask_client import OAuth
from sqlalchemy.exc import IntegrityError
from pdf_generator import generate_monthly_report_pdf
from models import db, User, Allowance, Room, Split, Expense, MoneyOwed


def load_dotenv_file(filepath=None):
    """Load key=value pairs from .env into os.environ if not already present."""
    if filepath is None:
        filepath = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(filepath):
        return
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = val
    except Exception:
        pass


# Load local environment configuration if .env exists
load_dotenv_file()

def is_production():
    """Detect if running in production (Render, Vercel, or with FLASK_ENV=production)."""
    return bool(
        os.environ.get("RENDER")
        or os.environ.get("VERCEL")
        or os.environ.get("FLASK_ENV") == "production"
    )

app = Flask(__name__)

# Secret Key Configuration
secret_key = os.environ.get("SECRET_KEY")
if not secret_key:
    if is_production():
        raise RuntimeError("CRITICAL: SECRET_KEY environment variable is required in production.")
    secret_key = "hostelite-secure-prod-key-98218941"
app.secret_key = secret_key

# Session Cookie Security Configuration
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if is_production():
    app.config["SESSION_COOKIE_SECURE"] = True

# Reverse Proxy Support for Render / Production Load Balancers
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

# -------------------------------------------------------------
# Database Configuration (Supabase PostgreSQL / SQLAlchemy)
# -------------------------------------------------------------
database_url = os.environ.get("DATABASE_URL")
if database_url and database_url.startswith("postgres://"):
    database_url = "postgresql://" + database_url[len("postgres://"):]

if database_url:
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    engine_opts = {
        "pool_pre_ping": True,
    }
    if ":6543" in database_url:
        engine_opts["connect_args"] = {"options": "-c search_path=public"}
    if is_production():
        from sqlalchemy.pool import NullPool
        engine_opts["poolclass"] = NullPool
    elif "sqlite" in database_url:
        from sqlalchemy.pool import StaticPool
        engine_opts["poolclass"] = StaticPool
        engine_opts["connect_args"] = {"check_same_thread": False}
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_opts
    db.init_app(app)

if is_production() and not app.config.get("SQLALCHEMY_DATABASE_URI"):
    raise RuntimeError(
        "CRITICAL: DATABASE_URL is not configured in production. "
        "Supabase PostgreSQL is required."
    )

# -------------------------------------------------------------
# Google OAuth 2.0 Configuration (Authlib)
# -------------------------------------------------------------
oauth = OAuth(app)
oauth.register(
    name="google",
    client_id=os.environ.get("GOOGLE_CLIENT_ID"),
    client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={
        "scope": "openid email profile"
    }
)



# -------------------------------------------------------------
# Jinja Custom Filters
# -------------------------------------------------------------
def format_rupees(amount):
    """Format numbers into clean Pakistani Rupees (e.g. Rs. 30,000 or Rs. 250.50)."""
    try:
        val = float(amount)
        sign = "-" if val < 0 else ""
        val = abs(val)
        if val.is_integer():
            return f"{sign}Rs. {int(val):,}"
        else:
            return f"{sign}Rs. {val:,.2f}"
    except (ValueError, TypeError):
        return f"Rs. {amount}"

def urlencode_filter(s):
    """URL encode text for WhatsApp and web sharing links."""
    return urllib.parse.quote_plus(str(s))

app.jinja_env.filters["rupees"] = format_rupees
app.jinja_env.filters["urlencode"] = urlencode_filter


# -------------------------------------------------------------
# Name Normalization Helper
# -------------------------------------------------------------
def normalize_person_name(name, existing_records=None, existing_rooms=None):
    """
    Standardize person names by stripping whitespace and doing case-insensitive matching.
    If the name matches an existing recorded person (e.g. 'Ali'), return that canonical casing.
    Otherwise return clean title-cased name (e.g. 'Saad').
    """
    if not name:
        return ""
    clean = " ".join(str(name).strip().split())
    if not clean:
        return ""

    # Check if this person already exists in money_owed records
    if existing_records:
        for r in existing_records:
            existing = r.get("person", "").strip()
            if existing.lower() == clean.lower():
                return existing

    # Check if exists in rooms
    if existing_rooms:
        for room in existing_rooms:
            for member in room.get("members", []):
                if member.strip().lower() == clean.lower():
                    return member.strip()

    # Default to Title Case
    return clean.title()

def is_db_active():
    """Check if database storage backend is configured and active."""
    if not has_app_context():
        return False
    if is_production() and not app.config.get("SQLALCHEMY_DATABASE_URI"):
        raise RuntimeError("CRITICAL: DATABASE_URL is not configured in production.")
    return bool(app.config.get("SQLALCHEMY_DATABASE_URI"))

def get_active_user_id(user_id=None):
    """Resolve the active user ID from param, request context, session, or test config."""
    if user_id is not None:
        try:
            return int(user_id)
        except (ValueError, TypeError):
            return None
    try:
        if hasattr(g, "user_id") and g.user_id:
            return int(g.user_id)
        if "user_id" in session:
            return int(session.get("user_id"))
    except RuntimeError:
        pass
    if app.config.get("TEST_ACTIVE_USER_ID"):
        return int(app.config.get("TEST_ACTIVE_USER_ID"))
    return None

def parse_date(date_val):
    """Safely parse date from string or date object."""
    if not date_val:
        return None
    if isinstance(date_val, (date, datetime)):
        return date_val if isinstance(date_val, date) else date_val.date()
    try:
        return datetime.strptime(str(date_val).strip()[:10], "%Y-%m-%d").date()
    except Exception:
        return None

def load_users():
    """Load all registered users from database."""
    if is_db_active():
        return [u.to_dict() for u in User.query.all()]
    return []

def save_users(users):
    """Save registered users to database."""
    if not is_db_active():
        return
    try:
        existing = {u.id: u for u in User.query.all()}
        for u in users:
            u_id = int(u["id"])
            created_dt = parse_date(u.get("created_at"))
            created_datetime = datetime.combine(created_dt, datetime.min.time()) if created_dt else datetime.now(timezone.utc)
            if u_id in existing:
                user_obj = existing[u_id]
                user_obj.username = u.get("username", user_obj.username)
                user_obj.display_name = u.get("display_name", user_obj.display_name)
                user_obj.email = u.get("email") or None
                user_obj.email_verified = bool(u.get("email_verified", False))
                user_obj.password_hash = u.get("password_hash")
                user_obj.google_id = u.get("google_id") or None
                user_obj.auth_provider = u.get("auth_provider", "local")
            else:
                new_user = User(
                    id=u_id,
                    username=u.get("username"),
                    display_name=u.get("display_name") or u.get("username"),
                    email=u.get("email") or None,
                    email_verified=bool(u.get("email_verified", False)),
                    password_hash=u.get("password_hash"),
                    google_id=u.get("google_id") or None,
                    auth_provider=u.get("auth_provider", "local"),
                    created_at=created_datetime
                )
                db.session.add(new_user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

def find_user_by_username(username):
    """Lookup user by case-insensitive username."""
    if not username or not is_db_active():
        return None
    clean = username.strip().lower()
    u = User.query.filter(db.func.lower(User.username) == clean).first()
    return u.to_dict() if u else None

def find_user_by_id(user_id):
    """Lookup user by unique integer or string ID."""
    if not user_id or not is_db_active():
        return None
    try:
        u = db.session.get(User, int(user_id))
        return u.to_dict() if u else None
    except (ValueError, TypeError):
        return None

def find_user_by_google_id(google_id):
    """Lookup user by stable Google subject identifier (sub)."""
    if not google_id or not is_db_active():
        return None
    gid = str(google_id).strip()
    u = User.query.filter_by(google_id=gid).first()
    return u.to_dict() if u else None

def find_user_by_email(email):
    """Lookup user by email address (case-insensitive)."""
    if not email or not is_db_active():
        return None
    clean = email.strip().lower()
    u = User.query.filter(db.func.lower(User.email) == clean).first()
    return u.to_dict() if u else None

def init_user_storage(user_id):
    """Ensure initial database records (allowance) exist for user."""
    u_id = get_active_user_id(user_id)
    if is_db_active() and u_id:
        try:
            al = Allowance.query.filter_by(user_id=u_id).first()
            if not al:
                db.session.add(Allowance(user_id=u_id, amount=Decimal("0.0"), received_date=None))
                db.session.commit()
        except Exception:
            db.session.rollback()

@app.before_request
def load_logged_in_user():
    try:
        g.user_id = session.get("user_id")
        if g.user_id:
            g.user = find_user_by_id(g.user_id)
        else:
            g.user = None
    except Exception:
        g.user_id = None
        g.user = None

def login_required(f):
    """Decorator to ensure route requires authentication."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if app.config.get("TESTING") and app.config.get("TEST_ACTIVE_USER_ID"):
            return f(*args, **kwargs)
        if "user_id" not in session:
            flash("Please sign in to access your finances.", "warning")
            return redirect(url_for("login", next=request.path))
        return f(*args, **kwargs)
    return decorated_function


# -------------------------------------------------------------
# Storage Helper Functions (Supabase PostgreSQL / SQLAlchemy)
# -------------------------------------------------------------
def load_expenses(user_id=None):
    """Load all expenses for user ordered by date and id."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return []
    records = Expense.query.filter_by(user_id=u_id).order_by(Expense.date.desc(), Expense.id.desc()).all()
    return [r.to_dict() for r in records]

def save_expenses(expenses, user_id=None):
    """Save the list of expenses back to database."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return
    try:
        existing = {e.id: e for e in Expense.query.filter_by(user_id=u_id).all()}
        incoming_ids = set()
        for item in expenses:
            e_id = int(item.get("id"))
            incoming_ids.add(e_id)
            e_date = parse_date(item.get("date")) or date.today()
            s_id = item.get("split_id")
            global_exp = db.session.get(Expense, e_id)
            if global_exp and global_exp.user_id != u_id:
                raise ValueError(f"Cross-user ID collision: Expense ID {e_id} belongs to user {global_exp.user_id}, cannot assign to user {u_id}")
            if e_id in existing:
                exp_obj = existing[e_id]
                exp_obj.name = item.get("name", exp_obj.name)
                exp_obj.category = item.get("category", exp_obj.category)
                exp_obj.amount = Decimal(str(item.get("amount", 0.0)))
                exp_obj.date = e_date
                exp_obj.note = item.get("note", "") or ""
                exp_obj.payment_method = item.get("payment_method", "Cash") or "Cash"
                exp_obj.split_id = int(s_id) if s_id else None
            else:
                new_exp = Expense(
                    id=e_id,
                    user_id=u_id,
                    name=item.get("name", "Expense"),
                    category=item.get("category", "General"),
                    amount=Decimal(str(item.get("amount", 0.0))),
                    date=e_date,
                    note=item.get("note", "") or "",
                    payment_method=item.get("payment_method", "Cash") or "Cash",
                    split_id=int(s_id) if s_id else None
                )
                db.session.add(new_exp)
        for e_id, record in existing.items():
            if e_id not in incoming_ids:
                db.session.delete(record)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

def load_allowance(user_id=None):
    """Load monthly allowance data from database."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return {"amount": 0.0, "allowance": 0.0, "received_date": ""}
    row = Allowance.query.filter_by(user_id=u_id).first()
    if row:
        return row.to_dict()
    return {"amount": 0.0, "allowance": 0.0, "received_date": ""}

def save_allowance(amount, received_date="", user_id=None):
    """Save allowance and received date to database."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return
    parsed_d = parse_date(received_date)
    try:
        row = Allowance.query.filter_by(user_id=u_id).first()
        if not row:
            row = Allowance(user_id=u_id, amount=Decimal(str(amount)), received_date=parsed_d)
            db.session.add(row)
        else:
            row.amount = Decimal(str(amount))
            row.received_date = parsed_d
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

def load_money_owed(user_id=None):
    """Load money owed records from database."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return []
    records = MoneyOwed.query.filter_by(user_id=u_id).order_by(MoneyOwed.date.desc(), MoneyOwed.id.desc()).all()
    return [r.to_dict() for r in records]

def save_money_owed(records, user_id=None):
    """Save money owed records to database."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return
    try:
        existing = {m.id: m for m in MoneyOwed.query.filter_by(user_id=u_id).all()}
        incoming_ids = set()
        for item in records:
            m_id = int(item.get("id"))
            incoming_ids.add(m_id)
            m_date = parse_date(item.get("date")) or date.today()
            s_id = item.get("split_id")
            global_debt = db.session.get(MoneyOwed, m_id)
            if global_debt and global_debt.user_id != u_id:
                raise ValueError(f"Cross-user ID collision: MoneyOwed ID {m_id} belongs to user {global_debt.user_id}, cannot assign to user {u_id}")
            if m_id in existing:
                debt_obj = existing[m_id]
                debt_obj.person = item.get("person", debt_obj.person)
                debt_obj.type = item.get("type", debt_obj.type)
                debt_obj.amount = Decimal(str(item.get("amount", 0.0)))
                debt_obj.date = m_date
                debt_obj.reason = item.get("reason", "") or ""
                debt_obj.note = item.get("note", "") or ""
                debt_obj.status = item.get("status", "Pending") or "Pending"
                debt_obj.split_id = int(s_id) if s_id else None
            else:
                new_debt = MoneyOwed(
                    id=m_id,
                    user_id=u_id,
                    person=item.get("person", "Friend"),
                    type=item.get("type", "they_owe_me"),
                    amount=Decimal(str(item.get("amount", 0.0))),
                    date=m_date,
                    reason=item.get("reason", "") or "",
                    note=item.get("note", "") or "",
                    status=item.get("status", "Pending") or "Pending",
                    split_id=int(s_id) if s_id else None
                )
                db.session.add(new_debt)
        for m_id, record in existing.items():
            if m_id not in incoming_ids:
                db.session.delete(record)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

def load_splits(user_id=None):
    """Load bill splitting history from database."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return []
    records = Split.query.filter_by(user_id=u_id).order_by(Split.date.desc(), Split.id.desc()).all()
    return [s.to_dict() for s in records]

def load_rooms(user_id=None):
    """Load rooms and roommate rosters from database."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return []
    records = Room.query.filter_by(user_id=u_id).all()
    return [r.to_dict() for r in records]

def save_rooms(rooms, user_id=None):
    """Save rooms roster to database."""
    u_id = get_active_user_id(user_id)
    if not is_db_active() or not u_id:
        return
    try:
        existing = {r.id: r for r in Room.query.filter_by(user_id=u_id).all()}
        incoming_ids = set()
        for item in rooms:
            r_id = int(item.get("id"))
            incoming_ids.add(r_id)
            global_room = db.session.get(Room, r_id)
            if global_room and global_room.user_id != u_id:
                raise ValueError(f"Cross-user ID collision: Room ID {r_id} belongs to user {global_room.user_id}, cannot assign to user {u_id}")
            if r_id in existing:
                room_obj = existing[r_id]
                room_obj.name = item.get("name", room_obj.name)
                room_obj.members = item.get("members", [])
            else:
                new_room = Room(
                    id=r_id,
                    user_id=u_id,
                    name=item.get("name", "Room"),
                    members=item.get("members", [])
                )
                db.session.add(new_room)
        for r_id, record in existing.items():
            if r_id not in incoming_ids:
                db.session.delete(record)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


# -------------------------------------------------------------
# Budget & Cycle Calculation Helpers
# -------------------------------------------------------------
def get_cycle_info(received_date_str):
    """
    Calculate the 1-month budget cycle based on the allowance received date.
    Does NOT assume cycle begins on the 1st of the month.
    """
    today = date.today()
    if not received_date_str:
        # Default fallback: calendar month
        _, total_days = calendar.monthrange(today.year, today.month)
        cycle_start = date(today.year, today.month, 1)
        cycle_end = date(today.year, today.month, total_days)
        days_rem = max(1, total_days - today.day + 1)
        return cycle_start, cycle_end, days_rem

    try:
        rec_date = datetime.strptime(received_date_str, "%Y-%m-%d").date()
    except ValueError:
        return get_cycle_info(None)

    # 1 month cycle from received_date
    y = rec_date.year
    m = rec_date.month
    d = rec_date.day

    next_m = m + 1 if m < 12 else 1
    next_y = y if m < 12 else y + 1
    max_d_in_next_m = calendar.monthrange(next_y, next_m)[1]
    next_cycle_start = date(next_y, next_m, min(d, max_d_in_next_m))
    cycle_end = next_cycle_start - timedelta(days=1)

    diff = (cycle_end - today).days + 1
    days_rem = max(1, diff) if diff > 0 else 1
    return rec_date, cycle_end, days_rem


# -------------------------------------------------------------
# 0. AUTHENTICATION & PROFILE ROUTES (REGISTER, LOGIN, LOGOUT)
# -------------------------------------------------------------
@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("home"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        display_name = request.form.get("display_name", "").strip() or username
        password = request.form.get("password", "").strip()
        confirm_password = request.form.get("confirm_password", "").strip()

        # Validation
        if not username or len(username) < 3:
            flash("Username must be at least 3 characters long.", "error")
            return render_template("register.html", username=username, display_name=display_name)

        if not re.match(r"^[a-zA-Z0-9_.-]+$", username):
            flash("Username can only contain letters, numbers, dots, and underscores.", "error")
            return render_template("register.html", username=username, display_name=display_name)

        if not password or len(password) < 6:
            flash("Password must be at least 6 characters long.", "error")
            return render_template("register.html", username=username, display_name=display_name)

        if password != confirm_password:
            flash("Passwords do not match. Please re-enter.", "error")
            return render_template("register.html", username=username, display_name=display_name)

        if find_user_by_username(username):
            flash(f"Username '{username}' is already taken. Please pick another.", "error")
            return render_template("register.html", username=username, display_name=display_name)

        # Create user
        users = load_users()
        user_id = int(time.time() * 1000)
        new_user = {
            "id": user_id,
            "username": username,
            "display_name": display_name,
            "password_hash": generate_password_hash(password),
            "created_at": date.today().isoformat()
        }
        users.append(new_user)
        save_users(users)

        # Initialize private data folder
        init_user_storage(user_id)

        # Automatically log in the user
        session["user_id"] = user_id
        session["username"] = username
        session["display_name"] = display_name

        flash(f"Welcome, {display_name}! Your account has been created successfully.", "success")
        return redirect(url_for("home"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("home"))

    next_url = request.args.get("next")

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        if not username or not password:
            flash("Please enter both username and password.", "error")
            return render_template("login.html", username=username, next=next_url)

        user = find_user_by_username(username)
        if not user or not check_password_hash(user.get("password_hash", ""), password):
            flash("Invalid username or password. Please try again.", "error")
            return render_template("login.html", username=username, next=next_url)

        # Login successful
        session["user_id"] = user["id"]
        session["username"] = user["username"]
        session["display_name"] = user.get("display_name", user["username"])

        # Ensure user folder exists
        init_user_storage(user["id"])

        flash(f"Welcome back, {session['display_name']}!", "success")
        if next_url and next_url.startswith("/"):
            return redirect(next_url)
        return redirect(url_for("home"))

    return render_template("login.html", next=next_url)


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out successfully.", "info")
    return redirect(url_for("login"))


# -------------------------------------------------------------
# Google OAuth 2.0 Routes
# -------------------------------------------------------------
def get_oauth_redirect_uri():
    """
    Generate external redirect URI for Google OAuth callback.
    Safeguards HTTPS for reverse proxies like Render / PythonAnywhere.
    Allows optional GOOGLE_REDIRECT_URI override from environment.
    """
    custom_uri = os.environ.get("GOOGLE_REDIRECT_URI")
    if custom_uri and custom_uri.strip():
        return custom_uri.strip()

    redirect_uri = url_for("google_callback", _external=True)
    proto = request.headers.get("X-Forwarded-Proto")
    if (proto == "https" or is_production()) and redirect_uri.startswith("http://"):
        redirect_uri = "https://" + redirect_uri[len("http://"):]
    return redirect_uri


@app.route("/login/google")
def login_google():
    """Initiate Google OAuth 2.0 sign-in flow."""
    if "user_id" in session:
        return redirect(url_for("home"))

    if "GOOGLE_CLIENT_ID" not in os.environ or "GOOGLE_CLIENT_SECRET" not in os.environ:
        load_dotenv_file()

    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        flash("Google Sign-In is not configured yet. Please configure GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in your environment or .env file.", "warning")
        return redirect(url_for("login"))

    oauth.google.client_id = client_id
    oauth.google.client_secret = client_secret

    redirect_uri = get_oauth_redirect_uri()
    return oauth.google.authorize_redirect(redirect_uri)


@app.route("/login/google/callback")
def google_callback():
    """Handle callback from Google OAuth 2.0."""
    if "user_id" in session:
        return redirect(url_for("home"))

    # 1. Handle user cancellation or errors returned in query params
    error = request.args.get("error")
    if error:
        if error == "access_denied":
            flash("Google sign-in was cancelled.", "info")
        else:
            flash(f"Google sign-in was not completed: {error}", "error")
        return redirect(url_for("login"))

    if "GOOGLE_CLIENT_ID" not in os.environ or "GOOGLE_CLIENT_SECRET" not in os.environ:
        load_dotenv_file()

    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        flash("Google Sign-In is not configured yet. Please configure GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.", "warning")
        return redirect(url_for("login"))

    oauth.google.client_id = client_id
    oauth.google.client_secret = client_secret

    # 2. Token exchange
    try:
        token = oauth.google.authorize_access_token()
    except Exception:
        flash("Google authentication could not be completed. Please try again.", "error")
        return redirect(url_for("login"))

    if not token:
        flash("Authentication failed. No token received from Google.", "error")
        return redirect(url_for("login"))

    # 3. Retrieve verified userinfo (from ID token or userinfo endpoint)
    userinfo = token.get("userinfo")
    if not userinfo:
        try:
            resp = oauth.google.get("https://openidconnect.googleapis.com/v1/userinfo")
            userinfo = resp.json()
        except Exception:
            userinfo = None

    if not userinfo or not userinfo.get("sub"):
        flash("Failed to retrieve verified account details from Google.", "error")
        return redirect(url_for("login"))

    google_sub = str(userinfo.get("sub")).strip()
    email = str(userinfo.get("email", "")).strip().lower()
    name = str(userinfo.get("name", "")).strip() or str(userinfo.get("given_name", "")).strip()
    email_verified = userinfo.get("email_verified", False)

    users = load_users()

    # 4. Check if an account already has this stable Google sub ID
    user = find_user_by_google_id(google_sub)
    if user:
        # Existing user: login directly, strictly preserve user files
        session["user_id"] = user["id"]
        session["username"] = user["username"]
        session["display_name"] = user.get("display_name", user["username"])
        init_user_storage(user["id"])
        flash(f"Welcome back, {session['display_name']}!", "success")
        return redirect(url_for("home"))

    # 5. Collision check: email exists on an account without this google_id
    # Requirement 7: Do not automatically merge accounts solely because their email addresses match.
    if email:
        existing_by_email = find_user_by_email(email)
        if existing_by_email:
            flash(
                f"An account with email '{email}' already exists. "
                "For your security, automatic merging is disabled. "
                "Please sign in with your username and password.",
                "warning"
            )
            return redirect(url_for("login"))

    # 6. New user registration: generate unique, clean username
    base_candidate = ""
    if email:
        base_candidate = re.sub(r"[^a-zA-Z0-9_.-]", "", email.split("@")[0])
    if not base_candidate and name:
        base_candidate = re.sub(r"[^a-zA-Z0-9_.-]", "", name.lower().replace(" ", "_"))
    if not base_candidate or len(base_candidate) < 3:
        base_candidate = f"hostelite_{int(time.time()) % 100000}"

    candidate_username = base_candidate
    counter = 1
    while find_user_by_username(candidate_username):
        candidate_username = f"{base_candidate}_{counter}"
        counter += 1

    display_name = name if name else candidate_username
    new_user_id = int(time.time() * 1000)
    new_user = {
        "id": new_user_id,
        "username": candidate_username,
        "display_name": display_name,
        "email": email,
        "email_verified": bool(email_verified),
        "google_id": google_sub,
        "auth_provider": "google",
        "created_at": date.today().isoformat()
    }

    users.append(new_user)
    save_users(users)

    # Initialize isolated private user storage folder
    init_user_storage(new_user_id)

    # Establish session
    session["user_id"] = new_user_id
    session["username"] = candidate_username
    session["display_name"] = display_name

    flash(f"Welcome to Hostelite Finance, {display_name}!", "success")
    return redirect(url_for("home"))



@app.route("/backup-data")
@login_required
def backup_data():
    """Download user's complete data bundle as a JSON file."""
    user_id = session.get("user_id")
    bundle = {
        "app": "Hostelite Finance",
        "exported_at": date.today().isoformat(),
        "username": session.get("username"),
        "display_name": session.get("display_name"),
        "allowance": load_allowance(user_id=user_id),
        "expenses": load_expenses(user_id=user_id),
        "money_owed": load_money_owed(user_id=user_id),
        "splits": load_splits(user_id=user_id),
        "rooms": load_rooms(user_id=user_id)
    }
    json_bytes = json.dumps(bundle, indent=4).encode("utf-8")
    return Response(
        json_bytes,
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment; filename=hostelite_backup_{session.get('username')}_{date.today().isoformat()}.json"}
    )


# -------------------------------------------------------------
# 1. DASHBOARD & QUICK ADD ROUTES
# -------------------------------------------------------------
@app.route("/")
@login_required
def home():
    expenses = load_expenses()
    allowance_info = load_allowance()
    allowance = allowance_info["amount"]
    received_date = allowance_info["received_date"]

    cycle_start, cycle_end, days_remaining = get_cycle_info(received_date)

    # Calculate expenses within the current allowance cycle
    if received_date:
        cycle_expenses = [e for e in expenses if e.get("date", "") >= received_date]
    else:
        cycle_expenses = expenses

    total_expense = sum(float(e.get("amount", 0)) for e in cycle_expenses)
    all_time_total = sum(float(e.get("amount", 0)) for e in expenses)

    # Budget calculations (Allowance stays the fixed baseline)
    remaining = allowance - total_expense
    percentage_spent = round((total_expense / allowance) * 100, 1) if allowance > 0 else 0.0

    if allowance > 0 and remaining > 0:
        daily_limit = round(remaining / days_remaining, 2)
    else:
        daily_limit = 0.0

    is_over_budget = (allowance > 0 and remaining < 0)

    # Money Owed overview
    money_owed_records = load_money_owed()
    others_owe_you = sum(float(r.get("amount", 0)) for r in money_owed_records if r.get("type") == "they_owe_me" and r.get("status") == "Pending")
    you_owe_others = sum(float(r.get("amount", 0)) for r in money_owed_records if r.get("type") == "i_owe_them" and r.get("status") == "Pending")
    pending_records_count = sum(1 for r in money_owed_records if r.get("status") == "Pending")

    # Available Cash calculation (Cash in hand):
    # Allowance Remaining + Cash borrowed from friends - Cash lent to friends
    if allowance > 0:
        available_cash = remaining + you_owe_others - others_owe_you
    else:
        available_cash = you_owe_others - others_owe_you

    # ---------------------------------------------------------
    # Daily Safe Spending Limit Warning System (Thresholds: Rs. 300, Rs. 200)
    # ---------------------------------------------------------
    contextual_warnings = []
    daily_limit_status = "normal"

    if allowance <= 0:
        daily_limit_status = "unconfigured"
    else:
        if daily_limit >= 300.0:
            daily_limit_status = "normal"
            # Rs. 300 or more: Normal behavior, no warning
        elif 200.0 <= daily_limit < 300.0:
            daily_limit_status = "low"
            contextual_warnings.append({
                "type": "warning",
                "title": "Low daily limit",
                "message": f"You have only {format_rupees(daily_limit)} available per day."
            })
        else: # daily_limit < 200.0 (including 0.0 or over budget)
            daily_limit_status = "critical"
            if is_over_budget:
                warning_msg = f"Very low daily limit — review your remaining budget. You have exceeded your allowance by {format_rupees(abs(remaining))}."
            else:
                warning_msg = f"Very low daily limit — review your remaining budget. Only {format_rupees(daily_limit)}/day available."

            contextual_warnings.append({
                "type": "danger",
                "title": "Very low daily limit",
                "message": warning_msg
            })

            # If critical balance AND friends owe money, show separate actionable reminder
            if others_owe_you > 0:
                debtors_map = {}
                for r in money_owed_records:
                    if r.get("type") == "they_owe_me" and r.get("status") == "Pending":
                        p = r.get("person", "").strip().title()
                        if p:
                            debtors_map[p] = debtors_map.get(p, 0.0) + float(r.get("amount", 0))

                top_debtors = sorted([{"name": k, "amount": v} for k, v in debtors_map.items()], key=lambda x: x["amount"], reverse=True)
                debtors_summary = ", ".join([f"{d['name']} ({format_rupees(d['amount'])})" for d in top_debtors[:3]])
                debtor_count = len(debtors_map)

                contextual_warnings.append({
                    "type": "info",
                    "title": "Money to Get Back",
                    "message": f"Friends owe you {format_rupees(others_owe_you)} across {debtor_count} {'person' if debtor_count == 1 else 'people'} ({debtors_summary}). You may want to remind them.",
                    "action_url": "/money-owed",
                    "action_text": "View Money Owed"
                })

    recent_cats = []
    for e in reversed(expenses):
        c = e.get("category", "").strip().capitalize()
        if c and c not in recent_cats:
            recent_cats.append(c)
    defaults = ["Mess/Food", "Chai/Snacks", "Transport", "Groceries", "Laundry"]
    quick_categories = (recent_cats + [d for d in defaults if d not in recent_cats])[:5]
    last_payment_method = expenses[-1].get("payment_method", "Cash") if expenses else "Cash"

    # Recent expenses (last 5, newest first)
    recent_expenses = list(reversed(expenses))[:5]

    # Pending debts snapshot for dashboard (newest first, up to 4)
    pending_debts = [r for r in reversed(money_owed_records) if r.get("status") == "Pending"][:4]

    return render_template(
        "index.html",
        expenses=expenses,
        recent_expenses=recent_expenses,
        pending_debts=pending_debts,
        total_expense=total_expense,
        all_time_total=all_time_total,
        allowance=allowance,
        received_date=received_date,
        cycle_start=cycle_start.strftime("%b %d, %Y"),
        cycle_end=cycle_end.strftime("%b %d, %Y"),
        remaining=remaining,
        available_cash=available_cash,
        percentage_spent=percentage_spent,
        days_remaining=days_remaining,
        daily_limit=daily_limit,
        daily_limit_status=daily_limit_status,
        is_over_budget=is_over_budget,
        contextual_warnings=contextual_warnings,
        others_owe_you=others_owe_you,
        you_owe_others=you_owe_others,
        pending_records_count=pending_records_count,
        quick_categories=quick_categories,
        last_payment_method=last_payment_method,
        today=date.today().isoformat(),
        active_page="dashboard"
    )


@app.route("/quick-add-expense", methods=["POST"])
@login_required
def quick_add_expense():
    """Rapid expense entry directly from Dashboard."""
    amount_raw = request.form.get("amount", "").strip()
    category = request.form.get("category", "").strip() or "General"
    name = request.form.get("name", "").strip() or category
    payment_method = request.form.get("payment_method", "Cash").strip() or "Cash"
    date_val = request.form.get("date", "").strip() or date.today().isoformat()
    note = request.form.get("note", "").strip()

    try:
        amount = round(float(amount_raw), 2)
        if amount <= 0:
            raise ValueError
    except ValueError:
        flash("Please enter a valid positive expense amount.", "error")
        return redirect(url_for("home"))

    expenses = load_expenses()
    new_expense = {
        "id": int(time.time() * 1000),
        "name": name,
        "category": category,
        "amount": amount,
        "date": date_val,
        "note": note,
        "payment_method": payment_method
    }
    expenses.append(new_expense)
    save_expenses(expenses)
    flash(f"Expense '{name}' ({format_rupees(amount)}) recorded successfully.", "success")
    return redirect(url_for("home"))

@app.route("/expenses")
@login_required
def list_expenses():
    expenses = load_expenses()

    q = request.args.get("q", "").strip().lower()
    category_filter = request.args.get("category", "").strip().lower()
    payment_filter = request.args.get("payment_method", "").strip()
    date_filter = request.args.get("date", "").strip()

    filtered = []
    for exp in reversed(expenses):
        match = True

        if q:
            name_match = q in exp.get("name", "").lower()
            cat_match = q in exp.get("category", "").lower()
            note_match = q in exp.get("note", "").lower()
            if not (name_match or cat_match or note_match):
                match = False

        if match and category_filter:
            if category_filter not in exp.get("category", "").lower():
                match = False

        if match and payment_filter and payment_filter != "All":
            if exp.get("payment_method", "Cash") != payment_filter:
                match = False

        if match and date_filter:
            if exp.get("date", "") != date_filter:
                match = False

        if match:
            filtered.append(exp)

    filtered_total = sum(float(exp.get("amount", 0)) for exp in filtered)

    return render_template(
        "expenses.html",
        expenses=filtered,
        total_count=len(expenses),
        filtered_count=len(filtered),
        filtered_total=filtered_total,
        q=request.args.get("q", ""),
        category_filter=request.args.get("category", ""),
        payment_filter=payment_filter,
        date_filter=date_filter,
        active_page="expenses"
    )

@app.route("/add-expense", methods=["GET", "POST"])
@login_required
def add_expense():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        category = request.form.get("category", "").strip()
        amount_raw = request.form.get("amount", "").strip()
        date_val = request.form.get("date", "").strip()
        note = request.form.get("note", "").strip()
        payment_method = request.form.get("payment_method", "Cash").strip() or "Cash"

        try:
            amount = round(float(amount_raw), 2)
            if amount <= 0:
                raise ValueError
        except ValueError:
            return render_template(
                "add_expense.html",
                error="Please enter a valid positive amount.",
                today=date.today().isoformat(),
                active_page="expenses"
            )

        if not name or not category or not date_val:
            return render_template(
                "add_expense.html",
                error="Please fill in all required fields (Name, Category, Amount, Date).",
                today=date.today().isoformat(),
                active_page="expenses"
            )

        expenses = load_expenses()
        new_expense = {
            "id": int(time.time() * 1000),
            "name": name,
            "category": category,
            "amount": amount,
            "date": date_val,
            "note": note,
            "payment_method": payment_method
        }

        expenses.append(new_expense)
        save_expenses(expenses)
        flash(f"Expense '{name}' ({format_rupees(amount)}) added successfully.", "success")
        return redirect(url_for("list_expenses"))

    return render_template(
        "add_expense.html",
        today=date.today().isoformat(),
        active_page="expenses"
    )

@app.route("/edit-expense/<int:item_id>", methods=["GET", "POST"])
@login_required
def edit_expense(item_id):
    expenses = load_expenses()
    target_idx = None
    for idx, exp in enumerate(expenses):
        if exp.get("id") == item_id:
            target_idx = idx
            break

    if target_idx is None:
        flash("Expense not found or already deleted.", "error")
        return redirect(url_for("list_expenses"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        category = request.form.get("category", "").strip()
        amount_raw = request.form.get("amount", "").strip()
        date_val = request.form.get("date", "").strip()
        note = request.form.get("note", "").strip()
        payment_method = request.form.get("payment_method", "Cash").strip() or "Cash"

        try:
            amount = round(float(amount_raw), 2)
            if amount <= 0:
                raise ValueError
        except ValueError:
            return render_template(
                "edit_expense.html",
                expense=expenses[target_idx],
                item_id=item_id,
                error="Please enter a valid positive amount.",
                active_page="expenses"
            )

        if not name or not category or not date_val:
            return render_template(
                "edit_expense.html",
                expense=expenses[target_idx],
                item_id=item_id,
                error="Please fill in all required fields.",
                active_page="expenses"
            )

        # Preserve split_id if linked
        old_split_id = expenses[target_idx].get("split_id")
        updated_expense = {
            "id": item_id,
            "name": name,
            "category": category,
            "amount": amount,
            "date": date_val,
            "note": note,
            "payment_method": payment_method
        }
        if old_split_id:
            updated_expense["split_id"] = old_split_id

        expenses[target_idx] = updated_expense
        save_expenses(expenses)
        flash(f"Expense '{name}' updated successfully.", "success")
        return redirect(url_for("list_expenses"))

    return render_template(
        "edit_expense.html",
        expense=expenses[target_idx],
        item_id=item_id,
        active_page="expenses"
    )

@app.route("/delete-expense/<int:item_id>", methods=["GET", "POST"])
@login_required
def delete_expense(item_id):
    expenses = load_expenses()
    deleted_exp = None
    new_expenses = []

    for exp in expenses:
        if exp.get("id") == item_id:
            deleted_exp = exp
        else:
            new_expenses.append(exp)

    if deleted_exp:
        save_expenses(new_expenses)
        flash(f"Deleted expense '{deleted_exp.get('name')}' ({format_rupees(deleted_exp.get('amount', 0))}).", "success")
    else:
        flash("Could not delete expense: item not found.", "error")

    referrer = request.referrer
    if referrer and "/expenses" in referrer:
        return redirect(url_for("list_expenses"))
    return redirect(url_for("home"))

@app.route("/set-allowance", methods=["GET", "POST"])
@login_required
def set_allowance():
    if request.method == "POST":
        allowance_raw = request.form.get("allowance", "").strip()
        received_date = request.form.get("received_date", "").strip()

        try:
            amount = round(float(allowance_raw), 2)
            if amount < 0:
                raise ValueError
        except ValueError:
            current_info = load_allowance()
            return render_template(
                "set_allowance.html",
                allowance=current_info["amount"],
                received_date=current_info["received_date"],
                error="Please enter a valid allowance amount (0 or greater).",
                active_page="dashboard"
            )

        save_allowance(amount, received_date)
        flash("Monthly allowance updated successfully.", "success")
        return redirect(url_for("home"))

    current_info = load_allowance()
    return render_template(
        "set_allowance.html",
        allowance=current_info["amount"],
        received_date=current_info["received_date"],
        today=date.today().isoformat(),
        active_page="dashboard"
    )

def calculate_money_owed_stats(records):
    """Calculate key summary statistics and per-person balances for Money Owed."""
    others_owe_you = sum(float(r.get("amount", 0)) for r in records if r.get("type") == "they_owe_me" and r.get("status") == "Pending")
    you_owe_others = sum(float(r.get("amount", 0)) for r in records if r.get("type") == "i_owe_them" and r.get("status") == "Pending")

    people_who_owe_me = set(r.get("person", "").strip().lower() for r in records if r.get("type") == "they_owe_me" and r.get("status") == "Pending" and r.get("person", "").strip())
    people_who_owe_me_count = len(people_who_owe_me)

    people_you_owe = set(r.get("person", "").strip().lower() for r in records if r.get("type") == "i_owe_them" and r.get("status") == "Pending" and r.get("person", "").strip())
    people_you_owe_count = len(people_you_owe)

    pending_count = sum(1 for r in records if r.get("status") == "Pending")
    settled_count = sum(1 for r in records if r.get("status") == "Settled")
    settled_total = sum(float(r.get("amount", 0)) for r in records if r.get("status") == "Settled")

    person_groups = {}
    for r in records:
        raw_person = r.get("person", "").strip()
        if not raw_person:
            continue
        key = raw_person.lower()
        if key not in person_groups:
            person_groups[key] = {
                "display_name": raw_person.title(),
                "they_owe": 0.0,
                "you_owe": 0.0,
                "settled_total": 0.0,
                "records": []
            }
        person_groups[key]["records"].append(r)
        amt = float(r.get("amount", 0))
        if r.get("status") == "Pending":
            if r.get("type") == "they_owe_me":
                person_groups[key]["they_owe"] += amt
            else:
                person_groups[key]["you_owe"] += amt
        else:
            person_groups[key]["settled_total"] += amt

    grouped_list = []
    for key, group in person_groups.items():
        net = round(group["they_owe"] - group["you_owe"], 2)
        group["net"] = net
        grouped_list.append(group)

    # Sort grouped list: active debts first (highest owed to user at top)
    grouped_list.sort(key=lambda g: (g["they_owe"] > 0, g["net"], abs(g["net"])), reverse=True)

    return {
        "others_owe_you": others_owe_you,
        "you_owe_others": you_owe_others,
        "people_who_owe_me_count": people_who_owe_me_count,
        "people_you_owe_count": people_you_owe_count,
        "pending_count": pending_count,
        "settled_count": settled_count,
        "settled_total": settled_total,
        "grouped_by_person": grouped_list
    }


# =============================================================
# MONEY OWED - ONE UNIFIED LEDGER
# Personal debts, shared expenses (formerly "Split Bill"),
# and settlements.
# =============================================================
CENT = Decimal("0.01")
MAX_MONEY = Decimal("9999999999.99")      # fits Numeric(12, 2)
YOU_ALIASES = ("you", "me", "myself")
DEBT_TYPES = ("they_owe_me", "i_owe_them")
MAX_NAME_LEN = 100                        # String(100) columns
MAX_TITLE_LEN = 200
MAX_REASON_LEN = 200                      # String(255) with room for "Split: " prefix
MAX_NOTE_LEN = 1000
MAX_PARTICIPANTS = 30
MONEY_OWED_PANELS = ("transaction", "split", "rooms")

_record_id_lock = threading.Lock()
_last_record_id = 0


def unique_time_id():
    """Millisecond-based record id that is strictly increasing within this process."""
    global _last_record_id
    with _record_id_lock:
        _last_record_id = max(int(time.time() * 1000), _last_record_id + 1)
        return _last_record_id


def new_form_token():
    """Random one-time token embedded in forms to make submissions idempotent."""
    return uuid.uuid4().hex


def clean_form_token(raw):
    raw = (raw or "").strip()
    return raw if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", raw) else None


def derive_record_id(user_id, token, label=""):
    """
    Deterministic BigInteger primary key derived from (user, form token, label).
    Re-submitting the same form produces the same id, so the database primary
    key itself rejects the duplicate - no timestamps or time windows involved.
    """
    digest = hashlib.sha256(f"{user_id}:{token}:{label}".encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], "big") & ((1 << 62) - 1)
    return value | (1 << 55)   # keep well above millisecond-timestamp ids


app.jinja_env.globals["new_form_token"] = new_form_token


# ---------------------------------------------------------------
# Validation / money arithmetic helpers
# ---------------------------------------------------------------
def parse_money(raw, label="Amount", allow_zero=False):
    """Parse user money input into a 2-decimal Decimal. Rejects NaN/inf/negative/zero/huge."""
    text = str(raw if raw is not None else "").strip().replace(",", "")
    if not text:
        raise ValueError(f"{label} is required.")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"{label} must be a valid number.")
    if not value.is_finite():
        raise ValueError(f"{label} must be a valid number.")
    if value.copy_abs() > MAX_MONEY:
        raise ValueError(f"{label} is too large.")
    value = value.quantize(CENT, rounding=ROUND_HALF_UP)
    if value < 0:
        raise ValueError(f"{label} cannot be negative.")
    if value == 0 and not allow_zero:
        raise ValueError(f"{label} must be greater than zero.")
    return value


def to_cents(value):
    return int((Decimal(value) * 100).to_integral_value())


def cents_to_float(cents):
    return float((Decimal(cents) / 100).quantize(CENT))


def parse_entry_date(raw):
    raw = (raw or "").strip()
    if not raw:
        return date.today().isoformat()
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ValueError("Please enter a valid date.")


def is_you(name):
    return str(name or "").strip().lower() in YOU_ALIASES


def append_note(note, line):
    note = (note or "").strip()
    return f"{note} | {line}" if note else line


def validate_debt_form(form, records, rooms, person=None):
    """
    Validate a Money Owed transaction form. Returns a clean dict or raises ValueError.
    `person` overrides the form's person field (used on a person's own ledger page).
    """
    person_raw = " ".join((person if person is not None else form.get("person", "")).split())
    if not person_raw:
        raise ValueError("Please enter a person name.")
    if len(person_raw) > MAX_NAME_LEN:
        raise ValueError(f"Person name must be at most {MAX_NAME_LEN} characters.")
    if is_you(person_raw):
        raise ValueError("A transaction must be with another person, not 'You'.")
    item_type = form.get("type", "").strip()
    if item_type not in DEBT_TYPES:
        raise ValueError("Please choose who owes whom.")
    amount = parse_money(form.get("amount"), "Amount")
    reason = " ".join(form.get("reason", "").split())
    if len(reason) > MAX_REASON_LEN:
        raise ValueError(f"Reason must be at most {MAX_REASON_LEN} characters.")
    note = form.get("note", "").strip()
    if len(note) > MAX_NOTE_LEN:
        raise ValueError(f"Note must be at most {MAX_NOTE_LEN} characters.")
    return {
        "person": normalize_person_name(person_raw, records, rooms),
        "type": item_type,
        "amount": amount,
        "date": parse_entry_date(form.get("date")),
        "reason": reason or "General",
        "note": note,
    }


def build_split_plan(total, split_type, participants, payer, raw_shares):
    """
    Pure split calculation in integer cents so the shares ALWAYS add up to the total.
      equal : total // n each; the leftover cents go one-by-one to the payer first,
              then to the remaining participants in listed order.
      custom: every share must be a valid amount >= 0 and the shares must add up
              to the total exactly (no tolerance).
    Returns {"breakdown": [...], "who_owes_whom": [...]} or raises ValueError.
    """
    total_cents = to_cents(total)
    count = len(participants)
    if count == 0:
        raise ValueError("Please select or enter at least one participant sharing this bill.")

    if split_type == "equal":
        base, extra = divmod(total_cents, count)
        shares = [base] * count
        order = sorted(range(count), key=lambda i: 0 if participants[i].lower() == payer.lower() else 1)
        for i in order[:extra]:
            shares[i] += 1
    elif split_type == "custom":
        shares = []
        for name in participants:
            raw = (raw_shares.get(name) or "").strip()
            if raw == "":
                raise ValueError(f"Please enter a share for {name} (use 0 if they owe nothing).")
            shares.append(to_cents(parse_money(raw, f"Share for {name}", allow_zero=True)))
        diff = total_cents - sum(shares)
        if diff != 0:
            if diff > 0:
                detail = f"{format_rupees(cents_to_float(diff))} left over"
            else:
                detail = f"shares are over the total by {format_rupees(cents_to_float(-diff))}"
            raise ValueError(
                f"Individual shares ({format_rupees(cents_to_float(sum(shares)))}) don't match "
                f"the total bill ({format_rupees(cents_to_float(total_cents))}) - {detail}."
            )
    else:
        raise ValueError("Unknown split type.")

    assert sum(shares) == total_cents
    breakdown = []
    who_owes_whom = []
    for name, cents in zip(participants, shares):
        is_payer = name.lower() == payer.lower()
        share = cents_to_float(cents)
        breakdown.append({"name": name, "share": share, "is_payer": is_payer})
        if not is_payer and cents > 0:
            who_owes_whom.append(f"{name} owes {payer} {format_rupees(share)}")
    return {"breakdown": breakdown, "who_owes_whom": who_owes_whom}


# ---------------------------------------------------------------
# Targeted database helpers (single-row operations in one transaction;
# no whole-table rewrite, so a stale page can never wipe other records)
# ---------------------------------------------------------------
def _db_user():
    u_id = get_active_user_id()
    if not is_db_active() or not u_id:
        raise RuntimeError("No active database session or user.")
    return u_id


def _debt_from_item(item, u_id):
    return MoneyOwed(
        id=int(item["id"]),
        user_id=u_id,
        person=item["person"],
        type=item["type"],
        amount=Decimal(str(item["amount"])),
        date=parse_date(item.get("date")) or date.today(),
        reason=item.get("reason", "") or "",
        note=item.get("note", "") or "",
        status=item.get("status", "Pending") or "Pending",
        split_id=int(item["split_id"]) if item.get("split_id") else None,
    )


def insert_money_owed_once(item):
    """Insert one ledger transaction. Returns False if its id already exists (duplicate submit)."""
    u_id = _db_user()
    try:
        if db.session.get(MoneyOwed, int(item["id"])) is not None:
            return False
        db.session.add(_debt_from_item(item, u_id))
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        if db.session.get(MoneyOwed, int(item["id"])) is not None:
            return False
        raise
    except Exception:
        db.session.rollback()
        raise


def update_money_owed_row(item_id, fields):
    """Update the given columns of one of the user's transactions. Returns False if not found."""
    u_id = _db_user()
    try:
        row = MoneyOwed.query.filter_by(id=item_id, user_id=u_id).first()
        if row is None:
            return False
        for key, value in fields.items():
            if key == "amount":
                value = Decimal(str(value))
            elif key == "date":
                value = parse_date(value) or row.date
            setattr(row, key, value)
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        raise


def delete_money_owed_row(item_id):
    u_id = _db_user()
    try:
        row = MoneyOwed.query.filter_by(id=item_id, user_id=u_id).first()
        if row is None:
            return None
        person_key = (row.person or "").strip().lower()
        db.session.delete(row)
        db.session.commit()
        return person_key
    except Exception:
        db.session.rollback()
        raise


def settle_money_owed_row(item_id, amount=None, token=None, settled_on=None):
    """
    Settle a pending transaction without losing any history.
      * full settlement  -> the row is marked Settled (amount unchanged).
      * partial payment  -> the row is SPLIT in two: a Settled row holding the paid
        part and the original row keeping the still-pending remainder. Both keep the
        person, direction, date, reason and shared-expense link, so the total never
        changes and every payment stays visible in the ledger.
    Returns (outcome, detail): outcome is one of not_found | already_settled |
    too_much | settled | partial | duplicate.
    """
    u_id = _db_user()
    settled_on = settled_on or date.today().isoformat()
    try:
        row = MoneyOwed.query.filter_by(id=item_id, user_id=u_id).first()
        if row is None:
            return "not_found", None
        if row.status == "Settled":
            return "already_settled", None
        remaining = Decimal(str(row.amount)).quantize(CENT)
        if amount is not None and amount > remaining:
            return "too_much", remaining
        if amount is None or amount == remaining:
            row.status = "Settled"
            row.note = append_note(row.note, f"Marked as paid in full on {settled_on}.")
            db.session.commit()
            return "settled", remaining
        part_id = derive_record_id(u_id, token, f"settle:{item_id}") if token else unique_time_id()
        if db.session.get(MoneyOwed, part_id) is not None:
            return "duplicate", None
        left = remaining - amount
        part_note = append_note(row.note, f"Paid some on {settled_on}: {format_rupees(amount)} of {format_rupees(remaining)}.")
        db.session.add(MoneyOwed(
            id=part_id, user_id=u_id, person=row.person, type=row.type, amount=amount,
            date=row.date, reason=row.reason, note=part_note, status="Settled", split_id=row.split_id,
        ))
        row.amount = left
        row.note = append_note(row.note, f"Paid {format_rupees(amount)} on {settled_on}; {format_rupees(left)} left.")
        db.session.commit()
        return "partial", left
    except IntegrityError:
        db.session.rollback()
        return "duplicate", None
    except Exception:
        db.session.rollback()
        raise


def reopen_money_owed_row(item_id, reopened_on=None):
    u_id = _db_user()
    reopened_on = reopened_on or date.today().isoformat()
    try:
        row = MoneyOwed.query.filter_by(id=item_id, user_id=u_id).first()
        if row is None:
            return "not_found"
        if row.status != "Settled":
            return "already_pending"
        row.status = "Pending"
        row.note = append_note(row.note, f"Marked as unpaid on {reopened_on}.")
        db.session.commit()
        return "reopened"
    except Exception:
        db.session.rollback()
        raise


def settle_all_for_person(person_key, settled_on=None):
    """Mark every pending transaction of one person as Settled. Returns the number settled."""
    u_id = _db_user()
    settled_on = settled_on or date.today().isoformat()
    try:
        rows = MoneyOwed.query.filter_by(user_id=u_id, status="Pending").all()
        count = 0
        for row in rows:
            if row.person.strip().lower() == person_key:
                row.status = "Settled"
                row.note = append_note(row.note, f"Marked as paid in full on {settled_on}.")
                count += 1
        db.session.commit()
        return count
    except Exception:
        db.session.rollback()
        raise


def create_shared_expense_records(split_item, debt_items, expense_item=None):
    """
    Atomically store a shared expense: the Split header first (the foreign key
    target), then its generated debts and optional personal-share expense.
    Returns False when this exact submission (same derived ids) was already stored.
    """
    u_id = _db_user()
    split_id = int(split_item["id"])
    try:
        if db.session.get(Split, split_id) is not None:
            return False
        db.session.add(Split(
            id=split_id, user_id=u_id, title=split_item["title"],
            total_amount=Decimal(str(split_item["total_amount"])),
            payer=split_item["payer"], date=parse_date(split_item["date"]) or date.today(),
            split_mode=split_item["split_mode"], split_type=split_item["split_type"],
            participants=split_item["participants"], breakdown=split_item["breakdown"],
            who_owes_whom=split_item["who_owes_whom"],
        ))
        db.session.flush()
        for item in debt_items:
            db.session.add(_debt_from_item(item, u_id))
        if expense_item:
            db.session.add(Expense(
                id=int(expense_item["id"]), user_id=u_id, name=expense_item["name"],
                category=expense_item["category"], amount=Decimal(str(expense_item["amount"])),
                date=parse_date(expense_item["date"]) or date.today(), note=expense_item["note"],
                payment_method=expense_item["payment_method"], split_id=split_id,
            ))
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        if db.session.get(Split, split_id) is not None:
            return False
        raise
    except Exception:
        db.session.rollback()
        raise


def delete_shared_expense_records(split_id):
    """
    Delete a shared expense. Pending debts and the generated personal-share expense
    are removed; debts that already have a settlement are KEPT as history, detached
    from the deleted shared expense. Returns (removed_debts, kept_debts) or None.
    """
    u_id = _db_user()
    try:
        split = Split.query.filter_by(id=split_id, user_id=u_id).first()
        if split is None:
            return None
        removed = kept = 0
        for debt in MoneyOwed.query.filter_by(user_id=u_id, split_id=split_id).all():
            if debt.status == "Settled":
                debt.split_id = None
                debt.note = append_note(debt.note, f"From deleted shared expense '{split.title}'.")
                kept += 1
            else:
                db.session.delete(debt)
                removed += 1
        for exp in Expense.query.filter_by(user_id=u_id, split_id=split_id).all():
            db.session.delete(exp)
        db.session.flush()
        db.session.expire(split)
        db.session.delete(split)
        db.session.commit()
        return removed, kept
    except Exception:
        db.session.rollback()
        raise


# ---------------------------------------------------------------
# Page helpers
# ---------------------------------------------------------------
def _safe_next(default):
    """Return a same-site return URL from `next` (must start with /money-owed), else `default`."""
    nxt = (request.form.get("next") or request.args.get("next") or "").strip()
    if nxt.startswith("/money-owed") and "//" not in nxt and "\\" not in nxt and "\n" not in nxt and "\r" not in nxt:
        return nxt
    return default


def _known_people(records, rooms):
    people = {}
    for rm in rooms:
        for m in rm.get("members", []):
            if m.strip() and not is_you(m):
                people.setdefault(m.strip().lower(), m.strip())
    for r in records:
        p = r.get("person", "").strip()
        if p and not is_you(p):
            people.setdefault(p.lower(), p)
    return sorted(people.values(), key=str.lower)


def _money_owed_page_context(**extra):
    records = load_money_owed()
    rooms = load_rooms()
    splits = load_splits()
    stats = calculate_money_owed_stats(records)

    q = request.args.get("q", "").strip().lower()
    status_filter = request.args.get("status", "All").strip()
    person_filter = request.args.get("person", "").strip().lower()

    filtered = []
    for r in records:
        if q and not (q in r.get("person", "").lower() or q in r.get("reason", "").lower() or q in r.get("note", "").lower()):
            continue
        if status_filter in ("Pending", "Settled") and r.get("status") != status_filter:
            continue
        if person_filter and r.get("person", "").strip().lower() != person_filter:
            continue
        filtered.append(r)

    shared_expenses = []
    for s in splits:
        linked = [r for r in records if r.get("split_id") == s["id"]]
        shared_expenses.append({
            **s,
            "debt_count": len(linked),
            "pending_count": sum(1 for r in linked if r.get("status") == "Pending"),
            "settled_count": sum(1 for r in linked if r.get("status") == "Settled"),
        })

    panel = request.args.get("panel", "transaction")
    ctx = {
        "records": filtered,
        "total_records_count": len(records),
        "q": request.args.get("q", ""),
        "status_filter": status_filter,
        "person_filter": request.args.get("person", ""),
        "today": date.today().isoformat(),
        "rooms": rooms,
        "known_people": _known_people(records, rooms),
        "shared_expenses": shared_expenses,
        "split_map": {s["id"]: s for s in splits},
        "entry_token": new_form_token(),
        "split_token": new_form_token(),
        "panel": panel if panel in MONEY_OWED_PANELS else "transaction",
        "active_page": "money_owed",
    }
    ctx.update(stats)
    ctx.update(extra)
    return ctx


def _person_records(person_name, records=None):
    """Return (display_name, records, stats) for one person (case-insensitive match)."""
    if records is None:
        records = load_money_owed()
    key = (person_name or "").strip().lower()
    mine = [r for r in records if r.get("person", "").strip().lower() == key]
    mine.sort(key=lambda r: (r.get("date", ""), r.get("id", 0)), reverse=True)
    they_owe = sum(float(r.get("amount", 0)) for r in mine if r.get("type") == "they_owe_me" and r.get("status") == "Pending")
    you_owe = sum(float(r.get("amount", 0)) for r in mine if r.get("type") == "i_owe_them" and r.get("status") == "Pending")
    settled_total = sum(float(r.get("amount", 0)) for r in mine if r.get("status") == "Settled")
    display = mine[0].get("person", person_name).strip().title() if mine else (person_name or "").strip().title()
    stats = {
        "they_owe": round(they_owe, 2),
        "you_owe": round(you_owe, 2),
        "net": round(they_owe - you_owe, 2),
        "settled_total": round(settled_total, 2),
        "pending_count": sum(1 for r in mine if r.get("status") == "Pending"),
        "settled_count": sum(1 for r in mine if r.get("status") == "Settled"),
        "total_count": len(mine),
    }
    return display, mine, stats


def _create_manual_transaction(form, records, rooms, redirect_to, person=None):
    """Shared by the main add form and a person's ledger page. Returns a response."""
    u_id = get_active_user_id()
    token = clean_form_token(form.get("entry_token"))
    try:
        clean = validate_debt_form(form, records, rooms, person=person)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(redirect_to)
    entry_id = derive_record_id(u_id, token, "entry") if token else unique_time_id()
    clean["id"] = entry_id
    clean["status"] = "Pending"
    if insert_money_owed_once(clean):
        flash(f"Saved: {clean['person']} ({format_rupees(clean['amount'])}).", "success")
    else:
        flash(f"Already saved for {clean['person']} - duplicate ignored.", "warning")
    return redirect(redirect_to)


# ---------------------------------------------------------------
# Money Owed routes
# ---------------------------------------------------------------
@app.route("/money-owed", methods=["GET", "POST"])
@login_required
def money_owed():
    if request.method == "POST":
        return _create_manual_transaction(request.form, load_money_owed(), load_rooms(), url_for("money_owed"))
    return render_template("money_owed.html", **_money_owed_page_context())


@app.route("/money-owed/split", methods=["GET", "POST"])
@login_required
def create_split():
    """Record a shared expense: calculate shares and generate Money Owed transactions."""
    if request.method == "GET":
        return redirect(url_for("money_owed", panel="split"))

    u_id = get_active_user_id()
    rooms = load_rooms()
    records = load_money_owed()
    form = request.form

    submitted_token = clean_form_token(form.get("split_token"))
    token = submitted_token or new_form_token()
    title = " ".join(form.get("title", "").split()) or "Group Expense"
    split_mode = form.get("split_mode", "room").strip()
    split_type = form.get("split_type", "equal").strip()
    sync_expense = form.get("sync_expense") == "yes"
    form_data = {
        "title": title,
        "total_amount": form.get("total_amount", "").strip(),
        "payer": form.get("payer", "You").strip() or "You",
        "split_mode": split_mode if split_mode in ("room", "people") else "room",
        "split_type": split_type,
        "date": form.get("date", "").strip() or date.today().isoformat(),
        "room_id": form.get("room_id", "").strip(),
        "room_participants": form.getlist("room_participants"),
        "custom_people": form.get("custom_people", "").strip(),
        "shares": {},
        "sync_expense": sync_expense,
        "expense_category": form.get("expense_category", "").strip() or "Food / Mess",
        "payment_method": form.get("payment_method", "Cash").strip() or "Cash",
    }

    def fail(message):
        return render_template(
            "money_owed.html",
            **_money_owed_page_context(split_error=message, split_form=form_data, split_token=token, panel="split"),
        )

    try:
        if len(title) > MAX_TITLE_LEN:
            raise ValueError(f"Expense title must be at most {MAX_TITLE_LEN} characters.")
        total = parse_money(form.get("total_amount"), "Total bill amount")
        entry_date = parse_entry_date(form.get("date"))

        raw_names = form.getlist("room_participants") if form_data["split_mode"] == "room" \
            else [p for p in form.get("custom_people", "").split(",")]
        participants = []
        for raw in raw_names:
            clean = " ".join(raw.split())
            if not clean:
                continue
            if len(clean) > MAX_NAME_LEN:
                raise ValueError(f"Names must be at most {MAX_NAME_LEN} characters.")
            name = "You" if is_you(clean) else normalize_person_name(clean, records, rooms)
            if name.lower() not in [p.lower() for p in participants]:
                participants.append(name)
        if len(participants) > MAX_PARTICIPANTS:
            raise ValueError(f"A shared expense can have at most {MAX_PARTICIPANTS} participants.")

        payer_raw = " ".join(form_data["payer"].split())
        if len(payer_raw) > MAX_NAME_LEN:
            raise ValueError(f"Names must be at most {MAX_NAME_LEN} characters.")
        payer = "You" if is_you(payer_raw) else normalize_person_name(payer_raw, records, rooms)

        share_by_lower = {
            k[6:].strip().lower(): v
            for k, v in form.items()
            if k.startswith("share_")
        }
        raw_shares = {
            p: (form.get(f"share_{p}") if form.get(f"share_{p}", "") != "" else share_by_lower.get(p.lower(), ""))
            for p in participants
        }
        form_data["shares"] = raw_shares
        plan = build_split_plan(total, split_type, participants, payer, raw_shares)
        if not submitted_token:
            # Deterministic fallback token when caller omits split_token (idempotent without timestamps)
            payload_sig = json.dumps({
                "title": title,
                "total": str(total),
                "date": entry_date,
                "mode": form_data["split_mode"],
                "type": split_type,
                "payer": payer.lower(),
                "shares": [(b["name"].lower(), b["share"]) for b in plan["breakdown"]],
            }, sort_keys=True)
            token = hashlib.sha256(payload_sig.encode("utf-8")).hexdigest()[:32]
    except ValueError as exc:
        return fail(str(exc))

    breakdown = plan["breakdown"]
    split_id = derive_record_id(u_id, token, "split")
    note_total = format_rupees(total)

    debt_items = []
    if payer == "You":
        for item in breakdown:
            if item["name"] != "You" and item["share"] > 0:
                debt_items.append({
                    "id": derive_record_id(u_id, token, f"debt:{item['name'].lower()}"),
                    "split_id": split_id, "person": item["name"], "type": "they_owe_me",
                    "amount": item["share"], "date": entry_date, "reason": f"Split: {title}"[:MAX_REASON_LEN + 7],
                    "note": f"Share of {note_total} bill paid by You", "status": "Pending",
                })
    else:
        mine = next((i for i in breakdown if i["name"] == "You"), None)
        if mine and mine["share"] > 0:
            debt_items.append({
                "id": derive_record_id(u_id, token, f"debt:{payer.lower()}"),
                "split_id": split_id, "person": payer, "type": "i_owe_them",
                "amount": mine["share"], "date": entry_date, "reason": f"Split: {title}"[:MAX_REASON_LEN + 7],
                "note": f"Your share of {note_total} bill paid by {payer}", "status": "Pending",
            })
    if not debt_items:
        return fail("Nothing to record: this split creates no debt for you. Pick yourself as payer or as a participant "
                    "with a share, and include at least one other person with a share above zero.")

    expense_item = None
    my_item = next((i for i in breakdown if i["name"] == "You"), None)
    if sync_expense and my_item and my_item["share"] > 0:
        expense_item = {
            "id": derive_record_id(u_id, token, "expense"),
            "name": f"{title} (My share)", "category": form_data["expense_category"][:100],
            "amount": my_item["share"], "date": entry_date,
            "note": f"Personal share of {note_total} {title} split",
            "payment_method": form_data["payment_method"][:50],
        }

    split_item = {
        "id": split_id, "title": title, "total_amount": float(total), "payer": payer, "date": entry_date,
        "split_mode": form_data["split_mode"], "split_type": split_type,
        "participants": participants, "breakdown": breakdown, "who_owes_whom": plan["who_owes_whom"],
    }

    if not create_shared_expense_records(split_item, debt_items, expense_item):
        flash("This shared bill was already saved - duplicate ignored.", "warning")
        return redirect(url_for("money_owed"))

    msg = f"Shared bill '{title}' saved: {len(debt_items)} entry/entries added to Money Owed"
    if expense_item:
        msg += f" and your share of {format_rupees(expense_item['amount'])} added to Expenses"
    flash(msg + ".", "success")
    return redirect(url_for("money_owed") + f"#shared-{split_id}")


@app.route("/money-owed/split/<int:split_id>/delete", methods=["POST"])
@login_required
def delete_split(split_id):
    result = delete_shared_expense_records(split_id)
    if result is None:
        flash("Shared bill not found.", "error")
    else:
        removed, kept = result
        msg = f"Shared bill deleted: {removed} unpaid record(s) removed."
        if kept:
            msg += f" {kept} paid record(s) kept in your history."
        flash(msg, "success")
    return redirect(url_for("money_owed"))


@app.route("/split-expense")
@app.route("/split-expense/<path:rest>")
def legacy_split_redirect(rest=None):
    """Old Split Bill bookmarks land on the Money Owed split panel."""
    return redirect(url_for("money_owed", panel="split"), code=301)


@app.route("/money-owed/edit/<int:item_id>", methods=["GET", "POST"])
@login_required
def edit_money_owed(item_id):
    records = load_money_owed()
    record = next((r for r in records if r.get("id") == item_id), None)
    if record is None:
        flash("Record not found.", "error")
        return redirect(url_for("money_owed"))

    back = _safe_next(url_for("money_owed"))
    split = next((s for s in load_splits() if s.get("id") == record.get("split_id")), None) if record.get("split_id") else None

    if request.method == "POST":
        form = request.form
        status = form.get("status", "").strip()
        try:
            if status not in ("Pending", "Settled"):
                raise ValueError("Please choose a valid status.")
            clean = validate_debt_form(form, records, load_rooms())
        except ValueError as exc:
            shown = {**record, "person": form.get("person", record["person"]), "type": form.get("type", record["type"]),
                     "amount": form.get("amount", record["amount"]), "date": form.get("date", record["date"]),
                     "reason": form.get("reason", record["reason"]), "note": form.get("note", record["note"]),
                     "status": status or record["status"]}
            return render_template("edit_money_owed.html", record=shown, split=split, error=str(exc), back=back,
                                   today=date.today().isoformat(), active_page="money_owed")
        clean["status"] = status
        update_money_owed_row(item_id, clean)
        flash(f"Updated record for {clean['person']}.", "success")
        if back.startswith("/money-owed/person/") and clean["person"].strip().lower() != record.get("person", "").strip().lower():
            _, remaining_old, _ = _person_records(record.get("person", ""))
            if not remaining_old:
                return redirect(url_for("person_detail", person_name=clean["person"]))
        return redirect(back)

    return render_template("edit_money_owed.html", record=record, split=split, back=back,
                           today=date.today().isoformat(), active_page="money_owed")


@app.route("/money-owed/settle/<int:item_id>", methods=["POST"])
@login_required
def settle_money_owed(item_id):
    back = _safe_next(url_for("money_owed"))
    raw_amount = request.form.get("amount", "").strip()
    try:
        amount = parse_money(raw_amount, "Payment amount") if raw_amount else None
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(back)
    token = clean_form_token(request.form.get("settle_token"))
    outcome, detail = settle_money_owed_row(item_id, amount, token)
    messages = {
        "not_found": ("Record not found.", "error"),
        "already_settled": ("Already marked as paid.", "warning"),
        "too_much": (f"Amount is more than the remaining amount ({format_rupees(detail)}).", "error"),
        "settled": ("Marked as paid. Kept in your history.", "success"),
        "partial": (f"Saved payment. {format_rupees(detail)} remaining.", "success"),
        "duplicate": ("This payment was already saved - duplicate ignored.", "warning"),
    }
    text, category = messages[outcome]
    flash(text, category)
    return redirect(back)


@app.route("/money-owed/reopen/<int:item_id>", methods=["POST"])
@login_required
def reopen_money_owed(item_id):
    outcome = reopen_money_owed_row(item_id)
    messages = {
        "not_found": ("Record not found.", "error"),
        "already_pending": ("Already marked as unpaid.", "warning"),
        "reopened": ("Marked as unpaid.", "success"),
    }
    text, category = messages[outcome]
    flash(text, category)
    return redirect(_safe_next(url_for("money_owed")))


@app.route("/money-owed/delete/<int:item_id>", methods=["POST"])
@login_required
def delete_money_owed(item_id):
    back = _safe_next(url_for("money_owed"))
    deleted_person = delete_money_owed_row(item_id)
    if deleted_person is not None:
        flash("Transaction deleted.", "success")
        if back.startswith("/money-owed/person/"):
            _, remaining, _ = _person_records(deleted_person)
            if not remaining:
                return redirect(url_for("money_owed"))
    else:
        flash("Record not found or already deleted.", "error")
    return redirect(back)


@app.route("/money-owed/person/<path:person_name>", methods=["GET", "POST"])
@login_required
def person_detail(person_name):
    records = load_money_owed()
    display, mine, stats = _person_records(person_name, records)
    if not mine:
        flash("No transactions found for that person.", "error")
        return redirect(url_for("money_owed"))

    if request.method == "POST":
        return _create_manual_transaction(
            request.form, records, load_rooms(), url_for("person_detail", person_name=display), person=display
        )

    return render_template(
        "money_owed_person.html",
        person=display,
        records=mine,
        stats=stats,
        split_map={s["id"]: s for s in load_splits()},
        entry_token=new_form_token(),
        today=date.today().isoformat(),
        active_page="money_owed",
    )


@app.route("/money-owed/person/<path:person_name>/settle-all", methods=["POST"])
@login_required
def settle_person_all(person_name):
    display, mine, _ = _person_records(person_name)
    if not mine:
        flash("No transactions found for that person.", "error")
        return redirect(url_for("money_owed"))
    count = settle_all_for_person(display.strip().lower())
    if count:
        flash(f"Marked {count} unpaid record(s) with {display} as paid. History kept.", "success")
    else:
        flash(f"{display} has no unpaid records.", "warning")
    return redirect(url_for("person_detail", person_name=display))


# ---------------------------------------------------------------
# Rooms (roommate rosters used by the shared-expense form)
# ---------------------------------------------------------------
def _parse_members(members_raw):
    members = []
    for m in members_raw.split(","):
        clean = " ".join(m.strip().split()).title()
        if clean and not is_you(clean) and clean.lower() not in [x.lower() for x in members]:
            members.append(clean)
    return members


def _validate_room_form(rooms, ignore_id=None):
    name = " ".join(request.form.get("room_name", "").split())
    if not name:
        raise ValueError("Room name is required.")
    if len(name) > MAX_NAME_LEN:
        raise ValueError(f"Room name must be at most {MAX_NAME_LEN} characters.")
    members = _parse_members(request.form.get("members", ""))
    if not members:
        raise ValueError("Add at least one roommate (comma separated).")
    if len(members) > MAX_PARTICIPANTS:
        raise ValueError(f"A room can have at most {MAX_PARTICIPANTS} roommates.")
    if any(r.get("id") != ignore_id and r.get("name", "").strip().lower() == name.lower() for r in rooms):
        raise ValueError(f"A room named '{name}' already exists.")
    return name, members


@app.route("/rooms/add", methods=["POST"])
@login_required
def add_room():
    rooms = load_rooms()
    back = url_for("money_owed", panel="rooms")
    try:
        name, members = _validate_room_form(rooms)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(back)
    rooms.append({"id": unique_time_id(), "name": name, "members": members})
    save_rooms(rooms)
    flash(f"Room '{name}' created with {len(members)} roommate(s).", "success")
    return redirect(back)


@app.route("/rooms/edit/<int:room_id>", methods=["POST"])
@login_required
def edit_room(room_id):
    rooms = load_rooms()
    back = url_for("money_owed", panel="rooms")
    target = next((r for r in rooms if r.get("id") == room_id), None)
    if not target:
        flash("Room not found.", "error")
        return redirect(back)
    try:
        name, members = _validate_room_form(rooms, ignore_id=room_id)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(back)
    target["name"] = name
    target["members"] = members
    save_rooms(rooms)
    flash(f"Room '{name}' updated.", "success")
    return redirect(back)


@app.route("/rooms/delete/<int:room_id>", methods=["POST"])
@login_required
def delete_room(room_id):
    rooms = load_rooms()
    remaining = [r for r in rooms if r.get("id") != room_id]
    if len(remaining) < len(rooms):
        save_rooms(remaining)
        flash("Room deleted. Existing transactions are not affected.", "success")
    else:
        flash("Room not found.", "error")
    return redirect(url_for("money_owed", panel="rooms"))


def _resolve_report_month(args, expenses, money_owed=None):
    """Parse either ?month=YYYY-MM or separate ?month=MM&year=YYYY parameters."""
    today = date.today()
    years = {today.year, today.year - 1}
    for row in list(expenses or []) + list(money_owed or []):
        d = (row.get("date") or "").strip()
        if len(d) >= 4 and d[:4].isdigit():
            y = int(d[:4])
            if 2000 <= y <= 2100:
                years.add(y)

    raw_month = (args.get("month") or "").strip()
    raw_year = (args.get("year") or "").strip()
    yr, mo = today.year, today.month
    if re.fullmatch(r"\d{4}-\d{2}", raw_month):
        cand_y, cand_m = map(int, raw_month.split("-"))
        if 2000 <= cand_y <= 2100 and 1 <= cand_m <= 12:
            yr, mo = cand_y, cand_m
    elif re.fullmatch(r"\d{1,2}", raw_month) and re.fullmatch(r"\d{4}", raw_year):
        cand_y, cand_m = int(raw_year), int(raw_month)
        if 2000 <= cand_y <= 2100 and 1 <= cand_m <= 12:
            yr, mo = cand_y, cand_m
    elif re.fullmatch(r"\d{4}", raw_year):
        cand_y = int(raw_year)
        if 2000 <= cand_y <= 2100:
            yr = cand_y

    years.add(yr)
    return f"{yr:04d}-{mo:02d}", yr, mo, sorted(years, reverse=True)


def get_monthly_report_data(selected_month, user_id=None):
    """Compile report figures strictly for the selected YYYY-MM month."""
    expenses = load_expenses(user_id=user_id)
    allowance_info = load_allowance(user_id=user_id)
    allowance = allowance_info["amount"]
    try:
        yr, mo = map(int, selected_month.split("-"))
        if not (1 <= mo <= 12):
            raise ValueError
        selected_month = f"{yr:04d}-{mo:02d}"
    except (ValueError, TypeError):
        today = date.today()
        yr, mo = today.year, today.month
        selected_month = f"{yr:04d}-{mo:02d}"

    _, days_in_month = calendar.monthrange(yr, mo)
    month_label = date(yr, mo, 1).strftime("%B %Y")

    month_expenses = [e for e in expenses if e.get("date", "").startswith(selected_month)]
    total_spent = sum(float(e.get("amount", 0)) for e in month_expenses)
    daily_average = round(total_spent / days_in_month, 2) if days_in_month > 0 else 0.0

    day_totals = {}
    for e in month_expenses:
        d = e.get("date", "")
        day_totals[d] = day_totals.get(d, 0.0) + float(e.get("amount", 0))

    daily_labels = []
    daily_data = []
    for day_num in range(1, days_in_month + 1):
        d = date(yr, mo, day_num)
        daily_labels.append(d.strftime("%b %d"))
        daily_data.append(round(day_totals.get(d.isoformat(), 0.0), 2))

    cat_map = {}
    for e in month_expenses:
        cat = e.get("category", "General").strip().capitalize() or "General"
        cat_map[cat] = cat_map.get(cat, 0.0) + float(e.get("amount", 0))

    category_stats = []
    category_labels = []
    category_data = []
    for cat, amt in sorted(cat_map.items(), key=lambda x: x[1], reverse=True):
        pct = round((amt / total_spent) * 100, 1) if total_spent > 0 else 0.0
        category_stats.append({"category": cat, "amount": amt, "percentage": pct})
        category_labels.append(cat)
        category_data.append(round(amt, 2))

    pm_map = {}
    for e in month_expenses:
        pm = e.get("payment_method", "Cash").strip() or "Cash"
        pm_map[pm] = pm_map.get(pm, 0.0) + float(e.get("amount", 0))

    payment_stats = []
    payment_labels = []
    payment_data = []
    for pm, amt in sorted(pm_map.items(), key=lambda x: x[1], reverse=True):
        pct = round((amt / total_spent) * 100, 1) if total_spent > 0 else 0.0
        payment_stats.append({"method": pm, "amount": amt, "percentage": pct})
        payment_labels.append(pm)
        payment_data.append(round(amt, 2))

    money_owed_records = load_money_owed(user_id=user_id)
    month_owed = [r for r in money_owed_records if r.get("date", "").startswith(selected_month)]
    others_owe_you = sum(float(r.get("amount", 0)) for r in month_owed if r.get("type") == "they_owe_me" and r.get("status") == "Pending")
    you_owe_others = sum(float(r.get("amount", 0)) for r in month_owed if r.get("type") == "i_owe_them" and r.get("status") == "Pending")
    settled_in_month = sum(float(r.get("amount", 0)) for r in month_owed if r.get("status") == "Settled")

    remaining = round(allowance - total_spent, 2) if allowance > 0 else 0.0

    return {
        "selected_month": selected_month,
        "month_label": month_label,
        "days_in_month": days_in_month,
        "total_spent": total_spent,
        "expense_count": len(month_expenses),
        "daily_average": daily_average,
        "allowance": allowance,
        "remaining": remaining,
        "daily_labels": daily_labels,
        "daily_data": daily_data,
        "category_stats": category_stats,
        "category_labels": category_labels,
        "category_data": category_data,
        "payment_stats": payment_stats,
        "payment_labels": payment_labels,
        "payment_data": payment_data,
        "others_owe_you": others_owe_you,
        "you_owe_others": you_owe_others,
        "settled_in_month": settled_in_month,
        "money_owed_count": len(month_owed),
    }


@app.route("/reports")
@login_required
def reports():
    expenses = load_expenses()
    money_owed_records = load_money_owed()
    selected_month, selected_year, selected_month_num, available_years = _resolve_report_month(
        request.args, expenses, money_owed_records
    )

    report_data = get_monthly_report_data(selected_month)

    top_cats_text = ""
    for c in report_data["category_stats"][:3]:
        top_cats_text += f"- {c['category']}: {format_rupees(c['amount'])} ({c['percentage']}%)\n"
    if not top_cats_text:
        top_cats_text = "- None recorded\n"

    whatsapp_summary = (
        f"*Hostelite Monthly Report - {report_data['month_label']}*\n\n"
        f"Total Expenses: {format_rupees(report_data['total_spent'])}\n"
        f"Average Per Day: {format_rupees(report_data['daily_average'])}/day\n\n"
        f"*Top Categories:*\n"
        f"{top_cats_text}\n"
        f"*Budget:*\n"
        f"- Monthly Budget: {format_rupees(report_data['allowance'])}\n"
        f"- Money Left: {format_rupees(report_data['remaining'])}\n\n"
        f"*Money Owed ({report_data['month_label']}):*\n"
        f"- Friends owe you: {format_rupees(report_data['others_owe_you'])}\n"
        f"- You owe friends: {format_rupees(report_data['you_owe_others'])}\n\n"
        f"Hostelite Finance"
    )

    month_choices = [{"num": m, "name": calendar.month_name[m]} for m in range(1, 13)]

    return render_template(
        "reports.html",
        selected_month=selected_month,
        selected_year=selected_year,
        selected_month_num=selected_month_num,
        available_years=available_years,
        month_choices=month_choices,
        report_data=report_data,
        whatsapp_summary=whatsapp_summary,
        daily_labels_json=json.dumps(report_data["daily_labels"]),
        daily_data_json=json.dumps(report_data["daily_data"]),
        category_labels_json=json.dumps(report_data["category_labels"]),
        category_data_json=json.dumps(report_data["category_data"]),
        payment_labels_json=json.dumps(report_data["payment_labels"]),
        payment_data_json=json.dumps(report_data["payment_data"]),
        active_page="reports"
    )


@app.route("/reports/download-pdf")
@login_required
def download_pdf_report():
    selected_month, _, _, _ = _resolve_report_month(request.args, load_expenses(), load_money_owed())
    report_data = get_monthly_report_data(selected_month)
    pdf_bytes = generate_monthly_report_pdf(report_data)

    safe_filename = f"Hostelite_Report_{selected_month}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={safe_filename}"}
    )


if __name__ == "__main__":
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    extra = [env_path] if os.path.exists(env_path) else None
    port = int(os.environ.get("PORT", 5000))
    debug_mode = not is_production()
    app.run(host="0.0.0.0", port=port, debug=debug_mode, extra_files=extra if debug_mode else None)