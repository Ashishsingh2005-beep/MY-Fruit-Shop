from flask import Flask, jsonify, send_from_directory, request, Response, stream_with_context
from flask_cors import CORS
import json
import os
import logging
import traceback
import requests
from datetime import datetime
from dotenv import load_dotenv
import time
import queue
import threading

# Load environment variables
load_dotenv()
import random

# --- SAFE PRINT UTILITY ---
def safe_print(text):
    try:
        print(text)
    except Exception:
        try:
            s = str(text).encode('ascii', errors='replace').decode('ascii')
            print(s)
        except Exception:
            try:
                print("[LOG] Message contains unprintable chars")
            except:
                pass

# --- MONGO DB CONNECTION ---
mongo_client = None
mongo_db = None
mongo_mode = "not_configured"

MONGO_URI = os.getenv("MONGO_URI")
if not MONGO_URI:
    try:
        # Go up one level to root, then server/.env
        ROOT_DIR_ENV = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        server_env_path = os.path.join(ROOT_DIR_ENV, 'server', '.env')
        if os.path.exists(server_env_path):
            with open(server_env_path, 'r', encoding='utf-8') as f:
                for line in f:
                    if line.strip().startswith('MONGO_URI='):
                        MONGO_URI = line.split('=', 1)[1].strip()
                        break
    except Exception as e:
        print("Failed to read server/.env MONGO_URI:", e)

def _extract_db_name(uri, default="ajay_fruit_mart"):
    try:
        after_scheme = uri.split('//')[-1]
        if '/' in after_scheme:
            path_part = after_scheme.split('/', 1)[1]
            name = path_part.split('?')[0] if '?' in path_part else path_part
            return name or default
    except Exception:
        pass
    return default

try:
    import pymongo
    if MONGO_URI:
        try:
            safe_print("Connecting to configured MongoDB...")
            mongo_client = pymongo.MongoClient(MONGO_URI, serverSelectionTimeoutMS=4000)
            mongo_client.server_info()
            db_name = _extract_db_name(MONGO_URI)
            mongo_db = mongo_client[db_name]
            mongo_mode = "connected"
            safe_print(f"[OK] Connected to MongoDB Database: {db_name}")
        except Exception as atlas_err:
            safe_print(f"[INFO] Primary MongoDB unavailable ({atlas_err}); trying local MongoDB...")
            mongo_client = None
            mongo_db = None

    if mongo_db is None:
        local_uri = os.getenv("LOCAL_MONGO_URI", "mongodb://127.0.0.1:27017/ajay_fruit_mart")
        try:
            mongo_client = pymongo.MongoClient(local_uri, serverSelectionTimeoutMS=2500)
            mongo_client.server_info()
            db_name = _extract_db_name(local_uri)
            mongo_db = mongo_client[db_name]
            mongo_mode = "connected"
            safe_print(f"[OK] Connected to Local MongoDB Database: {db_name}")
        except Exception as local_err:
            safe_print(f"[INFO] Local MongoDB unavailable ({local_err}); using JSON file storage.")
            mongo_db = None
            mongo_mode = "connection_failed" if MONGO_URI else "not_configured"
except ImportError as imp_err:
    safe_print(f"[INFO] pymongo not installed ({imp_err}); using JSON file storage.")
    mongo_db = None
    mongo_mode = "not_configured"


# ─── IMPORT ML ENGINE ───────────────────────────────────────
try:
    from ml_engine import (
        collaborative_filter_recommendations,
        content_based_recommendations,
        market_basket_analysis,
        rfm_segmentation,
        demand_forecast,
        analyze_sentiment,
        analyze_all_feedback,
        generate_inventory_alerts
    )
    ML_AVAILABLE = True
    print("[ML ENGINE] [OK] Machine Learning Engine loaded successfully!")
except ImportError:
    ML_AVAILABLE = False
    print("[ML ENGINE] Using built-in recommendation & forecast engine.")

# ─── SSE (Server-Sent Events) for Real-time Notifications ───
sse_clients = []
sse_lock = threading.Lock()

FALLBACK_RESPONSES = [
    "Hi! I'm Ajay from Ajay Fruit Mart. How can I help you today? 🍎",
    "Our mangoes are very fresh today! Would you like to see them? 🥭",
    "We deliver in 12 minutes within Delhi! 🚀",
    "You can see our full collection on the homepage. Any specific fruit you're looking for?",
    "That sounds delicious! We have the freshest fruits ready for you."
]

# --- CONFIG & GLOBALS ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(BASE_DIR) # Assumes server.py is in backend/
DATA_DIR = os.path.join(BASE_DIR, 'backend_data')

if not os.path.exists(DATA_DIR):
    os.makedirs(DATA_DIR)

# File Paths
PENDING_FILE = os.path.join(DATA_DIR, 'pending_payments.json')
APPROVED_FILE = os.path.join(DATA_DIR, 'approved_payments.json')
USERS_FILE = os.path.join(DATA_DIR, 'users.json')
ORDERS_FILE = os.path.join(DATA_DIR, 'orders.json')
COMPLAINTS_FILE = os.path.join(DATA_DIR, 'complaints.json')
FEEDBACK_FILE = os.path.join(DATA_DIR, 'feedback.json')
RATINGS_FILE = os.path.join(DATA_DIR, 'ratings.json')
ACTIVITIES_FILE = os.path.join(DATA_DIR, 'activities.json')
PRODUCTS_FILE = os.path.join(BASE_DIR, 'product.json')
SETTINGS_FILE = os.path.join(DATA_DIR, 'settings.json')

# In-memory database initialization
pending_verifications = []
approved_verifications = []
users_db = {}
orders_db = []
complaints_db = []
feedback_db = []
ratings_db = []
recent_activities = []
ADMIN_SESSIONS_FILE = os.path.join(DATA_DIR, 'admin_sessions.json')
admin_sessions = []
products_db = []
otp_storage = {}
settings_db = {}

# Load sessions persistently if available
try:
    if os.path.exists(ADMIN_SESSIONS_FILE):
        with open(ADMIN_SESSIONS_FILE, 'r', encoding='utf-8') as f:
            admin_sessions = json.load(f)
except Exception as e:
    admin_sessions = []

from functools import wraps

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if request.method == 'OPTIONS':
            return jsonify({}), 200
        
        token = None
        auth_header = request.headers.get('Authorization')
        if auth_header and auth_header.startswith('Bearer '):
            token = auth_header.split(' ')[1]
        
        if not token and request.is_json:
            token = request.json.get('token')
            
        if not token or token not in admin_sessions:
            logging.warning(f"Unauthorized Admin Access attempt to {request.path}")
            return jsonify({"success": False, "message": "Unauthorized Admin Access"}), 401
            
        return f(*args, **kwargs)
    return decorated


# --- HELPER FUNCTIONS ---

def load_local_json_fallback(filepath, default_value):
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r') as f:
                content = f.read().strip()
                if content:
                    return json.loads(content)
        except Exception:
            pass
    return default_value

def save_local_cache(filepath, data):
    try:
        temp_file = filepath + '.tmp'
        with open(temp_file, 'w') as f:
            json.dump(data, f, indent=4)
        if os.path.exists(filepath):
            os.remove(filepath)
        os.rename(temp_file, filepath)
    except Exception as e:
        print(f"Error saving local cache: {e}")

def safe_load_json(filepath, default_value):
    if mongo_db is not None:
        try:
            # Sync / Read from MongoDB
            if filepath == ORDERS_FILE:
                data = list(mongo_db['orders'].find({}, {'_id': 0}))
                if not data:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        col = mongo_db['orders']
                        for order in local_data:
                            if 'id' in order:
                                col.replace_one({'id': order['id']}, order, upsert=True)
                        data = local_data
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == USERS_FILE:
                data_list = list(mongo_db['users'].find({}, {'_id': 0}))
                if not data_list:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        col = mongo_db['users']
                        for phone, u in local_data.items():
                            col.replace_one({'phone': phone}, u, upsert=True)
                        data_list = list(local_data.values())
                if data_list:
                    data = {u['phone']: u for u in data_list if 'phone' in u}
                    save_local_cache(filepath, data)
                    return data
            elif filepath == PENDING_FILE:
                data = list(mongo_db['pending_payments'].find({}, {'_id': 0}))
                if not data:
                    data = load_local_json_fallback(filepath, default_value)
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == APPROVED_FILE:
                data = list(mongo_db['approved_payments'].find({}, {'_id': 0}))
                if not data:
                    data = load_local_json_fallback(filepath, default_value)
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == COMPLAINTS_FILE:
                data = list(mongo_db['complaints'].find({}, {'_id': 0}))
                if not data:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        col = mongo_db['complaints']
                        for c in local_data:
                            if 'id' in c:
                                col.replace_one({'id': c['id']}, c, upsert=True)
                        data = local_data
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == ACTIVITIES_FILE:
                data = list(mongo_db['activities'].find({}, {'_id': 0}).sort('time', -1).limit(100))
                if not data:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        col = mongo_db['activities']
                        for a in local_data:
                            col.replace_one({
                                'time': a.get('time'),
                                'type': a.get('type'),
                                'user': a.get('user')
                            }, a, upsert=True)
                        data = local_data
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == PRODUCTS_FILE:
                data = list(mongo_db['products'].find({}, {'_id': 0}))
                if not data:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        col = mongo_db['products']
                        for prod in local_data:
                            if 'id' in prod:
                                col.replace_one({'id': prod['id']}, prod, upsert=True)
                        data = local_data
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == SETTINGS_FILE:
                doc = mongo_db['settings'].find_one({'_id': 'global_settings'})
                if doc and 'settings' in doc:
                    data = doc['settings']
                else:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        mongo_db['settings'].replace_one({'_id': 'global_settings'}, {'settings': local_data}, upsert=True)
                        data = local_data
                    else:
                        data = default_value
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == ADMIN_SESSIONS_FILE:
                data_list = list(mongo_db['admin_sessions'].find({}, {'_id': 0}))
                if not data_list:
                    data_list = [{'token': t} for t in load_local_json_fallback(filepath, default_value)]
                    if data_list:
                        col = mongo_db['admin_sessions']
                        for s in data_list:
                            col.replace_one({'token': s['token']}, s, upsert=True)
                if data_list:
                    data = [s['token'] for s in data_list if 'token' in s]
                    save_local_cache(filepath, data)
                    return data
            elif filepath == SUBSCRIPTIONS_FILE:
                data = list(mongo_db['subscriptions'].find({}, {'_id': 0}))
                if not data:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        col = mongo_db['subscriptions']
                        for s in local_data:
                            if 'id' in s:
                                col.replace_one({'id': s['id']}, s, upsert=True)
                        data = local_data
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == FEEDBACK_FILE:
                data = list(mongo_db['feedback'].find({}, {'_id': 0}))
                if not data:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        mongo_db['feedback'].insert_many([dict(x) for x in local_data])
                        data = local_data
                if data:
                    save_local_cache(filepath, data)
                    return data
            elif filepath == RATINGS_FILE:
                data = list(mongo_db['ratings'].find({}, {'_id': 0}))
                if not data:
                    local_data = load_local_json_fallback(filepath, default_value)
                    if local_data:
                        mongo_db['ratings'].insert_many([dict(x) for x in local_data])
                        data = local_data
                if data:
                    save_local_cache(filepath, data)
                    return data
        except Exception as e:
            print(f"Error loading from MongoDB for {filepath}: {e}")
            logging.error(f"Error loading from MongoDB for {filepath}: {e}")

    # Fallback to local files
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r') as f:
                content = f.read().strip()
                if not content: return default_value
                return json.loads(content)
        except Exception as e:
            print(f"Error loading {filepath}: {e}")
            logging.error(f"Error loading {filepath}: {e}")
    return default_value

def save_to_mongo(filepath, data):
    if mongo_db is None:
        return
    try:
        if filepath == ORDERS_FILE:
            col = mongo_db['orders']
            for order in data:
                order_id = order.get('id')
                if order_id:
                    col.replace_one({'id': order_id}, order, upsert=True)
        elif filepath == USERS_FILE:
            col = mongo_db['users']
            for phone, user_info in data.items():
                col.replace_one({'phone': phone}, user_info, upsert=True)
        elif filepath == PENDING_FILE:
            col = mongo_db['pending_payments']
            for pay in data:
                pay_id = pay.get('id')
                if pay_id:
                    col.replace_one({'id': pay_id}, pay, upsert=True)
            current_ids = [p.get('id') for p in data if p.get('id')]
            col.delete_many({'id': {'$nin': current_ids}})
        elif filepath == APPROVED_FILE:
            col = mongo_db['approved_payments']
            for pay in data:
                pay_id = pay.get('id')
                if pay_id:
                    col.replace_one({'id': pay_id}, pay, upsert=True)
        elif filepath == COMPLAINTS_FILE:
            col = mongo_db['complaints']
            for cmp in data:
                cmp_id = cmp.get('id')
                if cmp_id:
                    col.replace_one({'id': cmp_id}, cmp, upsert=True)
        elif filepath == ACTIVITIES_FILE:
            col = mongo_db['activities']
            for act in data:
                col.replace_one({
                    'time': act.get('time'),
                    'type': act.get('type'),
                    'user': act.get('user')
                }, act, upsert=True)
        elif filepath == PRODUCTS_FILE:
            col = mongo_db['products']
            for prod in data:
                prod_id = prod.get('id')
                if prod_id is not None:
                    col.replace_one({'id': prod_id}, prod, upsert=True)
        elif filepath == SETTINGS_FILE:
            col = mongo_db['settings']
            col.replace_one({'_id': 'global_settings'}, {'settings': data}, upsert=True)
        elif filepath == ADMIN_SESSIONS_FILE:
            col = mongo_db['admin_sessions']
            for token in data:
                col.replace_one({'token': token}, {'token': token}, upsert=True)
            col.delete_many({'token': {'$nin': data}})
        elif filepath == SUBSCRIPTIONS_FILE:
            col = mongo_db['subscriptions']
            for s in data:
                s_id = s.get('id')
                if s_id:
                    col.replace_one({'id': s_id}, s, upsert=True)
        elif filepath == FEEDBACK_FILE:
            col = mongo_db['feedback']
            col.delete_many({})
            if data:
                col.insert_many([dict(x) for x in data])
        elif filepath == RATINGS_FILE:
            col = mongo_db['ratings']
            col.delete_many({})
            if data:
                col.insert_many([dict(x) for x in data])
    except Exception as e:
        print(f"Error syncing to MongoDB ({filepath}): {e}")

def safe_save_json(filepath, data):
    try:
        temp_file = filepath + '.tmp'
        with open(temp_file, 'w') as f:
            json.dump(data, f, indent=4)
        if os.path.exists(filepath):
            os.remove(filepath)
        os.rename(temp_file, filepath)
    except Exception as e:
        print(f"Error saving {filepath}: {e}")
        logging.error(f"Error saving {filepath}: {e}")
    
    # Save to MongoDB
    save_to_mongo(filepath, data)

def load_data():
    global pending_verifications, users_db, orders_db, complaints_db, approved_verifications, feedback_db, ratings_db, products_db, recent_activities, settings_db
    
    pending_verifications = safe_load_json(PENDING_FILE, [])
    users_db = safe_load_json(USERS_FILE, {})
    orders_db = safe_load_json(ORDERS_FILE, [])
    approved_verifications = safe_load_json(APPROVED_FILE, [])
    complaints_db = safe_load_json(COMPLAINTS_FILE, [])
    feedback_db = safe_load_json(FEEDBACK_FILE, [])
    ratings_db = safe_load_json(RATINGS_FILE, [])
    recent_activities = safe_load_json(ACTIVITIES_FILE, [])
    products_db = safe_load_json(PRODUCTS_FILE, [])
    settings_db = safe_load_json(SETTINGS_FILE, {'weekend_discount': 5})
    
    # Init products stock if missing
    if products_db:
        for p in products_db:
            if 'in_stock' not in p: p['in_stock'] = True
    
    print("Data loaded successfully.")

# --- LOGGING SETUP ---
logging.basicConfig(filename=os.path.join(DATA_DIR, 'activity.log'), level=logging.INFO, 
                    format='%(asctime)s - %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

app = Flask(__name__, static_folder=ROOT_DIR, static_url_path='')
CORS(app) # Enable CORS for all routes

# Log every request
@app.before_request
def log_request():
    if not request.path.startswith('/assets') and not request.path.endswith('.css') and not request.path.endswith('.js'):
        logging.info(f"Page Visit: {request.remote_addr} accessed {request.path}")

@app.errorhandler(500)
def internal_error(exception):
    logging.error(f"500 Internal Server Error: {exception}\n{traceback.format_exc()}")
    return jsonify({"success": False, "message": "Internal Server Error", "details": str(exception)}), 500

@app.errorhandler(404)
def not_found_error(exception):
    asset_exts = ('.js', '.css', '.png', '.jpg', '.jpeg', '.svg', '.ico', '.map', '.json', '.webp', '.woff2')
    if request.path.startswith('/api/') or request.path.lower().endswith(asset_exts):
        return jsonify({"success": False, "message": "Not found"}), 404
    return send_from_directory(ROOT_DIR, 'index.html') # Single Page App fallbacks

@app.route('/api/health', methods=['GET', 'POST'])
def health_check():
    db_status = mongo_mode if mongo_db is None else "connected"
    return jsonify({
        "success": True,
        "status": "online",
        "database": db_status,
        "message": f"Server is running smoothly 🚀 (Database: {db_status})"
    })

# Enable CORS
@app.after_request
def after_request(response):
    response.headers.add('Access-Control-Allow-Origin', '*')
    response.headers.add('Access-Control-Allow-Headers', 'Content-Type,Authorization')
    response.headers.add('Access-Control-Allow-Methods', 'GET,PUT,POST,DELETE,OPTIONS')
    # Disable caching for EVERYTHING (HTML, CSS, JS) to fix update issues
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.route('/')
def serve_index():
    return send_from_directory(ROOT_DIR, 'index.html')


def calculate_dynamic_price(product):
    base_price = product.get('price', 0)
    
    # 1. Time-based Pricing (Happy Hour / Clearance)
    hour = datetime.now().hour
    if hour >= 20: # After 8 PM
        base_price *= 0.95 # 5% Discount
    elif hour >= 8 and hour <= 10: # Morning Rush
        base_price *= 1.05 # 5% Surge
        
    # 2. Seasonality (Mangoes in Summer)
    if 'Mango' in product.get('name', ''):
        month = datetime.now().month
        if 4 <= month <= 7: # April-July
            base_price *= 1.10 # High Demand
            
    # 3. Market Volatility (Random adjustment for "Live" feel)
    volatility = random.uniform(0.98, 1.02) # +/- 2%
    
    return int(base_price * volatility)

@app.route('/api/products')
def api_products():
    try:
        # Reload products if empty
        global products_db
        if not products_db:
            products_db = safe_load_json(PRODUCTS_FILE, [])
            
        # Apply AI Dynamic Pricing
        enriched_products = []
        for p in products_db:
            p_copy = p.copy()
            p_copy['original_base_price'] = p_copy['price']
            p_copy['price'] = calculate_dynamic_price(p_copy)
            p_copy['is_dynamic'] = True
            enriched_products.append(p_copy)
            
        return jsonify(enriched_products)
    except Exception as e:
        logging.error(f"Dynamic Products Error: {e}")
        return jsonify([]), 500

@app.route('/api/verify-payment', methods=['POST', 'OPTIONS'])
def api_verify_payment():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json or {}
        req_id = f"PAY-{int(datetime.now().timestamp() * 1000)}"
        
        request_entry = {
           "id": req_id,
           "user": data.get('user', 'Unknown'),
           "amount": data.get('amount', 0),
           "type": data.get('type', 'order'),
           "metadata": data.get('metadata', {}),
           "timestamp": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
           "status": "pending"
        }
        pending_verifications.append(request_entry)
        safe_save_json(PENDING_FILE, pending_verifications)
        
        logging.info(f"Payment Verification Requested: {req_id} by {request_entry['user']}")
        return jsonify({"success": True, "req_id": req_id})
    except Exception as e:
        logging.error(f"Verify Payment Error: {e}\n{traceback.format_exc()}")
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/check-payment-status')
def api_check_payment_status():
    try:
        req_id = request.args.get('req_id')
        
        # Check pending
        for req in pending_verifications:
            if req['id'] == req_id:
                return jsonify({"status": "pending"})
                
        # Check approved
        for req in approved_verifications:
            if req['id'] == req_id:
                return jsonify({"status": "approved"})
                
        # Reload checks from file just in case memory is stale
        disk_approved = safe_load_json(APPROVED_FILE, [])
        for req in disk_approved:
            if req['id'] == req_id:
                return jsonify({"status": "approved"})

        logging.warning(f"Check Payment 404: {req_id} not found in pending/approved")
        return jsonify({"status": "not_found"}), 404
    except Exception as e:
        logging.error(f"Check Status Error: {e}")
        return jsonify({"status": "error"}), 500

@app.route('/api/admin/pending-payments')
@admin_required
def api_pending_payments():
    return jsonify(pending_verifications)

@app.route('/api/admin/approve-payment', methods=['POST', 'OPTIONS'])
@admin_required
def api_approve_payment():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    data = request.json or {}
    req_id = data.get('req_id')
    
    global pending_verifications, approved_verifications
    for req in pending_verifications:
        if req['id'] == req_id:
            req['status'] = 'approved'
            approved_verifications.append(req)
            pending_verifications = [r for r in pending_verifications if r['id'] != req_id]
            
            safe_save_json(PENDING_FILE, pending_verifications)
            safe_save_json(APPROVED_FILE, approved_verifications)

            if req.get('type') == 'subscription' and isinstance(req.get('metadata'), dict):
                plan = req['metadata'].get('plan')
                u_info = req.get('user')
                u_phone = u_info.get('phone') if isinstance(u_info, dict) else None
                u_name = u_info.get('name') if isinstance(u_info, dict) else str(u_info or '')
                sub_obj = {
                    "plan": plan,
                    "startDate": datetime.now().strftime('%Y-%m-%d'),
                    "status": "active"
                }
                if u_phone and u_phone in users_db:
                    users_db[u_phone]['subscription'] = sub_obj
                    safe_save_json(USERS_FILE, users_db)
                elif u_name:
                    for ph, u in users_db.items():
                        if u.get('name') == u_name:
                            u['subscription'] = sub_obj
                            safe_save_json(USERS_FILE, users_db)
                            break
            
            logging.info(f"Payment Approved: {req_id}")
            return jsonify({"success": True})
            
    return jsonify({"success": False, "message": "Request not found"}), 404

# --- OTP SYSTEM ---
import random
import requests

def generate_otp():
    return str(random.randint(100000, 999999))

@app.route('/api/send-otp', methods=['POST', 'OPTIONS'])
def api_send_otp():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json
        phone = data.get('phone')
        
        # Basic validation
        if not phone or len(phone) < 10:
             return jsonify({"success": False, "message": "Invalid phone number"}), 400

        otp = generate_otp()
        otp_storage[phone] = otp
        
        # 1. LOG TO CONSOLE (Always for debugging)
        print(f"\n[OTP SYSTEM] GENERATED OTP FOR {phone}: {otp}\n")
        logging.info(f"OTP Generated for {phone}: {otp}")
        
        # 2. SEND VIA SMS (Fast2SMS or Twilio)
        fast2sms_key = os.getenv("FAST2SMS_API_KEY")
        twilio_sid = os.getenv("TWILIO_ACCOUNT_SID")
        twilio_token = os.getenv("TWILIO_AUTH_TOKEN")
        twilio_phone = os.getenv("TWILIO_PHONE")

        sms_sent = False
        
        # OPTION A: FAST2SMS (Preferred for India)
        if fast2sms_key and fast2sms_key.strip():
            url = "https://www.fast2sms.com/dev/bulkV2"
            # Using 'q' (Quick SMS) route to bypass strict 'OTP' route verification for Dev accounts
            # Note: 'flash=0' means normal SMS, not flash SMS.
            payload = f"message=Your Fruit Shop Verification Code is: {otp}&language=english&route=q&numbers={phone}"
            
            headers = {
                'authorization': fast2sms_key.strip(),
                'Content-Type': "application/x-www-form-urlencoded",
                'Cache-Control': "no-cache",
            }
            try:
                response = requests.request("POST", url, data=payload, headers=headers)
                logging.info(f"Fast2SMS Response: {response.text}")
                
                # Parse Response
                try:
                    resp_json = response.json()
                except:
                    resp_json = {}

                # Check for success (return: true) or status_code 200
                if '"return":true' in response.text or response.status_code == 200:
                   sms_sent = True
                else:
                    error_msg = resp_json.get('message', 'Unknown SMS API Error')
                    logging.warning(f"Fast2SMS Error: {error_msg}")
            except Exception as f2s_err:
                logging.error(f"Fast2SMS Failed: {f2s_err}")
                error_msg = str(f2s_err)

        # OPTION B: TWILIO (Fallback/International)
        elif twilio_sid and twilio_token and twilio_phone:
            try:
                # Add country code if missing (Assuming India +91 for 10 digits)
                to_number = f"+91{phone}" if len(phone) == 10 and not phone.startswith('+') else phone
                
                url = f"https://api.twilio.com/2010-04-01/Accounts/{twilio_sid}/Messages.json"
                payload = {
                    "From": twilio_phone,
                    "To": to_number,
                    "Body": f"Your Fruit Shop Verification Code is: {otp}"
                }
                response = requests.post(url, data=payload, auth=(twilio_sid, twilio_token))
                logging.info(f"Twilio Response: {response.text}")
                if response.status_code in [200, 201]:
                    sms_sent = True
                else:
                     error_msg = "Twilio Error: " + response.text
            except Exception as tw_err:
                logging.error(f"Twilio Failed: {tw_err}")
                error_msg = str(tw_err)

        if sms_sent:
            return jsonify({"success": True, "message": "OTP sent via SMS"})
        else:
            logging.warning("SMS Provider Failed. Falling back to Dev Mode.")
            return jsonify({
                "success": True, 
                "message": f"SMS Failed ({error_msg}). using Dev Mode.", 
                "debug_otp": otp
            })

    except Exception as e:
        logging.error(f"Send OTP Error: {e}")
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/verify-otp', methods=['POST', 'OPTIONS'])
def api_verify_otp():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json
        phone = data.get('phone')
        user_otp = data.get('otp')
        
        if phone in otp_storage and otp_storage[phone] == user_otp:
            del otp_storage[phone] # One-time use
            return jsonify({"success": True})
        
        return jsonify({"success": False, "message": "Invalid OTP"}), 400
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/user')
def api_get_user():
    phone = request.args.get('phone')
    if phone in users_db:
        return jsonify({"found": True, "user": users_db[phone]})
    return jsonify({"found": False})

@app.route('/api/login', methods=['POST', 'OPTIONS'])
def api_login():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    data = request.json
    username = data.get('name', 'Anonymous')
    phone = data.get('phone', 'Unknown')
    address = data.get('address', 'Unknown')
    email = data.get('email', 'No email provided')
    
    if phone != 'Unknown':
        users_db[phone] = {
            "name": username,
            "phone": phone,
            "address": address,
            "email": email,
            "last_login": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            "is_banned": users_db[phone].get("is_banned", False) if phone in users_db else False
        }
        
        if users_db[phone].get("is_banned", False):
             return jsonify({"success": False, "error": "Account suspended"}), 403
             
        safe_save_json(USERS_FILE, users_db)

    # Convert user object details to string for safe logging
    user_str = f"{username}"
    
    recent_activities.insert(0, {
        "time": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        "type": "login",
        "user": user_str,
        "details": f"Logged in from {request.remote_addr}"
    })
    safe_save_json(ACTIVITIES_FILE, recent_activities)
    
    logging.info(f"USER LOGIN: {username} ({phone})")
    
    return jsonify({"success": True, "user": data})

@app.route('/api/order', methods=['POST', 'OPTIONS'])
def api_order_post():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json or {}
        user = data.get('user', {})
        cart = data.get('cart', [])
        total = data.get('total', 0)
        payment = data.get('payment', 'Unknown')
        delivery_type = data.get('deliveryType', 'DELIVERY')
        
        items_str = ", ".join([f"{item['name']} x{item.get('qty', 1)}" for item in cart])
        
        new_order = {
            "id": f"ORD-{int(datetime.now().timestamp() * 1000)}",
            "time": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            "name": user.get('name'),
            "phone": user.get('phone'),
            "address": "Take Away (Self Pickup)" if delivery_type == 'TAKEAWAY' else user.get('address'),
            "deliveryType": delivery_type,
            "total": total,
            "payment": payment,
            "items": items_str,
            "cart_details": cart,
            "delivery_status": "Processing",
            "payment_status": "Pending" if payment == "COD" else "Paid",
            "trackingCoords": []
        }
        orders_db.append(new_order)
        safe_save_json(ORDERS_FILE, orders_db)
        
        logging.info(f"USER ORDER: {new_order['id']} by {user.get('name')}")
        return jsonify({"success": True, "order_id": new_order['id']})
    except Exception as e:
        logging.error(f"Order Error: {e}")
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/orders')
def api_orders_get():
    user_phone = request.args.get('phone')
    if user_phone:
        user_orders = [o for o in orders_db if o.get('phone') == user_phone]
        return jsonify(user_orders[::-1])
    return jsonify(orders_db[::-1])

@app.route('/api/all-orders')
def api_all_orders():
    """Endpoint for AI recommendation system - returns all orders for collaborative filtering"""
    try:
        # Return all orders (anonymized for privacy)
        anonymized_orders = []
        for order in orders_db:
            anonymized_orders.append({
                'id': order.get('id'),
                'items': order.get('items', ''),
                'total': order.get('total', 0),
                'time': order.get('time', '')
            })
        return jsonify(anonymized_orders)
    except Exception as e:
        logging.error(f"Error in all-orders endpoint: {e}")
        return jsonify([]), 500

@app.route('/api/admin/login', methods=['POST', 'OPTIONS'])
def api_admin_login():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    data = request.json
    password = data.get('password')
    
    logging.info(f"Admin Login Attempt with password: {password}")
    
    if password == 'admin123':
        token = f"ADM-{int(datetime.now().timestamp() * 1000)}"
        admin_sessions.append(token)
        safe_save_json(ADMIN_SESSIONS_FILE, admin_sessions)
        return jsonify({"success": True, "token": token})
    else:
        return jsonify({"success": False, "message": "Invalid Password"}), 401

@app.route('/api/admin/verify', methods=['POST', 'OPTIONS'])
def api_admin_verify():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    token = request.json.get('token')
    if token in admin_sessions:
        return jsonify({"success": True})
        
    return jsonify({"success": False}), 401


@app.route('/api/admin/stats')
@admin_required
def api_admin_stats():
    try:
        total_orders = len(orders_db)
        total_revenue = sum([float(o.get('total', 0)) for o in orders_db if o.get('delivery_status') != 'Cancelled'])
        pending_orders = len([o for o in orders_db if o.get('delivery_status') == 'Processing'])
        total_users = len(users_db)
        
        return jsonify({
            "totalOrders": total_orders,
            "totalRevenue": total_revenue,
            "pendingOrders": pending_orders,
            "totalUsers": total_users
        })
    except Exception as e:
        logging.error(f"Stats Error: {e}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/activities')
@admin_required
def api_activity():
    return jsonify(recent_activities)

@app.route('/api/clear-activities', methods=['POST', 'OPTIONS'])
@admin_required
def api_clear_activity():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    global recent_activities
    recent_activities = []
    safe_save_json(ACTIVITIES_FILE, recent_activities)
    return jsonify({"success": True})

# --- OTHER ADMIN ROUTES (Simplified) ---
@app.route('/api/admin/users')
@admin_required
def api_admin_users():
    return jsonify(list(users_db.values()))

@app.route('/api/admin/update-order', methods=['POST', 'OPTIONS'])
@admin_required
def api_admin_update_order():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    data = request.json
    order_id = data.get('order_id')
    status_type = data.get('type')
    new_value = data.get('value')
    
    for order in orders_db:
        if order['id'] == order_id:
            if status_type in ['delivery', 'delivery_status']: order['delivery_status'] = new_value
            elif status_type in ['payment', 'payment_status']: order['payment_status'] = new_value
            safe_save_json(ORDERS_FILE, orders_db)
            return jsonify({"success": True})
    return jsonify({"success": False}), 404

@app.route('/api/admin/ban-user', methods=['POST', 'OPTIONS'])
@admin_required
def api_admin_ban_user():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    data = request.json
    phone = data.get('phone')
    action = data.get('action') 
    
    if phone in users_db:
        users_db[phone]['is_banned'] = (action == 'ban')
        safe_save_json(USERS_FILE, users_db)
        return jsonify({"success": True})
    return jsonify({"success": False}), 404

@app.route('/api/admin/resolve-complaint', methods=['POST', 'OPTIONS'])
@admin_required
def api_admin_resolve_complaint():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    data = request.json
    try:
        cmp_id = data.get('id')
        reply = data.get('reply')
        for c in complaints_db:
            if c['id'] == cmp_id:
                c['status'] = 'Resolved'
                c['admin_reply'] = reply
                safe_save_json(COMPLAINTS_FILE, complaints_db)
                return jsonify({"success": True})
        return jsonify({"success": False}), 404
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/admin/complaints')
@admin_required
def api_admin_complaints():
    return jsonify(complaints_db[::-1])


@app.route('/api/complaint', methods=['GET', 'POST', 'OPTIONS'])
def api_complaint():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    if request.method == 'GET':
        phone = request.args.get('phone')
        user_complaints = [c for c in complaints_db if c.get('phone') == phone]
        return jsonify(user_complaints)
        
    data = request.json
    complaint = {
        "id": f"CMP-{int(datetime.now().timestamp() * 1000)}",
        "time": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        "order_id": data.get('order_id'),
        "type": data.get('type'),
        "desc": data.get('description'),
        "phone": data.get('user_phone'),
        "status": "Open", 
        "admin_reply": ""
    }
    complaints_db.append(complaint)
    safe_save_json(COMPLAINTS_FILE, complaints_db)
    return jsonify({"success": True})

@app.route('/api/admin/add-product', methods=['POST', 'OPTIONS'])
@admin_required
def api_add_product():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json
        new_id = max([p['id'] for p in products_db]) + 1 if products_db else 101
        new_product = {
            "id": new_id,
            "name": data.get('name'),
            "price": int(data.get('price', 0)),
            "category": data.get('category', 'Fruits'),
            "subCategory": "Normal",
            "color": data.get('color', '#FF8C00'),
            "description": data.get('description', ''),
            "rating": 5.0,
            "in_stock": True
        }
        if 'originalPrice' in data and data['originalPrice']:
            new_product['originalPrice'] = int(data['originalPrice'])
            
        products_db.append(new_product)
        safe_save_json(PRODUCTS_FILE, products_db)
        return jsonify({"success": True, "product": new_product})
    except Exception as e:
        logging.error(f"Add Product Error: {e}")
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/admin/update-price', methods=['POST', 'OPTIONS'])
@admin_required
def api_update_price():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json
        prod_id = int(data.get('id'))
        new_price = int(data.get('price'))
        for p in products_db:
            if p['id'] == prod_id:
                p['price'] = new_price
                safe_save_json(PRODUCTS_FILE, products_db)
                return jsonify({"success": True})
        return jsonify({"success": False, "message": "Not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/admin/update-original-price', methods=['POST', 'OPTIONS'])
@admin_required
def api_update_original_price():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json
        prod_id = int(data.get('id'))
        original_price = data.get('originalPrice')
        for p in products_db:
            if p['id'] == prod_id:
                if original_price: p['originalPrice'] = int(original_price)
                elif 'originalPrice' in p: del p['originalPrice']
                safe_save_json(PRODUCTS_FILE, products_db)
                return jsonify({"success": True})
        return jsonify({"success": False, "message": "Not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/admin/toggle-stock', methods=['POST', 'OPTIONS'])
@admin_required
def api_toggle_stock():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json
        prod_id = int(data.get('id'))
        for p in products_db:
            if p['id'] == prod_id:
                p['in_stock'] = not p.get('in_stock', True)
                safe_save_json(PRODUCTS_FILE, products_db)
                return jsonify({"success": True, "in_stock": p['in_stock']})
        return jsonify({"success": False}), 404
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/settings', methods=['GET', 'POST', 'OPTIONS'])
def handle_settings():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    if request.method == 'POST':
        # Authorize admin for settings POST
        token = None
        auth_header = request.headers.get('Authorization')
        if auth_header and auth_header.startswith('Bearer '):
            token = auth_header.split(' ')[1]
        if not token and request.is_json:
            token = request.json.get('token')
        if not token or token not in admin_sessions:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        
        try:
            data = request.json
            settings_db.update(data)
            safe_save_json(SETTINGS_FILE, settings_db)
            return jsonify({"success": True, "settings": settings_db})
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500
    return jsonify(settings_db)
    
@app.route('/api/ai-chat', methods=['POST', 'OPTIONS'])
def ai_chat():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
        
    try:
        safe_print("=== AI CHAT REQUEST RECEIVED ===")
        # Check if request has JSON
        if not request.is_json:
            safe_print("Error: Request missing JSON")
            return jsonify({"success": False, "message": "Missing JSON body"}), 400

        data = request.json
        safe_print(f"Request data: {repr(data)}")
        
        prompt = data.get('prompt')
        history = data.get('history', [])
        
        safe_print(f"Prompt: {repr(prompt)}")
        
        api_key = os.getenv("GEMINI_API_KEY")
        
        # Prepare Context (Feed ALL product data to AI)
        all_products_info = []
        for p in products_db:
            if isinstance(p, dict) and 'name' in p and 'price' in p:
                all_products_info.append(f"{p['name']}: ₹{p['price']}/{p.get('unit', 'kg')}")
        
        product_context = "\n".join(all_products_info)
        
        system_instruction = f"""
        You are 'Ajay', the AI assistant for 'Ajay Fruit Mart', Delhi.
        You know EVERYTHING about our shop and products. 
        Delivery: 12-minute express delivery.
        
        FULL PRODUCT LIST & PRICES:
        {product_context}
        
        Policies: 100% Refund for damage (via Order History > Help). Cancellations allowed if not 'Out for Delivery'.
        Rules: Be helpful, brief, and romantic/friendly.
        """

        # --- MULTI-MODEL FAILOVER SYSTEM ---
        models_to_try = [
            "gemini-2.0-flash", 
            "gemini-1.5-flash",
            "gemini-1.5-pro",
            "gemini-pro"
        ]
        
        ai_response = None
        last_error = "No models reached"
        
        for model_name in models_to_try:
            try:
                safe_print(f"Trying Gemini Model: {model_name}")
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
                
                payload = {
                    "contents": [{
                        "parts": [{"text": f"{system_instruction}\n\nUser Question: {prompt}\nAjay:"}]
                    }],
                    "generationConfig": {
                        "temperature": 0.7,
                        "topP": 0.8,
                        "topK": 40
                    }
                }
                
                r = requests.post(url, headers={'Content-Type': 'application/json'}, json=payload, timeout=12)
                
                if r.status_code == 200:
                    result = r.json()
                    ai_response = result['candidates'][0]['content']['parts'][0]['text']
                    safe_print(f"Success with {model_name}!")
                    break
                else:
                    last_error = f"{model_name} failed (HTTP {r.status_code})"
                    safe_print(last_error)
                    continue
                    
            except Exception as model_err:
                last_error = f"Error with {model_name}: {repr(model_err)}"
                safe_print(last_error)
                continue

        if ai_response:
            logging.info(f"AI CHAT SUCCESS: Prompt: {prompt} | Response: {ai_response[:100]}...")
            return jsonify({
                "success": True, 
                "response": ai_response.replace('*', '').strip(),
                "source": "gemini_failover"
            })
            
        # --- ZOMATO/SWIGGY STYLE ULTIMATE BRAIN (V3 - RANDOMIZED) ---
        safe_print(f"Executing Smart Intelligence for: {prompt}")


        
        lower_prompt = str(prompt or "").lower()
        
        # 1. Dietary Categories
        high_vitamin = [p['name'] for p in products_db if any(x in p['name'].lower() for x in ['orange', 'kiwi', 'lemon', 'papaya', 'amla'])]
        sugar_free = [p['name'] for p in products_db if any(x in p['name'].lower() for x in ['apple', 'berry', 'strawberry', 'pear'])]
        hot_deals = sorted(products_db, key=lambda x: x['price'])[:3]

        # 2. Match Products
        found_products = [p for p in products_db if p['name'].lower() in lower_prompt]
        
        # 3. Randomized Logic
        if found_products:
             p = found_products[0]
             if any(x in lower_prompt for x in ['price', 'how much', 'cost', 'rate']):
                  price_templates = [
                      f"Fresh {p['name']} is available at ₹{p['price']}/{p.get('unit', 'kg')}. We have a 4.8★ rating for this! Would you like to add it? 🛒",
                      f"You can get our premium {p['name']} for just ₹{p['price']}. It's one of our best-sellers today! 🔥",
                      f"The current rate for {p['name']} is ₹{p['price']} per {p.get('unit', 'kg')}. It's direct from the farm! 🚜✨",
                      f"For the finest {p['name']}, it's ₹{p['price']}. It's extraordinarily juicy today! 🍎💖"
                  ]
                  response = random.choice(price_templates)
             elif any(x in lower_prompt for x in ['health', 'benefit', 'good', 'why']):
                  health_templates = [
                      f"Excellent choice! {p['name']} is packed with nutrition and energy. Great for your daily diet! 🥦⚡",
                      f"{p['name']} is a superfood! It boosts immunity and keeps you active all day. 🏃‍♂️🔥",
                      f"Doctors recommend {p['name']} for its high vitamin content. And we deliver the freshest ones in Delhi! 🩺📦"
                  ]
                  response = random.choice(health_templates)
             else:
                  response = f"The {p['name']} we have in stock is perfect right now! Price: ₹{p['price']}. Ready for 12-min delivery! 🚀🔥"
        
        elif any(x in lower_prompt for x in ['vitamin', 'immunity', 'energy']):
             response = f"Boost your health! I recommend {', '.join(high_vitamin[:3])}. These are Delhi's freshest! 🥝🔋"
             
        elif any(x in lower_prompt for x in ['sugar', 'diabetes', 'diet']):
             response = f"For a healthy diet, try {', '.join(sugar_free[:3])}. Low GI and highly recommended! 🥗🍎"
             
        elif any(x in lower_prompt for x in ['deal', 'offer', 'offer', 'cheap']):
             response = f"Today's Deal: {hot_deals[0]['name']} at just ₹{hot_deals[0]['price']}! Plus, use code WELCOME50 for extra savings! 🏷️💰"
             
        elif any(x in lower_prompt for x in ['track', 'status', 'where']):
             response = "Live tracking is active! Go to 'Profile' -> 'Order History' -> 'Track Order'. Our rider is on the way! 🛵📍"
             
        elif any(x in lower_prompt for x in ['best', 'top', 'popular', 'recommend']):
             response = f"Delhi is loving our {', '.join([p['name'] for p in products_db[:3]])} this week! 📈🔥"
             
        elif any(x in lower_prompt for x in ['delivery', 'fast', 'time']):
             response = "We are the fastest in the city! 🚀 12-minute delivery from Ajay Fruit Mart. No delays, just fresh fruits! 🚚💨"
             
        elif any(x in lower_prompt for x in ['hello', 'hi', 'hey', 'ajay']):
             response = "Hey there! Ajay here. Ready for some fresh fruits in 12 minutes? What can I get you? 🥭🍎"

        elif any(x in lower_prompt for x in ['romantic', 'love', 'girlfriend']):
             response = "Love is sweet! ❤️ Gift your special one our premium Fruit Basket. Use code ROMANCE10 for 10% off! 🍓🎁"

        else:
             response = f"I'm Ajay! Ask me about fruit prices (like Mangoes at ₹200), track your order, or check health tips. Trending: {products_db[0]['name']}! 😊"

        # Try Real AI first, if quota remains, otherwise give this smart response
        if ai_response:
            return jsonify({"success": True, "response": ai_response.replace('*', '').strip(), "source": "gemini_failover"})
        else:
            return jsonify({"success": True, "response": response, "source": "shop_intelligence_v3"})

    except Exception as e:
        safe_print(f"CRITICAL SYSTEM ERROR: {repr(e)}")
        safe_print(traceback.format_exc())
        return jsonify({
            "success": True, 
            "response": "Hello! I'm Ajay. How can I help you find the best fruits? 🍎", 
            "source": "critical_emergency_fallback"
        })

# --- SAFE DATA LOADING ---
def init_critical_files():
    # Ensure all DB files exist with valid JSON
    files = {
        PENDING_FILE: [], APPROVED_FILE: [], USERS_FILE: {}, 
        ORDERS_FILE: [], COMPLAINTS_FILE: [], FEEDBACK_FILE: [], 
        RATINGS_FILE: [], ACTIVITIES_FILE: [], PRODUCTS_FILE: [], 
        SETTINGS_FILE: {'weekend_discount': 5}
    }
    for fpath, default_val in files.items():
        if not os.path.exists(fpath):
            safe_save_json(fpath, default_val)
        else:
            # Validate JSON content
            try:
                with open(fpath, 'r') as f:
                    content = f.read().strip()
                    if not content: raise ValueError("Empty file")
                    json.loads(content)
            except:
                logging.error(f"Corrupted file found: {fpath}. Resetting.")
                safe_save_json(fpath, default_val)

init_critical_files()

# --- ADMIN ENDPOINTS ---
@app.route('/api/admin/clear-activity', methods=['POST'])
@admin_required
def clear_activity():
    global recent_activities
    recent_activities = []
    safe_save_json(ACTIVITIES_FILE, [])
    return jsonify({"success": True})

# --- ANALYTICS ENDPOINTS ---
@app.route('/api/admin/analytics', methods=['GET'])
@admin_required
def get_analytics():
    # Category Sales
    category_sales = {}
    for o in orders_db:
        for item_str in o.get('items', '').split(','):
             # Very basic parsing, ideally we use 'fullItems'
             pass
    
    # Better: Use fullItems if available in recent orders
    # Mocking Data for Charts
    categories = {"Fruits": 0, "Vegetables": 0, "Exotic": 0, "Seasonal": 0}
    for p in products_db:
        # Simulate sales based on product popularity (rating)
        sales_mock = int(p.get('rating', 3) * random.randint(10, 50))
        cat = p.get('category', 'Fruits')
        categories[cat] = categories.get(cat, 0) + sales_mock
        
    top_products = sorted(products_db, key=lambda x: x.get('rating', 0), reverse=True)[:5]
    top_products_data = [{"name": p['name'], "sales": int(p['rating']*20)} for p in top_products]

    return jsonify({
        "success": True,
        "category_sales": categories,
        "top_products": top_products_data
    })

# --- RECOMMENDATION ENGINE ---
@app.route('/api/recommendations', methods=['GET'])
def get_recommendations():
    # Simple Content-Based Filtering Mock
    # 1. Trending (High Rating)
    trending = sorted(products_db, key=lambda x: x.get('rating', 0), reverse=True)[:4]
    
    # 2. "Because you viewed..." (Random for now, or based on Category)
    # In real app, we'd use User History from JWT
    suggestions = random.sample(products_db, min(4, len(products_db)))
    
    return jsonify({
        "success": True,
        "trending": trending,
        "foryou": suggestions
    })

# --- SUBSCRIPTION MODEL ---
SUBSCRIPTIONS_FILE = os.path.join(DATA_DIR, 'subscriptions.json')
if not os.path.exists(SUBSCRIPTIONS_FILE): safe_save_json(SUBSCRIPTIONS_FILE, [])

@app.route('/api/subscribe', methods=['POST'])
def subscribe():
    try:
        data = request.json
        # Generate Sub ID
        sub_id = f"SUB-{random.randint(10000,99999)}"
        new_sub = {
            "id": sub_id,
            "user": data.get('user'),
            "plan": data.get('plan'), # 'Weekly-Box', 'Daily-Milk'
            "price": data.get('price'),
            "status": "Active",
            "start_date": datetime.now().strftime('%Y-%m-%d')
        }
        
        subs = safe_load_json(SUBSCRIPTIONS_FILE, [])
        subs.append(new_sub)
        safe_save_json(SUBSCRIPTIONS_FILE, subs)
        
        return jsonify({"success": True, "sub_id": sub_id})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/admin/delete-product', methods=['POST'])
@admin_required
def delete_product():
    data = request.json
    pid = data.get('id')
    global products_db
    products_db = [p for p in products_db if p['id'] != pid]
    safe_save_json(PRODUCTS_FILE, products_db)
    return jsonify({"success": True})


# Global error handler to prevent HTML errors
@app.errorhandler(500)
def internal_error(error):
    safe_print(f"500 Error caught: {repr(error)}")
    return jsonify({"success": False, "message": "Server encountered an error. Please try again."}), 500

@app.route('/admin')
def serve_admin():
    return send_from_directory(ROOT_DIR, 'admin.html')

@app.route('/<path:path>')
def serve_static(path):
    return send_from_directory(ROOT_DIR, path)

# --- STARTUP ---
load_data()


@app.route('/api/detect-freshness', methods=['POST'])
def api_detect_freshness():
    try:
        # returns JSON: { score: 95, label: "Fresh", details: "..." }
        # Real impl would use OpenCV/TensorFlow on uploaded image
        
        # Simulate Analysis
        score = random.randint(70, 99)
        label = "Premium Fresh" if score > 90 else "Good" if score > 75 else "Average"
        
        return jsonify({
            "success": True,
            "score": score,
            "label": label,
            "details": f"AI Scan completed. Surface texture analysis indicates {score}% freshness."
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/api/demand-forecast', methods=['GET'])
@app.route('/api/admin/demand-forecast', methods=['GET'])
def api_demand_forecast():
    # Returns simulated sales forecast for Admin Dashboard
    forecast = []
    today = datetime.now()
    for i in range(7): # Next 7 days
        day = (today.timestamp() + (i * 86400))
        date_str = datetime.fromtimestamp(day).strftime('%a')
        predicted_sales = random.randint(20, 50)
        forecast.append({"day": date_str, "sales": predicted_sales})
        
    return jsonify({"success": True, "forecast": forecast})


# --- ADDITIONAL FRONTEND COMPATIBILITY ENDPOINTS ---
@app.route('/api/log-activity', methods=['POST', 'OPTIONS'])
def api_log_activity():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json or {}
        entry = {
            "time": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            "type": data.get('type', 'activity'),
            "user": data.get('user', 'Guest'),
            "details": data.get('details', '')
        }
        recent_activities.insert(0, entry)
        if len(recent_activities) > 200:
            del recent_activities[200:]
        safe_save_json(ACTIVITIES_FILE, recent_activities)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route('/api/cancel-order', methods=['POST', 'OPTIONS'])
def api_cancel_order():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json or {}
        order_id = data.get('order_id')
        for order in orders_db:
            if order.get('id') == order_id or order.get('orderId') == order_id:
                order['delivery_status'] = 'Cancelled'
                safe_save_json(ORDERS_FILE, orders_db)
                return jsonify({"success": True})
        return jsonify({"success": False, "message": "Order not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route('/api/feedback', methods=['POST', 'OPTIONS'])
def api_feedback():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json or {}
        entry = {
            "user": data.get('user', 'Anonymous'),
            "rating": data.get('rating', 5),
            "comment": data.get('comment', ''),
            "time": datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }
        feedback_db.append(entry)
        safe_save_json(FEEDBACK_FILE, feedback_db)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route('/api/rate', methods=['POST', 'OPTIONS'])
def api_rate():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json or {}
        prod_id = data.get('product_id')
        rating_val = float(data.get('rating', 5))
        entry = {
            "product_id": prod_id,
            "rating": rating_val,
            "user": data.get('user', 'Anonymous'),
            "time": datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }
        ratings_db.append(entry)
        safe_save_json(RATINGS_FILE, ratings_db)

        for p in products_db:
            if str(p.get('id')) == str(prod_id) or p.get('name') == prod_id:
                count = int(p.get('reviewCount', 0)) + 1
                old_r = float(p.get('rating', 4.5))
                p['rating'] = round(((old_r * (count - 1)) + rating_val) / count, 1)
                p['reviewCount'] = count
                safe_save_json(PRODUCTS_FILE, products_db)
                break

        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route('/api/ratings', methods=['GET'])
def api_ratings():
    return jsonify(ratings_db)


@app.route('/api/admin/ratings', methods=['GET'])
@admin_required
def api_admin_ratings():
    return jsonify(ratings_db[::-1])


@app.route('/api/admin/orders', methods=['GET'])
@admin_required
def api_admin_orders():
    return jsonify(orders_db[::-1])


@app.route('/api/subscribe/cancel', methods=['POST', 'OPTIONS'])
def api_subscribe_cancel():
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json or {}
        user_name = data.get('user')
        for ph, u in users_db.items():
            if u.get('name') == user_name or ph == user_name:
                u['subscription'] = None
                safe_save_json(USERS_FILE, users_db)
                break
        return jsonify({"success": True, "subscription": None})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route('/api/order/<order_id>/tracking', methods=['GET'])
def api_order_tracking(order_id):
    for order in orders_db:
        if order.get('id') == order_id or order.get('orderId') == order_id:
            return jsonify({
                "success": True,
                "status": order.get('delivery_status', 'Processing'),
                "trackingCoords": order.get('trackingCoords', [])
            })
    return jsonify({"success": True, "status": "Processing", "trackingCoords": []})


@app.route('/api/order/<order_id>/location', methods=['POST', 'OPTIONS'])
def api_order_location(order_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200
    try:
        data = request.json or {}
        lat = data.get('lat')
        lng = data.get('lng')
        if lat is None or lng is None:
            return jsonify({"success": False, "message": "Latitude and Longitude are required"}), 400
        for order in orders_db:
            if order.get('id') == order_id or order.get('orderId') == order_id:
                coords = order.setdefault('trackingCoords', [])
                coords.append({
                    "lat": float(lat),
                    "lng": float(lng),
                    "timestamp": datetime.now().isoformat()
                })
                safe_save_json(ORDERS_FILE, orders_db)
                return jsonify({"success": True, "trackingCoords": coords})
        return jsonify({"success": False, "message": "Order not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug_mode = os.environ.get('FLASK_DEBUG', 'False').lower() == 'true'
    safe_print(f"Starting server on port {port}")
    app.run(host='0.0.0.0', port=port, debug=debug_mode)
