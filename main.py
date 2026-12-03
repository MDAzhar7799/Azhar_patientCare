import asyncio
import base64
import binascii
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import datetime
from typing import Any

import certifi
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fpdf import FPDF
from pydantic import BaseModel, Field
from pymongo import MongoClient
from pymongo.errors import PyMongoError

load_dotenv()
logger = logging.getLogger("patient-care")
app = FastAPI(title="Patient Care Symptom Assistant")
app.mount("/static", StaticFiles(directory="static"), name="static")
SESSIONS: dict[str, dict[str, Any]] = {}
_RAW_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
MODEL = "gemini-3.5-flash-lite" if _RAW_MODEL in {"gemini-2.5-flash", "gemini-3.8-flash"} else _RAW_MODEL
FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.1-flash-lite")
_MONGO_CLIENT: MongoClient | None = None


def get_db():
    global _MONGO_CLIENT
    uri = os.getenv("MONGODB_URI", "").strip()
    if not uri:
        return None
    if _MONGO_CLIENT is None:
        _MONGO_CLIENT = MongoClient(uri, tlsCAFile=certifi.where(), serverSelectionTimeoutMS=5000)
    db_name = os.getenv("MONGODB_DB", "patient_care").strip() or "patient_care"
    return _MONGO_CLIENT[db_name]


def _auth_secret() -> bytes:
    secret = os.getenv("AUTH_SECRET", "").strip() or os.getenv("GEMINI_API_KEY", "").strip() or "patient-care-dev-secret"
    return secret.encode("utf-8")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return f"{salt.hex()}:{digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def create_token(user_id: str, email: str, name: str) -> str:
    payload = {"uid": user_id, "email": email, "name": name, "exp": int(time.time()) + 60 * 60 * 24 * 7}
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(_auth_secret(), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def verify_token(token: str) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    try:
        raw, sig = token.rsplit(".", 1)
        expected = hmac.new(_auth_secret(), raw.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padded = raw + "=" * (-len(raw) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def current_user(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get("pc_session", "")
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    return verify_token(token)
PROFILE_FIELDS = ("age", "symptoms", "duration", "severity", "history", "medications", "allergies")
LANGUAGE_NAMES = {
    "en-IN": "English", "hi-IN": "Hindi (Devanagari script)", "ta-IN": "Tamil (Tamil script)",
    "te-IN": "Telugu (Telugu script)", "bn-IN": "Bengali (Bengali script)",
    "mr-IN": "Marathi (Devanagari script)", "kn-IN": "Kannada (Kannada script)",
    "ml-IN": "Malayalam (Malayalam script)", "gu-IN": "Gujarati (Gujarati script)",
    "pa-IN": "Punjabi (Gurmukhi script)", "ur-IN": "Urdu (Perso-Arabic script)",
}
FIELD_LABELS = {
    "age": "Age", "symptoms": "Reported symptoms", "duration": "Duration / onset",
    "severity": "Severity", "history": "Medical history", "medications": "Medications / supplements",
    "allergies": "Allergies",
}


def gemini_configured() -> bool:
    key = os.getenv("GEMINI_API_KEY", "").strip()
    return bool(key and key.lower() not in {
        "your_gemini_api_key",
        "your_real_api_key_here",
        "replace_me",
        "changeme",
    })

# These signals are intentionally conservative. They are a backstop, not a diagnostic system.
EMERGENCY_PATTERNS = [
    r"chest pain", r"can't breathe", r"cannot breathe", r"difficulty breathing", r"shortness of breath",
    r"face droop", r"one side.{0,20}weak", r"sudden weakness", r"unconscious", r"not waking",
    r"severe bleeding", r"heavy bleeding", r"seizure", r"suicid", r"poison", r"overdose",
    r"blue lips", r"severe allergic", r"anaphyl",
]
NEGATION = re.compile(r"\b(?:no|not|never|without|denies|don't have|do not have|isn't experiencing|aren't experiencing)\b[^.!?]{0,35}$")
STOP_REQUEST = re.compile(r"\b(stop|that's all|that is all|no more questions|i want a summary|please summarize|give me an assessment)\b|यहीं रोकें|बंद करें|बस इतना ही|थांबूया|पुरे|इतकेच|நிறுத்துங்கள்|போதும்|ఆపండి|ఇంతే|থামুন|এটুকুই|ನಿಲ್ಲಿಸಿ|ಇಷ್ಟೇ|നിർത്തൂ|മതി|રોકો|બસ|ਰੋਕੋ|بس کریں|یہیں روکیں", re.I)


def emergency(text: str) -> bool:
    lowered = text.lower()
    for pattern in EMERGENCY_PATTERNS:
        for match in re.finditer(pattern, lowered):
            if not NEGATION.search(lowered[max(0, match.start() - 45):match.start()]):
                return True
    return False


class StartBody(BaseModel):
    language: str = Field(default="en-IN", pattern=r"^(en-IN|hi-IN|ta-IN|te-IN|bn-IN|mr-IN|kn-IN|ml-IN|gu-IN|pa-IN|ur-IN)$")
    face_observation: str = Field(default="", max_length=2000)


class FaceCheckBody(BaseModel):
    image_data: str = Field(min_length=40, max_length=1_500_000)
    language: str = Field(default="en-IN", pattern=r"^(en-IN|hi-IN|ta-IN|te-IN|bn-IN|mr-IN|kn-IN|ml-IN|gu-IN|pa-IN|ur-IN)$")
    consent: bool = False


class TurnBody(BaseModel):
    session_id: str = Field(min_length=1)
    message: str = Field(min_length=1, max_length=4000)
    language: str = Field(default="en-IN", pattern=r"^(en-IN|hi-IN|ta-IN|te-IN|bn-IN|mr-IN|kn-IN|ml-IN|gu-IN|pa-IN|ur-IN)$")
    state: dict[str, Any] | None = None


class ReportBody(BaseModel):
    session_id: str = Field(min_length=1)
    state: dict[str, Any] | None = None


class StopBody(BaseModel):
    session_id: str = Field(min_length=1)
    state: dict[str, Any] | None = None


class RegisterBody(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=4, max_length=180)
    password: str = Field(min_length=6, max_length=128)
    phone: str = Field(default="", max_length=30)
    age: str = Field(default="", max_length=20)


class LoginBody(BaseModel):
    email: str = Field(min_length=4, max_length=180)
    password: str = Field(min_length=1, max_length=128)


@app.post("/api/auth/register")
def register_user(body: RegisterBody, response: Response):
    db = get_db()
    if db is None:
        raise HTTPException(503, "MongoDB is not configured yet. Add MONGODB_URI to environment variables.")
    email = body.email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(400, "Please enter a valid email address.")
    try:
        if db.users.find_one({"email": email}):
            raise HTTPException(409, "An account with this email already exists. Please sign in.")
        uid = str(uuid.uuid4())
        user_doc = {
            "_id": uid,
            "name": body.name.strip(),
            "email": email,
            "phone": body.phone.strip(),
            "age": body.age.strip(),
            "password_hash": hash_password(body.password),
            "created_at": datetime.utcnow().isoformat() + "Z",
        }
        db.users.insert_one(user_doc)
    except HTTPException:
        raise
    except PyMongoError as exc:
        logger.warning("MongoDB register failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Could not connect to MongoDB Atlas. Make sure Network Access allows 0.0.0.0/0 in MongoDB Atlas.")
    token = create_token(uid, email, user_doc["name"])
    response.set_cookie("pc_session", token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
    return {"user": {"id": uid, "name": user_doc["name"], "email": email, "age": user_doc["age"]}, "token": token}


@app.post("/api/auth/login")
def login_user(body: LoginBody, response: Response):
    db = get_db()
    if db is None:
        raise HTTPException(503, "MongoDB is not configured yet. Add MONGODB_URI to environment variables.")
    email = body.email.strip().lower()
    try:
        user_doc = db.users.find_one({"email": email})
    except PyMongoError as exc:
        logger.warning("MongoDB login failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Could not connect to MongoDB Atlas. Make sure Network Access allows 0.0.0.0/0 in MongoDB Atlas.")
    if not user_doc or not verify_password(body.password, user_doc.get("password_hash", "")):
        raise HTTPException(401, "Invalid email or password.")
    uid = str(user_doc["_id"])
    token = create_token(uid, email, user_doc.get("name", ""))
    response.set_cookie("pc_session", token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
    return {"user": {"id": uid, "name": user_doc.get("name", ""), "email": email, "age": user_doc.get("age", "")}, "token": token}


@app.post("/api/auth/logout")
def logout_user(response: Response):
    response.delete_cookie("pc_session")
    return {"ok": True}


@app.get("/api/auth/me")
def get_me(request: Request):
    user = current_user(request)
    db = get_db()
    if not user:
        return {"user": None, "db_configured": db is not None}
    recent = []
    if db is not None:
        try:
            cursor = db.checkins.find({"user_id": user["uid"]}, {"_id": 0, "session_id": 1, "profile": 1, "recommendation": 1, "updated_at": 1}).sort("updated_at", -1).limit(5)
            recent = list(cursor)
        except Exception:
            recent = []
    return {"user": {"id": user["uid"], "name": user["name"], "email": user["email"]}, "db_configured": db is not None, "recent_checkins": recent}


def get_or_restore_session(session_id: str, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
    session = SESSIONS.get(session_id)
    if session is not None:
        return session
    if not isinstance(state, dict):
        return None
    raw_history = state.get("history") if isinstance(state.get("history"), list) else []
    history = [
        {"role": str(item.get("role", "user")), "text": str(item.get("text", ""))}
        for item in raw_history[-40:]
        if isinstance(item, dict) and item.get("text")
    ]
    raw_profile = state.get("profile") if isinstance(state.get("profile"), dict) else {}
    profile = {
        key: str(raw_profile[key]).strip()
        for key in PROFILE_FIELDS
        if isinstance(raw_profile.get(key), str) and raw_profile[key].strip()
    }
    lang = state.get("language") if state.get("language") in LANGUAGE_NAMES else "en-IN"
    restored = {
        "history": history,
        "profile": profile,
        "pending": state.get("pending") if isinstance(state.get("pending"), str) else None,
        "assessment": str(state.get("assessment") or ""),
        "management": str(state.get("management") or ""),
        "recommendation": str(state.get("recommendation") or ""),
        "done": bool(state.get("done")),
        "language": lang,
        "face_observation": str(state.get("face_observation") or "").strip(),
    }
    SESSIONS[session_id] = restored
    return restored


@app.get("/")
def home():
    return FileResponse("static/index.html")


GREETINGS = {
    "en-IN": "Hi, I’m Patient Care. What’s bothering you today?",
    "hi-IN": "नमस्ते, मैं Patient Care हूँ। आज आपको क्या परेशानी हो रही है?",
    "ta-IN": "வணக்கம், நான் Patient Care. இன்று உங்களுக்கு என்ன தொந்தரவு?",
    "te-IN": "నమస్కారం, నేను కేర్‌వాయిస్. ఈ రోజు మీకు ఏమి ఇబ్బందిగా ఉంది?",
    "bn-IN": "নমস্কার, আমি কেয়ারভয়েস। আজ আপনার কী সমস্যা হচ্ছে?",
    "mr-IN": "नमस्कार, मी केअरव्हॉइस आहे. आज तुम्हाला काय त्रास होत आहे?",
    "kn-IN": "ನಮಸ್ಕಾರ, ನಾನು ಕೇರ್‌ವಾಯ್ಸ್. ಇಂದು ನಿಮಗೆ ಏನು ತೊಂದರೆ?",
    "ml-IN": "നമസ്കാരം, ഞാൻ കെയർവോയ്സ്. ഇന്ന് നിങ്ങൾക്ക് എന്താണ് ബുദ്ധിമുട്ട്?",
    "gu-IN": "નમસ્તે, હું કેરવૉઇસ છું. આજે તમને શું તકલીફ છે?",
    "pa-IN": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ, ਮੈਂ ਕੇਅਰਵੌਇਸ ਹਾਂ। ਅੱਜ ਤੁਹਾਨੂੰ ਕੀ ਤਕਲੀਫ਼ ਹੈ?",
    "ur-IN": "السلام علیکم، میں کیئر وائس ہوں۔ آج آپ کو کیا پریشانی ہے؟",
}


@app.post("/api/start")
async def start(body: StartBody):
    sid = str(uuid.uuid4())
    obs = body.face_observation.strip()
    greeting = GREETINGS[body.language]
    if obs and gemini_configured():
        try:
            from google import genai
            from google.genai import types
            client = genai.Client(
                api_key=os.getenv("GEMINI_API_KEY"),
                http_options=types.HttpOptions(timeout=10000, retry_options=types.HttpRetryOptions(attempts=1)),
            ).aio
            lang_name = LANGUAGE_NAMES.get(body.language, "English")
            prompt = (
                f"You are Patient Care, a friendly health-information assistant. The patient just shared a photo with this visual observation:\n\"{obs}\"\n\n"
                f"Write a short, warm 1-2 sentence opening message in {lang_name} (native script) that briefly acknowledges what was seen in the photo "
                "and asks ONE specific, helpful first follow-up question about their symptom (such as when it started, whether it hurts/itches, or how they feel). "
                "Do not diagnose or prescribe."
            )
            try:
                for model_name in [MODEL, *(m for m in FALLBACK_MODELS if m != MODEL)]:
                    try:
                        resp = await asyncio.wait_for(
                            client.models.generate_content(model=model_name, contents=prompt),
                            timeout=10,
                        )
                        if resp.text and resp.text.strip():
                            greeting = resp.text.strip()
                        break
                    except Exception:
                        continue
            finally:
                await client.aclose()
        except Exception as exc:
            logger.warning("Photo-guided start fallback (%s)", type(exc).__name__)
    SESSIONS[sid] = {
        "history": [{"role": "assistant", "text": greeting}],
        "profile": {}, "pending": None, "assessment": "", "management": "", "recommendation": "", "done": False,
        "language": body.language, "face_observation": obs,
    }
    return {"session_id": sid, "reply": greeting, "language": body.language, "state": SESSIONS[sid]}


FACE_CHECK_PROMPT = """You are a cautious visual health-information assistant, not a doctor. Inspect this uploaded or camera photo (it may show a person's face, skin, eye, swelling, rash, or another visible symptom).
1. Neutrally describe only what is clearly visible (color, swelling, rash, redness, or facial asymmetry), or state if the image is unclear.
2. Mention 1-2 general things a clinician might consider (never diagnose, never prescribe, never claim a normal-looking photo rules out an emergency).
3. End with ONE clear, simple suggested question the patient can answer next (for example: when it started, whether it itches or hurts, or if there are other symptoms).
4. If obvious sudden facial drooping is visible, remind them to call 112 in India or local emergency services immediately if it is new or sudden.
Keep the response concise (3-4 short sentences). Reply naturally in {language}, using its native script. Do not replace the language with question marks or romanized text."""


@app.post("/api/face-check")
async def face_check(body: FaceCheckBody):
    if not body.consent:
        raise HTTPException(400, "Consent is required before sending a face photo for analysis.")
    if not gemini_configured():
        raise HTTPException(503, "The visual check needs a configured Gemini API key.")
    match = re.fullmatch(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)", body.image_data)
    if not match:
        raise HTTPException(400, "Use a JPEG, PNG, or WebP camera image.")
    mime_type = f"image/{match.group(1)}"
    try:
        image_bytes = base64.b64decode(match.group(2), validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "The camera image could not be read. Please take it again.")
    if not image_bytes or len(image_bytes) > 1_000_000:
        raise HTTPException(413, "The camera image is too large. Please take it again.")

    from google import genai
    from google.genai import types
    client = genai.Client(
        api_key=os.getenv("GEMINI_API_KEY"),
        http_options=types.HttpOptions(timeout=12000, retry_options=types.HttpRetryOptions(attempts=1)),
    ).aio
    prompt = FACE_CHECK_PROMPT.format(language=LANGUAGE_NAMES.get(body.language, "English"))
    try:
        response = None
        last_exc: Exception | None = None
        for model_name in [MODEL, *(m for m in FALLBACK_MODELS if m != MODEL)]:
            try:
                response = await asyncio.wait_for(
                    client.models.generate_content(
                        model=model_name,
                        contents=[types.Part.from_bytes(data=image_bytes, mime_type=mime_type), prompt],
                        config={"thinking_config": {"thinking_budget": 512}} if model_name.startswith("gemini-2.5") else None,
                    ),
                    timeout=15,
                )
                break
            except Exception as exc:
                last_exc = exc
                logger.warning("Photo check failed on %s (%s; code=%s)", model_name, type(exc).__name__, getattr(exc, "code", None))
                continue
        if response is None and last_exc is not None:
            raise last_exc
    except asyncio.TimeoutError:
        raise HTTPException(504, "The visual check timed out. You can skip it and continue to symptom questions.")
    except Exception as exc:
        logger.warning("Face check failed (%s; code=%s)", type(exc).__name__, getattr(exc, "code", None))
        raise HTTPException(503, "The visual check is unavailable. You can skip it and continue to symptom questions.")
    finally:
        await client.aclose()
    # The image is used for this request only; it is never added to session state or the PDF.
    return {"observation": (response.text or "I could not make a reliable visual observation from this image.").strip(), "language": body.language}


SYSTEM = '''You are Patient Care, a friendly and careful health-information assistant, not a clinician. Talk like a calm, thoughtful person: acknowledge what the patient said briefly, use everyday language, and ask only ONE useful follow-up question at a time tailored to the patient's specific symptom or problem. NEVER repeat a question that was already asked in Recent conversation or already answered in Details already collected. Avoid sounding like a form or giving a long disclaimer in every turn. Let people share in their own order. When one answer contains several facts, capture all of them and do not ask again for information already shared. If they do not know or prefer not to answer, accept that and continue. Be warm without claiming to feel emotions. Treat any optional face-photo observation as uncertain, never as a measurement of strength or a diagnosis; ask the patient to confirm symptoms, and never use a normal-looking photo to rule out an emergency. Reply in the same language as the patient's latest message. Use the selected conversation language if the patient's words are ambiguous, and switch naturally when the patient switches language. Keep spoken replies concise.

Learn what is relevant about the patient's specific problem (location, onset/duration, triggers, associated symptoms, severity/impact) as well as age, medical history, medications, and allergies when relevant. Focus first on clarifying the main concern and any safety signals. Answer simple questions briefly when asked, then gently return to the interview if appropriate. If the patient asks to stop or wants an assessment, do not force missing details; clearly mention what is unknown.

Once you have enough context (typically after 3 to 5 focused exchanges, or sooner if the patient gave rich detail or asks for an assessment), set assessment_complete to true and fill ALL summary fields in the SAME language as the patient's selected conversation language (never leave single-word English values like "routine"):
- assessment: List up to three POSSIBLE, UNCONFIRMED issues/conditions and briefly explain which of the patient's reported symptoms fit each.
- management: Give practical, safe general care steps and warning signs to watch for (never prescribe medication or dosage).
- recommendation: Give a clear, actionable consultation recommendation (not a single word):
  * For EMERGENCY signs: State EMERGENCY clearly, instruct them to call 112 in India (or local emergency number) / go to the nearest Emergency Room immediately, not drive themselves, and keep someone nearby.
  * For URGENT signs: Recommend seeing a doctor or clinic today / within 24 hours, and state which worsening signs require calling 112.
  * For ROUTINE signs: Recommend booking a routine doctor visit in the next few days, what to monitor, and when to seek urgent care sooner.
Never present a possibility as a diagnosis, prescribe medication or dosage, promise a cure, or say that a symptom is definitely harmless. If the information is too limited, say so and recommend a clinician rather than guessing.

If the patient reports a current emergency warning sign (for example severe trouble breathing, chest pain, stroke signs, unconsciousness, severe bleeding, seizure, poisoning/overdose, or imminent self-harm), set emergency:true and assessment_complete:true, tell them clearly in reply to call 112 in India or go to the nearest emergency room immediately, and also populate assessment, management, and recommendation with clear emergency guidance in their language.

If the patient asks for tablet names, medicine names, cost, or where to buy low-cost medicine online, and it is NOT an emergency:
- Do NOT write a prescription or give personalized medical dosages.
- You MAY provide safe, commonly used Over-The-Counter (OTC) informational references in India (for example: Paracetamol / Crocin / Dolo for mild fever or pain, Cetirizine / Cetzine for mild allergy/cold, Oral Rehydration Salts (ORS) for dehydration, or an antacid like Gelusil/Digene for mild acidity) ONLY when appropriate for mild symptoms, and always remind them to confirm with a doctor or pharmacist (especially for children, pregnancy, allergies, or liver/kidney conditions) and follow the package label.
- For prescription-only medicines (such as antibiotics, steroids, or chronic disease drugs), clearly state that a doctor's prescription is required.
- Populate the optional JSON array "otc_options" (up to 2 items, or empty [] if not applicable/emergency) with: [{"name":"Generic name (e.g. Paracetamol 500mg / Dolo)","purpose":"what symptom it is commonly used for","approx_cost":"approx price in INR (e.g. ₹15–₹35 per strip; Jan Aushadhi ~₹5–₹10)","low_cost_tip":"e.g. Ask for generic Paracetamol at Jan Aushadhi Kendra or compare on 1mg / PharmEasy / Apollo 24|7","search_query":"Paracetamol 500mg tablet"}].

Return ONLY valid JSON with these keys: {"reply":"patient-facing response", "profile":{"age":"...","symptoms":"...","duration":"...","severity":"...","history":"...","medications":"...","allergies":"..."}, "assessment":"possible explanations and why they may fit, or empty", "management":"general management guidance and practical next steps, or empty", "recommendation":"emergency/urgent/routine recommendation or empty", "otc_options":[{"name":"...","purpose":"...","approx_cost":"...","low_cost_tip":"...","search_query":"..."}], "assessment_complete":true/false, "emergency":true/false}. Profile values are cumulative, preserve useful detail, and use empty strings for unknown fields. Escape JSON strings correctly.'''


async def gemini_reply(history: list[dict[str, str]], user_text: str, session_profile: dict[str, str], language: str, face_observation: str = "") -> dict[str, Any]:
    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=os.getenv("GEMINI_API_KEY"),
        http_options=types.HttpOptions(
            timeout=12000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    ).aio
    transcript = "\n".join(f"{m['role']}: {m['text']}" for m in history[-12:])
    patient_facts = json.dumps(session_profile, ensure_ascii=False)
    prompt = (
        f"{SYSTEM}\n\nThe user's selected conversation language is {LANGUAGE_NAMES.get(language, 'English')} ({language})."
        f"Write every patient-facing reply naturally in {LANGUAGE_NAMES.get(language, 'English')} and its native script."
        " Never use question marks or romanized text as a substitute for the selected language."
        f"\n\nDetails already collected (update these, do not ask again): {patient_facts}"
        f"\n\nOptional photo note (uncertain visual observation, not a measure of weakness or diagnosis): {face_observation or 'none'}"
        f"\n\nRecent conversation:\n{transcript}\n\nPatient: {user_text}\n\nReturn the required JSON."
    )
    config = {"response_mime_type": "application/json"}
    if MODEL.startswith("gemini-2.5"):
        # Keep the interview responsive while retaining a small reasoning budget.
        config["thinking_config"] = {"thinking_budget": 512}
    deadline = asyncio.get_running_loop().time() + 18
    candidate_models = [MODEL, *(m for m in FALLBACK_MODELS if m != MODEL)]
    try:
        response = None
        last_exc: Exception | None = None
        for model_name in candidate_models:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            try:
                response = await asyncio.wait_for(
                    client.models.generate_content(model=model_name, contents=prompt, config=config),
                    timeout=remaining,
                )
                break
            except Exception as exc:
                last_exc = exc
                status_code = getattr(exc, "code", None)
                kind = type(exc).__name__
                logger.warning("Gemini request failed on %s (%s; code=%s)", model_name, kind, status_code)
                retryable = (
                    any(term in kind.lower() for term in ("connect", "network", "server"))
                    or status_code in {404, 408, 429, 500, 502, 503, 504}
                )
                if not retryable:
                    raise
        if response is None and last_exc is not None:
            raise last_exc
    finally:
        await client.aclose()
    raw = (response.text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
    # Tolerate a small amount of surrounding text if the model fails to follow JSON-only instructions.
    if not raw.startswith("{"):
        start_at, end_at = raw.find("{"), raw.rfind("}")
        if start_at >= 0 and end_at > start_at:
            raw = raw[start_at:end_at + 1]
    result = json.loads(raw)
    if not isinstance(result, dict) or not isinstance(result.get("reply"), str):
        raise ValueError("Gemini returned an invalid response")
    return result


LOCALIZED_QUESTIONS = {
    "en-IN": ["Thanks for explaining that. When did it start, and has it changed since then?", "How much is it affecting you right now? You can use a 0–10 scale, or just say mild, moderate, or severe.", "So I can keep the guidance relevant, how old are you? You can skip this if you’d rather not say.", "Do you have any health conditions or relevant medical history I should include?", "Are you taking any medicines or supplements at the moment?", "And do you have any allergies, especially to medicines?"],
    "hi-IN": ["बताने के लिए धन्यवाद। यह कब शुरू हुआ, और तब से इसमें कोई बदलाव आया है?", "अभी यह आपको कितना प्रभावित कर रहा है? आप 0 से 10 तक बता सकते हैं, या हल्का, मध्यम अथवा गंभीर कह सकते हैं।", "सही जानकारी देने के लिए, आपकी उम्र क्या है? चाहें तो यह बताना छोड़ सकते हैं।", "क्या आपकी कोई स्वास्थ्य समस्या या पुरानी बीमारी है जिसे मुझे शामिल करना चाहिए?", "क्या आप अभी कोई दवा या सप्लीमेंट लेते हैं?", "क्या आपको किसी चीज़ से, खासकर दवाओं से, एलर्जी है?"],
    "mr-IN": ["सांगितल्याबद्दल धन्यवाद. हा त्रास कधी सुरू झाला? तेव्हापासून काही बदल झाला आहे का?", "सध्या याचा तुम्हाला किती त्रास होतो? ० ते १० मध्ये सांगा, किंवा सौम्य, मध्यम अथवा तीव्र असे सांगू शकता.", "योग्य माहिती देण्यासाठी, तुमचे वय किती आहे? नको असल्यास सांगणे टाळू शकता.", "तुम्हाला काही आजार किंवा वैद्यकीय इतिहास आहे का, जो मी नोंदवावा?", "तुम्ही सध्या औषधे किंवा पूरक आहार घेत आहात का?", "विशेषतः औषधांची काही ॲलर्जी आहे का?"],
    "ta-IN": ["சொன்னதற்கு நன்றி. இது எப்போது தொடங்கியது? அதன் பிறகு ஏதேனும் மாற்றம் ஏற்பட்டதா?", "இப்போது இது உங்களை எந்த அளவுக்கு பாதிக்கிறது? 0 முதல் 10 வரை சொல்லலாம், அல்லது லேசானது, மிதமானது, கடுமையானது எனக் கூறலாம்.", "உங்களுக்கு பொருத்தமான தகவலை வழங்க, உங்கள் வயது என்ன? விருப்பமில்லையெனில் இதைத் தவிர்க்கலாம்.", "நான் சேர்த்துக்கொள்ள வேண்டிய உடல்நலப் பிரச்சினைகள் அல்லது மருத்துவ வரலாறு ஏதேனும் உள்ளதா?", "இப்போது ஏதேனும் மருந்துகள் அல்லது துணைச் சத்துப் பொருட்கள் எடுத்துக்கொள்கிறீர்களா?", "குறிப்பாக மருந்துகளுக்கு ஏதேனும் ஒவ்வாமை உள்ளதா?"],
    "te-IN": ["చెప్పినందుకు ధన్యవాదాలు. ఇది ఎప్పుడు మొదలైంది? అప్పటి నుంచి ఏమైనా మార్పు ఉందా?", "ఇప్పుడు ఇది మిమ్మల్ని ఎంతగా ఇబ్బంది పెడుతోంది? 0 నుంచి 10 వరకు చెప్పవచ్చు లేదా స్వల్పం, మధ్యస్థం, తీవ్రమైనది అని చెప్పవచ్చు.", "మీకు తగిన సమాచారం ఇవ్వడానికి, మీ వయస్సు ఎంత? చెప్పకూడదనుకుంటే వదిలేయవచ్చు.", "నేను చేర్చాల్సిన ఆరోగ్య సమస్యలు లేదా వైద్య చరిత్ర ఏమైనా ఉన్నాయా?", "ప్రస్తుతం ఏవైనా మందులు లేదా సప్లిమెంట్లు తీసుకుంటున్నారా?", "ముఖ్యంగా మందుల వల్ల ఏవైనా అలర్జీలు ఉన్నాయా?"],
    "bn-IN": ["জানানোর জন্য ধন্যবাদ। এটি কখন শুরু হয়েছে? তারপর থেকে কি কোনো পরিবর্তন হয়েছে?", "এখন এটি আপনাকে কতটা অসুবিধায় ফেলছে? ০–১০-এর মধ্যে বলতে পারেন, অথবা হালকা, মাঝারি বা তীব্র বলতে পারেন।", "আপনার জন্য প্রাসঙ্গিক তথ্য দিতে, আপনার বয়স কত? না চাইলে এড়িয়ে যেতে পারেন।", "আমার নথিভুক্ত করা উচিত এমন কোনো স্বাস্থ্য সমস্যা বা চিকিৎসার ইতিহাস আছে কি?", "আপনি কি এখন কোনো ওষুধ বা সাপ্লিমেন্ট নিচ্ছেন?", "বিশেষ করে ওষুধে কোনো অ্যালার্জি আছে কি?"],
    "kn-IN": ["ತಿಳಿಸಿದ್ದಕ್ಕೆ ಧನ್ಯವಾದಗಳು. ಇದು ಯಾವಾಗ ಪ್ರಾರಂಭವಾಯಿತು? ಆಮೇಲೆ ಏನಾದರೂ ಬದಲಾವಣೆ ಆಗಿದೆಯೇ?", "ಈಗ ಇದು ನಿಮಗೆ ಎಷ್ಟು ತೊಂದರೆ ಉಂಟುಮಾಡುತ್ತಿದೆ? 0–10ರ ಮಟ್ಟದಲ್ಲಿ ಹೇಳಬಹುದು, ಅಥವಾ ಸೌಮ್ಯ, ಮಧ್ಯಮ, ತೀವ್ರ ಎಂದು ಹೇಳಬಹುದು.", "ನಿಮಗೆ ಸೂಕ್ತ ಮಾಹಿತಿ ನೀಡಲು, ನಿಮ್ಮ ವಯಸ್ಸು ಎಷ್ಟು? ಹೇಳಲು ಇಷ್ಟವಿಲ್ಲದಿದ್ದರೆ ಬಿಡಬಹುದು.", "ನಾನು ಸೇರಿಸಬೇಕಾದ ಆರೋಗ್ಯ ಸಮಸ್ಯೆಗಳು ಅಥವಾ ವೈದ್ಯಕೀಯ ಇತಿಹಾಸ ಏನಾದರೂ ಇದೆಯೇ?", "ಈಗ ಯಾವುದಾದರೂ ಔಷಧಿ ಅಥವಾ ಪೂರಕಗಳನ್ನು ತೆಗೆದುಕೊಳ್ಳುತ್ತಿದ್ದೀರಾ?", "ವಿಶೇಷವಾಗಿ ಔಷಧಿಗಳಿಗೆ ಯಾವುದಾದರೂ ಅಲರ್ಜಿ ಇದೆಯೇ?"],
    "ml-IN": ["പറഞ്ഞതിന് നന്ദി. ഇത് എപ്പോഴാണ് തുടങ്ങിയത്? അതിനുശേഷം മാറ്റമുണ്ടായിട്ടുണ്ടോ?", "ഇപ്പോൾ ഇത് നിങ്ങളെ എത്രത്തോളം ബുദ്ധിമുട്ടിക്കുന്നു? 0–10 വരെ പറയാം, അല്ലെങ്കിൽ നേരിയതോ മിതമായതോ ഗുരുതരമോ എന്ന് പറയാം.", "നിങ്ങൾക്ക് അനുയോജ്യമായ വിവരം നൽകാൻ, നിങ്ങളുടെ പ്രായം എത്രയാണ്? പറയാൻ താൽപ്പര്യമില്ലെങ്കിൽ ഒഴിവാക്കാം.", "ഞാൻ ഉൾപ്പെടുത്തേണ്ട ആരോഗ്യപ്രശ്നങ്ങളോ ചികിത്സാ ചരിത്രമോ ഉണ്ടോ?", "ഇപ്പോൾ ഏതെങ്കിലും മരുന്നുകളോ സപ്ലിമെന്റുകളോ കഴിക്കുന്നുണ്ടോ?", "പ്രത്യേകിച്ച് മരുന്നുകളോട് എന്തെങ്കിലും അലർജിയുണ്ടോ?"],
    "gu-IN": ["જણાવવા બદલ આભાર. આ તકલીફ ક્યારે શરૂ થઈ? ત્યારથી તેમાં કોઈ ફેરફાર થયો છે?", "હમણાં આ તમને કેટલી અસર કરે છે? ૦થી ૧૦ સુધી કહી શકો, અથવા હળવી, મધ્યમ કે ગંભીર કહી શકો.", "તમારા માટે યોગ્ય માહિતી આપવા, તમારી ઉંમર કેટલી છે? ન કહેવું હોય તો છોડી શકો છો.", "મારે નોંધવી જોઈએ એવી કોઈ સ્વાસ્થ્ય સમસ્યા કે તબીબી ઇતિહાસ છે?", "તમે અત્યારે કોઈ દવા કે પૂરક આહાર લો છો?", "ખાસ કરીને દવાઓથી કોઈ એલર્જી છે?"],
    "pa-IN": ["ਦੱਸਣ ਲਈ ਧੰਨਵਾਦ। ਇਹ ਕਦੋਂ ਸ਼ੁਰੂ ਹੋਇਆ? ਉਸ ਤੋਂ ਬਾਅਦ ਕੋਈ ਬਦਲਾਅ ਆਇਆ ਹੈ?", "ਇਸ ਵੇਲੇ ਇਹ ਤੁਹਾਨੂੰ ਕਿੰਨਾ ਪਰੇਸ਼ਾਨ ਕਰ ਰਿਹਾ ਹੈ? 0 ਤੋਂ 10 ਤੱਕ ਦੱਸੋ ਜਾਂ ਹਲਕਾ, ਦਰਮਿਆਨਾ ਜਾਂ ਗੰਭੀਰ ਕਹੋ।", "ਤੁਹਾਡੇ ਲਈ ਢੁੱਕਵੀਂ ਜਾਣਕਾਰੀ ਦੇਣ ਵਾਸਤੇ, ਤੁਹਾਡੀ ਉਮਰ ਕਿੰਨੀ ਹੈ? ਨਾ ਦੱਸਣਾ ਚਾਹੋ ਤਾਂ ਛੱਡ ਸਕਦੇ ਹੋ।", "ਕੀ ਤੁਹਾਨੂੰ ਕੋਈ ਸਿਹਤ ਸਮੱਸਿਆ ਜਾਂ ਪੁਰਾਣੀ ਬਿਮਾਰੀ ਹੈ ਜਿਸ ਨੂੰ ਮੈਂ ਸ਼ਾਮਲ ਕਰਾਂ?", "ਕੀ ਤੁਸੀਂ ਇਸ ਵੇਲੇ ਕੋਈ ਦਵਾਈ ਜਾਂ ਸਪਲੀਮੈਂਟ ਲੈਂਦੇ ਹੋ?", "ਖ਼ਾਸ ਕਰਕੇ ਦਵਾਈਆਂ ਤੋਂ ਕੋਈ ਐਲਰਜੀ ਹੈ?"],
    "ur-IN": ["بتانے کا شکریہ۔ یہ کب شروع ہوا؟ اس کے بعد سے کوئی تبدیلی آئی ہے؟", "اس وقت یہ آپ کو کتنا متاثر کر رہا ہے؟ آپ صفر سے دس تک بتا سکتے ہیں، یا ہلکا، درمیانہ یا شدید کہہ سکتے ہیں۔", "آپ کے لیے موزوں معلومات دینے کے لیے، آپ کی عمر کیا ہے؟ اگر نہ بتانا چاہیں تو چھوڑ سکتے ہیں۔", "کیا آپ کو کوئی صحت کا مسئلہ یا طبی تاریخ ہے جسے مجھے شامل کرنا چاہیے؟", "کیا آپ اس وقت کوئی دوا یا سپلیمنٹ لیتے ہیں؟", "خاص طور پر دواؤں سے کوئی الرجی ہے؟"],
}


def basic_reply(session: dict[str, Any], message: str, first_message: bool) -> dict[str, Any]:
    """A friendly collection-only fallback; it does not guess possible diseases."""
    profile = session["profile"]
    greeting = re.fullmatch(r"(?i)(?:hi|hello|hey|namaste|नमस्ते|हेलो|नमस्कार|salam)[!. ]*", message.strip())
    if greeting:
        localized_greeting = {
            "en-IN": "Hello! What symptom or concern would you like help checking today?",
            "hi-IN": "नमस्ते! आज आपको कौन सा लक्षण या परेशानी है?",
            "mr-IN": "नमस्कार! आज तुम्हाला कोणता लक्षण किंवा समस्या आहे?",
            "ta-IN": "வணக்கம்! இன்று உங்களுக்கு என்ன அறிகுறி அல்லது கவலை இருக்கிறது?",
            "te-IN": "నమస్కారం! ఈ రోజు మీకు ఏ లక్షణం లేదా సమస్య ఉందో చెప్పండి?",
            "bn-IN": "নমস্কার! আজ আপনার কোন লক্ষণ বা উদ্বেগ আছে?",
            "kn-IN": "ನಮಸ್ಕಾರ! ಇಂದು ನಿಮಗೆ ಯಾವ ಲಕ್ಷಣ ಅಥವಾ ತೊಂದರೆ ಇದೆ?",
            "ml-IN": "നമസ്കാരം! ഇന്ന് നിങ്ങളുടെ എന്ത് ലക്ഷണമോ പ്രശ്നമോ ആണ്?",
            "gu-IN": "નમસ્તે! આજે તમને કયું લક્ષણ અથવા તકલીફ છે?",
            "pa-IN": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ! ਅੱਜ ਤੁਹਾਨੂੰ ਕਿਹੜਾ ਲੱਛਣ ਜਾਂ ਤਕਲੀਫ਼ ਹੈ?",
            "ur-IN": "السلام علیکم! آج آپ کو کون سی علامت یا پریشانی ہے؟",
        }.get(session.get("language"), "Hello! What symptom or concern would you like help checking today?")
        session["pending"] = "symptoms"
        return {"reply": localized_greeting, "profile": profile, "assessment_complete": False}
    if STOP_REQUEST.search(message):
        response = (
            "Of course—we can stop here. I’ve put together the details you shared. "
            "This demo isn’t connected to Gemini, so I can’t suggest possible causes. "
            "Please use this summary when speaking with a healthcare professional."
        )
        session["pending"] = None
        localized = {
            "ta-IN": "சரி, இங்கே நிறுத்திக்கொள்வோம். நீங்கள் பகிர்ந்த தகவல்களைச் சுருக்கமாக வைத்துள்ளேன். இந்தச் சேவை Gemini-யுடன் இணைக்கப்படவில்லை; அதனால் சாத்தியமான காரணங்களைக் கூற முடியாது. இந்தச் சுருக்கத்தை ஒரு சுகாதார நிபுணரிடம் பகிரவும்.",
            "te-IN": "సరే, ఇక్కడ ఆపుదాం. మీరు చెప్పిన వివరాలను సంక్షిప్తంగా ఉంచాను. ఈ సేవ Geminiకి అనుసంధానించబడలేదు, కాబట్టి సాధ్యమైన కారణాలను చెప్పలేను. ఈ సారాంశాన్ని వైద్య నిపుణుడితో పంచుకోండి.",
            "bn-IN": "ঠিক আছে, আমরা এখানেই থামি। আপনার দেওয়া তথ্যের একটি সারাংশ রেখেছি। এই পরিষেবাটি Gemini-র সঙ্গে যুক্ত নয়, তাই সম্ভাব্য কারণ বলতে পারি না। অনুগ্রহ করে এই সারাংশটি একজন স্বাস্থ্যকর্মীকে দেখান।",
            "kn-IN": "ಸರಿ, ಇಲ್ಲಿಗೆ ನಿಲ್ಲಿಸೋಣ. ನೀವು ಹಂಚಿಕೊಂಡ ವಿವರಗಳನ್ನು ಸಂಕ್ಷಿಪ್ತವಾಗಿ ಉಳಿಸಿದ್ದೇನೆ. ಈ ಸೇವೆ Geminiಗೆ ಸಂಪರ್ಕಗೊಂಡಿಲ್ಲ, ಆದ್ದರಿಂದ ಸಂಭವನೀಯ ಕಾರಣಗಳನ್ನು ಹೇಳಲು ಸಾಧ್ಯವಿಲ್ಲ. ಈ ಸಾರಾಂಶವನ್ನು ಆರೋಗ್ಯ ತಜ್ಞರೊಂದಿಗೆ ಹಂಚಿಕೊಳ್ಳಿ.",
            "ml-IN": "ശരി, ഇവിടെ നിർത്താം. നിങ്ങൾ പങ്കുവെച്ച വിവരങ്ങൾ ചുരുക്കി ചേർത്തിട്ടുണ്ട്. ഈ സേവനം Gemini-യുമായി ബന്ധിപ്പിച്ചിട്ടില്ലാത്തതിനാൽ സാധ്യതയുള്ള കാരണങ്ങൾ പറയാനാവില്ല. ഈ സംഗ്രഹം ഒരു ആരോഗ്യപ്രവർത്തകനുമായി പങ്കിടുക.",
            "gu-IN": "બરાબર, અહીં અટકીએ. તમે આપેલી માહિતીનો સારાંશ રાખ્યો છે. આ સેવા Gemini સાથે જોડાયેલી નથી, તેથી સંભવિત કારણો જણાવી શકતી નથી. આ સારાંશ આરોગ્ય નિષ્ણાત સાથે શેર કરો.",
            "pa-IN": "ਠੀਕ ਹੈ, ਇੱਥੇ ਰੁਕਦੇ ਹਾਂ। ਤੁਹਾਡੇ ਵੱਲੋਂ ਸਾਂਝੀ ਕੀਤੀ ਜਾਣਕਾਰੀ ਦਾ ਸਾਰ ਰੱਖਿਆ ਹੈ। ਇਹ ਸੇਵਾ Gemini ਨਾਲ ਜੁੜੀ ਨਹੀਂ ਹੈ, ਇਸ ਲਈ ਸੰਭਾਵੀ ਕਾਰਨ ਨਹੀਂ ਦੱਸ ਸਕਦੀ। ਇਹ ਸਾਰ ਕਿਸੇ ਸਿਹਤ ਮਾਹਿਰ ਨਾਲ ਸਾਂਝਾ ਕਰੋ।",
            "ur-IN": "ٹھیک ہے، ہم یہیں رک جاتے ہیں۔ آپ کی دی ہوئی معلومات کا خلاصہ تیار ہے۔ یہ سروس Gemini سے منسلک نہیں، اس لیے ممکنہ وجوہات نہیں بتا سکتی۔ براہِ کرم یہ خلاصہ کسی طبی ماہر سے شیئر کریں۔",
            "hi-IN": "ठीक है, हम यहीं रुकते हैं। आपने जो जानकारी दी है, उसे मैंने संक्षेप में रखा है। यह सेवा Gemini से जुड़ी नहीं है, इसलिए मैं संभावित कारण नहीं बता सकता। कृपया इस सारांश पर किसी स्वास्थ्य पेशेवर से बात करें।",
            "mr-IN": "ठीक आहे, आपण इथे थांबूया. तुम्ही दिलेली माहिती मी सारांशात ठेवली आहे. ही सेवा Gemini शी जोडलेली नसल्यामुळे संभाव्य कारणे सांगू शकत नाही. कृपया या सारांशाबद्दल आरोग्यतज्ज्ञांशी बोला.",
        }.get(session.get("language"), response)
        return {
            "reply": localized, "profile": profile, "assessment": localized,
            "management": localized,
            "recommendation": "Discuss the reported symptoms with a healthcare professional. Seek urgent care if symptoms worsen; call 112 in India for an emergency.",
            "assessment_complete": True,
        }
    if first_message and not profile.get("symptoms"):
        profile["symptoms"] = message
    elif session.get("pending"):
        key = session["pending"]
        existing = profile.get(key, "")
        profile[key] = f"{existing}; {message}".strip("; ") if existing else message
    session["pending"] = None

    keys = [
        ("duration", "Thanks for explaining that. When did it start, and has it changed since then?"),
        ("severity", "How much is it affecting you right now? You can use a 0–10 scale, or just say mild, moderate, or severe."),
        ("age", "So I can keep the guidance relevant, how old are you? You can skip this if you’d rather not say."),
        ("history", "Do you have any health conditions or relevant medical history I should include?"),
        ("medications", "Are you taking any medicines or supplements at the moment?"),
        ("allergies", "And do you have any allergies, especially to medicines?"),
    ]
    questions = LOCALIZED_QUESTIONS.get(session.get("language", "en-IN"), LOCALIZED_QUESTIONS["en-IN"])
    for (key, _), question in zip(keys, questions):
        if not profile.get(key):
            session["pending"] = key
            return {"reply": question, "profile": profile, "assessment_complete": False}

    response = (
        "Thanks, that gives me a useful summary. I can help organize these details, but this demo is not connected "
        "to Gemini, so I can’t responsibly suggest possible causes. Please discuss the symptoms with a healthcare "
        "professional. If they become severe or worsen quickly, seek urgent help; call 112 in India for an emergency."
    )
    response = {
        "ta-IN": "நன்றி, இது ஒரு சுருக்கத்தைத் தயாரிக்க உதவியது. இந்தச் சேவை Gemini-யுடன் இணைக்கப்படவில்லை; எனவே சாத்தியமான காரணங்களைக் கூற முடியாது. ஒரு சுகாதார நிபுணரிடம் பேசுங்கள். அறிகுறிகள் கடுமையாக இருந்தால் அல்லது வேகமாக மோசமானால் உடனடி உதவி பெறுங்கள்; இந்தியாவில் அவசரநிலைக்கு 112-ஐ அழைக்கவும்.",
        "te-IN": "ధన్యవాదాలు, ఈ వివరాలు సారాంశం రూపొందించడానికి ఉపయోగపడ్డాయి. ఈ సేవ Geminiకి అనుసంధానించబడలేదు, కాబట్టి సాధ్యమైన కారణాలను చెప్పలేను. వైద్య నిపుణుడితో మాట్లాడండి. లక్షణాలు తీవ్రమైతే లేదా వేగంగా పెరిగితే వెంటనే సహాయం పొందండి; భారతదేశంలో అత్యవసర పరిస్థితికి 112కు కాల్ చేయండి.",
        "bn-IN": "ধন্যবাদ, এতে একটি সারাংশ তৈরি করা গেল। এই পরিষেবাটি Gemini-র সঙ্গে যুক্ত নয়, তাই সম্ভাব্য কারণ বলতে পারি না। একজন স্বাস্থ্যকর্মীর সঙ্গে কথা বলুন। উপসর্গ গুরুতর হলে বা দ্রুত বাড়লে জরুরি সাহায্য নিন; ভারতে জরুরি অবস্থায় ১১২ নম্বরে ফোন করুন।",
        "kn-IN": "ಧನ್ಯವಾದಗಳು, ಈ ಮಾಹಿತಿಯಿಂದ ಸಾರಾಂಶ ಸಿದ್ಧವಾಗಿದೆ. ಈ ಸೇವೆ Geminiಗೆ ಸಂಪರ್ಕಗೊಂಡಿಲ್ಲ, ಆದ್ದರಿಂದ ಸಂಭವನೀಯ ಕಾರಣಗಳನ್ನು ಹೇಳಲು ಸಾಧ್ಯವಿಲ್ಲ. ಆರೋಗ್ಯ ತಜ್ಞರೊಂದಿಗೆ ಮಾತನಾಡಿ. ಲಕ್ಷಣಗಳು ತೀವ್ರವಾದರೆ ಅಥವಾ ಬೇಗ ಹದಗೆಟ್ಟರೆ ತಕ್ಷಣ ಸಹಾಯ ಪಡೆಯಿರಿ; ಭಾರತದಲ್ಲಿ ತುರ್ತು ಪರಿಸ್ಥಿತಿಗೆ 112ಕ್ಕೆ ಕರೆ ಮಾಡಿ.",
        "ml-IN": "നന്ദി, ഈ വിവരങ്ങൾ ഒരു സംഗ്രഹം തയ്യാറാക്കാൻ സഹായിച്ചു. ഈ സേവനം Gemini-യുമായി ബന്ധിപ്പിച്ചിട്ടില്ലാത്തതിനാൽ സാധ്യതയുള്ള കാരണങ്ങൾ പറയാനാവില്ല. ഒരു ആരോഗ്യപ്രവർത്തകനോട് സംസാരിക്കുക. ലക്ഷണങ്ങൾ ഗുരുതരമാകുകയോ വേഗത്തിൽ വഷളാകുകയോ ചെയ്താൽ ഉടൻ സഹായം തേടുക; ഇന്ത്യയിൽ അടിയന്തരാവസ്ഥയ്ക്ക് 112 വിളിക്കുക.",
        "gu-IN": "આભાર, આ માહિતીથી સારાંશ તૈયાર થયો. આ સેવા Gemini સાથે જોડાયેલી નથી, તેથી સંભવિત કારણો કહી શકતી નથી. આરોગ્ય નિષ્ણાત સાથે વાત કરો. લક્ષણો ગંભીર થાય અથવા ઝડપથી વધે તો તાત્કાલિક મદદ લો; ભારતમાં કટોકટી માટે 112 પર ફોન કરો.",
        "pa-IN": "ਧੰਨਵਾਦ, ਇਸ ਜਾਣਕਾਰੀ ਨਾਲ ਸਾਰ ਤਿਆਰ ਹੋ ਗਿਆ ਹੈ। ਇਹ ਸੇਵਾ Gemini ਨਾਲ ਜੁੜੀ ਨਹੀਂ ਹੈ, ਇਸ ਲਈ ਸੰਭਾਵੀ ਕਾਰਨ ਨਹੀਂ ਦੱਸ ਸਕਦੀ। ਕਿਸੇ ਸਿਹਤ ਮਾਹਿਰ ਨਾਲ ਗੱਲ ਕਰੋ। ਲੱਛਣ ਗੰਭੀਰ ਹੋਣ ਜਾਂ ਤੇਜ਼ੀ ਨਾਲ ਵਿਗੜਨ ਤਾਂ ਤੁਰੰਤ ਮਦਦ ਲਵੋ; ਭਾਰਤ ਵਿੱਚ ਐਮਰਜੈਂਸੀ ਲਈ 112 ਤੇ ਕਾਲ ਕਰੋ।",
        "ur-IN": "شکریہ، اس معلومات سے خلاصہ تیار ہوا۔ یہ سروس Gemini سے منسلک نہیں، اس لیے ممکنہ وجوہات نہیں بتا سکتی۔ کسی طبی ماہر سے بات کریں۔ علامات شدید ہوں یا تیزی سے بگڑیں تو فوری مدد لیں؛ بھارت میں ہنگامی حالت کے لیے 112 پر کال کریں۔",
        "hi-IN": "धन्यवाद, इससे सारांश बनाने में मदद मिली। यह सेवा Gemini से जुड़ी नहीं है, इसलिए मैं संभावित कारण नहीं बता सकता। कृपया किसी स्वास्थ्य पेशेवर से बात करें। लक्षण गंभीर हों या तेज़ी से बिगड़ें तो तुरंत मदद लें; भारत में आपात स्थिति में 112 पर कॉल करें।",
        "hi-IN": "धन्यवाद, इससे सारांश बनाने में मदद मिली। यह सेवा Gemini से जुड़ी नहीं है, इसलिए मैं संभावित कारण नहीं बता सकता। कृपया किसी स्वास्थ्य पेशेवर से बात करें। लक्षण गंभीर हों या तेज़ी से बिगड़ें तो तुरंत मदद लें; भारत में आपात स्थिति में 112 पर कॉल करें।",
        "mr-IN": "धन्यवाद, या माहितीमुळे सारांश तयार करता आला. ही सेवा Gemini शी जोडलेली नसल्यामुळे संभाव्य कारणे सांगू शकत नाही. कृपया आरोग्यतज्ज्ञांशी बोला. त्रास गंभीर झाला किंवा झपाट्याने वाढला तर तातडीने मदत घ्या; भारतात आपत्कालीन स्थितीत 112 वर कॉल करा.",
    }.get(session.get("language"), response)
    return {
        "reply": response, "profile": profile, "assessment": response,
        "management": "Arrange a clinician consultation to discuss appropriate care; seek urgent care if symptoms worsen. Call 112 in India for an emergency.",
        "recommendation": "Arrange a clinician consultation; seek urgent care if symptoms worsen. Call 112 in India for an emergency.",
        "assessment_complete": True,
    }


def save_checkin_to_db(request: Request, session_id: str, session: dict[str, Any]) -> None:
    user = current_user(request)
    db = get_db()
    if not user or db is None:
        return
    try:
        db.checkins.update_one(
            {"session_id": session_id, "user_id": user["uid"]},
            {
                "$set": {
                    "session_id": session_id,
                    "user_id": user["uid"],
                    "email": user["email"],
                    "name": user["name"],
                    "language": session.get("language", "en-IN"),
                    "profile": session.get("profile", {}),
                    "assessment": session.get("assessment", ""),
                    "management": session.get("management", ""),
                    "recommendation": session.get("recommendation", ""),
                    "updated_at": datetime.utcnow().isoformat() + "Z",
                }
            },
            upsert=True,
        )
    except Exception as exc:
        logger.warning("Could not save check-in to MongoDB (%s)", type(exc).__name__)


@app.post("/api/turn")
async def turn(body: TurnBody, request: Request):
    session = get_or_restore_session(body.session_id, body.state)
    if not session:
        raise HTTPException(404, "This conversation has expired. Please start a new one.")
    message = body.message.strip()
    if not message:
        raise HTTPException(400, "Please say or type a message.")

    first_message = len(session["history"]) == 1
    session["language"] = body.language
    session["history"].append({"role": "user", "text": message})
    if emergency(message):
        prior = session["profile"].get("symptoms", "")
        session["profile"]["symptoms"] = f"{prior}; {message}".strip("; ") if prior else message
        english_emergency = (
            "That could be an emergency. Please call 112 in India now, or your local emergency number. "
            "Please don’t wait for this chat. If possible, ask someone nearby to stay with you."
        )
        reply = {
            "hi-IN": "यह आपात स्थिति हो सकती है। भारत में अभी 112 पर कॉल करें, या अपने स्थानीय आपात नंबर पर कॉल करें। इस चैट का इंतज़ार न करें। हो सके तो किसी पास के व्यक्ति से अपने साथ रहने को कहें।",
            "mr-IN": "ही आपत्कालीन स्थिती असू शकते. भारतात आत्ताच 112 वर किंवा स्थानिक आपत्कालीन क्रमांकावर कॉल करा. या चॅटची वाट पाहू नका. शक्य असल्यास जवळच्या व्यक्तीला तुमच्यासोबत थांबायला सांगा.",
            "ta-IN": "இது அவசரநிலையாக இருக்கலாம். இந்தியாவில் இப்போதே 112 அல்லது உங்கள் உள்ளூர் அவசர எண்ணை அழைக்கவும். இந்த உரையாடலுக்காகக் காத்திருக்க வேண்டாம். முடிந்தால் அருகிலுள்ள ஒருவரை உங்களுடன் இருக்கச் சொல்லுங்கள்.",
            "te-IN": "ఇది అత్యవసర పరిస్థితి కావచ్చు. భారతదేశంలో ఇప్పుడే 112కు లేదా మీ స్థానిక అత్యవసర నంబరుకు కాల్ చేయండి. ఈ చాట్ కోసం వేచి ఉండకండి. వీలైతే దగ్గరలో ఉన్నవారిని మీతో ఉండమని అడగండి.",
            "bn-IN": "এটি জরুরি অবস্থা হতে পারে। ভারতে এখনই ১১২ বা আপনার স্থানীয় জরুরি নম্বরে ফোন করুন। এই চ্যাটের জন্য অপেক্ষা করবেন না। সম্ভব হলে কাছের কাউকে আপনার সঙ্গে থাকতে বলুন।",
            "kn-IN": "ಇದು ತುರ್ತು ಪರಿಸ್ಥಿತಿಯಾಗಿರಬಹುದು. ಭಾರತದಲ್ಲಿ ಈಗಲೇ 112ಕ್ಕೆ ಅಥವಾ ನಿಮ್ಮ ಸ್ಥಳೀಯ ತುರ್ತು ಸಂಖ್ಯೆಗೆ ಕರೆ ಮಾಡಿ. ಈ ಚಾಟ್‌ಗಾಗಿ ಕಾಯಬೇಡಿ. ಸಾಧ್ಯವಾದರೆ ಹತ್ತಿರದ ಯಾರಾದರೂ ನಿಮ್ಮ ಜೊತೆ ಇರಲು ಹೇಳಿ.",
            "ml-IN": "ഇത് അടിയന്തരാവസ്ഥയായിരിക്കാം. ഇന്ത്യയിൽ ഇപ്പോൾ തന്നെ 112-ലോ നിങ്ങളുടെ പ്രാദേശിക അടിയന്തര നമ്പറിലോ വിളിക്കുക. ഈ ചാറ്റിനായി കാത്തിരിക്കരുത്. കഴിയുമെങ്കിൽ അടുത്തുള്ള ഒരാളോട് നിങ്ങളോടൊപ്പം ഇരിക്കാൻ പറയുക.",
            "gu-IN": "આ કટોકટી હોઈ શકે છે. ભારતમાં હમણાં જ 112 અથવા તમારા સ્થાનિક કટોકટી નંબર પર ફોન કરો. આ ચેટની રાહ ન જુઓ. શક્ય હોય તો નજીકની વ્યક્તિને તમારી સાથે રહેવા કહો.",
            "pa-IN": "ਇਹ ਐਮਰਜੈਂਸੀ ਹੋ ਸਕਦੀ ਹੈ। ਭਾਰਤ ਵਿੱਚ ਹੁਣੇ 112 ਜਾਂ ਆਪਣੇ ਸਥਾਨਕ ਐਮਰਜੈਂਸੀ ਨੰਬਰ ਤੇ ਕਾਲ ਕਰੋ। ਇਸ ਚੈਟ ਦੀ ਉਡੀਕ ਨਾ ਕਰੋ। ਹੋ ਸਕੇ ਤਾਂ ਨੇੜੇ ਕਿਸੇ ਨੂੰ ਆਪਣੇ ਨਾਲ ਰਹਿਣ ਲਈ ਕਹੋ।",
            "ur-IN": "یہ ہنگامی حالت ہو سکتی ہے۔ بھارت میں ابھی 112 یا اپنے مقامی ہنگامی نمبر پر کال کریں۔ اس چیٹ کا انتظار نہ کریں۔ اگر ممکن ہو تو کسی قریبی شخص سے اپنے ساتھ رہنے کو کہیں۔",
        }.get(session["language"], english_emergency)
        emergency_rec = {
            "hi-IN": "आपातकालीन स्थिति: तुरंत 112 पर कॉल करें या नजदीकी इमरजेंसी अस्पताल जाएं। खुद गाड़ी न चलाएं और किसी को अपने पास रहने को कहें।",
            "mr-IN": "तातडीची परिस्थिती: आत्ताच 112 वर कॉल करा किंवा जवळच्या इमर्जन्सी रुग्णालयात जा. स्वतः वाहन चालवू नका.",
        }.get(session["language"], "EMERGENCY: Call 112 in India or go to the nearest emergency room immediately. Do not drive yourself and ask someone nearby to stay with you.")
        result = {"reply": reply, "profile": session["profile"], "assessment": reply,
                  "management": reply,
                  "recommendation": emergency_rec,
                  "assessment_complete": True, "emergency": True}
    elif gemini_configured():
        try:
            result = await gemini_reply(session["history"][:-1], message, session["profile"], session["language"], session.get("face_observation", ""))
        except Exception as exc:
            logger.warning("Gemini turn ended without assessment (%s)", type(exc).__name__)
            status_code = getattr(exc, "code", None)
            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in str(exc).lower() or "timed out" in str(exc).lower():
                reply = "I’m sorry, the reply is taking too long, so I haven’t assessed your symptoms yet. I’ve kept what you shared. Please try once more, or contact a healthcare professional if you need help sooner. Call 112 in India for an emergency."
            elif status_code == 429:
                reply = "The service has reached its request limit for now, so I haven’t assessed your symptoms yet. I’ve kept what you shared. Please wait a little before trying again, or contact a healthcare professional if you need help sooner. Call 112 in India for an emergency."
            elif status_code == 503:
                reply = "The health information service is temporarily busy, so I haven’t assessed your symptoms yet. I’ve kept what you shared. Please try again shortly, or contact a healthcare professional if you need help sooner. Call 112 in India for an emergency."
            else:
                reply = "I’m having trouble getting an AI response right now, so I haven’t assessed your symptoms yet. I’ve kept what you shared—please try again, or contact a healthcare professional if you need help sooner. Call 112 in India for an emergency."
            result = {"reply": reply, "profile": session["profile"], "assessment_complete": False}
    else:
        result = basic_reply(session, message, first_message)

    if isinstance(result.get("profile"), dict):
        for key in PROFILE_FIELDS:
            value = result["profile"].get(key)
            if isinstance(value, str) and value.strip():
                session["profile"][key] = value.strip()
    session["done"] = bool(result.get("assessment_complete"))
    if session["done"]:
        session["assessment"] = str(result.get("assessment") or result["reply"])
        session["management"] = str(result.get("management") or "Discuss appropriate care and next steps with a qualified healthcare professional.")
        session["recommendation"] = str(result.get("recommendation") or "Refer to the care recommendation in the conversation.")
        save_checkin_to_db(request, body.session_id, session)
    session["history"].append({"role": "assistant", "text": result["reply"]})
    return {
        "reply": result["reply"], "profile": session["profile"],
        "assessment_complete": session["done"], "emergency": bool(result.get("emergency")),
        "otc_options": result.get("otc_options") if isinstance(result.get("otc_options"), list) else [],
        "language": session["language"],
        "state": session,
    }


@app.post("/api/stop")
def stop_conversation(body: StopBody, request: Request):
    session = get_or_restore_session(body.session_id, body.state)
    if not session:
        raise HTTPException(404, "This conversation has expired. Please start a new one.")
    localized = {
        "hi-IN": "चर्चा रोक दी गई है। जो जानकारी आपने साझा की है उसका सारांश PDF में उपलब्ध है। तुरंत मदद चाहिए तो 112 पर कॉल करें।",
        "mr-IN": "चर्चा थांबवली आहे. तुम्ही दिलेल्या माहितीचा सारांश PDF मध्ये उपलब्ध आहे. लगेच मदतीची गरज असल्यास 112 वर कॉल करा.",
        "ta-IN": "உரையாடல் நிறுத்தப்பட்டது. நீங்கள் பகிர்ந்த தகவலின் சுருக்கம் PDF வடிவில் பதிவிறக்கம் செய்யலாம். உடனடி உதவி தேவை என்றால் 112-ஐ அழைக்கவும்.",
        "te-IN": "చర్చను ఆపేసాం. మీరు పంచుకున్న సమాచార సారాంశం PDFలో డౌన్లోడ్ చేయడానికి అందుబాటులో ఉంది. వెంటనే సహాయం కావాలంటే 112కు కాల్ చేయండి.",
    }.get(session["language"], "The conversation has been stopped. A summary of what you shared is ready to download. Call 112 in India now if you need urgent help.")
    session["done"] = True
    default_mgmt = {
        "hi-IN": "बताए गए लक्षणों और अगले कदमों के बारे में किसी योग्य डॉक्टर या स्वास्थ्य विशेषज्ञ से सलाह लें।",
        "mr-IN": "सांगितलेल्या लक्षणांबद्दल आणि पुढील उपायांबद्दल योग्य डॉक्टरांचा सल्ला घ्या.",
    }.get(session["language"], "Discuss the reported symptoms and appropriate next steps with a qualified healthcare professional.")
    default_rec = {
        "hi-IN": "डॉक्टर से परामर्श लें; यदि लक्षण बढ़ें या गंभीर लगें तो तुरंत चिकित्सा सहायता लें (आपात स्थिति में 112 पर कॉल करें)।",
        "mr-IN": "डॉक्टरांचा सल्ला घ्या; लक्षणे वाढल्यास तातडीने वैद्यकीय मदत घ्या (आपत्कालीन स्थितीत 112 वर कॉल करा).",
    }.get(session["language"], "Seek a clinician consultation; seek urgent care if symptoms worsen.")
    session["assessment"] = str(session["assessment"] or localized)
    session["management"] = str(session["management"] or default_mgmt)
    session["recommendation"] = str(session["recommendation"] or default_rec)
    save_checkin_to_db(request, body.session_id, session)
    session["history"].append({"role": "assistant", "text": localized})
    return {"reply": localized, "assessment_complete": True, "profile": session["profile"], "language": session["language"], "state": session}


REPORT_TEXTS = {
    "en-IN": {
        "title": "Patient Care · Symptom Summary",
        "prepared": "Prepared",
        "patient_info": "Patient information",
        "not_provided": "Not provided",
        "photo_heading": "Optional photo observation (not a diagnosis)",
        "conditions_heading": "Possible issues / conditions (unconfirmed)",
        "management_heading": "General management and next steps",
        "recommendation_heading": "Consultation recommendation",
        "disclaimer_heading": "Medical disclaimer",
        "default_management": "Discuss appropriate care and next steps with a qualified healthcare professional.",
        "default_recommendation": "Consult a qualified healthcare professional; seek urgent care if symptoms worsen (call 112 in India for emergencies).",
        "summary_prefix": "Summary prepared from the details shared so far: ",
        "no_assessment": "No assessment was provided.",
        "disclaimer": "This AI-generated summary is for discussion with a qualified healthcare professional. Possible conditions are unconfirmed and are not a diagnosis. It does not replace medical evaluation. No medicine or dosage is prescribed. For severe or rapidly worsening symptoms, seek emergency care; in India call 112.",
        "fields": FIELD_LABELS,
    },
    "hi-IN": {
        "title": "Patient Care · लक्षण सारांश",
        "prepared": "तैयार किया गया:",
        "patient_info": "रोगी की जानकारी",
        "not_provided": "जानकारी नहीं दी गई",
        "photo_heading": "वैकल्पिक फ़ोटो अवलोकन (यह निदान नहीं है)",
        "conditions_heading": "संभावित समस्याएँ / कारण (अपुष्ट)",
        "management_heading": "सामान्य देखभाल और अगले कदम",
        "recommendation_heading": "डॉक्टर से परामर्श की सलाह",
        "disclaimer_heading": "चिकित्सा अस्वीकरण",
        "default_management": "उचित देखभाल और अगले कदमों के लिए किसी योग्य डॉक्टर या स्वास्थ्य विशेषज्ञ से सलाह लें।",
        "default_recommendation": "किसी योग्य डॉक्टर से परामर्श लें; लक्षण बढ़ें या गंभीर हों तो तुरंत आपातकालीन सहायता लें (भारत में 112 पर कॉल करें)।",
        "summary_prefix": "अब तक साझा की गई जानकारी का सारांश: ",
        "no_assessment": "अभी तक कोई मूल्यांकन उपलब्ध नहीं है।",
        "disclaimer": "यह AI द्वारा तैयार सारांश केवल डॉक्टर या योग्य स्वास्थ्य विशेषज्ञ से चर्चा के लिए है। संभावित समस्याएँ अपुष्ट हैं और यह चिकित्सा निदान नहीं है। इसमें कोई दवा या खुराक नहीं बताई गई है। गंभीर या तेज़ी से बढ़ते लक्षणों के लिए तुरंत आपातकालीन सहायता लें; भारत में 112 पर कॉल करें।",
        "fields": {
            "age": "उम्र",
            "symptoms": "बताए गए लक्षण",
            "duration": "अवधि / शुरुआत",
            "severity": "गंभीरता",
            "history": "चिकित्सा इतिहास",
            "medications": "दवाइयाँ / सप्लीमेंट",
            "allergies": "एलर्जी",
        },
    },
    "mr-IN": {
        "title": "Patient Care · लक्षणांचा सारांश",
        "prepared": "तयार केले:",
        "patient_info": "रुग्णाची माहिती",
        "not_provided": "माहिती दिलेली नाही",
        "photo_heading": "पर्यायी फोटो निरीक्षण (हे निदान नाही)",
        "conditions_heading": "संभाव्य समस्या / कारणे (अनिश्चित)",
        "management_heading": "सामान्य काळजी आणि पुढील पावले",
        "recommendation_heading": "डॉक्टरांच्या सल्ल्याची शिफारस",
        "disclaimer_heading": "वैद्यकीय अस्वीकरण",
        "default_management": "योग्य काळजी आणि पुढील उपायांसाठी पात्र डॉक्टरांचा सल्ला घ्या.",
        "default_recommendation": "पात्र डॉक्टरांचा सल्ला घ्या; लक्षणे वाढल्यास तातडीने मदत घ्या (भारतात 112 वर कॉल करा).",
        "summary_prefix": "आतापर्यंत दिलेल्या माहितीचा सारांश: ",
        "no_assessment": "अद्याप मूल्यांकन उपलब्ध नाही.",
        "disclaimer": "हा AI ने तयार केलेला सारांश केवळ डॉक्टरांशी चर्चा करण्यासाठी आहे. संभाव्य कारणे निश्चित निदान नाहीत. यात कोणतेही औषध किंवा डोस दिलेला नाही. गंभीर लक्षणांसाठी तातडीने 112 वर कॉल करा.",
        "fields": {
            "age": "वय",
            "symptoms": "लक्षणे",
            "duration": "कालावधी / सुरुवात",
            "severity": "तीव्रता",
            "history": "वैद्यकीय इतिहास",
            "medications": "औषधे / सप्लिमेंट्स",
            "allergies": "ॲलर्जी",
        },
    },
}


@app.post("/api/report")
def report(body: ReportBody):
    session = get_or_restore_session(body.session_id, body.state)
    if not session:
        raise HTTPException(404, "This conversation has expired. Please start a new one.")

    patient_notes = [
        m["text"] for m in session.get("history", [])
        if m.get("role") == "user" and m.get("text")
    ]
    if not session["done"] and not patient_notes and not any(session["profile"].values()):
        raise HTTPException(409, "Share at least one symptom before downloading a summary.")

    lang = session.get("language", "en-IN")
    copy = REPORT_TEXTS.get(lang, REPORT_TEXTS["en-IN"])
    fields_map = copy["fields"]

    base_dir = os.path.dirname(os.path.abspath(__file__))
    latin_font = os.path.join(base_dir, "static", "fonts", "NotoSans.ttf")
    deva_font = os.path.join(base_dir, "static", "fonts", "NotoSansDevanagari.ttf")

    pdf = FPDF(format="Letter")
    pdf.set_margins(18, 16, 18)
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.add_page()
    pdf.add_font("Noto", "", latin_font)
    pdf.add_font("Noto", "B", latin_font)
    pdf.add_font("NotoDeva", "", deva_font)
    pdf.add_font("NotoDeva", "B", deva_font)
    pdf.set_text_shaping(True)

    primary = "NotoDeva" if lang in {"hi-IN", "mr-IN"} else "Noto"
    fallback = ["Noto"] if primary == "NotoDeva" else ["NotoDeva"]
    pdf.set_font(primary, "B", 18)
    pdf.set_fallback_fonts(fallback)
    pdf.set_text_color(23, 52, 49)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(pdf.epw, 9, copy["title"], align="C")

    pdf.set_font(primary, "", 10)
    pdf.set_text_color(100, 115, 112)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(pdf.epw, 6, f"{copy['prepared']} {datetime.now().strftime('%d %b %Y, %H:%M')}", align="C")
    pdf.ln(5)

    def add_section(heading: str, body_text: str = "") -> None:
        pdf.ln(3)
        pdf.set_font(primary, "B", 13)
        pdf.set_text_color(22, 124, 116)
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(pdf.epw, 7, heading)
        pdf.ln(1)
        if body_text:
            pdf.set_font(primary, "", 10.5)
            pdf.set_text_color(35, 45, 45)
            pdf.set_x(pdf.l_margin)
            pdf.multi_cell(pdf.epw, 6, str(body_text))

    add_section(copy["patient_info"])
    pdf.set_font(primary, "", 10.5)
    pdf.set_text_color(35, 45, 45)
    for key in PROFILE_FIELDS:
        value = session["profile"].get(key) or copy["not_provided"]
        label = fields_map.get(key, FIELD_LABELS[key])
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(pdf.epw, 6, f"{label}: {value}")
        pdf.ln(1)

    if session.get("face_observation"):
        add_section(copy["photo_heading"], session["face_observation"])

    fallback_summary = (
        copy["summary_prefix"] + " | ".join(patient_notes[-5:])
        if not session.get("assessment") and patient_notes
        else copy["no_assessment"]
    )
    add_section(copy["conditions_heading"], session.get("assessment") or fallback_summary)
    add_section(copy["management_heading"], session.get("management") or copy["default_management"])
    add_section(copy["recommendation_heading"], session.get("recommendation") or copy["default_recommendation"])
    add_section(copy["disclaimer_heading"], copy["disclaimer"])

    buffer = io.BytesIO(bytes(pdf.output()))
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=patient-care-symptom-report.pdf"},
    )
