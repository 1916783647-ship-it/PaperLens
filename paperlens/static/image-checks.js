"use strict";

const imageDraftStore = new ReviewDraftStore(() => window.localStorage);
const imageChecks = {result: null, version: 0, running: false, modelRunning: false, batchRunning:false, drafts: imageDraftStore.load()};

function showModelBudget(data) {
  const budget = data.model_budget;
  const summary = document.getElementById("model-budget-summary");
  if (!budget || !summary) return;
  summary.textContent = budget.error || `本论文任务模型调用：已用 ${budget.used} / ${budget.limit} 次，剩余 ${budget.remaining} 次；已知 Token 用量 ${budget.known_tokens}，${budget.unknown_usage_requests} 次用量未知。失败及超时计入，跨版本累计；缓存不占次数。此处不是账单。`;
  for (const control of document.querySelectorAll('[data-model-send="true"]')) {
    control.disabled = budget.remaining === 0 || imageChecks.batchRunning || control.dataset.modelBlocked === "true";
  }
}

function candidateContextPanel(data, match) {
  const panel = el("section", "image-human-review");
  panel.append(el("h4", "", "相关正文与一次补查"));
  const paragraphs = el("div");
  const note = el("p", "helper", "先在本机查看相关正文。按图号和位置检索，邻近内容不一定解释复用用途。");
  const assessment = el("div");
  const version = imageChecks.version;
  let context = null;
  const selectedParagraphs = new Set();
  const renderFollowup = () => {
    assessment.replaceChildren();
    const record = match.model_context_review;
    if (!record) return;
    const names = {explained_reuse: "证据支持合理复用", review_required: "建议进一步复核", insufficient: "现有证据不足"};
    const initial = match.model_review?.advice.status;
    assessment.append(el("p", "helper", `审核变化：${names[initial] || "初次意见"} → ${names[record.advice.status]}。${initial === record.advice.status ? "类别未改变，补充正文依据。" : "类别变化来自正文补查，仍需人工确认。"}`));
    assessment.append(el("p", "", `正文补查意见：${names[record.advice.status]} · ${record.advice.reason}`));
    for (const quote of record.text_citations || []) {
      assessment.append(el("blockquote", "", quote.quote), button(`引用原文第 ${quote.page} 页 ↗`,
        "button secondary", () => locate(quote, "block_id", quote)));
    }
    for (const limitation of record.advice.limitations) assessment.append(el("p", "helper", limitation));
    assessment.append(el("p", "helper", `${record.model} · ${new Date(record.saved_at).toLocaleString()} · Token 用量 ${record.usage?.total_tokens ?? "未知"}。${record.warning}`));
  };
  const sync = () => {
    const parent = match.model_review;
    const cached = !!match.model_context_review;
    const eligible = parent && (parent.advice.needs_context || ["insufficient", "review_required"].includes(parent.advice.status));
    followup.textContent = cached ? "查看已保存补查意见（不调用模型）" : "发送已核对正文补查一次";
    followup.dataset.modelSend = cached ? "false" : "true";
    followup.dataset.modelBlocked = !cached && (!eligible || !selectedParagraphs.size || match.context_followup_attempted) ? "true" : "false";
    followup.disabled = !cached && (followup.dataset.modelBlocked === "true" || data.model_budget?.remaining === 0);
    if (parent?.advice.needs_context) question.textContent = `初次模型希望核对：${parent.advice.context_reason}`;
    else question.textContent = parent ? "初次意见仍保留；只有需要进一步复核或证据不足时才开放一次正文补查。" : "请先完成图片和图注的初次模型审核。";
    if (match.context_followup_attempted && !cached) question.textContent += " 本条意见的补查机会已使用（含失败），不再发送。";
    renderFollowup();
  };
  const load = button("查看相关正文（本机，不调用模型）", "button secondary", async () => {
    if (state.dirty || version !== imageChecks.version) return;
    load.disabled = true;
    try {
      context = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-context`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({base_revision: data.bundle_revision, match_id: match.match_id, advanced: data.advanced}),
      });
      if (state.dirty || version !== imageChecks.version) return;
      paragraphs.replaceChildren();
      selectedParagraphs.clear();
      note.textContent = `${context.note} ${context.omitted_count ? `另有 ${context.omitted_count} 段未列出。` : ""}`;
      if (!context.paragraphs.length) paragraphs.append(el("p", "helper", "没有找到符合规则的相关正文。这不代表全文没有说明，可自行查看原文。"));
      for (const item of context.paragraphs) {
        const label = el("label", "helper", " 将此段用于正文补查");
        const selected = el("input"); selected.type = "checkbox";
        selected.disabled = !item.eligible_for_model;
        selected.checked = item.eligible_for_model && item.reason === "正文提及候选图号";
        if (selected.checked) selectedParagraphs.add(item.block_id);
        selected.addEventListener("change", () => {
          if (selected.checked) selectedParagraphs.add(item.block_id); else selectedParagraphs.delete(item.block_id);
          sync();
        });
        label.prepend(selected); paragraphs.append(label);
        paragraphs.append(el("p", "helper", `第 ${item.page} 页 · ${item.reason} · ${item.eligible_for_model ? "已核对，可用于补查" : item.exclusion_reason}${item.truncated ? " · 此处为节选" : ""}`),
          el("blockquote", "", item.text), button(`正文第 ${item.page} 页 ↗`, "button secondary", () => locate(item, "block_id", item)));
      }
      sync();
    } catch (error) { if (version === imageChecks.version) note.textContent = error.message; }
    finally { load.disabled = false; }
  });
  const question = el("p", "helper");
  const followup = button("发送已核对正文补查一次", "button secondary", async () => {
    if (state.dirty || version !== imageChecks.version) return;
    if (match.model_context_review) { renderFollowup(); return; }
    if (!context || !match.model_review || imageChecks.modelRunning || imageChecks.batchRunning) return;
    const eligible = context.paragraphs.filter(item => item.eligible_for_model && selectedParagraphs.has(item.block_id));
    if (!await confirmVision(data,[match.match_id],eligible,match.model_review)) return;
    imageChecks.modelRunning = true;
    followup.disabled = true;
    note.textContent = "正在结合正文补查；初次意见和人工意见保留。";
    try {
      const response = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-context-reviews`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({base_revision: data.bundle_revision, match_id: match.match_id,
          advanced: data.advanced, consent: true, parent_review_id: match.model_review.review_id, context_key: context.context_key,
          block_ids:eligible.map(p => p.block_id)}),
      });
      if (version !== imageChecks.version || state.dirty) return;
      match.model_context_review = response.review;
      window.dispatchEvent(new Event("paperlens-image-updated"));
      match.context_followup_attempted = true;
      const latest = imageChecks.result?.matches.find(m => m.match_id === match.match_id);
      if (latest) Object.assign(latest, {model_context_review: response.review, context_followup_attempted: true});
      note.textContent = response.cached ? "已读取保存的补查意见，未调用模型。" : "正文补查意见已单独保存，仍需人工复核。";
    } catch (error) { if (version === imageChecks.version) note.textContent = error.message; }
    finally {
      imageChecks.modelRunning = false;
      if (version === imageChecks.version) {
        try {
          const fresh = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-checks`, {
            method:"POST", headers:{"Content-Type":"application/json"},
            body:JSON.stringify({base_revision:data.bundle_revision,advanced:data.advanced}),
          });
          if (version === imageChecks.version) {
            const current = fresh.matches.find(m => m.match_id === match.match_id);
            if (current) match.context_followup_attempted = current.context_followup_attempted;
          }
        } catch (_) { /* Keep the visible failure; do not retry the model. */ }
        sync();
        await refreshModelBudget(data, version);
      }
    }
  });
  panel.append(load, note, paragraphs, question, followup, assessment);
  sync();
  return {element: panel, sync};
}

async function refreshModelBudget(data, version) {
  try {
    const budget = await api(`/api/runs/${encodeURIComponent(data.run_id)}/model-budget`);
    if (version !== imageChecks.version) return;
    data.model_budget = budget;
    if (imageChecks.result) imageChecks.result.model_budget = budget;
    showModelBudget(data);
  } catch (error) {
    const summary = document.getElementById("model-budget-summary");
    if (version === imageChecks.version && summary) summary.textContent = error.message;
  }
}

function candidateModelPanel(data, match) {
  const panel = el("section", "image-human-review");
  panel.append(el("h4", "", "模型辅助审核"), el("p", "helper",
    "发送两张包含整图与局部放大的证据对照图、图注、页码及检测线索，消耗调用额度。可先在本机预览；模型意见需要人工复核。"));
  if (match.previous_model_reviews?.length) {
    const history = el("details");
    history.append(el("summary", "", "查看旧证据或合并前的模型意见（仅供参考）"));
    for (const record of match.previous_model_reviews) history.append(el("p", "helper",
      `${record.model} · ${new Date(record.saved_at).toLocaleString()} · ${record.advice.reason}（不作为当前证据结论）`));
    panel.append(history);
  }
  const output = el("div");
  const related = candidateContextPanel(data, match);
  const note = el("p", "helper");
  const render = record => {
    output.replaceChildren();
    if (!record) return;
    const advice = record.advice;
    const labels = {explained_reuse: "证据支持合理复用", review_required: "建议进一步复核", insufficient: "现有证据不足"};
    output.append(el("p", "", `模型建议：${labels[advice.status]} · ${advice.reason}`));
    for (const text of advice.observations) output.append(el("p", "", `观察：${text}`));
    for (const quote of advice.caption_quotes) output.append(el("p", "", `图 ${quote.side} 图注引用：${quote.quote}`));
    for (const text of advice.limitations) output.append(el("p", "helper", `局限与建议：${text}`));
    output.append(el("p", "helper", `${record.model} · ${new Date(record.saved_at).toLocaleString()} · Token 用量 ${record.usage?.total_tokens ?? "未返回"}`),
      el("p", "helper", record.warning),
      el("p", "helper", "模型可能误读方向和细节，请以原文、检测框及人工核对为准。"));
  };
  const version = imageChecks.version;
  const previewArea = el("div", "image-match-pair");
  const previewNote = el("p", "helper");
  const previewButton = button("预览将发送的图片（不调用模型）", "button secondary", async () => {
    if (state.dirty || version !== imageChecks.version) return;
    if (previewArea.childElementCount) {
      previewArea.hidden = !previewArea.hidden;
      return;
    }
    previewButton.disabled = true;
    try {
      const response = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-model-preview`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({base_revision: data.bundle_revision, match_id: match.match_id, advanced: data.advanced}),
      });
      if (state.dirty || version !== imageChecks.version) return;
      for (const [index, encoded] of response.sheets.entries()) {
        const picture = el("img");
        const bytes = Uint8Array.from(atob(encoded), value => value.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes], {type: "image/jpeg"}));
        picture.onload = picture.onerror = () => URL.revokeObjectURL(url);
        picture.src = url;
        picture.alt = `图 ${index + 1} 的整图与局部证据对照`;
        previewArea.append(picture);
      }
      previewNote.textContent = `${response.note} FULL 表示整图，红框对应下方或右侧局部；MATCH 为匹配区域，DIFFERENCE 为差异区域。每侧最多展示三处局部，放大不会增加原始细节。`;
      for (const sheet of response.layout) {
        if (sheet.omitted_details) previewNote.textContent += ` 图 ${sheet.side} 另有 ${sheet.omitted_details} 处局部未放大，不能视为已完成核对。`;
      }
    } catch (error) { if (version === imageChecks.version) previewNote.textContent = error.message; }
    finally { previewButton.disabled = false; }
  });
  const run = button(match.model_review ? "查看已保存意见（不调用模型）" : "发送此候选进行模型审核", "button secondary", async () => {
    if (state.dirty || version !== imageChecks.version) return;
    if (match.model_review) { render(match.model_review); note.textContent = "已读取本地保存意见，未调用模型。"; return; }
    if (imageChecks.batchRunning) { note.textContent = "批量任务正在运行，请先暂停或等待完成。"; return; }
    if (imageChecks.modelRunning) { note.textContent = "已有一条模型审核正在运行，请等待完成。"; return; }
    if (!await confirmVision(data,[match.match_id])) return;
    imageChecks.modelRunning = true;
    run.disabled = true;
    note.textContent = "正在审核，请稍候；不会自动重试。";
    try {
      const response = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-model-reviews`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({base_revision: data.bundle_revision, match_id: match.match_id,
          advanced: data.advanced, consent: true}),
      });
      if (state.dirty || version !== imageChecks.version) return;
      match.model_review = response.review;
      window.dispatchEvent(new Event("paperlens-image-updated"));
      const latest = imageChecks.result?.matches.find(item => item.match_id === match.match_id);
      if (latest) latest.model_review = response.review;
      render(response.review);
      run.textContent = "查看已保存意见（不调用模型）";
      run.dataset.modelSend = "false";
      related.sync();
      note.textContent = response.cached ? "已读取本地保存意见，未调用模型。" : "模型意见已单独保存；人工复核结论由你填写。";
    } catch (error) {
      if (version === imageChecks.version) note.textContent = error.message;
    } finally {
      imageChecks.modelRunning = false; run.disabled = false;
      await refreshModelBudget(data, version);
    }
  });
  run.dataset.modelSend = match.model_review ? "false" : "true";
  run.disabled = !match.model_review && data.model_budget?.remaining === 0;
  render(match.model_review);
  panel.append(previewButton, previewNote, previewArea, run, note, output, related.element);
  return panel;
}

function hasUnsavedImageReviews() { return imageChecks.drafts.size > 0; }

function discardImageReviewsAllowed() {
  if (!hasUnsavedImageReviews()) return true;
  if (!window.confirm("有未保存的图像复核意见，是否放弃这些意见并继续？")) return false;
  for (const key of imageChecks.drafts.keys()) imageDraftStore.remove(key);
  imageChecks.drafts.clear();
  return true;
}

function imageExportAllowed() {
  return !hasUnsavedImageReviews() || window.confirm("导出仅包含已保存的复核意见。还有未保存意见，仍要导出吗？");
}

function resetImageChecks() {
  imageChecks.version++;
  imageChecks.result = null;
  imageChecks.running = false;
  imageChecks.batchRunning = false;
  $("image-checks-result").replaceChildren();
  $("image-checks-export").hidden = true;
  $("image-report-export").hidden = true;
}

function syncImageChecks() {
  if (state.dirty) resetImageChecks();
  $("image-checks-run").disabled = !state.bundle || state.dirty || imageChecks.running;
  $("image-checks-note").textContent = state.dirty ? "请先保存修改，再运行检查。" :
    "未核对的图片会列为跳过，请先在图片标签中核对并保存。";
}

function showImageChecks(data) {
  const container = $("image-checks-result");
  const crops = data.matches.filter(match => match.method === "exact_crop_pixels").length;
  const approximate = data.matches.filter(match => ["normalized_whole_image", "rotated_whole_image"].includes(match.method)).length;
  const extended = data.matches.filter(match => ["transformed_region", "reference_difference", "internal_copy"].includes(match.method)).length;
  container.replaceChildren(el("p", "", `已检查 ${data.checked_images} 处图像，找到 ${data.matches.length - crops - approximate - extended} 对整图重复、${crops} 对裁剪重复、${approximate} 对整图近似重复、${extended} 条扩展线索。`));
  container.append(el("p", "helper", `本次模式：${data.advanced ? "扩展检查（含基础检查）" : "基础检查"} · 读取图片记录 ${data.checked_image_records ?? data.checked_images} 条 · 未完成检查记录 ${data.skipped.length} 条。未发现候选不代表论文无异常。`));
  if (data.deduplication?.merged_records) container.append(el("p", "helper",
    `已将 ${data.checked_image_records} 条已核对图片记录合并为 ${data.checked_images} 处图像，避免同一位置的整图与嵌入图重复生成候选；不同位置的重复使用仍保留。`));
  container.append(el("p", "helper", imageDraftStore.error || "未保存的复核文字会备份在本机浏览器；正式结论仍需点击“保存复核意见”。"));
  const filterLabel = el("label", "numeric-field", "按人工复核状态筛选");
  const filter = el("select");
  filter.append(new Option("全部结果", "all"), new Option("待复核", "pending"),
    new Option("已复核", "reviewed"), new Option("保留疑点", "retain_concern"));
  filterLabel.append(filter);
  const typeLabel = el("label", "numeric-field", "按检测类型筛选");
  const typeFilter = el("select");
  typeFilter.append(new Option("全部类型", "all"), new Option("变换后的局部对应", "transformed_region"),
    new Option("单张图内部复制", "internal_copy"), new Option("参考图局部差异", "reference_difference"));
  typeLabel.append(typeFilter);
  const progress = el("p", "helper");
  container.append(filterLabel, typeLabel, progress);
  const cards = new Map();
  const batchSelections = new Map();
  container.append(imageBatchPanel(data, batchSelections));
  const budgetSummary = el("p", "helper");
  budgetSummary.id = "model-budget-summary";
  container.append(budgetSummary);
  const updateFilter = () => {
    let visible = 0;
    const reviewed = data.matches.filter(match => match.human_review).length;
    for (const match of data.matches) {
      const human = match.human_review;
      const statusMatch = filter.value === "all" || (filter.value === "pending" && !human) ||
        (filter.value === "reviewed" && human) || human?.decision === filter.value;
      const show = statusMatch && (typeFilter.value === "all" || typeFilter.value === match.method);
      cards.get(match.match_id).hidden = !show;
      if (show) visible++;
    }
    const unsaved = [...imageChecks.drafts.keys()].filter(key => key.startsWith(`${data.run_id}/`)).length;
    progress.textContent = `已复核 ${reviewed} / ${data.matches.length} 对 · 待复核 ${data.matches.length - reviewed} 对 · 当前显示 ${visible} 对 · 未保存意见 ${unsaved} 份`;
  };
  filter.addEventListener("change", updateFilter);
  typeFilter.addEventListener("change", updateFilter);
  for (const match of data.matches) {
    const card = el("section", "image-match");
    card.dataset.match = match.match_id;
    const selectionLabel = el("label", "helper", " 勾选此候选用于批量初审");
    const selection = el("input");
    selection.type = "checkbox";
    selectionLabel.prepend(selection);
    batchSelections.set(match.match_id, selection);
    card.append(selectionLabel);
    cards.set(match.match_id, card);
    const methods = {exact_crop_pixels: "裁剪区域像素一致", exact_rgb_pixels: "完整像素一致",
      normalized_whole_image: "整图高度相似", rotated_whole_image: "旋转后整图高度相似",
      transformed_region: "变换后的区域对应", internal_copy: "单张图内部重复区域",
      reference_difference: "参考图对齐后的局部差异"};
    card.append(el("h3", "", `${methods[match.method]} · 请核对复用用途`));
    if (match.measurements?.mean_pixel_error !== undefined) {
      card.append(el("p", "helper", `归一化像素相似度 ${(match.score * 100).toFixed(2)}%，平均像素差 ${match.measurements.mean_pixel_error}（0–255），请对照细节复核。`));
    }
    if (match.measurements?.inliers) {
      card.append(el("p", "helper", `几何一致匹配点 ${match.measurements.inliers} 个。`));
      if (match.measurements.right_scale_to_left !== undefined) card.append(el("p", "helper",
        `右图映射到左图：${match.measurements.right_mirrored_horizontally ? "先水平翻转，" : ""}顺时针旋转约 ${match.measurements.right_rotation_clockwise_degrees}°，缩放系数 ${match.measurements.right_scale_to_left}。`));
    }
    if (match.measurements?.right_rotation_clockwise) {
      card.append(el("p", "", `将右图顺时针旋转 ${match.measurements.right_rotation_clockwise}° 后与左图对齐。下方保留原始方向，便于定位原文。`));
    }
    if (match.review) {
      const labels = {explained_reuse: "已说明复用", review_required: "建议复核", insufficient: "证据不足"};
      card.append(el("p", `image-review-status ${match.review.status}`, labels[match.review.status]),
        el("p", "", match.review.reason),
        el("p", "helper", match.review.source === "geometry_and_pixels" ?
          "依据局部特征、几何关系与像素对照生成线索，请结合原文和原始数据复核。" :
          "依据当前已保存的图注文字生成提示，请结合原文复核。"));
    }
    const pair = el("div", "image-match-pair");
    for (const [index, image] of match.images.entries()) {
      const side = el("div");
      const picture = el("img");
      picture.src = asset(image.source_asset_path || image.asset_path);
      picture.alt = `第 ${image.page} 页图片 ${image.image_id}`;
      const visual = el("div", "image-match-visual");
      visual.append(picture);
      const region = match.regions?.[index];
      if (region) {
        const box = el("div", "image-match-box");
        box.style.left = `${region[0] * 100}%`;
        box.style.top = `${region[1] * 100}%`;
        box.style.width = `${(region[2] - region[0]) * 100}%`;
        box.style.height = `${(region[3] - region[1]) * 100}%`;
        visual.append(box);
      }
      if (index === 0) for (const area of match.measurements?.aligned_difference_regions_left || []) {
        const difference = el("div", "image-match-box image-difference-box");
        difference.style.left = `${area[0] * 100}%`;
        difference.style.top = `${area[1] * 100}%`;
        difference.style.width = `${(area[2] - area[0]) * 100}%`;
        difference.style.height = `${(area[3] - area[1]) * 100}%`;
        visual.append(difference);
      }
      side.append(visual, el("p", "", image.caption || "暂无图注"),
        button(`原文第 ${image.page} 页 ↗`, "button secondary", () => locate(image, "image_id", image)));
      if (index === 1 && match.measurements?.right_rotation_clockwise) {
        let aligned = null;
        const toggle = button("查看旋转对齐", "button secondary", () => {
          if (!picture.complete || !picture.naturalWidth) return;
          if (!aligned) {
            const angle = match.measurements.right_rotation_clockwise;
            aligned = el("canvas", "image-aligned-preview");
            aligned.setAttribute("role", "img");
            aligned.setAttribute("aria-label", `右图顺时针旋转 ${angle} 度后的对齐预览`);
            aligned.width = angle === 180 ? picture.naturalWidth : picture.naturalHeight;
            aligned.height = angle === 180 ? picture.naturalHeight : picture.naturalWidth;
            const context = aligned.getContext("2d");
            context.translate(aligned.width / 2, aligned.height / 2);
            context.rotate(angle * Math.PI / 180);
            context.drawImage(picture, -picture.naturalWidth / 2, -picture.naturalHeight / 2);
            aligned.hidden = true;
            visual.prepend(aligned);
          }
          aligned.hidden = !aligned.hidden;
          picture.hidden = !aligned.hidden;
          toggle.textContent = aligned.hidden ? "查看旋转对齐" : "恢复原始方向";
        });
        side.append(toggle);
      }
      pair.append(side);
    }
    card.append(pair);
    card.append(candidateModelPanel(data, match));
    const form = el("form", "image-human-review");
    const saved = match.human_review;
    const draftKey = `${data.run_id}/${match.match_id}`;
    let draft = imageChecks.drafts.get(draftKey);
    const superseded = draft && ((draft.base_review_id !== undefined && draft.base_review_id !== (saved?.review_id || null)) ||
      (saved && draft.backed_up_at && Date.parse(saved.saved_at) >= Date.parse(draft.backed_up_at)));
    if (superseded) {
      const recovery = el("details");
      recovery.append(el("summary", "", "发现旧草稿备份，未覆盖新保存意见"), el("p", "", `${draft.actor} · ${draft.reason}`),
        button("放弃这份旧备份", "button secondary", () => {
          imageChecks.drafts.delete(draftKey); imageDraftStore.remove(draftKey); recovery.remove(); updateFilter();
        }));
      form.append(recovery);
      draft = null;
    }
    const decisionLabel = el("label", "numeric-field", "人工复核结论");
    const decision = el("select");
    decision.append(new Option("请选择", ""), new Option("确认合理复用", "reasonable_reuse"),
      new Option("保留疑点", "retain_concern"), new Option("暂无法判断", "uncertain"));
    decision.value = draft?.decision ?? saved?.decision ?? "";
    decision.required = true;
    decisionLabel.append(decision);
    const actorLabel = el("label", "numeric-field", "复核人");
    const actor = el("input");
    actor.value = draft?.actor ?? saved?.actor ?? "";
    actor.required = true;
    actor.maxLength = 80;
    actorLabel.append(actor);
    const reasonLabel = el("label", "numeric-field", "复核理由");
    const reason = el("textarea");
    reason.value = draft?.reason ?? saved?.reason ?? "";
    reason.required = true;
    reason.maxLength = 4000;
    reasonLabel.append(reason);
    const note = el("p", "helper", saved ? `已保存 · ${saved.actor} · ${new Date(saved.saved_at).toLocaleString()}` :
      "填写并保存后，重新打开图像检查可恢复；导出包含已保存意见。");
    if (match.previous_reviews?.length && !saved) {
      note.textContent = "论文或匹配证据已变化，原有意见需重新复核。";
      const history = el("details");
      history.append(el("summary", "", "查看此前版本的复核意见"));
      for (const old of match.previous_reviews) {
        const names = {reasonable_reuse: "确认合理复用", retain_concern: "保留疑点", uncertain: "暂无法判断"};
        history.append(el("p", "", `${names[old.decision]} · ${old.actor} · ${old.reason}`));
      }
      form.append(history);
    }
    const submit = el("button", "button primary", "保存复核意见");
    submit.type = "submit";
    const version = imageChecks.version;
    const evidenceSignature = JSON.stringify([match.method,match.regions,match.images,match.measurements,match.score]);
    if (draft) note.textContent = draft.revision === data.bundle_revision && (!draft.evidence_signature || draft.evidence_signature === evidenceSignature) ?
      "已恢复本机备份的未保存意见，请核对后保存。" :
      "证据版本已变化，已保留此前未保存文字，请重新核对后保存。";
    form.addEventListener("input", () => {
      const baseline = match.human_review;
      const changed = decision.value !== (baseline?.decision || "") ||
        actor.value !== (baseline?.actor || "") || reason.value !== (baseline?.reason || "");
      if (changed) imageChecks.drafts.set(draftKey, {decision: decision.value, actor: actor.value,
        reason: reason.value, revision: data.bundle_revision, evidence_signature:evidenceSignature,
        base_review_id:match.human_review?.review_id || null});
      else imageChecks.drafts.delete(draftKey);
      const backedUp = changed ? imageDraftStore.put(draftKey, imageChecks.drafts.get(draftKey)) : imageDraftStore.remove(draftKey);
      note.textContent = changed ? "意见有未保存修改，请点击保存复核意见。" : "内容与已保存状态一致。";
      if (!backedUp) note.textContent += imageDraftStore.error;
      updateFilter();
    });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (state.dirty || version !== imageChecks.version) return;
      submit.disabled = true;
      decision.disabled = actor.disabled = reason.disabled = true;
      try {
        const updated = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-reviews`, {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({base_revision: data.bundle_revision, match_id: match.match_id,
            previous_review_id: match.human_review?.review_id || null,
            decision: decision.value, actor: actor.value, reason: reason.value, advanced: data.advanced}),
        });
        if (version !== imageChecks.version) return;
        imageChecks.result = updated;
        window.dispatchEvent(new Event("paperlens-image-updated"));
        match.human_review = updated.matches.find(item => item.match_id === match.match_id).human_review;
        imageChecks.drafts.delete(draftKey);
        imageDraftStore.remove(draftKey);
        note.textContent = "复核意见已保存，可重新打开检查或导出结果。";
        updateFilter();
      } catch (error) { note.textContent = error.message; }
      finally { submit.disabled = decision.disabled = actor.disabled = reason.disabled = false; }
    });
    form.append(decisionLabel, actorLabel, reasonLabel, submit, note);
    card.append(form);
    container.append(card);
  }
  updateFilter();
  showModelBudget(data);
  for (const [key, draft] of imageChecks.drafts) {
    if (key.startsWith(`${data.run_id}/`) && !data.matches.some(match => key === `${data.run_id}/${match.match_id}`)) {
      const recovery = el("section", "image-match");
      recovery.append(el("h3", "", "此前未保存的意见（当前匹配已变化）"),
        el("p", "", `${draft.actor} · ${draft.reason}`),
        button("放弃这份未保存意见", "button secondary", () => {
          imageChecks.drafts.delete(key);
          imageDraftStore.remove(key);
          recovery.remove();
        }));
      container.append(recovery);
    }
  }
  for (const item of data.skipped) {
    container.append(el("p", "helper", `跳过 ${item.image_id}：${item.reason}`));
  }
}

function initImageChecks() {
  $("image-checks-advanced").addEventListener("change", () => {
    if (!discardImageReviewsAllowed()) {
      $("image-checks-advanced").checked = !$("image-checks-advanced").checked;
      return;
    }
    resetImageChecks();
    syncImageChecks();
  });
  $("open-image-checks").addEventListener("click", () => {
    $("image-checks-panel").open = true;
    $("image-checks-panel").scrollIntoView({behavior: "smooth"});
    syncImageChecks();
    if (!imageChecks.result && !imageChecks.running && !state.dirty) $("image-checks-run").click();
  });
  $("image-checks-run").addEventListener("click", async () => {
    if (!state.bundle || state.dirty || imageChecks.running) return;
    if (imageChecks.result && !discardImageReviewsAllowed()) return;
    const version = ++imageChecks.version;
    imageChecks.running = true;
    imageChecks.result = null;
    $("image-checks-export").hidden = true;
    $("image-checks-result").textContent = "正在比较图片…";
    syncImageChecks();
    try {
      const data = await api(`/api/runs/${encodeURIComponent(state.bundle.run_id)}/image-checks`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({base_revision: state.bundle.bundle_revision,
          advanced: $("image-checks-advanced").checked}),
      });
      if (version !== imageChecks.version) return;
      imageChecks.result = data;
      showImageChecks(data);
      $("image-checks-export").hidden = false;
      $("image-report-export").hidden = false;
    } catch (error) {
      if (version === imageChecks.version) $("image-checks-result").textContent = error.message;
    } finally {
      if (version === imageChecks.version) {
        imageChecks.running = false;
        syncImageChecks();
      }
    }
  });
  $("image-checks-export").addEventListener("click", () => {
    if (!imageExportAllowed()) return;
    const data = imageChecks.result;
    if (!data) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: "application/json"}));
    const link = el("a");
    link.href = url;
    link.download = `${data.run_id}-r${data.bundle_revision}-images.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  $("image-report-export").addEventListener("click", async () => {
    if (!imageExportAllowed()) return;
    const data = imageChecks.result;
    if (!data || state.dirty) return;
    const control = $("image-report-export");
    control.disabled = true;
    try {
      const report = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-report`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({base_revision: data.bundle_revision, advanced: data.advanced}),
      });
      const url = URL.createObjectURL(new Blob([report.html], {type: "text/html;charset=utf-8"}));
      const link = el("a");
      link.href = url;
      link.download = report.filename;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) { tell(error.message, true); }
    finally { control.disabled = false; }
  });
}
