# Patient Care — Voice-Based Symptom Assistant
live project: https://azharpatientcare.vercel.app/
Patient Care is a small, three-step patient check-in app with a single-screen desktop layout. It uses an optional browser camera photo, a voice or text symptom interview, FastAPI, the Gemini API, browser speech synthesis, and ReportLab to create a downloadable PDF summary.

## What it does

- Starts with an optional camera photo check, followed by a short spoken greeting and adaptive symptom questions. The photo step can be skipped.
- With explicit consent, sends a small camera image to Gemini for a limited observation of clearly visible facial appearance. It does not assign a weakness score, diagnose a stroke, or use a normal-looking image to rule out an emergency. The image is not saved by this app or included in the PDF; the observation text may be included.
- Collects age, symptoms, duration, severity, medical history, medications, and allergies as the conversation allows.
- Uses Gemini to discuss up to three possible, unconfirmed conditions, general management information, and an emergency, urgent, or routine consultation recommendation. It must not diagnose or prescribe medicines or dosages.
- Provides a language selector for English, Hindi, Tamil, Telugu, Bengali, Marathi, Kannada, Malayalam, Gujarati, Punjabi, and Urdu. Select the language you plan to speak before using the microphone.
- Lets you adjust speech speed and choose a female voice when your browser has an identifiable voice available for that language.
- Creates a PDF summary after the symptom interview, with patient details, possible conditions, recommendations, and any optional text observation from the photo check. The photo itself is never placed in the PDF.
- Checks for several emergency warning phrases and directs patients in India to call 112. Do not rely on this check to identify every emergency.

## Requirements

- Python 3.10 or newer
- A Gemini API key for AI-powered interviews
- A supported browser with microphone access (Chrome or Edge recommended)

## Setup and run

Open a terminal in the project directory for the commands below.

### Windows PowerShell

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

If PowerShell blocks virtual-environment activation, use Command Prompt instead:

```bat
py -3 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
copy .env.example .env
```

### macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
```

### Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
```

### Add your Gemini API key

Open the `.env` file you just copied and replace the placeholder:

```dotenv
GEMINI_API_KEY=your_real_api_key_here
GEMINI_MODEL=gemini-3.8-flash
```

Keep `.env` private and do not commit it. The key is read by the Python backend; it is not placed in browser JavaScript. Without a key, the basic interview can collect details but cannot provide Gemini-powered possible conditions.

### Start the server

With the virtual environment activated, run this on Windows, macOS, or Linux:

```bash
python -m uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

This is live deploy project directly open copy link and paste in your browser https://azharpatientcare.vercel.app/ Leave the terminal running while you use Patient Care. Stop the server with `Ctrl+C`.

## Using voice and language settings

1. Choose the conversation language and voice settings in the separate settings panel beside the check-in.
2. Allow camera access if you choose **Open camera**. Read and accept the photo consent before sending it for the optional visual check, or select **Skip photo and start questions**.
3. Allow microphone access when the browser asks, then tap **Tap to speak**. Choose the language you plan to speak before tapping the microphone.
4. If speech recognition or the camera is unavailable, type your message or skip the photo.

Speech recognition and speech synthesis vary by browser and operating system. Speech recognition may use a service provided by the browser vendor. Female voice selection uses available browser voice names as a hint; some languages or devices may not provide a recognizable female voice. The selected speed applies to spoken replies.

## Troubleshooting

- **Microphone not working:** Use Chrome or Edge, allow microphone access for `127.0.0.1`, and check the operating system's microphone privacy settings. Select the language you are speaking before tapping the microphone.
- **Gemini says it reached a request limit:** This is a Gemini API quota or rate-limit response. Wait before retrying and check the key's project usage and limits in Google AI Studio. A valid key can still have limits.
- **Gemini is unavailable:** Patient Care may retry briefly, then tell the user no assessment was made. The conversation is not a substitute for seeking medical care.
- **Female voice is unavailable:** The browser may not provide a recognizable female voice for the selected language; Patient Care then uses the browser's default voice.
- **Port 8000 is already in use:** Stop the other server process or start this app on another port, such as `--port 8001`, then open the matching local URL.

## Project files

- `main.py` — FastAPI endpoints, in-memory interview state, Gemini requests, emergency phrase checks, and PDF generation.
- `static/index.html` — Chat and voice controls.
- `static/styles.css` — Healthcare interface styling.
- `static/app.js` — Microphone, speech recognition, speech synthesis, language selection, and browser interactions.
- `requirements.txt` — Python dependencies.
- `.env.example` — Gemini configuration template.

## Privacy and medical limits

Conversation state is stored in server memory and is cleared when the server restarts. The app has no accounts or persistent database. When Gemini is configured, conversation text and any explicitly consented photo are sent to Google's Gemini API. The photo is used for that request and is not stored in the app's session or PDF; the resulting text observation can be stored in the session and PDF. Browser speech recognition may also use the browser vendor's service.

A face photo cannot measure muscle weakness or reliably identify or rule out a stroke. Sudden facial drooping, one-sided face/arm/leg weakness, or trouble speaking needs urgent emergency attention regardless of a photo result. In India call **112**; do not wait for this app.

Patient Care provides general information, not a diagnosis. It does not replace a clinician or emergency services. Do not wait for the app during a medical emergency. In India call **112**; elsewhere use the local emergency number.
