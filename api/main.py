import os
import json
import base64
import io
import time
import tempfile
import uuid
import asyncio
from datetime import datetime

import cv2
import numpy as np

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from utils.pipeline import analyze_report
from utils.storage import load_incidents, save_incident
from utils.dl_classifier import classify_image
from utils.gemini_relief_agent import generate_relief_plan, chat_with_assistant
from utils.disaster_classifier import classify_disaster
from utils.location_extractor import extract_location
from utils.severity_prediction import predict_severity

# =====================================================
# APP
# =====================================================

app = FastAPI(
    title="CrisisLens AI API",
    version="2.0.0",
    description="AI-Powered Disaster Intelligence Platform — Full REST + WebSocket API"
)

# =====================================================
# CORS — allow all origins for dev
# =====================================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =====================================================
# REQUEST MODELS
# =====================================================

class ReportRequest(BaseModel):
    report: str

class ChatRequest(BaseModel):
    message: str
    context: str = ""

# =====================================================
# HELPERS
# =====================================================

DISASTER_TYPES = ["Flood", "Earthquake", "Landslide", "Cyclone", "Wildfire", "Unknown"]
SEVERITY_LEVELS = ["Critical", "High", "Medium", "Low"]
PAKISTAN_PROVINCES = [
    "Khyber Pakhtunkhwa", "Punjab", "Sindh", "Balochistan",
    "Gilgit-Baltistan", "Azad Kashmir", "Islamabad"
]

RECOMMENDATIONS_TEMPLATE = {
    "Flood": {
        "immediate": "Evacuate low-lying areas immediately. Turn off gas and electricity supply. Move to higher ground or designated shelters. Avoid crossing flooded roads or bridges.",
        "hour1": "Activate emergency response teams. Deploy sandbags and flood barriers. Set up temporary shelters in schools and community buildings. Distribute life jackets and flotation devices.",
        "hour6": "Establish relief camps with food, water, and medical supplies. Coordinate with NGOs for rescue operations. Begin damage assessment of infrastructure.",
        "recovery": "Conduct full damage assessment. Implement disease prevention measures (water purification, mosquito control). Rebuild damaged infrastructure with flood-resistant designs."
    },
    "Earthquake": {
        "immediate": "Drop, cover, and hold on. Stay away from windows and heavy furniture. If outdoors, move to open areas away from buildings. Expect aftershocks.",
        "hour1": "Initiate search and rescue operations. Check for gas leaks and structural damage. Set up field hospitals for casualties. Establish communication with affected areas.",
        "hour6": "Deploy heavy machinery for debris removal. Set up temporary shelters for displaced persons. Restore critical infrastructure (power, water,通信).",
        "recovery": "Structural integrity assessment of all buildings. Provide psychosocial support to survivors. Implement earthquake-resistant building codes for reconstruction."
    }
}

DEFAULT_RECOMMENDATIONS = {
    "immediate": "Activate emergency protocols. Assess situation and secure the area. Alert relevant authorities.",
    "hour1": "Mobilize response teams and resources. Establish communication with affected zones.",
    "hour6": "Scale up relief operations. Coordinate with government and NGO partners.",
    "recovery": "Conduct comprehensive assessment. Plan long-term rehabilitation and rebuilding."
}


def get_recommendations(disaster_type: str):
    return RECOMMENDATIONS_TEMPLATE.get(disaster_type, DEFAULT_RECOMMENDATIONS)


def infer_province(location: str) -> str:
    if not location or location == "Unknown":
        return "Unknown"
    loc_lower = location.lower()
    for prov in PAKISTAN_PROVINCES:
        if prov.lower() in loc_lower:
            return prov
    province_map = {
        "kpk": "Khyber Pakhtunkhwa", "peshawar": "Khyber Pakhtunkhwa", "swat": "Khyber Pakhtunkhwa",
        "abbottabad": "Khyber Pakhtunkhwa", "mardan": "Khyber Pakhtunkhwa",
        "lahore": "Punjab", "multan": "Punjab", "faisalabad": "Punjab", "rawalpindi": "Punjab",
        "islamabad": "Islamabad",
        "karachi": "Sindh", "hyderabad": "Sindh", "sukkur": "Sindh", "thatta": "Sindh",
        "quetta": "Balochistan", "gwadar": "Balochistan",
        "gilgit": "Gilgit-Baltistan", "skardu": "Gilgit-Baltistan",
        "muzaffarabad": "Azad Kashmir", "mirpur": "Azad Kashmir"
    }
    for key, prov in province_map.items():
        if key in loc_lower:
            return prov
    return "Unknown"


# =====================================================
# ROOT
# =====================================================

@app.get("/")
def root():
    return {
        "message": "CrisisLens AI Backend Running",
        "version": "2.0.0"
    }


# =====================================================
# HEALTH CHECK
# =====================================================

@app.get("/health")
def health():
    return {"status": "healthy"}


# =====================================================
# STATS — Dashboard analytics (by_type, by_priority)
# =====================================================

@app.get("/api/stats")
def stats():
    try:
        incidents = load_incidents()
        by_type = {}
        by_priority = {}
        for inc in incidents:
            dt = inc.get("disaster", "Unknown")
            sev = inc.get("severity", "Unknown")
            by_type[dt] = by_type.get(dt, 0) + 1
            by_priority[sev] = by_priority.get(sev, 0) + 1
        return {"by_type": by_type, "by_priority": by_priority}
    except Exception:
        return {"by_type": {"Flood": 0, "Earthquake": 0}, "by_priority": {"High": 0, "Medium": 0, "Low": 0}}


# =====================================================
# STATUS — System health for dashboard
# =====================================================

@app.get("/api/status")
def status():
    try:
        incidents = load_incidents()
        groq_key = os.getenv("GROQ_API_KEY", "")
        gemini_key = os.getenv("GEMINI_API_KEY", "")
        return {
            "status": "healthy",
            "database_records": len(incidents),
            "models_loaded": True,
            "groq_api_configured": bool(groq_key and groq_key != "your_groq_api_key_here"),
            "gemini_api_configured": bool(gemini_key and gemini_key != "your_gemini_api_key_here"),
            "version": "2.0.0"
        }
    except Exception:
        return {"status": "degraded", "database_records": 0, "models_loaded": False, "groq_api_configured": False}


# =====================================================
# INCIDENTS — Paginated, filtered, searchable
# =====================================================

@app.get("/api/incidents")
def get_incidents(
    page: int = Query(1, ge=1),
    limit: int = Query(8, ge=1, le=100),
    q: str = Query(""),
    disaster_type: str = Query(""),
    priority: str = Query(""),
    province: str = Query("")
):
    try:
        all_incidents = load_incidents()
        results = []
        for inc in all_incidents:
            label = inc.get("disaster", "Unknown")
            location = inc.get("location", "Unknown")
            severity = inc.get("severity", "Unknown")
            authenticity = inc.get("authenticity", "Unknown")
            report_text = inc.get("report", "")

            if q and q.lower() not in label.lower() and q.lower() not in location.lower() and q.lower() not in report_text.lower():
                continue
            if disaster_type and disaster_type.lower() != label.lower():
                continue
            if priority and priority.lower() != severity.lower():
                continue
            if province:
                inc_prov = infer_province(location)
                if province.lower() != inc_prov.lower():
                    continue

            results.append({
                "label": label,
                "priority": severity,
                "province": infer_province(location),
                "location": location,
                "text": report_text[:300],
                "authenticity": authenticity
            })

        total = len(results)
        pages = max(1, (total + limit - 1) // limit)
        start = (page - 1) * limit
        end = start + limit
        return {
            "total": total,
            "pages": pages,
            "results": results[start:end]
        }
    except Exception:
        return {"total": 0, "pages": 1, "results": []}


# =====================================================
# RECENT ANALYSES — Live feed for dashboard map
# =====================================================

@app.get("/api/recent_analyses")
def recent_analyses():
    try:
        incidents = load_incidents()
        recent = incidents[-20:] if len(incidents) > 20 else incidents
        results = []
        for i, inc in enumerate(recent):
            results.append({
                "id": f"INC-{i}",
                "disaster": inc.get("disaster", "Unknown"),
                "location": inc.get("location", "Unknown"),
                "severity": inc.get("severity", "Unknown"),
                "confidence": 0.85,
                "authenticity": inc.get("authenticity", "Unverified"),
                "report": inc.get("report", "No details provided.")[:200]
            })
        return {"results": results}
    except Exception:
        return {"results": []}


# =====================================================
# ANALYZE — Full crisis pipeline (text report)
# =====================================================

@app.post("/api/analyze")
def analyze(data: ReportRequest):
    try:
        result = analyze_report(data.report)
        disaster = result.get("disaster", "Unknown")
        location = result.get("location", "Unknown")
        severity = result.get("severity", "Medium")
        authenticity = result.get("authenticity", "Likely Real")
        recs = get_recommendations(disaster)
        confidence = 0.88 if authenticity == "Likely Real" else 0.65

        alerts = {
            "citizen": result.get("citizen_alert", "Citizen alert not available."),
            "ngo": result.get("ngo_alert", "NGO alert not available."),
            "government": result.get("government_alert", "Government alert not available.")
        }

        return {
            "data": {
                "disaster": disaster,
                "confidence": confidence,
                "severity": severity,
                "authenticity": authenticity,
                "location": location,
                "recommendations": recs,
                "alerts": alerts,
                "dl_result": result.get("dl_result")
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =====================================================
# ANALYZE IMAGE — Upload image → DL classify → Vision → pipeline
# =====================================================

@app.post("/api/analyze-image")
async def analyze_image(image: UploadFile = File(...)):
    try:
        contents = await image.read()
        img_bytes = io.BytesIO(contents)

        # DL classification
        dl_result = classify_image(contents)

        # Gemini Vision analysis
        with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as tmp:
            tmp.write(contents)
            tmp_path = tmp.name

        try:
            from utils.vision_report_generator import generate_incident_report
            vision_analysis = generate_incident_report(tmp_path)
        except Exception:
            vision_analysis = "Vision analysis unavailable."
        finally:
            os.unlink(tmp_path)

        # Text pipeline on vision output
        pipeline_result = analyze_report(vision_analysis, image_bytes=contents)

        disaster = pipeline_result.get("disaster", dl_result.get("dl_prediction", "Unknown"))
        severity = pipeline_result.get("severity", "Medium")
        location = pipeline_result.get("location", "Unknown")
        authenticity = pipeline_result.get("authenticity", "Likely Real")
        dl_conf = dl_result.get("dl_confidence", 0.8)

        return {
            "success": True,
            "disaster_type": disaster.split("|")[0].strip() if "|" in disaster else disaster,
            "severity_label": severity,
            "severity": {"Critical": 5, "High": 4, "Medium": 3, "Low": 2}.get(severity, 3),
            "confidence": round(dl_conf * 100, 1) if dl_conf else 85.0,
            "observations": [
                f"DL model classifies as {disaster}",
                f"Location identified: {location}",
                f"Authenticity: {authenticity}"
            ],
            "risks": [
                f"{severity} severity level detected",
                "Infrastructure potentially affected",
                "Population in area may need assistance"
            ],
            "recommended_actions": [
                f"Issue {severity.lower()} severity alert for {location}",
                "Deploy emergency response teams",
                "Establish communication with local authorities"
            ],
            "dl_result": dl_result,
            "error": None
        }
    except Exception as e:
        err = str(e)
        if "clipboard" in err and "does not support image" in err:
            err = "Image analysis failed: The AI model does not support this image format. Please try a different image or contact support."
        return {"success": False, "error": err}


# =====================================================
# VIDEO ANALYZE — Full video file (OpenCV frame-by-frame heuristic)
# =====================================================

@app.post("/api/video/analyze")
async def analyze_video(
    frame: UploadFile = File(...),
    source: str = Form("upload")
):
    try:

        start_time = time.time()

        # Save uploaded video
        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".mp4"
        ) as tmp:

            tmp.write(await frame.read())
            video_path = tmp.name

        # Open video
        cap = cv2.VideoCapture(video_path)

        if not cap.isOpened():

            return {
                "error": "Could not open video"
            }

        total_frames = 0
        analyzed_frames = 0

        flood_score = 0
        earthquake_score = 0

        while True:

            success, img = cap.read()

            if not success:
                break

            total_frames += 1

            # Analyze every 15th frame
            if total_frames % 15 != 0:
                continue

            analyzed_frames += 1

            blue_mean = np.mean(img[:, :, 0])

            gray = cv2.cvtColor(
                img,
                cv2.COLOR_BGR2GRAY
            )

            variance = np.var(gray)

            if blue_mean > 120:
                flood_score += 1

            if variance > 2500:
                earthquake_score += 1

        cap.release()

        if flood_score > earthquake_score:

            disaster_type = "Flood"
            confidence = min(
                flood_score /
                max(analyzed_frames, 1),
                0.99
            )

        elif earthquake_score > flood_score:

            disaster_type = "Earthquake"
            confidence = min(
                earthquake_score /
                max(analyzed_frames, 1),
                0.99
            )

        else:

            disaster_type = "No disaster detected"
            confidence = 0.01

        if confidence > 0.70:

            severity = "High"
            risk_level = "Critical Risk"

        elif confidence > 0.40:

            severity = "Medium"
            risk_level = "Moderate Risk"

        else:

            severity = "Low"
            risk_level = "Low Risk"

        return {

            "disaster_type": disaster_type,

            "severity": severity,

            "risk_level": risk_level,

            "confidence": round(
                confidence,
                4
            ),

            "scene_description":
                f"{disaster_type} analysis completed.",

            "timeline": [

                f"Frames Processed: {total_frames}",

                f"Frames Analyzed: {analyzed_frames}",

                f"Source: {source}"
            ],

            "objects_detected": [
                disaster_type
            ],

            "overlay_tags": [
                disaster_type,
                severity,
                risk_level
            ],

            "inference_ms": int(
                (time.time() - start_time) * 1000
            ),

            "location": "Analysis in progress"
        }

    except Exception as e:

        import traceback

        traceback.print_exc()

        return {
            "error": str(e)
        }


# =====================================================
# CHAT — Conversational AI Assistant
# =====================================================

@app.post("/api/chat")
def chat(data: ChatRequest):
    try:
        answer = chat_with_assistant(
            user_message=data.message,
            chat_history=[],
            context={"report": data.context[:500] if data.context else ""}
        )
        return {"response": answer}
    except Exception as e:
        err = str(e)
        if "clipboard" in err and "does not support image" in err:
            err = "I can only process text. Please use the Upload button 📁 to attach images for analysis."
        return {"error": err, "response": "Assistant is temporarily unavailable. Please retry in a moment."}


# =====================================================
# WEBSOCKET — Gemini Live (voice + video streaming)
# =====================================================

@app.websocket("/api/ws/gemini-live")
async def websocket_gemini_live(websocket: WebSocket):
    await websocket.accept()
    gemini_key = os.getenv("GEMINI_API_KEY", "")

    print("[WS] Gemini Live WebSocket connected")

    try:
        while True:
            message = await websocket.receive()

            if message.get("type") == "websocket.receive":
                raw = message.get("text")
                if raw:
                    try:
                        payload = json.loads(raw)
                        msg_type = payload.get("type", "")

                        if msg_type == "audio":
                            audio_b64 = payload.get("data", "")
                            if audio_b64:
                                audio_bytes = base64.b64decode(audio_b64)

                        elif msg_type == "video":
                            video_b64 = payload.get("data", "")
                            if video_b64:
                                if "," in video_b64:
                                    video_b64 = video_b64.split(",")[1]
                                video_bytes = base64.b64decode(video_b64)
                                dl_result = classify_image(video_bytes)
                                eq_prob = dl_result.get("earthquake_probability", 0.0) or 0.0
                                fl_prob = dl_result.get("flood_probability", 0.0) or 0.0
                                pred = dl_result.get("dl_prediction", "Unknown")

                                await websocket.send_json({
                                    "type": "briefing",
                                    "result": {
                                        "disaster_type": pred.split("|")[0].strip() if "|" in pred else pred,
                                        "severity": "High" if eq_prob > 0.7 or fl_prob > 0.7 else "Medium",
                                        "risk_level": "Immediate attention needed" if eq_prob > 0.8 or fl_prob > 0.8 else "Monitor",
                                        "confidence": max(eq_prob, fl_prob),
                                        "scene_description": f"Live analysis: {pred}",
                                        "inference_ms": round(time.time() * 1000) % 10000,
                                        "objects_detected": [],
                                        "overlay_tags": [f"EQ:{eq_prob*100:.0f}%", f"FL:{fl_prob*100:.0f}%"],
                                        "timeline": ["Live video frame analyzed"],
                                        "location": "Live feed"
                                    }
                                })

                        elif msg_type == "question":
                            question_text = payload.get("text", "")
                            if question_text:
                                answer = chat_with_assistant(
                                    user_message=question_text,
                                    chat_history=[],
                                    context={"report": "Live voice/video query from field operator"}
                                )
                                await websocket.send_json({
                                    "type": "briefing",
                                    "result": {
                                        "disaster_type": "Query",
                                        "severity": "Info",
                                        "risk_level": "Advisory",
                                        "scene_description": answer,
                                        "confidence": 0.9,
                                        "inference_ms": 0,
                                        "objects_detected": [],
                                        "overlay_tags": [],
                                        "timeline": ["AI response generated"],
                                        "location": "Query response"
                                    }
                                })

                    except json.JSONDecodeError:
                        pass
                elif message.get("bytes"):
                    binary_data = message["bytes"]

            elif message.get("type") == "websocket.disconnect":
                break

    except WebSocketDisconnect:
        print("[WS] Gemini Live WebSocket disconnected")
    except Exception as e:
        print(f"[WS] Error: {e}")
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# =====================================================
# ANALYTICS — Legacy endpoint
# =====================================================

@app.get("/analytics")
def analytics():
    try:
        incidents = load_incidents()
        total_reports = len(incidents)
        flood_reports = sum(1 for i in incidents if str(i.get("disaster", "")).lower() == "flood")
        earthquake_reports = sum(1 for i in incidents if str(i.get("disaster", "")).lower() == "earthquake")
        high_severity = sum(1 for i in incidents if str(i.get("severity", "")).lower() == "high")
        medium_severity = sum(1 for i in incidents if str(i.get("severity", "")).lower() == "medium")
        low_severity = sum(1 for i in incidents if str(i.get("severity", "")).lower() == "low")
        return {
            "total_reports": total_reports,
            "flood_reports": flood_reports,
            "earthquake_reports": earthquake_reports,
            "high_severity_reports": high_severity,
            "medium_severity_reports": medium_severity,
            "low_severity_reports": low_severity
        }
    except Exception as e:
        return {"error": str(e)}


# =====================================================
# RUN
# =====================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("api.main:app", host="0.0.0.0", port=8000, reload=True)
