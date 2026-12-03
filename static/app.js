const $ = (selector) => document.querySelector(selector);
const messages = $('#messages');
const input = $('#input');
const languageSelect = $('#language');
const voiceModeSelect = $('#voice-mode');
const faceStage = $('#face-stage');
const loginScreen = $('#login-screen');
const dashboardApp = $('#dashboard-app');
const interviewStage = $('#interview-stage');
const cameraVideo = $('#camera-video');
const supportedLanguages = new Set(['en-IN', 'hi-IN', 'ta-IN', 'te-IN', 'bn-IN', 'mr-IN', 'kn-IN', 'ml-IN', 'gu-IN', 'pa-IN', 'ur-IN']);
let sessionId = null;
let sessionState = null;
let currentUser = null;
let authToken = localStorage.getItem('patient-care-token') || '';
let recognition = null;
let listening = false;
let sending = false;
let voiceDraft = '';
let currentSpeech = null;
let cameraStream = null;
let faceImageData = '';
let faceObservation = '';
let voiceModeActive = false;

const scriptLanguages = [
  [/\p{Script=Devanagari}/u, 'hi-IN'], [/\p{Script=Tamil}/u, 'ta-IN'],
  [/\p{Script=Telugu}/u, 'te-IN'], [/\p{Script=Bengali}/u, 'bn-IN'],
  [/\p{Script=Gujarati}/u, 'gu-IN'], [/\p{Script=Gurmukhi}/u, 'pa-IN'],
  [/\p{Script=Kannada}/u, 'kn-IN'], [/\p{Script=Malayalam}/u, 'ml-IN'],
  [/\p{Script=Arabic}/u, 'ur-IN'],
];

function browserLanguage() {
  for (const locale of navigator.languages || [navigator.language]) {
    const base = (locale || '').split('-')[0].toLowerCase();
    const match = [...supportedLanguages].find((code) => code.toLowerCase().startsWith(`${base}-`));
    if (match) return match;
  }
  return 'en-IN';
}
function detectScriptLanguage(text, preferred = languageSelect.value) {
  if (/\p{Script=Devanagari}/u.test(text) && ['hi-IN', 'mr-IN'].includes(preferred)) return preferred;
  return scriptLanguages.find(([pattern]) => pattern.test(text))?.[1] || null;
}
function currentLanguage(text = '') {
  const detected = detectScriptLanguage(text);
  if (detected) {
    languageSelect.value = detected;
    localStorage.setItem('patient-care-language', detected);
    return detected;
  }
  return languageSelect.value || 'en-IN';
}
function networkMessage(error, duringStart = false) {
  if (error instanceof TypeError || error.message === 'Failed to fetch') {
    const origin = window.location.origin;
    return duringStart
      ? `Can’t reach Patient Care at ${origin}. Please check your connection and try again.`
      : 'Connection to Patient Care was lost. Please check your connection and try again.';
  }
  return error.message;
}

function addMessage(text, role) {
  $('#empty')?.remove();
  const message = document.createElement('div');
  message.className = `message ${role}`;
  message.textContent = text;
  messages.append(message);
  messages.scrollTop = messages.scrollHeight;
  return message;
}
function addOtcCards(options) {
  if (!Array.isArray(options) || !options.length) return;
  const wrap = document.createElement('div');
  wrap.className = 'otc-cards';
  options.slice(0, 2).forEach((item) => {
    if (!item || !item.name) return;
    const query = encodeURIComponent(item.search_query || item.name);
    const card = document.createElement('div');
    card.className = 'otc-card';
    card.innerHTML = `
      <img src="/static/tablet-3d.jpg" alt="${item.name}" class="otc-img">
      <div class="otc-info">
        <div class="otc-badge">OTC Reference · Confirm with doctor/pharmacist</div>
        <h4></h4>
        <p class="otc-purpose"></p>
        <p class="otc-cost"></p>
        <p class="otc-tip"></p>
        <div class="otc-links">
          <a href="https://www.1mg.com/search/all?name=${query}" target="_blank" rel="noopener">1mg</a>
          <a href="https://pharmeasy.in/search/all?name=${query}" target="_blank" rel="noopener">PharmEasy</a>
          <a href="https://www.apollopharmacy.in/search-medicines/${query}" target="_blank" rel="noopener">Apollo 24|7</a>
          <a href="https://janaushadhi.gov.in/" target="_blank" rel="noopener">Jan Aushadhi (Low Cost)</a>
        </div>
      </div>`;
    card.querySelector('h4').textContent = item.name;
    card.querySelector('.otc-purpose').textContent = item.purpose || '';
    card.querySelector('.otc-cost').textContent = item.approx_cost ? `Est. Cost: ${item.approx_cost}` : '';
    card.querySelector('.otc-tip').textContent = item.low_cost_tip || '';
    wrap.append(card);
  });
  if (wrap.children.length) {
    messages.append(wrap);
    messages.scrollTop = messages.scrollHeight;
  }
}

const femaleVoiceName = /\b(female|woman|samantha|victoria|karen|susan|zira|hazel|heera|veena|lekha|tessa|moira|ava|aria|jenny|joanna|kendra|kimberly|salli|ivy|raveena|sarah|lisa|allison|catherine)\b/i;
function chooseVoice(language) {
  if (!('speechSynthesis' in window)) {
    $('#voice-note').textContent = 'Spoken replies are not available in this browser; replies remain visible as text.';
    return null;
  }
  const voices = window.speechSynthesis.getVoices();
  const baseLanguage = language.split('-')[0].toLowerCase();
  const matching = voices.filter((item) => item.lang.toLowerCase() === language.toLowerCase())
    .concat(voices.filter((item) => item.lang.toLowerCase().startsWith(`${baseLanguage}-`)
      && item.lang.toLowerCase() !== language.toLowerCase()));
  if (voiceModeSelect.value === 'female') {
    const femaleVoice = matching.find((item) => femaleVoiceName.test(item.name));
    if (femaleVoice) {
      $('#voice-note').textContent = `Female voice: ${femaleVoice.name}`;
      return femaleVoice;
    }
    $('#voice-note').textContent = matching.length
      ? `No identified female voice; using ${matching[0].name}.`
      : `No installed ${language} voice was found. Text replies still work; install a ${language} voice in your device settings for speech.`;
  } else {
    $('#voice-note').textContent = matching.length
      ? `Voice available: ${matching[0].name}`
      : `No installed ${language} voice was found. Text replies still work; install a ${language} voice in your device settings for speech.`;
  }
  return matching[0] || null;
}
function speak(text, language = currentLanguage()) {
  if (!('speechSynthesis' in window)) {
    if (voiceModeActive) stopVoiceMode('Speech playback is unavailable here. You can continue by typing.');
    return;
  }
  window.speechSynthesis.cancel();
  currentSpeech = new SpeechSynthesisUtterance(text);
  currentSpeech.rate = Number($('#speed').value || 1);
  currentSpeech.lang = language;
  const voice = chooseVoice(language);
  if (voice) currentSpeech.voice = voice;
  currentSpeech.onstart = () => {
    setVoiceState('speaking', 'Patient Care is speaking…');
    const skipBtn = $('#skip-speech');
    if (skipBtn) skipBtn.hidden = false;
  };
  currentSpeech.onend = () => {
    const skipBtn = $('#skip-speech');
    if (skipBtn) skipBtn.hidden = true;
    if (voiceModeActive) window.setTimeout(startVoiceListening, 250);
    else setVoiceState('idle', 'Tap the microphone to start voice mode');
  };
  currentSpeech.onerror = () => {
    const skipBtn = $('#skip-speech');
    if (skipBtn) skipBtn.hidden = true;
    if (voiceModeActive) stopVoiceMode('Voice playback failed. You can continue by typing.');
  };
  window.speechSynthesis.speak(currentSpeech);
}

function setVoiceState(state, message) {
  $('#voice-visualizer').dataset.state = state;
  $('#voice-status').textContent = message;
}
function stopVoiceMode(message = 'Voice mode paused') {
  voiceModeActive = false;
  if (listening) recognition?.stop();
  window.speechSynthesis?.cancel();
  const skipBtn = $('#skip-speech');
  if (skipBtn) skipBtn.hidden = true;
  $('#mic').classList.remove('listening', 'voice-active');
  $('#mic-label').textContent = recognition ? 'Start voice mode' : 'Voice not supported';
  setVoiceState('idle', message);
}
$('#skip-speech')?.addEventListener('click', () => {
  window.speechSynthesis?.cancel();
  const skipBtn = $('#skip-speech');
  if (skipBtn) skipBtn.hidden = true;
  if (voiceModeActive) {
    startVoiceListening();
  } else {
    setVoiceState('idle', 'Speech skipped — ask your next question');
    input.focus();
  }
});
function startVoiceListening() {
  if (!voiceModeActive || !recognition || sending || window.speechSynthesis?.speaking) return;
  recognition.lang = currentLanguage();
  try { recognition.start(); }
  catch (error) {
    const messageText = 'Microphone could not start. Allow microphone access for this site, then try again or type instead.';
    addMessage(messageText, 'assistant');
    stopVoiceMode(messageText);
  }
}

function setDownloadEnabled(enabled) {
  $('#download').disabled = !enabled;
  const headerBtn = $('#header-download');
  if (headerBtn) headerBtn.disabled = !enabled;
}
function setBusy(busy) {
  sending = busy;
  $('#send').disabled = busy;
  input.disabled = busy;
  $('#mic').disabled = busy || !recognition;
}

function setFlowStep(active) {
  const order = ['camera', 'symptoms', 'report'];
  document.querySelectorAll('.step').forEach((step) => {
    const index = order.indexOf(step.dataset.step);
    const activeIndex = order.indexOf(active);
    step.classList.toggle('active', step.dataset.step === active);
    step.classList.toggle('complete', index < activeIndex);
  });
}

function stopCamera() {
  if (cameraStream) cameraStream.getTracks().forEach((track) => track.stop());
  cameraStream = null;
  if (cameraVideo) cameraVideo.srcObject = null;
  $('#camera-live').hidden = true;
}

async function startCamera() {
  const status = $('#camera-status');
  status.textContent = '';
  if (!navigator.mediaDevices?.getUserMedia) {
    status.textContent = 'Camera access is not available in this browser. You can skip the photo and continue.';
    return;
  }
  try {
    cameraStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'user' }, audio: false });
    cameraVideo.srcObject = cameraStream;
    $('#camera-live').hidden = false;
    $('#camera-placeholder').hidden = true;
    $('#camera-start').hidden = true;
    $('#upload-photo').hidden = true;
    $('#photo-preview').hidden = true;
    $('#face-result').hidden = true;
  } catch {
    status.textContent = 'I couldn’t open the camera. Check camera permission, or skip the photo and continue.';
  }
}

function resetPhotoStage() {
  stopCamera();
  faceImageData = '';
  faceObservation = '';
  $('#camera-status').textContent = '';
  $('#camera-start').hidden = false;
  $('#upload-photo').hidden = false;
  $('#photo-upload-input').value = '';
  $('#camera-placeholder').hidden = false;
  $('#photo-preview').hidden = true;
  $('#face-result').hidden = true;
  $('#photo-image').removeAttribute('src');
  $('#photo-consent').checked = false;
  $('#analyze-photo').disabled = true;
  $('#analyze-photo').textContent = 'Analyze photo & suggest questions';
}

async function startConversation(observation = '') {
  setBusy(true);
  const language = currentLanguage();
  try {
    const response = await fetch('/api/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ language, face_observation: observation }),
    });
    if (!response.ok) throw new Error('Could not start a conversation. Please refresh and try again.');
    const data = await response.json();
    sessionId = data.session_id;
    sessionState = data.state || null;
    faceStage.hidden = true;
    interviewStage.hidden = false;
    setFlowStep('symptoms');
    messages.innerHTML = '';
    addMessage(data.reply, 'assistant');
    setDownloadEnabled(false);
    $('#quick-symptoms').hidden = Boolean(observation);
    speak(data.reply, data.language || language);
  } catch (error) {
    $('#camera-status').textContent = networkMessage(error, true);
  } finally {
    setBusy(false);
  }
}

$('#camera-start').addEventListener('click', startCamera);
$('#capture-photo').addEventListener('click', () => {
  const width = cameraVideo.videoWidth;
  const height = cameraVideo.videoHeight;
  if (!width || !height) {
    $('#camera-status').textContent = 'The camera is not ready yet. Please wait a moment and try again.';
    return;
  }
  const scale = Math.min(1, 640 / width);
  const canvas = $('#face-canvas');
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  canvas.getContext('2d').drawImage(cameraVideo, 0, 0, canvas.width, canvas.height);
  faceImageData = canvas.toDataURL('image/jpeg', 0.78);
  $('#photo-image').src = faceImageData;
  $('#camera-status').textContent = '';
  stopCamera();
  $('#camera-start').hidden = true;
  $('#upload-photo').hidden = true;
  $('#photo-preview').hidden = false;
  $('#face-result').hidden = true;
});
$('#upload-photo').addEventListener('click', () => $('#photo-upload-input').click());
$('#photo-upload-input').addEventListener('change', (event) => {
  const file = event.target.files?.[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    const img = new Image();
    img.onload = () => {
      const scale = Math.min(1, 640 / img.width);
      const canvas = $('#face-canvas');
      canvas.width = Math.round(img.width * scale);
      canvas.height = Math.round(img.height * scale);
      canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
      faceImageData = canvas.toDataURL('image/jpeg', 0.78);
      $('#photo-image').src = faceImageData;
      $('#camera-status').textContent = '';
      stopCamera();
      $('#camera-start').hidden = true;
      $('#upload-photo').hidden = true;
      $('#photo-preview').hidden = false;
      $('#face-result').hidden = true;
      $('#photo-consent').checked = false;
      $('#analyze-photo').disabled = true;
    };
    img.onerror = () => {
      $('#camera-status').textContent = 'Could not read that image file. Please choose a JPEG, PNG, or WebP photo.';
    };
    img.src = reader.result;
  };
  reader.readAsDataURL(file);
});
$('#photo-consent').addEventListener('change', () => {
  $('#analyze-photo').disabled = !$('#photo-consent').checked || !faceImageData;
});
$('#retake-photo').addEventListener('click', resetPhotoStage);
$('#skip-photo').addEventListener('click', () => {
  stopCamera();
  startConversation('');
});
$('#continue-chat').addEventListener('click', () => startConversation(faceObservation));
$('#analyze-photo').addEventListener('click', async () => {
  if (!faceImageData || !$('#photo-consent').checked) return;
  const button = $('#analyze-photo');
  button.disabled = true;
  button.textContent = 'Checking photo…';
  $('#camera-status').textContent = 'Checking only for a clearly visible difference. This is not a weakness test.';
  try {
    const response = await fetch('/api/face-check', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ image_data: faceImageData, language: currentLanguage(), consent: true }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'The visual check is unavailable.');
    faceObservation = data.observation || '';
    $('#face-observation').textContent = faceObservation;
    speak(faceObservation, data.language || currentLanguage());
  } catch (error) {
    faceObservation = '';
    $('#face-observation').textContent = `${error.message} No visual assessment was made. If weakness is sudden or affects one side, call 112 in India or your local emergency number.`;
  } finally {
    faceImageData = '';
    $('#photo-image').removeAttribute('src');
    $('#photo-preview').hidden = true;
    $('#face-result').hidden = false;
    $('#camera-status').textContent = '';
    button.textContent = 'Analyze photo & suggest questions';
    button.disabled = true;
  }
});
function setAuthenticatedUser(user, token = '') {
  currentUser = user || null;
  if (token) {
    authToken = token;
    localStorage.setItem('patient-care-token', token);
  }
  const badge = $('#user-badge');
  const logoutBtn = $('#logout-btn');
  if (currentUser) {
    if (badge) { badge.textContent = `👤 ${currentUser.name || currentUser.email}`; badge.hidden = false; }
    if (logoutBtn) logoutBtn.hidden = false;
    if (loginScreen) loginScreen.hidden = true;
    if (dashboardApp) dashboardApp.hidden = false;
    faceStage.hidden = false;
    interviewStage.hidden = true;
    window.scrollTo(0, 0);
  } else {
    if (badge) { badge.textContent = ''; badge.hidden = true; }
    if (logoutBtn) logoutBtn.hidden = true;
    if (dashboardApp) dashboardApp.hidden = true;
    if (loginScreen) loginScreen.hidden = false;
  }
}

$('#tab-login')?.addEventListener('click', () => {
  $('#tab-login').classList.add('active');
  $('#tab-register').classList.remove('active');
  $('#login-form').hidden = false;
  $('#register-form').hidden = true;
  $('#auth-status').textContent = '';
});
$('#tab-register')?.addEventListener('click', () => {
  $('#tab-register').classList.add('active');
  $('#tab-login').classList.remove('active');
  $('#register-form').hidden = false;
  $('#login-form').hidden = true;
  $('#auth-status').textContent = '';
});

$('#login-form')?.addEventListener('submit', async (event) => {
  event.preventDefault();
  const btn = $('#login-submit');
  const status = $('#auth-status');
  status.textContent = '';
  btn.disabled = true;
  try {
    const response = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: $('#login-email').value.trim(), password: $('#login-password').value }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'Sign in failed.');
    setAuthenticatedUser(data.user, data.token || '');
  } catch (error) {
    status.textContent = networkMessage(error);
  } finally {
    btn.disabled = false;
  }
});

$('#register-form')?.addEventListener('submit', async (event) => {
  event.preventDefault();
  const btn = $('#register-submit');
  const status = $('#auth-status');
  status.textContent = '';
  btn.disabled = true;
  try {
    const response = await fetch('/api/auth/register', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: $('#reg-name').value.trim(),
        email: $('#reg-email').value.trim(),
        phone: $('#reg-phone').value.trim(),
        age: $('#reg-age').value.trim(),
        password: $('#reg-password').value,
      }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'Could not create account.');
    setAuthenticatedUser(data.user, data.token || '');
  } catch (error) {
    status.textContent = networkMessage(error);
  } finally {
    btn.disabled = false;
  }
});

$('#logout-btn')?.addEventListener('click', async () => {
  await fetch('/api/auth/logout', { method: 'POST' }).catch(() => {});
  authToken = '';
  localStorage.removeItem('patient-care-token');
  sessionId = null;
  sessionState = null;
  setDownloadEnabled(false);
  stopCamera();
  setAuthenticatedUser(null);
});

(async () => {
  try {
    const headers = authToken ? { Authorization: `Bearer ${authToken}` } : {};
    const res = await fetch('/api/auth/me', { headers });
    const data = await res.json();
    if (data.user) setAuthenticatedUser(data.user);
    else setAuthenticatedUser(null);
  } catch {
    setAuthenticatedUser(null);
  }
})();

$('#reset').addEventListener('click', () => {
  if (listening) recognition?.stop();
  voiceModeActive = false;
  window.speechSynthesis?.cancel();
  sessionId = null;
  sessionState = null;
  setDownloadEnabled(false);
  messages.innerHTML = '<div class="empty-state" id="empty"><div class="wave-icon">〰</div><h2>Let’s start with you</h2><p>Tap the microphone to share what’s bothering you, or type below.</p></div>';
  interviewStage.hidden = true;
  faceStage.hidden = false;
  resetPhotoStage();
  setFlowStep('camera');
});
$('#stop-conversation').addEventListener('click', async () => {
  if (!sessionId || sending) return;
  setBusy(true);
  if (listening) recognition?.stop();
  voiceModeActive = false;
  window.speechSynthesis?.cancel();
  try {
    const response = await fetch('/api/stop', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, state: sessionState }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'The conversation could not be stopped.');
    if (data.state) sessionState = data.state;
    addMessage(data.reply, 'assistant');
    addOtcCards(data.otc_options);
    setDownloadEnabled(true);
    setFlowStep('report');
    setVoiceState('idle', 'Conversation stopped');
  } catch (error) {
    addMessage(networkMessage(error), 'assistant');
  } finally {
    setBusy(false);
  }
});
window.addEventListener('pagehide', stopCamera);

async function send(text = input.value) {
  const message = text.trim();
  if (!message || !sessionId || sending) return;
  $('#quick-symptoms').hidden = true;
  const language = currentLanguage(message);
  input.value = '';
  input.style.height = 'auto';
  $('#transcript').hidden = true;
  addMessage(message, 'user');
  const typing = document.createElement('div');
  typing.className = 'typing';
  typing.textContent = 'Patient Care is thinking about what you shared…';
  const slowTimer = window.setTimeout(() => {
    typing.textContent = 'Still connecting. If symptoms are severe or suddenly worsening, don’t wait—call 112 in India or your local emergency number.';
  }, 8000);
  messages.append(typing);
  messages.scrollTop = messages.scrollHeight;
  setBusy(true);
  try {
    const response = await fetch('/api/turn', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, message, language, state: sessionState }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'I couldn’t send that. Please try again.');
    if (data.state) sessionState = data.state;
    addMessage(data.reply, 'assistant');
    addOtcCards(data.otc_options);
    setDownloadEnabled(true);
    const replyLanguage = data.language || language;
    speak(data.reply, replyLanguage);
    if (data.assessment_complete) { setFlowStep('report'); }
  } catch (error) {
    const messageText = networkMessage(error);
    addMessage(messageText, 'assistant');
    if (voiceModeActive) speak(messageText, language);
  } finally {
    window.clearTimeout(slowTimer);
    typing.remove();
    setBusy(false);
    input.focus();
  }
}

$('#send').addEventListener('click', () => send());
document.querySelectorAll('.symptom-chip').forEach((chip) => {
  chip.addEventListener('click', () => send(chip.dataset.symptom || chip.textContent));
});
input.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    send();
  }
});
input.addEventListener('input', () => {
  input.style.height = 'auto';
  input.style.height = `${Math.min(input.scrollHeight, 82)}px`;
});

$('#speed').value = localStorage.getItem('patient-care-speed') || '1';
voiceModeSelect.value = localStorage.getItem('patient-care-voice-mode') || 'default';
$('#speed-value').textContent = `${Number($('#speed').value).toFixed(2)}×`;
voiceModeSelect.addEventListener('change', () => {
  localStorage.setItem('patient-care-voice-mode', voiceModeSelect.value);
  chooseVoice(currentLanguage());
});
if ('speechSynthesis' in window) window.speechSynthesis.addEventListener('voiceschanged', () => chooseVoice(currentLanguage()));
$('#speed').addEventListener('input', () => {
  $('#speed-value').textContent = `${Number($('#speed').value).toFixed(2)}×`;
  localStorage.setItem('patient-care-speed', $('#speed').value);
});
const savedLanguage = localStorage.getItem('patient-care-language');
languageSelect.value = supportedLanguages.has(savedLanguage) ? savedLanguage : browserLanguage();
languageSelect.addEventListener('change', () => {
  localStorage.setItem('patient-care-language', languageSelect.value);
  if (recognition) recognition.lang = languageSelect.value;
  if ('speechSynthesis' in window) chooseVoice(languageSelect.value);
});

async function downloadSummaryReport() {
  if (!sessionId) return;
  const button = $('#download');
  const headerBtn = $('#header-download');
  button.disabled = true;
  if (headerBtn) headerBtn.disabled = true;
  try {
    const response = await fetch('/api/report', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, state: sessionState }),
    });
    if (!response.ok) {
      const data = await response.json();
      throw new Error(data.detail || 'The summary could not be created.');
    }
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement('a');
    link.href = url;
    link.download = 'patient-care-symptom-report.pdf';
    link.click();
    URL.revokeObjectURL(url);
  } catch (error) {
    addMessage(networkMessage(error), 'assistant');
  } finally {
    button.disabled = false;
    if (headerBtn) headerBtn.disabled = false;
  }
}
$('#download').addEventListener('click', downloadSummaryReport);
$('#header-download')?.addEventListener('click', downloadSummaryReport);

const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
if (SpeechRecognition) {
  recognition = new SpeechRecognition();
  recognition.lang = currentLanguage();
  recognition.interimResults = true;
  recognition.continuous = false;
  recognition.onstart = () => {
    voiceDraft = '';
    listening = true;
    $('#mic').classList.add('listening');
    $('#mic-label').textContent = 'Listening…';
    $('#mic').classList.add('voice-active');
    setVoiceState('listening', 'Listening… speak naturally, then pause');
  };
  recognition.onresult = (event) => {
    voiceDraft = Array.from(event.results).map((result) => result[0].transcript).join(' ').trim();
    currentLanguage(voiceDraft);
    const preview = $('#transcript');
    preview.hidden = !voiceDraft;
    preview.textContent = voiceDraft ? `I heard: “${voiceDraft}”` : '';
  };
  recognition.onerror = (event) => {
    const messagesByError = {
      'not-allowed': 'Microphone access is blocked. Allow microphone access for this site in your browser settings, then try again.',
      'service-not-allowed': 'Your browser has blocked its speech recognition service. You can type your message instead.',
      'audio-capture': 'I can’t find a working microphone. Check that one is connected and selected in your device settings.',
      'network': 'Speech recognition could not reach the browser’s speech service. Check your internet connection, then try again or type instead.',
      'no-speech': 'I didn’t hear any speech. Check that your microphone is on, then tap the microphone and try again.',
      'language-not-supported': 'This browser does not support speech recognition in the selected language. You can type your message instead.',
      'aborted': '',
    };
    const errorMessage = messagesByError[event.error]
      || `Speech recognition stopped (${event.error || 'unknown error'}). You can try again or type instead.`;
    if (errorMessage) addMessage(errorMessage, 'assistant');
    voiceDraft = '';
    stopListening();
    if (voiceModeActive && event.error !== 'aborted') stopVoiceMode(errorMessage || 'Voice mode paused');
  };
  recognition.onend = () => {
    const finalText = voiceDraft;
    stopListening();
    if (finalText) {
      setVoiceState(voiceModeActive ? 'thinking' : 'idle', voiceModeActive ? 'Patient Care is thinking…' : 'Tap the microphone to start voice mode');
      send(finalText);
    } else if (voiceModeActive) {
      window.setTimeout(startVoiceListening, 250);
    }
  };
} else {
  $('#mic-label').textContent = 'Voice not supported';
  $('#mic').disabled = true;
  $('.hint').textContent = 'You can type your message instead.';
}

function stopListening() {
  listening = false;
  $('#mic').classList.remove('listening');
  $('#mic-label').textContent = voiceModeActive ? 'Stop voice mode' : 'Start voice mode';
  if (!voiceModeActive) $('#mic').classList.remove('voice-active');
  if (!voiceDraft) $('#transcript').hidden = true;
}
$('#mic').addEventListener('click', () => {
  if (!recognition || sending) return;
  if (voiceModeActive) {
    stopVoiceMode('Voice mode paused');
    return;
  }
  voiceModeActive = true;
  $('#mic').classList.add('voice-active');
  $('#mic-label').textContent = 'Stop voice mode';
  window.speechSynthesis?.cancel();
  recognition.lang = currentLanguage();
  try {
    startVoiceListening();
  } catch (error) {
    voiceModeActive = false;
    $('#mic').classList.remove('voice-active');
    $('#mic-label').textContent = 'Start voice mode';
    setVoiceState('idle', 'Microphone could not start. Allow microphone access or type instead.');
  }
});
