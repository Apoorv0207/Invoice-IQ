import os
from dotenv import load_dotenv

load_dotenv()

# ─── Gemini ───────────────────────────────────────────────
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# gemini-2.5-flash was shut down 1 Dec 2026 (Google now routes it here), so name
# the model that actually runs. Re-run eval/run_eval.py before changing it.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")  # 3072 dims

# ─── MongoDB ──────────────────────────────────────────────
MONGODB_URI = os.getenv("MONGODB_URI")
MONGODB_DB_NAME = os.getenv("MONGODB_DB_NAME", "invoiceiq")

# Collections
INVOICES_COLLECTION = "invoices"
GL_CODES_COLLECTION = "gl_codes"
CORRECTIONS_COLLECTION = "corrections"
VENDOR_MEMORY_COLLECTION = "vendor_memory"
PO_COLLECTION = "purchase_orders"
EXPLAINABILITY_COLLECTION = "explainability"
GL_VECTOR_INDEX = "gl_code_vector_index"

# ─── Redis ────────────────────────────────────────────────
REDIS_URL = os.getenv("REDIS_URL")
EMBEDDING_CACHE_TTL = 60 * 60 * 24 * 7  # 7 days

# ─── Confidence Thresholds ───────────────────────────────
AUTO_APPROVE_THRESHOLD = 95
FLAG_THRESHOLD = 75
# Anything the exception agent touched is capped here, so an LLM decision
# can never auto-approve an invoice on its own — a human confirms it.
AGENT_RESOLVED_MAX_CONFIDENCE = 94

# ─── Agent loop ───────────────────────────────────────────
MAX_EXTRACTION_RETRIES = 2      # self-correction passes after a math failure
EXCEPTION_AGENT_MAX_STEPS = 6   # tool-call budget for the exception agent
# Atlas vectorSearchScore for cosine is (1 + cos) / 2, so it lives in 0.5–1.0.
# Calibrate this with eval/run_eval.py (it prints GL accuracy by score band).
GL_REVIEW_THRESHOLD = float(os.getenv("GL_REVIEW_THRESHOLD", "80"))
# A near-tie between the top two codes is as uncertain as a low score: the eval's
# only GL misses were "Office cleaning" at 81.2 (Repairs) vs 81.1 (Housekeeping).
# ponytail: 0.5 sits between that 0.1 miss and the smallest correct margin (0.9) over
# 19 synthetic descriptions; 2.0 sent 19/30 invoices to review. Recalibrate on real data.
GL_MARGIN = float(os.getenv("GL_MARGIN", "0.5"))

# ─── PO Matching ─────────────────────────────────────────
PO_MATCH_TOLERANCE_PERCENT = 5.0   # 5% variance allowed before flagging

# ─── Vendor Memory ───────────────────────────────────────
VENDOR_MEMORY_MAX_EXAMPLES = 5     # Max few-shot examples per vendor

# ─── Upload limits (protects the Gemini quota on the public demo) ─
UPLOADS_PER_IP_PER_HOUR = int(os.getenv("UPLOADS_PER_IP_PER_HOUR", "20"))
UPLOADS_GLOBAL_PER_HOUR = int(os.getenv("UPLOADS_GLOBAL_PER_HOUR", "200"))

# ─── App ──────────────────────────────────────────────────
ENVIRONMENT = os.getenv("ENVIRONMENT", "development")
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173")
