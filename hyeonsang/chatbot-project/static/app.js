import { renderMarkdown } from "/static/markdown.js";

const $ = (id) => document.getElementById(id);
const app = $("app"), thread = $("thread"), scroller = $("scroller"), input = $("input");
const composer = $("composer"), sendButton = $("send"), chips = $("chips"), notice = $("notice");
const narrow = matchMedia("(max-width: 767px)");

const state = {
  config: { ready: true, accept: [], max_upload_bytes: Infinity, max_attachments: 10 },
  conversations: [],
  id: null,          // 지금 보고 있는 대화 (null = 새 채팅)
  messages: [],
  uploads: [],       // 입력창에 붙은 파일
  source: null,      // 진행 중인 답변을 받는 EventSource
  busy: false,       // 지금 보는 대화의 답변을 만드는 중
  sending: false,
};

// ---------- 도우미 ----------

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.innerHTML = `<use href="#i-${name}"/>`;
  return svg;
}

async function api(path, { method = "GET", json, body } = {}) {
  let response;
  try {
    response = await fetch(path, {
      method,
      body: json === undefined ? body : JSON.stringify(json),
      headers: json === undefined ? {} : { "Content-Type": "application/json" },
    });
  } catch {
    throw new Error("서버에 연결할 수 없습니다. 서버가 켜져 있는지 확인해 주세요.");
  }
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const message = typeof data?.detail === "string" ? data.detail : "요청을 처리하지 못했습니다.";
    throw Object.assign(new Error(message), { status: response.status });
  }
  return data;
}

function showNotice(message) {
  notice.textContent = message;
  notice.hidden = !message;
}

async function copy(text, button) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    showNotice("클립보드에 복사하지 못했습니다.");
    return;
  }
  const use = button.querySelector("use");
  use.setAttribute("href", "#i-check");
  setTimeout(() => use.setAttribute("href", "#i-copy"), 1500);
}

const formatSize = (n) => (n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))}KB` : `${(n / 1024 / 1024).toFixed(1)}MB`);

// ---------- 스크롤: 맨 아래를 보고 있을 때만 따라 내려간다 ----------

let following = true;
const atBottom = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 60;

function scrollToBottom() {
  following = true;
  scroller.scrollTop = scroller.scrollHeight;
  $("to-bottom").hidden = true;
}

let lastTop = 0;
scroller.addEventListener("scroll", () => {
  // 내용이 늘어나서 생긴 이벤트와 구분하려고, 위로 움직였을 때만 따라가기를 끈다
  if (scroller.scrollTop < lastTop && !atBottom()) following = false;
  else if (atBottom()) following = true;
  lastTop = scroller.scrollTop;
  $("to-bottom").hidden = atBottom();
}, { passive: true });
$("to-bottom").onclick = scrollToBottom;
new ResizeObserver(() => { if (following) scrollToBottom(); else $("to-bottom").hidden = atBottom(); }).observe(thread);

// ---------- 메시지 그리기 ----------

function fileCard(file) {
  if (file.kind === "image") {
    const url = `/api/files/${file.id}`;
    const link = el("a", { className: "file image", href: url, target: "_blank", rel: "noopener", title: file.name }, el("img", { src: url, alt: file.name }));
    link.onclick = (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey) return;  // 새 탭으로 열기는 그대로 둔다
      event.preventDefault();
      openViewer(url, file.name);
    };
    return link;
  }
  const detail = `${file.chars.toLocaleString()}자${file.warning ? ` · ${file.warning}` : ""}`;
  return el("a", { className: "file", href: `/api/files/${file.id}`, target: "_blank", rel: "noopener", title: `${file.name}\n${detail}\n(변환된 내용 보기)` },
    el("span", { className: "file-icon" }, icon("file")),
    el("span", { className: "file-body" }, el("b", { textContent: file.name }), el("small", { textContent: detail })));
}

function openViewer(src, name) {
  Object.assign($("viewer-image"), { src, alt: name });
  $("viewer").showModal();
}
$("viewer-image").onload = ({ target }) => {  // 세로로 긴 캡처는 줄이지 않고 스크롤해서 본다
  $("viewer").classList.toggle("long", target.naturalHeight > target.naturalWidth * 2.5);
};
$("viewer").onclick = (event) => { if (event.target.id !== "viewer-image") $("viewer").close(); };

function actionButton(name, label, onclick) {
  const button = el("button", { type: "button", title: label }, icon(name));
  button.setAttribute("aria-label", label);
  button.onclick = () => onclick(button);
  return button;
}

function userMessage(message) {
  return el("article", { className: "msg user" },
    message.attachments.length ? el("div", { className: "files" }, ...message.attachments.map(fileCard)) : null,
    message.content ? el("div", { className: "bubble", textContent: message.content }) : null,
    message.content ? el("div", { className: "actions" }, actionButton("copy", "복사", (b) => copy(message.content, b))) : null);
}

function assistantMessage(message, isLast) {
  const node = el("article", { className: "msg assistant" });
  if (message.status === "streaming") {
    if (message.live) {
      const body = el("div", { className: "md" });
      renderMarkdown(body, message.live);
      node.append(body);
    } else {
      node.append(el("span", { className: "waiting", textContent: message.think ? "깊이 생각하는 중…" : "생각하는 중…" }));
    }
    return node;
  }
  if (message.content) {
    const body = el("div", { className: "md" });
    renderMarkdown(body, message.content);
    node.append(body);
  }
  if (message.status === "stopped") node.append(el("p", { className: "msg-note", textContent: "답변을 중지했습니다." }));
  if (message.error) node.append(el("p", { className: "msg-error", textContent: message.error }));
  node.append(el("div", { className: "actions" },
    message.content ? actionButton("copy", "복사", (b) => copy(message.content, b)) : null,
    isLast ? actionButton("retry", "다시 생성", regenerate) : null));
  return node;
}

function renderThread() {
  const last = state.messages.length - 1;
  thread.replaceChildren(...state.messages.map((m, i) => (m.role === "user" ? userMessage(m) : assistantMessage(m, i === last))));
  app.classList.toggle("is-empty", !state.messages.length);
}

function renderLastMessage() {
  const message = state.messages.at(-1);
  if (message?.role === "assistant") thread.lastElementChild?.replaceWith(assistantMessage(message, true));
}

// 조각이 아무리 자주 와도 화면은 일정 간격으로만 다시 그린다. 답이 길수록 그리는 비용이 커지므로 간격도 늘린다.
let renderTimer = null;
function scheduleRender() {
  if (renderTimer) return;
  const length = state.messages.at(-1)?.live?.length ?? 0;
  renderTimer = setTimeout(() => { renderTimer = null; renderLastMessage(); }, length < 8000 ? 50 : 200);
}

thread.addEventListener("click", (event) => {
  const button = event.target.closest("[data-copy-code]");
  if (button) copy(button.closest(".code").querySelector("pre").textContent, button);
});

// ---------- 답변 받기 ----------

function closeStream() {
  state.source?.close();
  state.source = null;
  clearTimeout(renderTimer);
  renderTimer = null;
}

function openStream(id) {
  closeStream();
  const source = new EventSource(`/api/conversations/${id}/stream`);
  state.source = source;
  const on = (name, handler) => source.addEventListener(name, (event) => {
    if (state.source === source) handler(JSON.parse(event.data));
  });
  let finished = false;

  // 연결이 끊겼다 다시 이어지면 snapshot 이 새로 오므로 빠진 글자 없이 이어진다
  on("snapshot", ({ text }) => { state.messages.at(-1).live = text; scheduleRender(); });
  on("delta", ({ text }) => { state.messages.at(-1).live += text; scheduleRender(); });
  on("done", ({ message, error }) => {
    finished = true;
    if (message) state.messages[state.messages.length - 1] = { ...message, attachments: [] };
    clearTimeout(renderTimer);
    renderTimer = null;
    renderLastMessage();
    if (error && !message?.error) showNotice(error);
    setBusy(false);
  });
  on("title", ({ title }) => {
    const item = state.conversations.find((c) => c.id === id);
    if (item) item.title = title;
    renderConversations();
  });
  on("end", () => {
    closeStream();
    if (!finished) reload(id);  // 연결하기 직전에 답변이 끝난 경우: 저장된 내용을 읽는다
  });
  source.onerror = () => {
    if (state.source === source && source.readyState === EventSource.CLOSED) { closeStream(); reload(id); }
  };
}

function setBusy(busy) {
  state.busy = busy;
  updateSend();
}

// ---------- 대화 열기 ----------

async function reload(id) {
  let data;
  try {
    data = await api(`/api/conversations/${id}`);
  } catch (error) {
    if (state.id !== id) return;
    if (error.status === 404) { history.replaceState(null, "", "/"); showNew(); }
    showNotice(error.message);
    return;
  }
  if (state.id === id) showConversation(data);
}

function showConversation(data, { think = false } = {}) {
  state.id = data.id;
  state.messages = data.messages;
  document.title = data.title;
  const last = state.messages.at(-1);
  const streaming = last?.status === "streaming";
  if (streaming) Object.assign(last, { live: "", think });
  setBusy(streaming);
  renderThread();
  renderConversations();
  scrollToBottom();
  if (streaming) openStream(data.id); else closeStream();
}

function showNew() {
  closeStream();
  state.id = null;
  state.messages = [];
  document.title = "Chatbot";
  setBusy(false);
  renderThread();
  renderConversations();
}

function route() {
  showNotice(state.config.ready ? "" : "GEMINI_API_KEY가 설정되지 않았습니다. .env 파일에 키를 넣고 서버를 다시 시작해 주세요.");
  const id = location.pathname.match(/^\/c\/([^/]+)$/)?.[1];
  if (!id) { showNew(); return; }
  if (id === state.id) return;
  closeStream();
  state.id = id;
  setBusy(false);
  renderConversations();
  return reload(id);
}

function navigate(path) {
  if (location.pathname !== path) history.pushState(null, "", path);
  if (narrow.matches) setSidebar(false);
  route();
  if (!narrow.matches) input.focus();
}

window.addEventListener("popstate", route);
document.addEventListener("click", (event) => {
  const link = event.target.closest("[data-new], [data-conversation]");
  if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.button) return;
  event.preventDefault();
  navigate(link.getAttribute("href"));
});

// ---------- 보내기 ----------

const canSend = () => !state.busy && !state.sending && state.config.ready
  && (input.value.trim() || state.uploads.length) && state.uploads.every((u) => u.file);

function updateSend() {
  sendButton.classList.toggle("is-stop", state.busy);
  sendButton.setAttribute("aria-label", state.busy ? "답변 중지" : "보내기");
  sendButton.title = state.busy ? "답변 중지" : "보내기";
  sendButton.querySelector("use").setAttribute("href", state.busy ? "#i-stop" : "#i-up");
  sendButton.disabled = !state.busy && !canSend();
}

const thinking = () => $("think").getAttribute("aria-pressed") === "true";

async function send() {
  if (!canSend()) return;
  const from = state.id;
  const content = input.value, uploads = state.uploads, think = thinking();
  state.sending = true;
  showNotice("");
  setInput("");
  state.uploads = [];
  renderUploads();
  updateSend();
  try {
    const data = await api("/api/chat", {
      method: "POST",
      json: { conversation_id: from, content, attachment_ids: uploads.map((u) => u.file.id), think },
    });
    uploads.forEach((u) => u.preview && URL.revokeObjectURL(u.preview));
    if (state.id === from) {  // 기다리는 동안 다른 대화로 옮기지 않았을 때만
      if (!from) history.pushState(null, "", `/c/${data.id}`);
      showConversation(data, { think });
    }
    loadConversations();
  } catch (error) {
    // 쓴 내용을 잃지 않게 되돌린다
    if (!input.value) setInput(content);
    state.uploads = [...uploads, ...state.uploads];
    renderUploads();
    showNotice(error.message);
  } finally {
    state.sending = false;
    updateSend();
  }
}

async function regenerate() {
  if (state.busy) return;
  const id = state.id, think = thinking();
  showNotice("");
  setBusy(true);
  try {
    await api(`/api/conversations/${id}/regenerate`, { method: "POST", json: { think } });
    if (state.id !== id) return;
    Object.assign(state.messages.at(-1), { status: "streaming", live: "", think });
    renderLastMessage();
    scrollToBottom();
    openStream(id);
  } catch (error) {
    if (state.id !== id) return;
    setBusy(false);
    showNotice(error.message);
  }
}

composer.addEventListener("submit", (event) => {
  event.preventDefault();
  if (state.busy) api(`/api/conversations/${state.id}/stop`, { method: "POST" }).catch((e) => showNotice(e.message));
  else send();
});

input.addEventListener("keydown", (event) => {
  // 한글 조합 중의 Enter 는 글자를 확정하는 키이므로 보내지 않는다 (Safari 는 keyCode 229 로만 알 수 있다)
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  if (narrow.matches && matchMedia("(hover: none)").matches) return;  // 휴대폰에서 Enter 는 줄바꿈
  event.preventDefault();
  send();
});

function resizeInput() {
  composer.classList.remove("tall");
  input.style.height = "auto";
  if (input.scrollHeight > 40 || state.uploads.length) composer.classList.add("tall");
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight}px`;
}

function setInput(value) {
  input.value = value;
  resizeInput();
}

input.addEventListener("input", () => { resizeInput(); updateSend(); });
window.addEventListener("resize", resizeInput);
composer.addEventListener("click", (event) => { if (event.target === composer) input.focus(); });

$("think").onclick = () => {
  const on = !thinking();
  $("think").setAttribute("aria-pressed", on);
  localStorage.setItem("think", on ? "1" : "");
};

// ---------- 파일 첨부 ----------

// 브라우저가 바로 보여 줄 수 있는 형식. HEIC 처럼 못 여는 사진은 서버가 변환한 뒤에 미리보기가 나온다.
const canPreview = (file) => /^image\/(png|jpeg|webp|gif|bmp|avif)$/.test(file.type);
const isPhoto = (name) => (state.config.accept_images ?? []).some((extension) => name.toLowerCase().endsWith(extension));

function renderUploads() {
  chips.hidden = !state.uploads.length;
  chips.replaceChildren(...state.uploads.map((upload) => {
    const remove = el("button", { type: "button", className: "remove" }, icon("close"));
    remove.setAttribute("aria-label", `${upload.name} 첨부 취소`);
    remove.onclick = () => removeUpload(upload);
    const preview = upload.preview ?? (upload.file?.kind === "image" ? `/api/files/${upload.file.id}` : null);
    if (preview) {
      return el("div", { className: `file image${upload.file ? "" : " loading"}`, title: upload.name },
        el("img", { src: preview, alt: upload.name }), upload.file ? null : el("span", { className: "spin" }), remove);
    }
    const detail = upload.file
      ? upload.file.warning || `${formatSize(upload.size)} · ${upload.file.chars.toLocaleString()}자`
      : isPhoto(upload.name) ? "사진 변환 중…" : "문서 읽는 중…";
    return el("div", { className: "file", title: `${upload.name}\n${detail}` },
      el("span", { className: "file-icon" }, upload.file ? icon("file") : el("span", { className: "spin" })),
      el("span", { className: "file-body" }, el("b", { textContent: upload.name }), el("small", { textContent: detail })), remove);
  }));
  resizeInput();
  updateSend();
}

function removeUpload(upload) {
  state.uploads = state.uploads.filter((u) => u !== upload);
  upload.abort.abort();
  if (upload.preview) URL.revokeObjectURL(upload.preview);
  if (upload.file) api(`/api/files/${upload.file.id}`, { method: "DELETE" }).catch(() => {});
  renderUploads();
}

async function addFile(file) {
  const upload = {
    name: file.name || "image.png", size: file.size, file: null, abort: new AbortController(),
    preview: canPreview(file) ? URL.createObjectURL(file) : null,
  };
  state.uploads.push(upload);
  renderUploads();
  const body = new FormData();
  body.append("file", file, upload.name);
  try {
    const response = await fetch("/api/files", { method: "POST", body, signal: upload.abort.signal });
    const data = await response.json().catch(() => null);
    if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : "파일을 올리지 못했습니다.");
    upload.file = data;
    renderUploads();
  } catch (error) {
    if (upload.abort.signal.aborted) return;
    removeUpload(upload);
    showNotice(`${upload.name}: ${error instanceof TypeError ? "서버에 연결할 수 없습니다." : error.message}`);
  }
}

function addFiles(files) {
  showNotice("");
  for (const file of files) {
    if (state.uploads.length >= state.config.max_attachments) {
      showNotice(`파일은 한 번에 ${state.config.max_attachments}개까지 보낼 수 있습니다.`);
      break;
    }
    if (file.size > state.config.max_upload_bytes) {
      showNotice(`${file.name}: 파일은 ${formatSize(state.config.max_upload_bytes)}까지 올릴 수 있습니다.`);
      continue;
    }
    addFile(file);
  }
}

$("attach").onclick = () => $("file").click();
$("attach-photo").onclick = () => $("photo").click();
for (const id of ["file", "photo"]) {
  $(id).onchange = (event) => { addFiles([...event.target.files]); event.target.value = ""; input.focus(); };
}
input.addEventListener("paste", (event) => {
  // 엑셀·워드에서 복사하면 글과 그림이 함께 오는데, 이때는 글을 붙여 넣는다
  const files = [...event.clipboardData.files];
  if (!files.length || event.clipboardData.getData("text/plain")) return;
  event.preventDefault();
  addFiles(files);
});

let dragDepth = 0;
const hasFiles = (event) => event.dataTransfer?.types.includes("Files");
window.addEventListener("dragenter", (e) => { if (hasFiles(e)) { dragDepth++; $("drop").hidden = false; } });
window.addEventListener("dragleave", (e) => { if (hasFiles(e) && --dragDepth <= 0) { dragDepth = 0; $("drop").hidden = true; } });
window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  $("drop").hidden = true;
  addFiles([...e.dataTransfer.files]);
});

// ---------- 사이드바 ----------

const list = $("conversations"), menu = $("menu");
let menuFor = null, renaming = null;

let listRequest = 0;
async function loadConversations() {
  const request = ++listRequest;
  try {
    const items = await api(`/api/conversations?q=${encodeURIComponent($("search").value.trim())}`);
    if (request !== listRequest) return;  // 더 늦게 보낸 검색의 결과를 덮지 않는다
    state.conversations = items;
    renderConversations();
  } catch (error) {
    showNotice(error.message);
  }
}

function renderConversations() {
  $("new-chat").classList.toggle("current", !state.id);
  document.title = state.conversations.find((c) => c.id === state.id)?.title ?? (state.id ? document.title : "Chatbot");
  if (renaming) return;  // 이름을 고치는 중에는 입력 칸을 없애지 않는다
  if (!state.conversations.length) {
    list.replaceChildren(el("li", { className: "side-empty", textContent: $("search").value.trim() ? "검색 결과가 없습니다." : "아직 대화가 없습니다." }));
    return;
  }
  list.replaceChildren(...state.conversations.map((item) => {
    const link = el("a", { className: "side-item", href: `/c/${item.id}`, title: item.title }, el("span", { textContent: item.title }));
    link.dataset.conversation = item.id;
    if (item.id === state.id) { link.classList.add("current"); link.setAttribute("aria-current", "page"); }
    const more = el("button", { type: "button", className: "conv-more" }, icon("dots"));
    more.setAttribute("aria-label", `${item.title} 메뉴`);
    more.setAttribute("aria-haspopup", "menu");
    more.onclick = () => openMenu(item, more);
    const row = el("li", { className: "conv" }, link, more);
    row.dataset.id = item.id;
    return row;
  }));
}

function openMenu(item, button) {
  closeMenu();
  menuFor = { item, button };
  button.setAttribute("aria-expanded", "true");
  menu.hidden = false;
  const box = button.getBoundingClientRect();
  menu.style.left = `${Math.min(box.left, innerWidth - menu.offsetWidth - 8)}px`;
  menu.style.top = `${box.bottom + menu.offsetHeight + 8 > innerHeight ? box.top - menu.offsetHeight - 4 : box.bottom + 4}px`;
  menu.querySelector("button").focus();
}

function closeMenu() {
  menuFor?.button.removeAttribute("aria-expanded");
  menuFor = null;
  menu.hidden = true;
}

document.addEventListener("pointerdown", (e) => { if (menuFor && !menu.contains(e.target) && !menuFor.button.contains(e.target)) closeMenu(); });
document.querySelector(".side-scroll").addEventListener("scroll", closeMenu, { passive: true });
menu.addEventListener("keydown", (event) => {
  if (event.key === "Escape") { const { button } = menuFor; closeMenu(); button.focus(); }
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    (document.activeElement.nextElementSibling ?? menu.firstElementChild).focus();
  }
});
menu.addEventListener("click", (event) => {
  const action = event.target.closest("[data-action]")?.dataset.action;
  if (!action) return;
  const { item } = menuFor;
  closeMenu();
  if (action === "rename") startRename(item); else confirmDelete(item);
});

function startRename(item) {
  const row = list.querySelector(`[data-id="${item.id}"]`);
  const field = el("input", { value: item.title, maxLength: 100 });
  field.setAttribute("aria-label", "새 이름");
  renaming = item.id;
  row.replaceChildren(field);
  field.focus();
  field.select();
  const finish = async (save) => {
    if (!renaming) return;
    renaming = null;
    const title = field.value.trim();
    if (save && title && title !== item.title) {
      try {
        await api(`/api/conversations/${item.id}`, { method: "PATCH", json: { title } });
      } catch (error) { showNotice(error.message); }
    }
    loadConversations();
  };
  field.onblur = () => finish(true);
  field.onkeydown = (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Enter") finish(true);
    if (event.key === "Escape") finish(false);
  };
}

function confirmDelete(item) {
  const dialog = $("confirm");
  $("confirm-title").textContent = item.title;
  dialog.returnValue = "";
  dialog.onclose = async () => {
    if (dialog.returnValue !== "ok") return;
    if (state.id === item.id) closeStream();
    try {
      await api(`/api/conversations/${item.id}`, { method: "DELETE" });
    } catch (error) {
      if (error.status !== 404) { showNotice(error.message); return; }
    }
    if (state.id === item.id) { history.replaceState(null, "", "/"); route(); }
    loadConversations();
  };
  dialog.showModal();
}

let searchTimer;
$("search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadConversations, 200); });

function setSidebar(open) {
  app.classList.toggle("sidebar-closed", !open);
  if (!narrow.matches) localStorage.setItem("sidebar", open ? "" : "closed");
}
$("open-sidebar").onclick = () => { setSidebar(true); $("close-sidebar").focus(); };
$("close-sidebar").onclick = () => setSidebar(false);
$("scrim").onclick = () => setSidebar(false);
const applySidebar = () => app.classList.toggle("sidebar-closed", narrow.matches || localStorage.getItem("sidebar") === "closed");
narrow.addEventListener("change", applySidebar);

function renderTheme() {
  const dark = document.documentElement.dataset.theme === "dark";
  $("theme").querySelector("use").setAttribute("href", dark ? "#i-sun" : "#i-moon");
  $("theme").querySelector("span").textContent = dark ? "밝은 화면" : "어두운 화면";
}
$("theme").onclick = () => {
  const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("theme", theme);
  renderTheme();
};

// ---------- 시작 ----------

applySidebar();
renderTheme();
$("think").setAttribute("aria-pressed", localStorage.getItem("think") === "1");
app.classList.toggle("is-empty", location.pathname === "/");
try {
  state.config = await api("/api/config");
  $("model").textContent = state.config.model;
  $("file").accept = state.config.accept.join(",");
  $("photo").accept = ["image/*", ...state.config.accept_images].join(",");
} catch (error) {
  showNotice(error.message);
}
loadConversations();
route();
