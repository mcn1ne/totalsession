"use strict";

const $ = (id) => document.getElementById(id);
const make = (tag, className, text) => {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
};
const STATUS = {
  starting: "켜는 중", ready: "준비됨", working: "작업 중", waiting: "답을 기다림",
  done: "답변 끝남", error: "오류로 멈춤", ended: "꺼짐",
};
const socketUrl = (path) => `ws://${location.host}${path}`;
const load = (key, fallback) => {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
};

function notify(text) {
  $("notice").textContent = text;
  clearTimeout(notify.timer);
  notify.timer = setTimeout(() => { $("notice").textContent = ""; }, 8000);
}

async function api(method, path, body) {
  const response = await fetch(path, { method, body: body && JSON.stringify(body) });
  if (!response.ok) throw new Error(await response.text());
  return response;
}

// ---- 세션 칸 ----

const panes = new Map();
let startFolder = "";

// ---- 데이/나이트 ----

const deviceDark = matchMedia("(prefers-color-scheme: dark)");
const LIGHT_TERM = {
  background: "#ffffff", foreground: "#1d2329", cursor: "#1d2329", cursorAccent: "#ffffff", selectionBackground: "#b5dcc9",
  black: "#1d2329", red: "#b3372a", green: "#1c7050", yellow: "#8a5300", blue: "#2458a6", magenta: "#8a3a8f", cyan: "#0f6c78", white: "#5a6570",
  brightBlack: "#6b7681", brightRed: "#c8483a", brightGreen: "#27835f", brightYellow: "#9c6206", brightBlue: "#3169bd", brightMagenta: "#9d4ba2", brightCyan: "#1b7e8b", brightWhite: "#1d2329",
};
const DARK_TERM = { background: "#16191d", foreground: "#e4e7ea", selectionBackground: "#3f6b59" };

function termLook() {
  const theme = load("theme", "auto");
  const dark = theme === "auto" ? deviceDark.matches : theme === "dark";
  // Claude가 어두운 화면용 색을 써도 밝은 바탕에서 읽히도록, 데이에서는 글자색을 자동으로 진하게 한다
  return { theme: dark ? DARK_TERM : LIGHT_TERM, minimumContrastRatio: dark ? 1 : 4.5 };
}

function applyTheme() {
  const theme = load("theme", "auto");
  $("theme").value = theme;
  if (theme === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  for (const pane of panes.values()) Object.assign(pane.term.options, termLook());
}

const MAC = /Mac/.test(navigator.platform);

// Windows·Linux: Ctrl+V는 붙여넣기, 글을 골랐을 때 Ctrl+C는 복사로 쓴다. false를 돌려주면 브라우저가 처리한다.
function copyOrPaste(event, term) {
  if (!event.ctrlKey || event.altKey || event.shiftKey) return true;
  if (event.code === "KeyV") return false;
  if (event.code !== "KeyC" || !term.hasSelection()) return true;
  // 복사한 뒤 고른 것을 풀어야 다음 Ctrl+C가 Claude에게 간다
  if (event.type === "keydown") setTimeout(() => term.clearSelection());
  return false;
}

function addPane(info) {
  const root = make("section", "pane");
  root.dataset.pane = info.id;
  const head = make("div", "pane-head");
  const name = make("span", "name", folderName(info.cwd));
  name.title = info.cwd;
  const status = make("span", "status");
  const close = make("button", "", "닫기");
  head.append(name, status, close);
  const holder = make("div", "term");
  const split = make("div", "pane-split");
  split.title = "끌어서 높이 조절 · 두 번 눌러 같은 높이로";
  split.tabIndex = 0;
  split.setAttribute("role", "separator");
  split.setAttribute("aria-orientation", "horizontal");
  split.setAttribute("aria-label", "위 세션과 이 세션의 높이 조절");
  root.append(head, holder, split);
  $("panes").append(root);

  const term = new Terminal({
    fontFamily: 'Menlo, "D2Coding", Consolas, "Apple SD Gothic Neo", "Malgun Gothic", monospace',
    fontSize: 13,
    scrollback: 10000,
    ...(info.windows_build && { windowsPty: { backend: "conpty", buildNumber: info.windows_build } }),
    macOptionClickForcesSelection: true, // Claude가 마우스를 쓰는 화면에서도 Option+드래그로 고를 수 있다
    allowProposedApi: true, // 아래 유니코드 11 폭 계산에 필요하다
    ...termLook(),
  });
  // 이모지를 Claude처럼 두 칸으로 센다. 한 칸으로 세면 자리가 어긋나 지난 글자가 남는다
  term.loadAddon(new Unicode11Addon.Unicode11Addon());
  term.unicode.activeVersion = "11";
  if (!MAC) term.attachCustomKeyEventHandler((event) => copyOrPaste(event, term));
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(holder);

  const pane = { id: info.id, root, split, status, term, name: folderName(info.cwd), label: name };
  panes.set(info.id, pane);
  dragSplit(split, (y) => sizePanes(pane, y), () => evenPanes(pane), () => root.getBoundingClientRect().top);

  const socket = new WebSocket(socketUrl(`/ws/panes/${info.id}`));
  socket.binaryType = "arraybuffer";
  pane.socket = socket;
  const send = (message) => { if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message)); };
  // 화면 크기는 서버가 정한다. 여러 창이 함께 볼 때는 지금 쓰는 창에 맞춘다
  const measure = () => {
    holder.classList.remove("larger"); // 스크롤 막대 자리를 빼지 않고 잰다
    const size = fit.proposeDimensions();
    holder.classList.toggle("larger", Boolean(size) && (term.rows > size.rows || term.cols > size.cols));
    return size;
  };
  const resize = (extra) => {
    const size = measure();
    if (size?.rows > 0 && size?.cols > 0) send({ rows: size.rows, cols: size.cols, ...extra });
  };

  let replaying = true;
  socket.onopen = () => resize({ redraw: true, active: holder.contains(document.activeElement) });
  holder.addEventListener("focusin", () => resize({ active: true }));
  socket.onmessage = (event) => {
    if (typeof event.data === "string") {
      const { rows, cols } = JSON.parse(event.data);
      if (rows) { term.resize(cols, rows); measure(); }
      return;
    }
    // 다시 그리는 옛 출력 속 질문에 화면이 또 대답하지 않도록, 첫 묶음 동안은 입력을 막는다
    const first = replaying;
    term.write(new Uint8Array(event.data), () => { if (first) replaying = false; });
  };
  term.onData((data) => { if (!replaying) send({ input: data }); });

  // 파일을 끌어다 놓거나 그림을 붙여 넣으면 서버에 맡기고, 받은 주소를 입력 칸에 써 넣는다.
  // 브라우저는 파일이 원래 있던 주소를 알려 주지 않아서 내용을 보내야 한다
  const attach = async (files) => {
    const paths = [];
    for (const file of files) {
      try {
        const response = await fetch(`/api/panes/${info.id}/files?name=${encodeURIComponent(file.name)}`, { method: "POST", body: file });
        if (!response.ok) throw new Error(response.status === 413 ? "30MB보다 큽니다." : await response.text());
        const { path } = await response.json();
        paths.push(/\s/.test(path) ? `"${path}"` : path);
      } catch (error) {
        notify(`${file.name || "파일"}을 붙이지 못했습니다. ${error.message}`);
      }
    }
    if (paths.length) term.paste(`${paths.join(" ")} `);
    term.focus();
  };
  const carriesFiles = (event) => [...(event.dataTransfer?.types ?? [])].includes("Files");
  holder.addEventListener("dragover", (event) => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    holder.classList.add("dropping");
  });
  holder.addEventListener("dragleave", (event) => {
    if (!holder.contains(event.relatedTarget)) holder.classList.remove("dropping");
  });
  holder.addEventListener("drop", (event) => {
    holder.classList.remove("dropping");
    if (!carriesFiles(event)) return;
    event.preventDefault();
    attach([...event.dataTransfer.files]);
  });
  // 글은 xterm이 붙이도록 두고, 그림이나 파일이 들어 있을 때만 가로챈다
  holder.addEventListener("paste", (event) => {
    const files = [...(event.clipboardData?.files ?? [])];
    if (!files.length) return;
    event.preventDefault();
    event.stopPropagation();
    attach(files);
  }, true);
  term.onBinary((data) => { if (!replaying) send({ input: data }); });

  pane.observer = new ResizeObserver(() => {
    clearTimeout(pane.resizing);
    pane.resizing = setTimeout(() => resize(), 60);
  });
  pane.observer.observe(holder);

  holder.addEventListener("mouseup", (event) => {
    setTimeout(() => {
      const selection = term.getSelection().trim();
      if (selection) openPop(pane, selection, event.clientX, event.clientY);
    });
  });
  close.onclick = () => {
    if (confirm("이 세션을 끌까요? 대화 기록은 남아서 왼쪽 ‘이전 대화’에서 다시 열 수 있습니다.")) {
      api("DELETE", `/api/panes/${info.id}`).catch((error) => notify(error.message));
    }
  };
  return pane;
}

// ---- 보기 방식과 새 답변 표시 ----

let current = null; // 하나씩 보기에서 보이는 칸
const unread = new Set(); // 답변이 왔지만 아직 보지 않은 칸
const single = () => load("layout", "split") === "single";
const focusedPane = () => document.activeElement?.closest?.(".pane")?.dataset.pane;

function arrange() {
  if (!panes.has(current)) current = panes.keys().next().value ?? null;
  const alone = single();
  for (const [id, pane] of panes) pane.root.hidden = alone && id !== current;
  const shown = alone ? [...panes.values()].filter((pane) => pane.id === current) : [...panes.values()];
  const count = Math.ceil(Math.sqrt(shown.length));
  const columns = Array.from({ length: count }, (_, at) => shown.filter((_, index) => index % count === at));
  columns.forEach((column, at) => {
    const total = column.reduce((sum, pane) => sum + share(pane), 0);
    let above = 0;
    column.forEach((pane, row) => {
      pane.column = column;
      pane.split.hidden = row === 0; // 손잡이는 바로 위 칸과의 경계에 있다
      // 1px은 칸 사이의 선 자리
      Object.assign(pane.root.style, {
        left: `${(at / count) * 100}%`,
        width: `calc(${100 / count}% - 1px)`,
        top: `${(above / total) * 100}%`,
        height: `calc(${(share(pane) / total) * 100}% - 1px)`,
      });
      above += share(pane);
    });
  });
}

// 나눠 보기의 세로 크기: 같은 열 안에서 칸마다 차지하는 몫. 정하지 않은 칸은 1이라 똑같이 나뉜다
const shares = load("pane-shares", {});
const share = (pane) => shares[pane.id] ?? 1;

function saveShares() {
  for (const id of Object.keys(shares)) if (!panes.has(id)) delete shares[id];
  localStorage.setItem("pane-shares", JSON.stringify(shares));
  arrange();
}

// 이 칸과 바로 위 칸의 경계를 화면 높이 y로 옮긴다. 같은 열의 다른 칸과 다른 열은 그대로다
function sizePanes(pane, y) {
  const upper = pane.column[pane.column.indexOf(pane) - 1];
  if (!upper) return;
  const top = upper.root.getBoundingClientRect().top;
  const height = pane.root.getBoundingClientRect().bottom - top;
  const least = Math.min(100, height / 2);
  const ratio = Math.max(least, Math.min(y - top, height - least)) / height;
  const both = share(upper) + share(pane);
  shares[upper.id] = both * ratio;
  shares[pane.id] = both * (1 - ratio);
  saveShares();
}

function evenPanes(pane) {
  for (const { id } of pane.column) delete shares[id];
  saveShares();
}

// 지금 보고 있는 칸: 하나씩 보기에서는 보이는 칸, 나눠 보기에서는 고른 칸. 다른 창을 보고 있으면 없다
const watching = () => (document.hasFocus() ? (single() ? current : focusedPane()) : null);

function show(id) {
  current = id;
  arrange();
  markSeen();
}

function markSeen() {
  const focused = focusedPane();
  if (focused) current = focused;
  if (unread.delete(watching())) showOpen(showOpen.infos);
  showTitle();
  markCurrent();
}

function showTitle() {
  const waiting = (showOpen.infos || []).filter((info) => info.status === "waiting").map((info) => info.id);
  const count = new Set([...waiting, ...unread]).size;
  document.title = count ? `(${count}) totalsession` : "totalsession";
}

function render(state) {
  const alive = new Set(state.panes.map((info) => info.id));
  for (const [id, pane] of panes) {
    if (alive.has(id)) continue;
    pane.observer.disconnect();
    pane.socket.close();
    pane.term.dispose();
    pane.root.remove();
    panes.delete(id);
    unread.delete(id);
  }
  for (const info of state.panes) {
    const pane = panes.get(info.id) || addPane(info);
    const before = pane.root.dataset.status;
    if (before && before !== info.status) {
      if (info.status === "done" || info.status === "error") unread.add(info.id);
      if (info.status === "working") unread.delete(info.id);
    }
    pane.root.dataset.status = info.status;
    pane.status.textContent = STATUS[info.status] || info.status;
    pane.label.textContent = info.title ? `${pane.name} · ${info.title}` : pane.name;
  }
  arrange();
  unread.delete(watching());
  startFolder = state.cwd;
  showOpen(state.panes);
  showTitle();
  focusWanted();
  // 세션이 열리거나 닫히거나 번호가 바뀌면 이전 대화 목록도 달라진다
  const key = state.panes.map((info) => `${info.session_id}${info.status === "ended"}`).join();
  if (key !== render.key) { render.key = key; loadPast(); }
}

function watch() {
  const socket = new WebSocket(socketUrl("/ws/events"));
  socket.onmessage = (event) => render(JSON.parse(event.data));
  socket.onclose = () => notify("서버와 연결이 끊겼습니다. totalsession을 다시 켠 뒤 새 주소로 열어 주세요.");
}

async function create(body) {
  const { id } = await (await api("POST", "/api/panes", body)).json();
  wanted = id;
  focusWanted();
}

// ---- 왼쪽 목록 ----

let wanted = null; // 방금 연 세션. 칸이 생기면 그리로 간다

function focusWanted() {
  const pane = panes.get(wanted);
  if (!pane || $("picker").open) return; // 폴더 창이 떠 있는 동안에는 칸에 글을 쓸 수 없다
  wanted = null;
  show(pane.id);
  pane.root.scrollIntoView({ block: "nearest" });
  pane.term.focus();
}

const folderName = (path) => path.split(/[\\/]/).pop() || path; // Windows 주소는 \ 로 나뉜다

function when(seconds) {
  const minutes = Math.floor((Date.now() / 1000 - seconds) / 60);
  if (minutes < 1) return "방금";
  if (minutes < 60) return `${minutes}분 전`;
  if (minutes < 60 * 24) return `${Math.floor(minutes / 60)}시간 전`;
  return new Date(seconds * 1000).toLocaleDateString("ko", { month: "long", day: "numeric" });
}

function listItem(title, meta, tooltip, onclick) {
  const row = make("li");
  const button = make("button", "item");
  button.type = "button";
  button.title = tooltip;
  button.append(make("span", "title", title), make("span", "meta", meta));
  button.onclick = onclick;
  row.append(button);
  return row;
}

function fill(list, rows, emptyText) {
  list.replaceChildren(...(rows.length ? rows : [make("li", "empty", emptyText)]));
}

let elsewhere = []; // 다른 터미널에서 켜져 있는 대화

function showOpen(infos) {
  showOpen.infos = infos;
  const outside = elsewhere.map((session) => listItem(session.title || "제목 없음",
    `${session.busy ? "터미널에서 답변 중" : "터미널에서 열림"} · ${folderName(session.cwd)}`, session.cwd,
    () => openPast(session)));
  $("open-count").textContent = infos.length + outside.length || "";
  fill($("open"), [...infos.map((info) => {
    const fresh = unread.has(info.id);
    const row = listItem(info.title || "새 대화", `${fresh ? (info.status === "error" ? "오류로 멈춤" : "새 답변") : STATUS[info.status]} · ${folderName(info.cwd)}`, info.cwd,
      () => { wanted = info.id; focusWanted(); });
    row.firstChild.classList.toggle("unread", fresh);
    row.firstChild.dataset.status = info.status;
    row.firstChild.dataset.pane = info.id;
    return row;
  }), ...outside], "열린 세션이 없습니다.");
  markCurrent();
}

function markCurrent() {
  const id = single() ? current : focusedPane();
  for (const button of $("open").querySelectorAll(".item")) {
    button.classList.toggle("current", Boolean(id) && button.dataset.pane === id);
  }
}

// 숨긴 대화는 목록에서만 빠진다. 기록 파일은 건드리지 않는다
function setHidden(id, hide) {
  const known = new Set(loadPast.sessions.map((session) => session.id));
  const kept = load("hidden", []).filter((other) => other !== id && known.has(other));
  localStorage.setItem("hidden", JSON.stringify(hide ? [...kept, id] : kept));
  showPast();
}

function showPast() {
  elsewhere = loadPast.sessions.filter((session) => session.elsewhere);
  showOpen(showOpen.infos || []);
  const past = loadPast.sessions.filter((session) => !session.elsewhere);
  const hidden = new Set(load("hidden", []));
  const row = (session) => {
    const isHidden = hidden.has(session.id);
    const title = session.title || "제목 없음";
    const item = listItem(title, `${when(session.modified)} · ${folderName(session.cwd)}`, session.cwd, () => openPast(session));
    const button = make("button", "side-button", isHidden ? "되돌리기" : "×");
    button.type = "button";
    button.title = isHidden ? "목록에 다시 보이기" : "목록에서 숨기기 (기록은 남습니다)";
    button.setAttribute("aria-label", `${title}: ${button.title}`);
    button.onclick = () => setHidden(session.id, !isHidden);
    item.append(button);
    return item;
  };
  const shown = past.filter((session) => !hidden.has(session.id));
  const put = past.filter((session) => hidden.has(session.id));
  $("past-count").textContent = shown.length || "";
  fill($("past"), shown.map(row), "보이는 대화가 없습니다.");
  $("hidden-box").hidden = !put.length;
  $("hidden-title").textContent = `숨긴 대화 ${put.length}개`;
  fill($("hidden"), put.map(row), "");
}

async function loadPast() {
  try {
    const sessions = await (await api("GET", "/api/sessions")).json();
    // 바뀐 것이 없으면 그대로 둔다. 누르려던 단추가 새로 그려져 놓치지 않게 한다
    const key = JSON.stringify([sessions, Math.floor(Date.now() / 60000)]);
    if (key === loadPast.key) return;
    loadPast.key = key;
    loadPast.sessions = sessions;
    showPast();
  } catch (error) {
    notify(error.message);
  }
}

async function openPast(session) {
  if (openPast.busy) return; // 두 번 눌러도 하나만 연다
  if (session.elsewhere && !confirm("이 대화는 다른 터미널에서 열려 있습니다. 두 곳에서 함께 쓰면 내용이 빠질 수 있어서, 지금까지의 내용으로 복사본을 엽니다. 계속할까요?")) return;
  openPast.busy = true;
  try { await create({ resume: session.id }); } catch (error) { notify(error.message); }
  openPast.busy = false;
}

// ---- 폴더 고르기 ----

let folder = "";

async function visit(path) {
  $("picker-error").textContent = "";
  try {
    const found = await (await api("GET", `/api/folders?path=${encodeURIComponent(path)}`)).json();
    folder = found.path;
    $("path").value = found.path;
    $("up").disabled = !found.parent;
    $("up").onclick = () => visit(found.parent);
    const drives = found.drives.filter((drive) => drive !== found.path);
    fill($("folders"), [...drives.map((drive) => folderButton(drive, () => visit(drive))), ...found.folders.map((name) => {
      const inside = `${found.path === "/" ? "" : found.path}/${name}`;
      return folderButton(name, () => visit(inside));
    })], "안에 다른 폴더가 없습니다.");
    $("folders").scrollTop = 0;
    return true;
  } catch (error) {
    $("picker-error").textContent = error.message;
    return false;
  }
}

function folderButton(text, onclick) {
  const row = make("li");
  const button = make("button", "item", text);
  button.type = "button";
  button.onclick = onclick;
  row.append(button);
  return row;
}

// 지금 보고 있는 폴더 안에 새 폴더를 만들고 그 안으로 들어간다
async function makeFolder() {
  if (!(await settle())) return false;
  try {
    const body = { parent: folder, name: $("folder-name").value };
    const made = await (await api("POST", "/api/folders", body)).json();
    $("folder-name").value = "";
    return await visit(made.path);
  } catch (error) {
    $("picker-error").textContent = error.message;
    return false;
  }
}

// 주소를 고쳐 쓰고 이동을 누르지 않았어도 그 폴더를 쓴다
async function settle() {
  const typed = $("path").value.trim();
  return typed === folder || visit(typed);
}

async function pick() {
  $("folder-name").value = "";
  const recent = load("recent", []);
  $("recent-box").hidden = !recent.length;
  $("recent").replaceChildren(...recent.slice(0, 4).map((path) => folderButton(path, () => visit(path))));
  $("picker").showModal();
  if (!(await visit(recent[0] || startFolder))) await visit(startFolder);
  $("start").focus();
}

async function start() {
  // 새 폴더 이름을 써 두고 바로 시작을 누르면, 만들고 나서 그 안에서 연다
  if (!(await ($("folder-name").value.trim() ? makeFolder() : settle()))) return;
  try {
    await create({ cwd: folder });
    const recent = [folder, ...load("recent", []).filter((path) => path !== folder)].slice(0, 8);
    localStorage.setItem("recent", JSON.stringify(recent));
    $("picker").close();
    focusWanted();
  } catch (error) {
    $("picker-error").textContent = error.message;
  }
}

// ---- 고른 글 옆에 뜨는 작은 창 ----

let picked = null;

function openPop(pane, selection, x, y) {
  picked = { pane, selection };
  const pop = $("pop");
  pop.hidden = false;
  $("question").value = "";
  const box = pop.getBoundingClientRect();
  pop.style.left = `${Math.max(8, Math.min(x, innerWidth - box.width - 8))}px`;
  pop.style.top = `${y + 14 + box.height > innerHeight ? y - box.height - 10 : y + 14}px`;
}

function closePop() { $("pop").hidden = true; }

function askPicked(question) {
  if (!picked) return;
  closePop();
  showSide(true);
  newCard(picked.pane, picked.selection, question);
}

// ---- 곁질문 카드 ----

const tokens = (count) => count >= 10000 ? `${(count / 10000).toFixed(1)}만` : count.toLocaleString("ko");

// 답변 글을 화면에 넣는다. HTML로 해석하지 않으므로 답변 속 태그가 실행되지 않는다.
function showAnswer(element, text) {
  element.replaceChildren(...text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/).map((piece) => {
    if (/^\*\*.+\*\*$/s.test(piece)) return make("strong", "", piece.slice(2, -2));
    if (/^`.+`$/s.test(piece)) return make("code", "", piece.slice(1, -1));
    return document.createTextNode(piece);
  }));
}

function newCard(pane, selection, question) {
  const card = make("details");
  card.open = true;
  const oneLine = selection.replace(/\s+/g, " ");
  card.append(make("summary", "", oneLine.length > 60 ? `${oneLine.slice(0, 60)}…` : oneLine));
  card.append(make("div", "from", `${pane.name} 세션에서`));
  const turns = make("div");
  const follow = make("form", "follow");
  const input = make("input");
  input.placeholder = "이어서 묻기";
  input.setAttribute("aria-label", "이어서 묻기");
  const button = make("button", "", "묻기");
  const remove = make("button", "", "지우기");
  remove.type = "button";
  follow.append(input, button, remove);
  card.append(turns, follow);
  $("cards").prepend(card);

  const history = [];
  let running = null;

  async function run(text) {
    running = new AbortController();
    button.textContent = "멈춤";
    const answer = make("div", "a", "생각하는 중…");
    const usage = make("div", "usage");
    turns.append(make("div", "q", text), answer, usage);
    let full = "";
    const fail = (message) => usage.after(make("div", "err", message));
    const handle = (item) => {
      if (item.text) { full += item.text; showAnswer(answer, full); }
      if (item.error) fail(item.error);
      if (item.usage) {
        const { cached, fresh, output } = item.usage;
        usage.textContent = `토큰: 캐시로 싸게 읽음 ${tokens(cached)} · 새로 읽음 ${tokens(fresh)} · 답변 ${tokens(output)}`;
      }
    };
    try {
      const response = await fetch(`/api/panes/${pane.id}/ask`, {
        method: "POST",
        signal: running.signal,
        body: JSON.stringify({ selection, question: text, history, mode: $("mode").value }),
      });
      if (!response.ok) throw new Error(await response.text());
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let rest = "";
      let finished = false;
      while (!finished) {
        const { value, done } = await reader.read();
        if (done) break;
        const lines = (rest + value).split("\n");
        rest = lines.pop();
        for (const line of lines.filter(Boolean)) {
          const item = JSON.parse(line);
          handle(item);
          if (item.usage) finished = true; // 마지막 소식. 서버 뒤처리는 기다리지 않는다
        }
      }
    } catch (error) {
      fail(error.name === "AbortError" ? "멈췄습니다." : error.message);
    }
    if (full) history.push({ q: text, a: full }); else answer.remove();
    running = null;
    button.textContent = "묻기";
  }

  follow.onsubmit = (event) => {
    event.preventDefault();
    if (running) return; // 답이 나오는 중에 Enter를 눌러도 쓰던 글을 지우지 않는다
    const text = input.value.trim();
    if (text) { input.value = ""; run(text); }
  };
  button.onclick = (event) => {
    if (running && event.detail > 0) { event.preventDefault(); running.abort(); } // Enter가 만든 클릭은 detail이 0
  };
  remove.onclick = () => { running?.abort(); card.remove(); };
  run(question);
}

function showSide(open) {
  $("side").hidden = !open;
  $("toggle").textContent = open ? "곁질문 접기" : "곁질문 펼치기";
  $("toggle").setAttribute("aria-expanded", String(open));
}

// ---- 시작 ----

$("new").onclick = pick;
$("go").onsubmit = (event) => { event.preventDefault(); visit($("path").value.trim()); };
$("make").onsubmit = async (event) => {
  event.preventDefault();
  if (await makeFolder()) $("start").focus();
};
$("start").onclick = start;
$("cancel").onclick = () => $("picker").close();
$("toggle-list").onclick = () => {
  const open = $("list").hidden;
  $("list").hidden = !open;
  $("toggle-list").textContent = open ? "목록 접기" : "목록 펼치기";
  $("toggle-list").setAttribute("aria-expanded", String(open));
};

// 위아래를 나누는 손잡이: 끌거나 화살표 키로 옮기고, 두 번 누르면 처음대로.
// move는 옮길 자리(화면 높이)를 받고, edge는 지금 자리를 돌려준다
function dragSplit(split, move, reset, edge) {
  split.onmousedown = (event) => event.preventDefault(); // 끄는 동안에도 글 쓰던 칸을 떠나지 않는다
  split.onpointerdown = (event) => {
    if (event.button !== 0) return;
    const grip = event.clientY - edge(); // 잡은 순간 경계가 튀지 않게 한다
    split.setPointerCapture(event.pointerId);
    split.classList.add("dragging");
    split.onpointermove = (event) => move(event.clientY - grip);
  };
  split.onpointerup = split.onpointercancel = () => {
    split.classList.remove("dragging");
    split.onpointermove = null;
  };
  split.ondblclick = reset;
  split.onkeydown = (event) => {
    const step = { ArrowUp: -24, ArrowDown: 24 }[event.key];
    if (!step) return;
    event.preventDefault();
    move(edge() + step);
  };
}

// 열린 세션과 이전 대화의 높이를 나눈다
function sizeLists(height) {
  const list = $("list");
  if (height == null) {
    list.classList.remove("sized");
    localStorage.removeItem("open-height");
    return;
  }
  // 이전 대화가 최소한은 보이도록 남긴다
  const most = list.getBoundingClientRect().bottom - $("open-box").getBoundingClientRect().top - 80;
  const fitted = Math.round(Math.max(48, Math.min(height, most)));
  list.style.setProperty("--open-height", `${fitted}px`);
  list.classList.add("sized");
  localStorage.setItem("open-height", JSON.stringify(fitted));
}
{
  const box = () => $("open-box").getBoundingClientRect();
  dragSplit($("list-split"), (y) => sizeLists(y - box().top), () => sizeLists(null), () => box().bottom);
  const saved = load("open-height", null);
  if (typeof saved === "number") {
    $("list").style.setProperty("--open-height", `${saved}px`);
    $("list").classList.add("sized");
  }
}
// 세션 밖에 파일을 놓쳐도 브라우저가 그 파일을 열어 화면이 바뀌지 않게 한다
for (const type of ["dragover", "drop"]) {
  window.addEventListener(type, (event) => {
    if ([...(event.dataTransfer?.types ?? [])].includes("Files")) event.preventDefault();
  });
}
document.addEventListener("focusin", markSeen);
window.addEventListener("focus", () => { markSeen(); loadPast(); });
$("layout").value = load("layout", "split");
$("layout").onchange = () => {
  localStorage.setItem("layout", JSON.stringify($("layout").value));
  show(current);
};
setInterval(() => { if (!document.hidden) loadPast(); }, 5000); // 터미널에서 새로 켠 대화도 보이게
$("toggle").onclick = () => showSide($("side").hidden);
deviceDark.addEventListener("change", applyTheme);
$("theme").onchange = () => { localStorage.setItem("theme", JSON.stringify($("theme").value)); applyTheme(); };
applyTheme();
if (MAC) $("hold-key").textContent = "Option(⌥)";
$("mode").value = load("mode", "context");
$("mode").onchange = () => localStorage.setItem("mode", JSON.stringify($("mode").value));
$("explain").onclick = () => askPicked("고른 글이 무슨 뜻인지 설명해 주세요.");
$("pop").onsubmit = (event) => {
  event.preventDefault();
  const text = $("question").value.trim();
  if (text) askPicked(text);
};
document.addEventListener("mousedown", (event) => { if (!$("pop").contains(event.target)) closePop(); });
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !$("pop").hidden) { event.stopPropagation(); event.preventDefault(); closePop(); }
}, true);
watch();
