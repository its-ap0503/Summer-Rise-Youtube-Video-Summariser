// Summer-Rise frontend. Plain JavaScript, no build step.
//
// How a summary is loaded:
//   1. POST /api/summarize with the URL.
//   2. 200 -> the summary was already saved, render it.
//      202 -> a background job started; poll GET /api/jobs/<id> every
//             couple of seconds, showing its progress, until it's "done"
//             or "failed".

// The first check comes quickly so short jobs feel instant, then every 2 s.
const FIRST_POLL_MS = 700;
const POLL_INTERVAL_MS = 2000;
// Give up polling after 15 minutes (a 6-hour video takes far less).
const MAX_POLL_MS = 15 * 60 * 1000;

// ---------------------------------------------------------------- state
let ytPlayer = null;
let isPlayerReady = false;
let currentVideoId = null;
let currentSummary = null;
let answeredCount = 0;
let correctCount = 0;

// ------------------------------------------------------------- elements
const $ = (id) => document.getElementById(id);

const summarizeForm = $("summarize-form");
const videoUrlInput = $("video-url-input");
const submitBtn = $("submit-btn");
const btnText = $("btn-text");
const btnSpinner = $("btn-spinner");
const statusBanner = $("status-banner");

const welcomeState = $("welcome-state");
const studyWorkspace = $("study-workspace");

const lectureTitle = $("lecture-title");
const lectureOverview = $("lecture-overview");
const videoIdBadge = $("video-id-badge");

const notesContainer = $("notes-container");
const quizContainer = $("quiz-container");
const notesCount = $("notes-count");
const quizCount = $("quiz-count");
const quizScoreText = $("quiz-score-text");
const resetQuizBtn = $("reset-quiz-btn");
const copyNotesBtn = $("copy-notes-btn");

const historyList = $("history-list");
const refreshHistoryBtn = $("refresh-history-btn");
const themeToggleBtn = $("theme-toggle-btn");
const themeLabel = $("theme-label");

// ---------------------------------------------------------------- theme
themeToggleBtn.addEventListener("click", () => {
  const root = document.documentElement;
  const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
  root.setAttribute("data-theme", next);
  themeLabel.textContent = next === "dark" ? "Light" : "Dark";
});

// ------------------------------------------------------ YouTube player
// The iframe API script (loaded in index.html) calls this global when ready.
window.onYouTubeIframeAPIReady = () => {
  if (currentVideoId) showVideo(currentVideoId);
};

function showVideo(videoId) {
  if (ytPlayer && isPlayerReady) {
    ytPlayer.cueVideoById(videoId);
    return;
  }
  // The API may not have loaded yet; onYouTubeIframeAPIReady retries then.
  if (window.YT && window.YT.Player && !ytPlayer) {
    ytPlayer = new YT.Player("yt-player", {
      height: "100%",
      width: "100%",
      videoId,
      playerVars: { playsinline: 1, rel: 0 },
      events: { onReady: () => (isPlayerReady = true) },
    });
  }
}

function seekTo(seconds) {
  if (ytPlayer && isPlayerReady) {
    ytPlayer.seekTo(seconds, true);
    ytPlayer.playVideo();
  }
}

// ----------------------------------------------------- status + loading
function showStatus(message, type = "info") {
  statusBanner.textContent = message;
  statusBanner.className = `status-banner ${type}`;
}

function hideStatus() {
  statusBanner.classList.add("hidden");
}

function setLoading(isLoading) {
  submitBtn.disabled = isLoading;
  btnText.textContent = isLoading ? "Processing" : "Summarize";
  btnSpinner.classList.toggle("hidden", !isLoading);
}

function showJobProgress(job) {
  let message = job.stage || "Working on it";
  if (job.progress_total > 1) {
    const percent = Math.round((job.progress_done / job.progress_total) * 100);
    message += ` (${percent}%)`;
  }
  showStatus(message + "…", "info");
}

// ------------------------------------------------------------ rendering
function renderStudyGuide(summary) {
  currentSummary = summary;
  currentVideoId = summary.video_id;

  // The workspace must be visible before the iframe is created, otherwise
  // the player is created with a size of 0x0.
  welcomeState.classList.add("hidden");
  studyWorkspace.classList.remove("hidden");

  lectureTitle.textContent = summary.title;
  lectureOverview.textContent = summary.overview;
  videoIdBadge.textContent = summary.video_id;
  showVideo(summary.video_id);

  notesCount.textContent = summary.notes.length;
  const fragment = document.createDocumentFragment();

  summary.notes.forEach((note) => {
    const card = document.createElement("div");
    card.className = "note-card";

    const header = document.createElement("div");
    header.className = "note-header";

    const timeBtn = document.createElement("button");
    timeBtn.type = "button";
    timeBtn.className = "timestamp-btn";
    timeBtn.textContent = note.timestamp;
    timeBtn.addEventListener("click", () => seekTo(note.start_seconds));

    const heading = document.createElement("h3");
    heading.className = "note-heading";
    heading.textContent = note.heading;

    const text = document.createElement("p");
    text.className = "note-summary";
    text.textContent = note.summary;

    header.append(timeBtn, heading);
    card.append(header, text);
    fragment.appendChild(card);
  });

  notesContainer.replaceChildren(fragment);
  renderQuiz(summary.quiz);
}

function renderQuiz(questions) {
  quizCount.textContent = questions.length;
  quizContainer.replaceChildren();
  answeredCount = 0;
  correctCount = 0;
  quizScoreText.textContent = `Score: 0 / ${questions.length}`;

  questions.forEach((item, index) => {
    const card = document.createElement("div");
    card.className = "quiz-card";

    const questionEl = document.createElement("div");
    questionEl.className = "quiz-question";
    questionEl.textContent = `${index + 1}. ${item.question}`;

    const optionsList = document.createElement("div");
    optionsList.className = "quiz-options";

    const explanationEl = document.createElement("div");
    explanationEl.className = "quiz-explanation hidden";
    explanationEl.textContent = item.explanation;

    item.options.forEach((optionText) => {
      const optBtn = document.createElement("button");
      optBtn.type = "button";
      optBtn.className = "quiz-option-btn";
      optBtn.textContent = optionText;

      optBtn.addEventListener("click", () => {
        // Lock the question and highlight the right answer.
        optionsList.querySelectorAll(".quiz-option-btn").forEach((btn) => {
          btn.disabled = true;
          if (btn.textContent === item.correct_answer) btn.classList.add("correct");
        });

        answeredCount += 1;
        if (optionText === item.correct_answer) {
          correctCount += 1;
        } else {
          optBtn.classList.add("wrong");
        }

        explanationEl.classList.remove("hidden");
        quizScoreText.textContent = `Score: ${correctCount} / ${questions.length} (${answeredCount} answered)`;
      });

      optionsList.appendChild(optBtn);
    });

    card.append(questionEl, optionsList, explanationEl);
    quizContainer.appendChild(card);
  });
}

resetQuizBtn.addEventListener("click", () => {
  if (currentSummary) renderQuiz(currentSummary.quiz);
});

copyNotesBtn.addEventListener("click", async () => {
  if (!currentSummary) return;
  const lines = [
    `# ${currentSummary.title}`,
    "",
    currentSummary.overview,
    "",
    "## Notes",
    ...currentSummary.notes.map((n) => `- **[${n.timestamp}] ${n.heading}**: ${n.summary}`),
  ];
  try {
    await navigator.clipboard.writeText(lines.join("\n"));
    copyNotesBtn.textContent = "Copied!";
    setTimeout(() => (copyNotesBtn.textContent = "Copy Notes"), 1500);
  } catch {
    showStatus("Could not copy notes to the clipboard.", "error");
  }
});

// ----------------------------------------------------------- API calls

// fetch() + JSON parsing with one place for error handling. Throws an Error
// whose message is fit to show to the user.
async function requestJson(url, options) {
  const response = await fetch(url, options);
  let data = null;
  try {
    data = await response.json();
  } catch {
    // Not JSON: usually a proxy error page (Cloudflare / Render).
  }
  if (!response.ok) {
    const detail = data && (typeof data.detail === "string" ? data.detail : data.error);
    const err = new Error(detail || `Server error (${response.status}). Please try again.`);
    err.status = response.status;
    throw err;
  }
  return data;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitForJob(job) {
  const startedAt = Date.now();
  let delay = FIRST_POLL_MS;
  let failures = 0;
  while (job.status === "queued" || job.status === "running") {
    showJobProgress(job);
    if (Date.now() - startedAt > MAX_POLL_MS) {
      throw new Error("This is taking unusually long. Please try again later.");
    }
    await sleep(delay);
    delay = POLL_INTERVAL_MS;
    try {
      job = await requestJson(`/api/jobs/${job.job_id}`);
      failures = 0;
    } catch (error) {
      // A dropped connection or a server restart shouldn't lose the job:
      // keep polling, and only give up after several failures in a row.
      failures += 1;
      if (failures >= 5 || error.status === 404) throw error;
    }
  }
  if (job.status === "failed") throw new Error(job.error || "Processing failed.");
  return job.summary;
}

async function summarizeByUrl(url) {
  setLoading(true);
  showStatus("Starting…", "info");
  try {
    const job = await requestJson("/api/summarize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    const summary = job.status === "done" ? job.summary : await waitForJob(job);
    hideStatus();
    renderStudyGuide(summary);
    loadHistory();
  } catch (error) {
    showStatus(error.message, "error");
  } finally {
    setLoading(false);
  }
}

// Opening a saved video reads it directly instead of starting a new job.
async function openSavedSummary(videoId) {
  try {
    hideStatus();
    renderStudyGuide(await requestJson(`/api/summaries/${videoId}`));
    loadHistory();
  } catch (error) {
    if (error.status === 404) {
      summarizeByUrl(`https://www.youtube.com/watch?v=${videoId}`);
    } else {
      showStatus(error.message, "error");
    }
  }
}

summarizeForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const url = videoUrlInput.value.trim();
  if (!url) {
    showStatus("Please paste a YouTube link first.", "error");
    return;
  }
  summarizeByUrl(url);
});

// -------------------------------------------------------- history sidebar
async function loadHistory() {
  let items;
  try {
    items = (await requestJson("/api/history?limit=20")).items;
  } catch (err) {
    console.warn("Could not load history:", err);
    return;
  }

  if (items.length === 0) {
    historyList.innerHTML = `<div class="empty-history">No saved lectures yet.</div>`;
    return;
  }

  historyList.replaceChildren();
  items.forEach((item) => {
    const card = document.createElement("div");
    card.className = "history-item" + (item.video_id === currentVideoId ? " active" : "");

    const title = document.createElement("div");
    title.className = "history-item-title";
    title.textContent = item.title;

    const meta = document.createElement("div");
    meta.className = "history-item-meta";
    meta.textContent = item.video_id;

    card.append(title, meta);
    card.addEventListener("click", () => {
      videoUrlInput.value = `https://www.youtube.com/watch?v=${item.video_id}`;
      openSavedSummary(item.video_id);
    });
    historyList.appendChild(card);
  });
}

// ----------------------------------------------------------------- tabs
document.querySelectorAll(".tab-btn").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-content").forEach((t) => t.classList.remove("active"));
    button.classList.add("active");
    $(button.dataset.tab).classList.add("active");
  });
});

refreshHistoryBtn.addEventListener("click", loadHistory);
document.addEventListener("DOMContentLoaded", loadHistory);
