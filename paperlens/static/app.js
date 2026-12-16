"use strict";

const $ = (id) => document.getElementById(id);
const state = {bundle: null, texts: [], tables: [], images: [], pageReviews: [], tab: "texts", page: 1,
  dirty: false, selected: null, cellBox: null, drawTarget: null, token: "", file: null,
  contentZoom: 1, readerZoom: 1, sourceHidden: false, regionTarget: null, regionBaseline: null,
  textParserVersion: "0.3.0", imageParserVersion: "0.2.0"};
const descriptions = {
  texts: "保留正文原文；点击条目可定位到对应页和区域。",
  tables: "直接修改单元格，保留百分号、误差范围等原始写法。",
  images: "核对图注与范围；可在左侧原文中重新框选或补充区域。",
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}
function button(label, className, action) {
  const node = el("button", className, label);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}
function tell(message, error = false) {
  $("notice").textContent = message;
  $("notice").className = error ? "notice error" : "notice";
  $("notice").hidden = false;
}
function busy(show, saving = false) {
  $("busy").hidden = !show;
  $("busy-title").textContent = saving ? "正在保存修改" : "正在解析论文";
  $("busy-description").textContent = saving ? "保存修改记录、更新图片区域，并校验数据引用。" :
    "正在提取正文、表格和图片，请保持页面打开。";
}
async function api(url, options = {}) {
  const response = await fetch(url, {...options, headers: {
    "X-Workspace-Token": state.token, ...options.headers,
  }});
  const data = await response.json().catch(() => ({detail: `本地服务请求失败（${response.status}），请检查服务窗口或重新加载。`}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "操作失败，请重试");
  return data;
}
function asset(path) {
  return `/api/runs/${encodeURIComponent(state.bundle.run_id)}/asset?path=${encodeURIComponent(path)}`;
}
function rowsOf(table) {
  const rows = Array.from({length: table.row_count}, () => Array(table.col_count).fill(""));
  table.cells.forEach(c => { rows[c.row - 1][c.col - 1] = c.text; });
  return rows;
}
function changed() {
  state.dirty = true;
  window.dispatchEvent(new Event("paperlens-changed"));
  $("acknowledged").checked = false;
  updateSaveState();
}
function objectId(item) { return item.block_id || item.table_id || item.image_id || item.review_id; }
function displayImages() { return state.images.filter(image => !image.parent_image_id); }
function allReviewItems() { return [...state.texts, ...state.tables, ...state.images, ...state.pageReviews]; }
function itemHasChanges(item) {
  if (item._new || item._reviewTouched) return true;
  const old = [...state.bundle.texts,...state.bundle.tables,...state.bundle.images,...(state.bundle.page_reviews||[])]
    .find(saved=>objectId(saved)===objectId(item));
  if (!old) return false;
  return item.page!==old.page || JSON.stringify(item.bbox)!==JSON.stringify(old.bbox) ||
    item.needs_review!==old.needs_review || (item.caption||"")!==(old.caption||"") ||
    (item.rows && JSON.stringify(item.rows)!==JSON.stringify(rowsOf(old)));
}
function pendingCount() { return allReviewItems().filter(item => item.needs_review).length; }
function changedItem(item) {
  item._edited = true;
  item.needs_review = true;
  item.reviewed_at = item.reviewed_by = null;
  item._reviewTouched = false;
  changed();
  renderStats();
  const card = document.querySelector(`[data-object="${CSS.escape(objectId(item))}"]`);
  if (card) {
    card.querySelector('.review-state')?.remove();
    card.querySelector('.card-label').after(reviewBadge(item));
    card.querySelector('.item-review')?.remove();
    appendReview(card, item);
  }
  updateTabCounts();
}
function markReviewed(item, reviewed) {
  item.needs_review = !reviewed;
  item.reviewed_at = reviewed ? new Date().toISOString() : null;
  item._reviewTouched = true;
  changed();
  const scroll = $("editor-body").scrollTop;
  renderEditor();
  $("editor-body").scrollTop = scroll;
  renderStats();
  tell(reviewed ? "已标记为已核对，请保存本次修改。" : "已重新标记为待核对，请保存本次修改。");
}
function updateSaveState() {
  syncImageChecks();
  $("inline-save-status").textContent = state.dirty ? "有未保存修改" : "已保存";
  $("save-state").textContent = state.dirty ? "有未保存修改" : state.bundle.confirmed ? "已确认" : pendingCount() ? "待核对" : "待确认";
  $("save-state").className = "status-pill" + (!state.dirty && state.bundle.confirmed ? " confirmed" : "");
  $("confirmation-note").textContent = state.bundle.confirmed && !state.dirty ?
    "当前提取内容已确认；再次编辑后需重新保存确认。" : "保存草稿会保留逐项核对状态；保存并确认将确认全文内容。";
  $("confirm-button").disabled = !$("acknowledged").checked;
  $("export-button").textContent = state.dirty ? "导出已保存版" : "导出数据";
}
function discardAllowed() {
  if (!discardImageReviewsAllowed()) return false;
  return !state.dirty || window.confirm("有未保存的修改，是否放弃这些修改并继续？");
}
function dateLabel(value) {
  return new Intl.DateTimeFormat("zh-CN", {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"}).format(new Date(value));
}
async function refreshRuns() {
  const runs = await api("/api/runs");
  const list = $("run-list");
  list.replaceChildren();
  if (!runs.length) list.append(el("p", "muted small", "还没有论文，上传后会保存在这里。"));
  runs.slice(0, 20).forEach(run => {
    const row = el("div", "run-row");
    const node = button("", state.bundle?.run_id === run.run_id ? "active" : "", () => {
      if (discardAllowed()) loadRun(run.run_id);
    });
    node.title = run.filename;
    node.append(el("span", "run-icon", "▤"));
    const text = el("span");
    text.append(el("span", "run-name", run.filename), el("small", "",
      `${dateLabel(run.created_at)} · ${run.confirmed ? "已确认" : "草稿"}`));
    node.append(text);
    const remove = button("×", "run-delete", () => deletePaper(run));
    remove.setAttribute("aria-label", `删除论文 ${run.filename}`);
    remove.title = "删除论文";
    row.addEventListener("contextmenu", event => {
      event.preventDefault();
      menuRun = run;
      $("run-menu").hidden = false;
      $("run-menu").style.left = `${Math.min(event.clientX, innerWidth - 150)}px`;
      $("run-menu").style.top = `${Math.min(event.clientY, innerHeight - 60)}px`;
      $("menu-delete-run").focus();
    });
    row.append(node, remove); list.append(row);
  });
}
let menuRun = null;
function clearWorkspace() {
  document.body.classList.remove("reading-report");
  resetImageChecks();
  state.bundle = null; state.dirty = false; state.regionTarget = state.drawTarget = null;
  $("workspace").hidden = true; $("upload-panel").hidden = false;
  $("breadcrumb").textContent = "论文准备";
  history.replaceState(null, "", "/");
}
async function deletePaper(run) {
  $("run-menu").hidden = true;
  if (!window.confirm(`删除“${run.filename}”？论文将移入“已删除论文”，可随时恢复。${state.bundle?.run_id === run.run_id && state.dirty ? "当前未保存修改将放弃。" : ""}`)) return;
  try {
    await api(`/api/runs/${encodeURIComponent(run.run_id)}`, {method:"DELETE",
      headers:{"Content-Type":"application/json"}, body:JSON.stringify({base_revision:run.revision})});
    if (state.bundle?.run_id === run.run_id) clearWorkspace();
    await refreshRuns(); tell("论文已删除，可在左侧“已删除论文”中恢复。");
  } catch(error) {tell(error.message,true); await refreshRuns();}
}
async function showDeleted() {
  try {
    const runs = await api("/api/deleted-runs");
    const list = $("deleted-list"); list.replaceChildren();
    if (!runs.length) list.append(el("p","helper","暂无已删除论文。"));
    runs.forEach(run => {
      const row = el("div","deleted-row");
      row.append(el("span","",run.filename),button("恢复","",async () => {
        try {
          await api(`/api/runs/${encodeURIComponent(run.run_id)}/restore`,{method:"POST"});
          await refreshRuns(); await showDeleted(); tell("论文已恢复，提取内容与修改记录已保留。");
        } catch(error) {tell(error.message,true);}
      })); list.append(row);
    });
    if (!$("deleted-dialog").open) $("deleted-dialog").showModal();
  } catch(error) {tell(error.message,true);}
}
async function loadRun(id) {
  try {
    accept(await api(`/api/runs/${encodeURIComponent(id)}`));
    tell("已恢复保存的提取内容与核对状态。");
    await refreshRuns();
  } catch (error) { tell(error.message, true); }
}
function accept(data, retain = false) {
  const page = retain ? state.page : 1;
  const tableViews = new Map(retain ? state.tables.map(t => [t.table_id, t._sourceView]) : []);
  resetImageChecks();
  state.bundle = data.bundle;
  window.dispatchEvent(new Event("paperlens-loaded"));
  state.texts = structuredClone(data.bundle.texts);
  state.tables = data.bundle.tables.map(t => ({
    ...structuredClone(t), rows: rowsOf(t), _sourceView: tableViews.get(t.table_id),
  }));
  state.images = structuredClone(data.bundle.images);
  state.pageReviews = structuredClone(data.bundle.page_reviews || []);
  state.dirty = false;
  state.page = page;
  state.selected = null;
  state.cellBox = null;
  state.drawTarget = null;
  state.regionTarget = null;
  $("upload-panel").hidden = true;
  $("workspace").hidden = false;
  $("acknowledged").checked = false;
  $("breadcrumb").textContent = "内容核对";
  $("document-title").textContent = state.bundle.source_filename;
  $("document-meta").textContent = `${state.bundle.page_count} 页 · 原始文件已保留`;
  $("export-button").href = `/api/runs/${encodeURIComponent(state.bundle.run_id)}/export`;
  $("source-link").href = asset(state.bundle.source_path);
  const url = new URL(location.href);
  url.searchParams.set("run", state.bundle.run_id);
  history.replaceState(null, "", url);
  renderStats();
  renderPage();
  renderEditor();
  updateSaveState();
  $("text-upgrade-note").hidden = state.bundle.parser_version === state.textParserVersion;
}
function renderStats() {
  const values = [["正文片段", state.bundle.texts.length, "段"], ["提取表格", state.tables.length, "张"],
    ["图片区域", displayImages().length, "处"], ["待核对条目", pendingCount(), "项"]];
  $("stats").replaceChildren(...values.map(([name, count, unit]) => {
    const card = el("div", "stat");
    const number = el("div");
    number.append(el("b", "", count), el("small", "", unit));
    card.append(el("span", "stat-label", name), number);
    return card;
  }));
}
function goPage(page) {
  if (!state.bundle) return;
  const number = Number(page);
  if (!Number.isInteger(number)) return;
  state.page = Math.max(1, Math.min(state.bundle.page_count, number));
  state.selected = null;
  state.cellBox = null;
  state.drawTarget = null;
  state.regionTarget = null;
  renderPage();
  renderEditor();
}
function makeRect(box, className) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", "rect");
  node.setAttribute("x", box[0] * 1000);
  node.setAttribute("y", box[1] * 1000);
  node.setAttribute("width", (box[2] - box[0]) * 1000);
  node.setAttribute("height", (box[3] - box[1]) * 1000);
  node.setAttribute("class", className);
  return node;
}
function renderOverlay() {
  const svg = $("page-overlay");
  svg.replaceChildren();
  const groups = [["texts", state.texts, "block_id"], ["tables", state.tables, "table_id"], ["images", displayImages(), "image_id"]];
  groups.forEach(([kind, items, key]) => items.filter(i => i.page === state.page && i.bbox).forEach(item => {
    const selected = state.selected === item[key];
    if (!$("show-boxes").checked && !selected) return;
    const rect = makeRect(item.bbox, `region ${kind}${selected ? " selected" : ""}`);
    const title = document.createElementNS("http://www.w3.org/2000/svg", "title");
    title.textContent = kind === "texts" ? item.text.slice(0, 100) : (item.caption || item[key]);
    rect.append(title);
    rect.addEventListener("click", () => {
      if (state.drawTarget) return;
      state.tab = kind;
      state.selected = item[key];
      state.cellBox = null;
      renderEditor();
      renderOverlay();
      document.querySelector(".selected-card")?.scrollIntoView({block: "nearest"});
    });
    svg.append(rect);
  }));
  if (state.cellBox) svg.append(makeRect(state.cellBox, "region cell"));
  const target = state.regionTarget;
  if (target?.page === state.page && target.bbox && !state.drawTarget) {
    const box = makeRect(target.bbox, "region-editor-box");
    box.dataset.handle = "move"; svg.append(box);
    const [x0,y0,x1,y1] = target.bbox;
    const points = {nw:[x0,y0],n:[(x0+x1)/2,y0],ne:[x1,y0],e:[x1,(y0+y1)/2],
      se:[x1,y1],s:[(x0+x1)/2,y1],sw:[x0,y1],w:[x0,(y0+y1)/2]};
    const bounds = svg.getBoundingClientRect();
    const hx = 5000 / Math.max(bounds.width,1), hy = 5000 / Math.max(bounds.height,1);
    Object.entries(points).forEach(([edge,[x,y]]) => {
      const handle = makeRect([x-hx/1000,y-hy/1000,x+hx/1000,y+hy/1000],`region-handle handle-${edge}`);
      handle.dataset.handle = edge;
      handle.setAttribute("aria-label",`调整截取框 ${edge}`);
      svg.append(handle);
    });
  }
  $("page-canvas").classList.toggle("drawing-mode", !!state.drawTarget);
  $("page-canvas").classList.toggle("editing-region", !!target);
  $("region-edit-toolbar").hidden = !target;
  $("viewer-hint").textContent = state.drawTarget ? "拖动重新框选，Esc 取消" : target ? "拖动框内移动，拖动控制点缩放" : "点击右侧条目，在原文中定位";
}
function renderPage() {
  const page = state.bundle.pages[state.page - 1];
  $("page-input").value = state.page;
  $("page-input").max = state.bundle.page_count;
  $("page-total").textContent = `/ ${state.bundle.page_count} 页`;
  $("prev-page").disabled = state.page === 1;
  $("next-page").disabled = state.page === state.bundle.page_count;
  $("content-page-input").value = state.page;
  $("content-page-input").max = state.bundle.page_count;
  $("content-page-total").textContent = `/ ${state.bundle.page_count} 页`;
  $("content-prev-page").disabled = state.page === 1;
  $("content-next-page").disabled = state.page === state.bundle.page_count;
  $("page-canvas").hidden = !page.preview_path;
  $("page-missing").hidden = !!page.preview_path;
  if (page.preview_path && $("page-image").dataset.path !== page.preview_path) {
    $("page-image").dataset.path = page.preview_path;
    $("page-image").src = asset(page.preview_path);
    $("page-scroll").scrollTop = 0;
  }
  $("page-image").alt = `原文第 ${state.page} 页`;
  renderOverlay();
}
function locate(item, key, cell = null) {
  if ($("workspace").classList.contains("report-mode")) window.dispatchEvent(new Event("paperlens-show-source"));
  if (state.regionTarget && state.regionTarget !== item) state.regionTarget = state.drawTarget = null;
  setSourceVisible(true);
  const previousPage = state.page;
  state.page = item.page;
  state.selected = item[key];
  state.cellBox = cell?.bbox || null;
  if (previousPage !== state.page) {
    state.drawTarget = null;
    renderPage();
    if (!$("all-pages").checked) renderEditor();
  } else renderOverlay();
  document.querySelectorAll("[data-object]").forEach(node => node.classList.toggle("selected-card", node.dataset.object === state.selected));
  const box = state.cellBox || item.bbox;
  const scrollTo = () => {
    if (box) $("page-scroll").scrollTop = Math.max(0, box[1] * $("page-image").height - 90);
  };
  if ($("page-image").complete) scrollTo();
  else $("page-image").addEventListener("load", scrollTo, {once: true});
}
function cardHeader(label, item, key) {
  const header = el("div", "card-header");
  header.append(el("span", "card-label", label));
  const badge = reviewBadge(item);
  if (badge) header.append(badge);
  header.append(button(`第 ${item.page} 页 ↗`, "locate", () => locate(item, key)));
  return header;
}
function reviewBadge(item) {
  if (item.needs_review) return el("span", "review-state pending", "待核对");
  if (item.reviewed_at) {
    const reviewed = button("已核对", "review-state reviewed", () => markReviewed(item, false));
    reviewed.title = "点击重新标记为待核对";
    return reviewed;
  }
  return null;
}
function appendReview(card, item) {
  if (!item.needs_review) return;
  const panel = el("div", "item-review");
  const notes = item.review_notes?.length ? item.review_notes : ["请对照原文核对内容是否完整、准确。"];
  const list = el("ul");
  [...new Set(notes)].forEach(note => list.append(el("li", "", note)));
  panel.append(list, button("标记已核对", "review-action", () => markReviewed(item, true)));
  card.append(panel);
}
function textCard(text, index) {
  const card = el("article", "text-card");
  card.dataset.object = text.block_id;
  card.classList.toggle("selected-card", state.selected === text.block_id);
  const kind = {formula:"公式片段",title:"论文标题",heading:"章节标题"}[text.content_kind] || "段落";
  const label = ["title", "heading"].includes(text.content_kind) ? kind : `${kind} ${String(index + 1).padStart(2, "0")}`;
  const header = cardHeader(label, text, "block_id");
  header.append(button("放大查看", "locate expand-content", () => openReader(text, "texts", index)));
  card.append(header);
  const content = textDisplay(text);
  content.addEventListener("click", event => {
    if (event.target.tagName === "IMG") openReader(text, "texts", index);
    else if (!state.sourceHidden) locate(text, "block_id");
  });
  card.append(content);
  card.append(regionControls(text, "texts", index));
  appendReview(card, text);
  return card;
}

function textDisplay(text) {
  if (text._cropChanged && text.bbox) return sourceCrop(text.page, text.bbox);
  if (text.render_path) {
    const region = el("div", "source-text-region");
    const img = el("img", "source-text-image");
    img.src = asset(text.render_path);
    img.alt = text.region_manual ? `第 ${text.page} 页人工调整的正文区域` : text.content_kind === "formula" ? `第 ${text.page} 页的完整公式原文` : `第 ${text.page} 页含公式的段落原文`;
    img.loading = "lazy";
    region.append(img);
    return region;
  }
  // A failed crop can use the page preview; old unresolved fragments retain
  // their data until explicitly re-extracted and never emit control glyphs.
  if (text.text_quality === "visual_required" && text.bbox) {
    return sourceCrop(text.page, text.bbox);
  }
  if (/[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd\ue000-\uf8ff]/u.test(text.text)) {
    return el("p", "helper", "公式片段含未解码符号。请点击“重新提取正文”合并并显示完整公式。");
  }
  if (["title", "heading"].includes(text.content_kind)) {
    return el(text.content_kind === "title" ? "h2" : "h3", `extracted-heading ${text.content_kind}`, text.text);
  }
  const content = el("p", "extracted-paragraph", text.text);
  return content;
}

function sourceCrop(pageNumber, box) {
  const page = state.bundle.pages[pageNumber - 1];
  if (!page.preview_path) return el("p", "helper", "该区域文字编码不完整，请打开原文核对。");
  const crop = el("div", "live-source-crop");
  crop.style.aspectRatio = `${(box[2]-box[0])*page.width} / ${(box[3]-box[1])*page.height}`;
  const img = el("img");
  img.src = asset(page.preview_path);
  img.alt = `原文第 ${pageNumber} 页区域`;
  img.style.width = `${100/(box[2]-box[0])}%`;
  img.style.left = `${-100*box[0]/(box[2]-box[0])}%`;
  img.style.top = `${-100*box[1]/(box[3]-box[1])}%`;
  crop.append(img);
  const wrapper = el("div", "source-text-region");
  wrapper.append(crop);
  return wrapper;
}

function tableHasSource(table) {
  return Boolean(table.bbox && (table.render_path || state.bundle.pages[table.page - 1]?.preview_path));
}

function tableShowsSource(table) {
  if (!tableHasSource(table)) return false;
  if (table._sourceView !== undefined) return table._sourceView;
  const notation = /\bO\s*\(|[⁰¹²³⁴⁵⁶⁷⁸⁹₀-₉∑∏∫√∂∇∈⟨⟩·⋅×\uFFFD\uE000-\uF8FF]/u;
  if (table.rows.some(row => row.some(value => notation.test(value)))) return true;
  // The PDF can place a superscript in a separate span even when the extracted
  // cells contain only ordinary digits. Use the original text layout as a hint.
  const [left, top, right, bottom] = table.bbox;
  return state.texts.some(text => {
    if (text.page !== table.page || text.text_quality !== "visual_required" || !text.bbox) return false;
    const [x0, y0, x1, y1] = text.bbox;
    const width = Math.max(0, Math.min(x1, right) - Math.max(x0, left));
    const height = Math.max(0, Math.min(y1, bottom) - Math.max(y0, top));
    return width * height >= .8 * (x1 - x0) * (y1 - y0);
  });
}

function tableSource(table) {
  const wrapper = el("div", "table-source-layout");
  if (table.render_path && !table._cropChanged) {
    const image = el("img", "source-text-image");
    image.alt = `第 ${table.page} 页表格原文排版`;
    image.addEventListener("error", () => wrapper.replaceChildren(sourceCrop(table.page, table.bbox)), {once: true});
    image.src = asset(table.render_path);
    wrapper.append(image);
  } else {
    wrapper.append(sourceCrop(table.page, table.bbox));
  }
  return wrapper;
}

function openReader(item, kind, index) {
  state.readerZoom = 1;
  $("reader-content").replaceChildren();
  const textName = {formula:"公式片段",title:"论文标题",heading:"章节标题"}[item.content_kind] || "正文段落";
  const names = {texts: textName, tables: "表格", images: "图片"};
  $("reader-title").textContent = `${names[kind]} ${index + 1}`;
  $("reader-meta").textContent = `第 ${item.page} 页 · ${state.bundle.source_filename}`;
  if (kind === "texts") $("reader-content").append(textDisplay(item));
  if (kind === "tables") {
    $("reader-content").append(el("p", "reader-caption", item.caption || ""));
    if (tableShowsSource(item)) {
      $("reader-content").append(tableSource(item));
    } else {
      const table = el("table", "reader-table");
      item.rows.forEach((row, r) => {
        const tr = el("tr");
        row.forEach(value => tr.append(el(r === 0 ? "th" : "td", "", value)));
        table.append(tr);
      });
      $("reader-content").append(table);
    }
  }
  if (kind === "images") {
    if (item._cropChanged && item.bbox) $("reader-content").append(sourceCrop(item.page, item.bbox));
    else if (item.asset_path) {
      const region = el("div", "source-text-region");
      const img = el("img", "source-text-image");
      img.src = asset(item.asset_path); img.alt = item.caption || "图片区域";
      region.append(img); $("reader-content").append(region);
    }
    $("reader-content").append(el("p", "reader-caption", item.caption || ""));
  }
  updateReaderZoom();
  $("content-reader").showModal();
}

function updateReaderZoom() {
  $("reader-content").style.setProperty("--reader-scale", state.readerZoom);
  $("reader-zoom-value").textContent = `${Math.round(state.readerZoom * 100)}%`;
  $("reader-zoom-out").disabled = state.readerZoom <= .75;
  $("reader-zoom-in").disabled = state.readerZoom >= 3;
}

function updateContentZoom() {
  $("editor-body").style.setProperty("--content-scale", state.contentZoom);
  $("zoom-value").textContent = `${Math.round(state.contentZoom * 100)}%`;
  $("zoom-out").disabled = state.contentZoom <= .8;
  $("zoom-in").disabled = state.contentZoom >= 2;
}

function setSourceVisible(visible) {
  state.sourceHidden = !visible;
  document.querySelector('.viewer').hidden = !visible;
  $("workbench").classList.toggle("source-hidden", !visible);
  $("toggle-source").textContent = visible ? "收起原文 PDF" : "展开原文 PDF";
  $("toggle-source").setAttribute("aria-expanded", String(visible));
  $("content-page-controls").hidden = visible;
}
function captionInput(item, prefix) {
  const wrapper = el("div");
  const id = `${prefix}-${item.table_id || item.image_id}`;
  const label = el("label", "caption-label", prefix === "table-caption" ? "表格标题" : "图注 / 区域说明");
  label.htmlFor = id;
  const input = el("textarea", "caption-input");
  input.id = id;
  input.maxLength = 20000;
  input.value = item.caption || "";
  input.rows = 2;
  input.placeholder = prefix === "table-caption" ? "补充或修正表格标题" : "补充原文图注或子图说明";
  input.addEventListener("input", () => { item.caption = input.value; changedItem(item); });
  wrapper.append(label, input);
  return wrapper;
}
function tableCard(table, index) {
  const card = el("article", "table-card");
  card.dataset.object = table.table_id;
  card.classList.toggle("selected-card", state.selected === table.table_id);
  const showSource = tableShowsSource(table);
  const dimensions = showSource ? "" : ` · ${table.rows.length} 行 × ${table.rows[0].length} 列`;
  const header = cardHeader(`表格 ${index + 1}${dimensions}`, table, "table_id");
  header.append(button("放大查看", "locate expand-content", () => openReader(table, "tables", index)));
  card.append(header);
  card.append(captionInput(table, "table-caption"));
  if (tableHasSource(table)) {
    const modes = el("div", "table-display-modes");
    modes.setAttribute("role", "group");
    modes.setAttribute("aria-label", "表格显示方式");
    for (const [label, source] of [["原文排版", true], ["编辑提取数据", false]]) {
      const option = button(label, "", () => {
        table._sourceView = source;
        const updated = tableCard(table, index);
        card.replaceWith(updated);
        updated.querySelector('[aria-pressed="true"]')?.focus({preventScroll: true});
      });
      option.setAttribute("aria-pressed", String(source === showSource));
      modes.append(option);
    }
    card.append(modes);
    if (showSource) {
      card.append(tableSource(table), el("p", "helper", "原文保留公式、上下标和行列排版。"));
      card.append(regionControls(table, "tables", index));
      appendReview(card, table);
      return card;
    }
  }
  if (tableHasSource(table) && (table._cropChanged || table.render_path)) {
    const preview = el("div", "table-region-preview");
    preview.append(el("span", "helper", "原文区域预览"), tableSource(table));
    card.append(preview);
  }
  const wrapper = el("div", "table-wrapper");
  const grid = el("table", "editable-table");
  const head = el("tr");
  head.append(el("th", "", ""));
  table.rows[0].forEach((_, i) => head.append(el("th", "", i + 1)));
  grid.append(head);
  table.rows.forEach((row, r) => {
    const tr = el("tr");
    tr.append(el("th", "", r + 1));
    row.forEach((text, c) => {
      const td = el("td");
      const input = el("textarea");
      input.value = text;
      input.rows = 1;
      input.maxLength = 20000;
      input.setAttribute("aria-label", `表格 ${index + 1} 第 ${r + 1} 行第 ${c + 1} 列`);
      input.addEventListener("input", () => { table.rows[r][c] = input.value; changedItem(table); });
      input.addEventListener("focus", () => locate(table, "table_id", table.cells.find(cell => cell.row === r + 1 && cell.col === c + 1)));
      td.append(input);
      tr.append(td);
    });
    grid.append(tr);
  });
  wrapper.append(grid);
  card.append(wrapper);
  const tools = el("div", "table-tools");
  const resize = (operation) => {
    operation();
    // A structural correction loses reliable per-cell coordinates.
    table.cells = [];
    changedItem(table);
    renderEditor();
  };
  tools.append(button("＋ 行", "", () => {if (table.rows.length < 500) resize(() => table.rows.push(Array(table.rows[0].length).fill("")));}),
    button("＋ 列", "", () => {if (table.rows[0].length < 100) resize(() => table.rows.forEach(row => row.push("")));}),
    button("删除末行", "", () => {if (table.rows.length > 1) resize(() => table.rows.pop());}),
    button("删除末列", "", () => {if (table.rows[0].length > 1) resize(() => table.rows.forEach(row => row.pop()));}));
  card.append(tools, el("p", "helper", "修改行列结构后保留整表位置，单元格精确坐标需重新核对。"));
  card.append(regionControls(table, "tables", index));
  appendReview(card, table);
  return card;
}
function keyFor(item) {return item.block_id ? "block_id" : item.table_id ? "table_id" : "image_id";}
function beginRegion(item, draw = false) {
  setSourceVisible(true);
  if (state.regionTarget !== item) {
    state.regionBaseline = {bbox: item.bbox ? [...item.bbox] : null, cropChanged: item._cropChanged,
      needs_review:item.needs_review,reviewed_at:item.reviewed_at,reviewed_by:item.reviewed_by,
      reviewTouched:item._reviewTouched,caption:item.caption,rows:JSON.stringify(item.rows)};
  }
  state.page = item.page;
  state.selected = objectId(item);
  state.cellBox = null;
  state.regionTarget = item;
  state.drawTarget = draw || !item.bbox ? item : null;
  renderPage();
  renderEditor();
  tell(state.drawTarget ? "在原文上拖动重新框选。按 Esc 取消。" : "拖动截取框内部移动，拖动八个控制点缩放，调整后点击“保存此项”。");
  const box = item.bbox;
  const scroll = () => {if (box) $("page-scroll").scrollTop = Math.max(0, box[1]*$("page-image").height-60);};
  if ($("page-image").complete) scroll(); else $("page-image").addEventListener("load",scroll,{once:true});
  $("region-edit-toolbar").scrollIntoView({block:"nearest"});
}
function beginDraw(item) {beginRegion(item,true);}
function regionControls(item, kind, index) {
  const panel = el("div", "region-controls");
  const names = {texts:"正文",tables:"表格",images:"图片"};
  const fields = el("div","box-fields");
  ["左","上","右","下"].forEach((name,i) => {
    const label = el("label","",`${name} / 0–1`), input = el("input");
    input.type="number"; input.min="0"; input.max="1"; input.step="0.0001";
    input.value = item.bbox ? Number(item.bbox[i].toFixed(6)) : "";
    input.dataset.regionCoordinate = i;
    input.setAttribute("aria-label",`${names[kind]} ${index+1} ${name}边界`);
    input.addEventListener("change",() => {
      const next = [...(item.bbox || [0,0,1,1])]; next[i]=Number(input.value);
      if (!input.value || !next.every(Number.isFinite) || next.some(v=>v<0||v>1) || next[0]>=next[2] || next[1]>=next[3]) {
        input.value=item.bbox?.[i] ?? ""; tell("坐标需位于 0～1，且左小于右、上小于下。",true); return;
      }
      item.bbox=next; item._cropChanged=true; changedItem(item);
      state.regionTarget=null; state.drawTarget=null;
      locate(item,keyFor(item)); renderEditor();
    }); label.append(input); fields.append(label);
  });
  const tools = el("div","region-tools");
  tools.append(button("调整截取框","",()=>beginRegion(item)),button("重新框选","",()=>beginDraw(item)),
    button("保存此项","save-item",()=>save(false,item)));
  const note = kind === "texts" ? "保存范围后更新框内文字与原文截图。" : kind === "tables" ?
    "调整范围更新原文截图；已校正的表格数据保留，请核对行列。" : "拖动时即时预览，保存后生成清晰截图。";
  panel.append(fields,tools,el("p","helper region-note",item._cropChanged ? "范围已修改，尚未保存。" : note));
  return panel;
}
function imageCard(image, index) {
  const card = el("article", "image-card");
  card.dataset.object = image.image_id;
  card.classList.toggle("selected-card", state.selected === image.image_id);
  const header = cardHeader(`图片 ${index + 1}${image._new ? " · 人工补充" : ""}`, image, "image_id");
  header.append(button("放大查看", "locate expand-content", () => openReader(image, "images", index)));
  card.append(header);
  if (image.asset_path && !image._cropChanged) {
    const img = el("img", "image-preview");
    img.src = asset(image.asset_path);
    img.alt = image.caption || `图片 ${index + 1}`;
    img.loading = "lazy";
    img.addEventListener("click", () => openReader(image, "images", index));
    img.style.cursor = "zoom-in";
    card.append(img);
  } else if (image.bbox) card.append(sourceCrop(image.page,image.bbox));
  else card.append(el("div", "crop-placeholder", "请在原文上框选图片区域"));
  card.append(captionInput(image, "image-caption"));
  card.append(regionControls(image,"images",index));
  const tools = el("div", "image-tools");
  if (image._new) tools.append(button("取消补充", "text-button", () => {
    state.images = state.images.filter(i => i !== image);
    if (state.drawTarget === image) state.drawTarget = null;
    changed(); renderEditor(); renderStats(); renderOverlay();
  }));
  else tools.append(el("span", "helper", {embedded:"嵌入图片",figure_region:"整图区域",manual_crop:"人工区域截图"}[image.image_kind]));
  card.append(tools);
  appendReview(card, image);
  return card;
}
function pageReviewCard(item) {
  const names = {text: "正文", table: "表格", image: "图片"};
  const card = el("article", "page-review-card");
  card.dataset.object = item.review_id;
  const header = el("div", "card-header");
  header.append(el("span", "card-label", `${item.page ? `第 ${item.page} 页` : "全文"}${names[item.category]}提取提示`),
    el("span", "review-state pending", "待核对"));
  if (item.page) header.append(button("查看原文 ↗", "locate", () => {setSourceVisible(true); goPage(item.page);}));
  card.append(header);
  appendReview(card, item);
  return card;
}
function visible(items) { return $("all-pages").checked ? items : items.filter(item => item.page === state.page || item.page === null); }
function updateTabCounts() {
  const items = {texts: state.texts, tables: state.tables, images: displayImages()};
  const categories = {texts: "text", tables: "table", images: "image"};
  document.querySelectorAll("[data-tab]").forEach(tab => {
    tab.setAttribute("aria-selected", tab.dataset.tab === state.tab);
    tab.tabIndex = tab.dataset.tab === state.tab ? 0 : -1;
    tab.querySelector("span").textContent = visible(items[tab.dataset.tab]).length;
    const pending = visible(items[tab.dataset.tab]).filter(i => i.needs_review).length +
      visible(state.pageReviews).filter(i => i.needs_review && i.category === categories[tab.dataset.tab]).length;
    tab.querySelector('.tab-pending').textContent = `待核对${pending}`;
    tab.querySelector('.tab-pending').hidden = !pending;
  });
}
function renderEditor() {
  const items = {texts: state.texts, tables: state.tables, images: displayImages()};
  const categories = {texts: "text", tables: "table", images: "image"};
  updateTabCounts();
  $("editor-body").setAttribute("aria-labelledby", `tab-${state.tab}`);
  $("tab-description").textContent = descriptions[state.tab];
  $("add-image").hidden = state.tab !== "images";
  $("refresh-images").hidden = state.tab !== "images";
  $("image-upgrade-note").hidden = state.tab !== "images" || state.bundle.image_parser_version === state.imageParserVersion;
  const filtered = visible(items[state.tab]);
  const notices = visible(state.pageReviews).filter(i => i.needs_review && i.category === categories[state.tab]);
  const renderers = {texts: textCard, tables: tableCard, images: imageCard};
  $("editor-body").replaceChildren(...notices.map(pageReviewCard), ...filtered.map((item) => renderers[state.tab](item, items[state.tab].indexOf(item))));
  if (!filtered.length) {
    const empty = el("div", "empty-state");
    empty.append(el("b", "", "⌁"), el("p", "", "当前范围没有此类提取内容"),
      el("p", "helper", $("all-pages").checked ? "可切换内容类型继续核对。" : "试试翻页或勾选「全部页」。"));
    $("editor-body").append(empty);
  }
}
function selectFile(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".pdf")) {tell("请选择 PDF 文件。", true); return;}
  if (file.size === 0 || file.size > 100 * 1024 * 1024) {tell("文件为空或超过 100 MB 限制。", true); return;}
  state.file = file;
  $("file-label").textContent = file.name;
  $("file-detail").textContent = `${(file.size / 1024 / 1024).toFixed(2)} MB · 已选择，可以开始解析`;
  $("parse-button").disabled = false;
  $("notice").hidden = true;
}
$("pdf-file").addEventListener("change", e => selectFile(e.target.files[0]));
["dragenter", "dragover"].forEach(event => $("dropzone").addEventListener(event, e => {e.preventDefault(); $("dropzone").classList.add("drag-over");}));
["dragleave", "drop"].forEach(event => $("dropzone").addEventListener(event, e => {e.preventDefault(); $("dropzone").classList.remove("drag-over");}));
$("dropzone").addEventListener("drop", e => selectFile(e.dataTransfer.files[0]));
$("parse-button").addEventListener("click", async () => {
  if (!state.file) return;
  busy(true);
  try {
    accept(await api(`/api/parse?filename=${encodeURIComponent(state.file.name)}`, {
      method: "POST", headers: {"Content-Type": "application/pdf"}, body: state.file,
    }));
    tell(pendingCount() ? `解析已完成，有 ${pendingCount()} 个条目待核对，提示已显示在对应内容中。` : "解析已完成。请核对正文、表格和图片，再保存确认。");
    await refreshRuns();
  } catch (error) {tell(error.message, true);}
  finally {busy(false);}
});
$("new-task").addEventListener("click", () => {
  if (!discardAllowed()) return;
  clearWorkspace();
  $("notice").hidden = true;
  $("breadcrumb").textContent = "论文准备";
  history.replaceState(null, "", "/");
  window.scrollTo({top: 0});
});
$("refresh-runs").addEventListener("click", () => refreshRuns().catch(e => tell(e.message, true)));
$("show-deleted").addEventListener("click",showDeleted);
$("close-deleted").addEventListener("click",()=>$("deleted-dialog").close());
$("menu-delete-run").addEventListener("click",()=>{if(menuRun) deletePaper(menuRun);});
document.addEventListener("click",()=>{$("run-menu").hidden=true;});
document.addEventListener("keydown",event=>{if(event.key==="Escape") $("run-menu").hidden=true;});
["actor","quick-actor"].forEach(id => $(id).addEventListener("input",()=>{
  $(id==="actor"?"quick-actor":"actor").value=$(id).value;
}));
$("save-all-inline").addEventListener("click",()=>save(false));
$("region-redraw").addEventListener("click",()=>{if(state.regionTarget) beginDraw(state.regionTarget);});
$("region-save").addEventListener("click",()=>{if(state.regionTarget) save(false,state.regionTarget);});
$("region-done").addEventListener("click",()=>{
  state.regionTarget=state.drawTarget=null; pointerDrag=null; renderOverlay();
  tell("已结束调整；未保存的范围请点击“保存此项”。");
});
$("region-cancel").addEventListener("click",cancelRegion);
$("prev-page").addEventListener("click", () => goPage(state.page - 1));
$("next-page").addEventListener("click", () => goPage(state.page + 1));
$("page-input").addEventListener("change", e => goPage(e.target.value));
$("page-input").addEventListener("keydown", e => {if (e.key === "Enter") goPage(e.target.value);});
$("jump-page").addEventListener("click", () => goPage($("page-input").value));
$("content-prev-page").addEventListener("click", () => goPage(state.page - 1));
$("content-next-page").addEventListener("click", () => goPage(state.page + 1));
$("content-jump-page").addEventListener("click", () => goPage($("content-page-input").value));
$("content-page-input").addEventListener("keydown", e => {if (e.key === "Enter") goPage(e.target.value);});
$("show-boxes").addEventListener("change", renderOverlay);
$("page-image").addEventListener("load",()=>{if(state.bundle) renderOverlay();});
window.addEventListener("resize",()=>{if(state.bundle) renderOverlay();});
$("all-pages").addEventListener("change", renderEditor);
$("acknowledged").addEventListener("change", updateSaveState);
document.querySelector('.viewer').id = "source-panel";
$("toggle-source").addEventListener("click", () => setSourceVisible(state.sourceHidden));
$("zoom-in").addEventListener("click", () => {state.contentZoom = Math.min(2, Math.round((state.contentZoom + .2)*10)/10); updateContentZoom();});
$("zoom-out").addEventListener("click", () => {state.contentZoom = Math.max(.8, Math.round((state.contentZoom - .2)*10)/10); updateContentZoom();});
$("zoom-reset").addEventListener("click", () => {state.contentZoom = 1; updateContentZoom();});
$("close-reader").addEventListener("click", () => $("content-reader").close());
$("reader-zoom-in").addEventListener("click", () => {state.readerZoom = Math.min(3, state.readerZoom + .25); updateReaderZoom();});
$("reader-zoom-out").addEventListener("click", () => {state.readerZoom = Math.max(.75, state.readerZoom - .25); updateReaderZoom();});
$("reader-zoom-reset").addEventListener("click", () => {state.readerZoom = 1; updateReaderZoom();});
$("refresh-text").addEventListener("click", async () => {
  if (state.dirty) {tell("请先保存当前修改，再重新提取正文。", true); return;}
  const actor = $("actor").value.trim();
  if (!actor) {tell("请先在下方填写修改人，再重新提取正文。", true); $("actor").focus(); return;}
  busy(true);
  $("busy-title").textContent = "正在重新提取正文";
  $("busy-description").textContent = "整理正文段落与公式区域，保留表格、图片和历史版本。";
  try {
    accept(await api(`/api/runs/${encodeURIComponent(state.bundle.run_id)}/refresh-text`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({base_revision: state.bundle.bundle_revision, actor}),
    }), true);
    tell("正文已更新，请核对后重新保存确认。");
    await refreshRuns();
  } catch (error) {tell(error.message, true);}
  finally {busy(false);}
});
$("refresh-images").addEventListener("click", async () => {
  if (state.dirty) {tell("请先保存当前修改，再重新提取图片。", true); return;}
  const actor = $("actor").value.trim();
  if (!actor) {tell("请先在下方填写修改人，再重新提取图片。", true); $("actor").focus(); return;}
  busy(true);
  $("busy-title").textContent = "正在重新提取整图";
  $("busy-description").textContent = "合并组合图中的图形、箭头和图内文字，保留人工补充与修改的图片。";
  try {
    accept(await api(`/api/runs/${encodeURIComponent(state.bundle.run_id)}/refresh-images`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({base_revision: state.bundle.bundle_revision, actor}),
    }), true);
    localStorage.setItem("paperlens-actor", actor);
    tell("图片已更新，请核对整图范围和图注后保存确认。");
    await refreshRuns();
  } catch (error) {tell(error.message, true);}
  finally {busy(false);}
});
document.querySelectorAll("[data-tab]").forEach(tab => {
  tab.addEventListener("click", () => {state.tab = tab.dataset.tab; state.drawTarget = state.regionTarget = null; renderEditor(); renderOverlay();});
  tab.addEventListener("keydown", e => {
    if (!["ArrowLeft", "ArrowRight"].includes(e.key)) return;
    e.preventDefault();
    const tabs = [...document.querySelectorAll("[data-tab]")];
    const next = tabs[(tabs.indexOf(tab) + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
    next.click(); next.focus();
  });
});
$("add-image").addEventListener("click", () => {
  if (!state.bundle.pages[state.page - 1].preview_path) {tell("当前页缺少预览图，无法框选区域。", true); return;}
  const image = {image_id: `new-${crypto.randomUUID()}`, page: state.page, bbox: null, caption: "", _new: true,
    needs_review: true, review_notes: ["请核对补充图片的范围和图注。"]};
  state.images.push(image); changed(); renderStats(); renderEditor(); beginDraw(image);
});
let pointerDrag = null;
function pointer(e) {
  const rect = $("page-overlay").getBoundingClientRect();
  return [Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width)), Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height))];
}
$("page-overlay").addEventListener("pointerdown", e => {
  if (e.button !== 0 || !state.regionTarget) return;
  const mode = state.drawTarget ? "draw" : e.target.dataset.handle;
  if (!mode) return;
  e.preventDefault();
  pointerDrag={start:pointer(e),box:state.regionTarget.bbox ? [...state.regionTarget.bbox] : null,
    mode,target:state.regionTarget, cropChanged:state.regionTarget._cropChanged};
  $("page-overlay").setPointerCapture(e.pointerId);
});
$("page-overlay").addEventListener("pointermove", e => {
  if (!pointerDrag) return;
  const end=pointer(e), d=pointerDrag, dx=end[0]-d.start[0],dy=end[1]-d.start[1];
  const box=d.mode==="draw" ? RegionGeometry.draw(d.start,end) : d.mode==="move" ?
    RegionGeometry.move(d.box,dx,dy) : RegionGeometry.resize(d.box,dx,dy,d.mode);
  if (box[2]-box[0]<.005 || box[3]-box[1]<.005) return;
  d.target.bbox=box; d.target._cropChanged=true;
  renderOverlay();
  if (d.mode==="draw") $("page-overlay").append(makeRect(box,"drawing"));
  const oldCard=document.querySelector(`[data-object="${CSS.escape(objectId(d.target))}"]`);
  if (oldCard) {
    const kind=d.target.block_id?"texts":d.target.table_id?"tables":"images";
    const items={texts:state.texts,tables:state.tables,images:displayImages()};
    oldCard.replaceWith(({texts:textCard,tables:tableCard,images:imageCard})[kind](d.target,items[kind].indexOf(d.target)));
  }
});
$("page-overlay").addEventListener("pointerup", e => {
  if (!pointerDrag) return;
  const d=pointerDrag; pointerDrag=null;
  if ($("page-overlay").hasPointerCapture(e.pointerId)) $("page-overlay").releasePointerCapture(e.pointerId);
  if (JSON.stringify(d.box)===JSON.stringify(d.target.bbox)) {
    d.target._cropChanged=d.cropChanged;renderOverlay();renderEditor();return;
  }
  state.drawTarget=null; changedItem(d.target); renderOverlay(); renderEditor();
  tell("截取范围已更新，可继续移动或缩放；点击“保存此项”保存。");
});
$("page-overlay").addEventListener("pointercancel", () => {
  if(pointerDrag) {pointerDrag.target.bbox=pointerDrag.box;pointerDrag.target._cropChanged=pointerDrag.cropChanged;}
  pointerDrag=null; renderOverlay(); renderEditor();
});
function cancelRegion() {
  const item=state.regionTarget;
  if (!item) return;
  if (item._new && !state.regionBaseline?.bbox) state.images=state.images.filter(i=>i!==item);
  else if (state.regionBaseline) {
    const before=state.regionBaseline;
    item.bbox=before.bbox;item._cropChanged=before.cropChanged;
    if(item.caption===before.caption && JSON.stringify(item.rows)===before.rows) {
      item.needs_review=before.needs_review;item.reviewed_at=before.reviewed_at;item.reviewed_by=before.reviewed_by;
      item._reviewTouched=before.reviewTouched;
    }
  }
  state.regionTarget=state.drawTarget=null; pointerDrag=null;
  state.dirty=allReviewItems().some(itemHasChanges);
  renderStats();renderEditor();renderOverlay();updateSaveState();
  tell("已取消本次范围调整，其他未保存修改仍保留。");
}
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && state.regionTarget && !$("content-reader").open) cancelRegion();
});
async function save(confirmed, onlyItem = null) {
  if (!state.bundle) return;
  const actor = $("actor").value.trim();
  if (!actor) {tell("请先在提取面板上方填写修改人。", true); $("quick-actor").focus(); return;}
  const included=item=>!onlyItem || objectId(item)===objectId(onlyItem);
  if (state.images.some(i => included(i) && i._new && !i.bbox)) {tell("还有未框选的图片，请先完成框选或取消补充。", true); return;}
  const originalTables = new Map(state.bundle.tables.map(t => [t.table_id, t]));
  const originalImages = new Map(state.bundle.images.map(i => [i.image_id, i]));
  const tables = state.tables.filter(included).filter(t => {
    const old = originalTables.get(t.table_id);
    return (t.caption || "") !== (old.caption || "") || JSON.stringify(t.rows) !== JSON.stringify(rowsOf(old));
  }).map(t => ({table_id: t.table_id, caption: t.caption || "", rows: t.rows}));
  const images = state.images.filter(included).filter(i => {
    const old = originalImages.get(i.image_id);
    return i._new || (i.caption || "") !== (old.caption || "") || i.page !== old.page || JSON.stringify(i.bbox) !== JSON.stringify(old.bbox);
  }).map(i => ({image_id: i._new ? null : i.image_id, page: i.page, bbox: i.bbox, caption: i.caption || "",
    reviewed: !!i._new && !i.needs_review}));
  const originalItems = new Map([
    ...state.bundle.texts, ...state.bundle.tables, ...state.bundle.images, ...(state.bundle.page_reviews || []),
  ].map(item => [objectId(item), item]));
  const reviews = allReviewItems().filter(included).filter(item => !item._new && (
    item._reviewTouched || item.needs_review !== originalItems.get(objectId(item))?.needs_review
  )).map(item => ({target_id: objectId(item), needs_review: item.needs_review}));
  const originals=new Map([...state.bundle.texts,...state.bundle.tables].map(item=>[objectId(item),item]));
  const regions=[...state.texts,...state.tables].filter(included).filter(item=>{
    const old=originals.get(objectId(item));
    return item.bbox && (item.page!==old.page || JSON.stringify(item.bbox)!==JSON.stringify(old.bbox));
  }).map(item=>({target_id:objectId(item),page:item.page,bbox:item.bbox}));
  const pending=onlyItem ? allReviewItems().filter(item=>!included(item) && itemHasChanges(item)) : [];
  const editorScroll=$("editor-body").scrollTop;
  busy(true, true);
  try {
    const result = await api(`/api/runs/${encodeURIComponent(state.bundle.run_id)}/revisions`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({base_revision: state.bundle.bundle_revision, actor, confirmed,
        acknowledged: $("acknowledged").checked, tables, images, reviews, regions}),
    });
    localStorage.setItem("paperlens-actor", actor);
    accept(result, true);
    for (const item of pending) {
      const items=item.block_id?state.texts:item.table_id?state.tables:item.image_id?state.images:state.pageReviews;
      const index=items.findIndex(i=>objectId(i)===objectId(item));
      if(index>=0) items[index]=item; else if(item._new) items.push(item);
    }
    state.dirty=pending.length>0;
    renderEditor();renderStats();renderOverlay();updateSaveState();$("editor-body").scrollTop=editorScroll;
    tell(onlyItem ? `此项已保存，${pending.length ? "其他修改尚未保存。" : "截图与范围已更新。"}` : confirmed ? "全文内容与核对状态已保存确认。" : "草稿与逐项核对状态已保存，可以继续核对。");
    await refreshRuns();
  } catch (error) {tell(error.message, true);}
  finally {busy(false);}
}
$("save-draft").addEventListener("click", () => save(false));
$("confirm-button").addEventListener("click", () => save(true));
window.addEventListener("beforeunload", e => {if (state.dirty || hasUnsavedImageReviews()) {e.preventDefault(); e.returnValue = "";}});
async function init() {
  try {
    const config = await api("/api/config");
    state.token = config.token;
    state.textParserVersion = config.text_parser_version || "0.3.0";
    state.imageParserVersion = config.image_parser_version || "0.2.0";
    $("actor").value = localStorage.getItem("paperlens-actor") || "";
    $("quick-actor").value = $("actor").value;
    updateContentZoom();
    await refreshRuns();
    const id = new URL(location.href).searchParams.get("run");
    if (id) await loadRun(id);
  } catch (error) {tell(`无法连接本地服务：${error.message}`, true);}
}
init();

initImageChecks();
