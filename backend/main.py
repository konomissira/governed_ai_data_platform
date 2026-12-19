import os
import time
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from backend.database import BigQueryClient
from backend.ai_router import IntentRouter

# Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)

# Module-level placeholders initialised during lifespan startup
bq_client: BigQueryClient = None
ai_router: IntentRouter = None

MAX_QUESTION_LENGTH = 300

REFUSAL_MESSAGES = {
    "unsupported_topic": (
        "I can only answer questions about overall revenue, sales, orders and items sold."
    ),
    "unsupported_filter": (
        "I can only filter by one Sales Organization code (GB01, US01 or DE01) and one "
        "currency. Dates, comparisons and country names are not supported yet."
    ),
    "unknown_value": (
        "I don't recognise that Sales Organization or currency. "
        "The Sales Organizations are GB01, US01 and DE01."
    ),
}

# The AI health check makes a real (paid) model call, so its result is cached.
AI_HEALTH_CACHE_SECONDS = 600
_ai_health = {"checked_at": None, "ok": False}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI lifespan handler runs startup checks before the app begins
    accepting requests, ensuring credentials and config are in place.
    Replaces the old pattern of initialising clients at module level.
    """
    global bq_client, ai_router

    logger.info("=== Governed AI Data Platform — Starting Up ===")

    # Validate critical environment variables before accepting any requests
    project_id = os.environ.get("GCP_PROJECT_ID")
    if not project_id:
        logger.error(
            "GCP_PROJECT_ID is not set. "
            "Please run: export GCP_PROJECT_ID='your-actual-project-id'"
        )
        raise RuntimeError("GCP_PROJECT_ID environment variable is required.")

    if not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        logger.warning(
            "GOOGLE_APPLICATION_CREDENTIALS is not set. "
            "Falling back to Application Default Credentials (ADC)."
        )

    # Initialise clients after validation passes
    bq_client = BigQueryClient()
    ai_router = IntentRouter()

    logger.info("=== Startup complete — API is ready to accept requests ===")

    yield  # App runs here

    # Shutdown
    logger.info("=== Governed AI Data Platform — Shutting Down ===")


# Initialise FastAPI with lifespan and metadata
app = FastAPI(
    title="Governed AI Data Platform",
    version="1.0.0",
    description=(
        "Enterprise AI Governance API — natural language questions are routed "
        "through Vertex AI (Gemini) for parameter extraction, then executed "
        "against governed dbt Gold layer tables in BigQuery."
    ),
    lifespan=lifespan,
)

# --- CORS Middleware ---
# Allows the React frontend (Vite default port 5173) to communicate with
# the FastAPI backend (port 8000) without being blocked by the browser.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "https://ai.kono-dev.co.uk"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Request / Response Models ---
class QuestionRequest(BaseModel):
    question: str


# --- Endpoints ---
@app.get("/")
def health_check():
    """Simple health check endpoint."""
    return {
        "status": "healthy",
        "service": "Governed AI Data Platform",
        "version": "1.0.0",
    }


@app.get("/health/ai")
def ai_health_check():
    """Calls the model for real, so a retired model or expired login shows up here."""
    now = time.monotonic()
    checked_at = _ai_health["checked_at"]
    if checked_at is None or now - checked_at > AI_HEALTH_CACHE_SECONDS:
        intent = ai_router.extract_intent("What is our total revenue?")
        _ai_health["ok"] = intent.get("is_supported_question") is True
        _ai_health["checked_at"] = now
    if not _ai_health["ok"]:
        raise HTTPException(status_code=503, detail="AI service unavailable")
    return {"status": "healthy", "model": ai_router.model_name}


@app.post("/api/ask")
def ask_question(payload: QuestionRequest):
    """
    Main governed AI endpoint.

    Flow:
    1. Vertex AI (Gemini) extracts filter parameters and evaluates if the
       question is supported by the platform (guardrail check).
    2. If unsupported, the request is rejected with a 400 before touching BigQuery.
       If the AI service itself fails, the caller gets a 503.
    3. If supported, parameters are passed to a pre-written, governed BigQuery SQL query.
    4. The LLM never generates SQL, it only extracts parameters.

    Example request:
        {"question": "Show me total revenue for GB01 in GBP"}

    Example response:
        {
            "question": "Show me total revenue for GB01 in GBP",
            "extracted_parameters": {"sales_org": "GB01", "currency": "GBP"},
            "data": {
                "total_orders": 312,
                "total_items_sold": 4821,
                "total_revenue": 1234567.89,
                "filters_applied": {"sales_org": "GB01", "currency": "GBP"}
            }
        }
    """
    question = payload.question.strip()
    if not question or len(question) > MAX_QUESTION_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Please ask a question of 1 to {MAX_QUESTION_LENGTH} characters.",
        )
    logger.info(f"Received question: {question!r}")

    # Step 1: Use Vertex AI to extract parameters and run guardrail check
    intent = ai_router.extract_intent(question)
    logger.info(f"Extracted parameters: {intent}")

    # --- GUARDRAIL CHECK ---
    # Blocks unsupported questions before they ever touch BigQuery.
    # An AI failure is reported as an outage, never as an unsupported question.
    if not intent.get("is_supported_question"):
        reason = intent.get("reason")
        if reason == "service_error":
            raise HTTPException(
                status_code=503,
                detail="The AI service is temporarily unavailable. Please try again shortly.",
            )
        logger.warning(f"Blocked question ({reason}): {question!r}")
        raise HTTPException(
            status_code=400,
            detail=REFUSAL_MESSAGES.get(reason, REFUSAL_MESSAGES["unsupported_topic"]),
        )

    # Step 2: Query the governed dbt Gold table using extracted parameters
    result = bq_client.get_sales_summary(
        sales_org=intent.get("sales_org"),
        currency=intent.get("currency"),
    )

    if "error" in result:
        logger.error(f"Data retrieval failed: {result['error']}")
        raise HTTPException(
            status_code=500, detail="The data could not be retrieved. Please try again later."
        )

    if not result.get("total_orders"):
        raise HTTPException(
            status_code=404, detail="No orders were found for those filters."
        )

    return {
        "question": question,
        "extracted_parameters": intent,
        "data": result,
    }
