"use strict";

function imageBatchPanel(data, selections) {
  const panel = el("section", "image-human-review");
  panel.append(el("h3", "", "勾选候选批量初审"), el("p", "helper",
    "只审核勾选的图片候选，不自动发送正文。最多勾选8条，共享论文任务预算；不足时停止。暂停在当前请求结束后生效。"));
  const note = el("p", "helper");
  const list = el("div");
  let job = null;
  const version = imageChecks.version;
  let polling = false;
  const render = () => {
    list.replaceChildren();
    const active = job && ["running", "pausing"].includes(job.status);
    start.disabled = !!active || imageChecks.modelRunning || data.model_budget?.remaining === 0;
    pause.disabled = !active;
    resume.disabled = !job || active || !job.items.some(i => i.status === "pending") || ["stale"].includes(job.status);
    if (!job) { note.textContent = "先勾选候选卡片，再点击开始。不会自动调用模型。"; return; }
    const done = job.items.filter(i => i.status === "completed").length;
    const failed = job.items.filter(i => i.status === "failed").length;
    note.textContent = `已完成 ${done}/${job.items.length} 条，失败 ${failed} 条。${job.message}`;
    const names = {pending:"未发送",running:"正在审核",completed:"已完成",failed:"失败，不自动重试"};
    for (const [index,item] of job.items.entries()) list.append(el("p", "helper",
      `第 ${index+1} 条：${names[item.status]}${item.cached ? "（缓存）" : ""}${item.error ? ` · ${item.error}` : ""}`));
  };
  const poll = async () => {
    if (polling || version !== imageChecks.version) return;
    polling = true;
    try {
      job = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-batches/latest`);
      if (version !== imageChecks.version) return;
      imageChecks.batchRunning = !!job && ["running","pausing"].includes(job.status);
      render();
      await refreshModelBudget(data, version);
      if (version === imageChecks.version) render();
    } catch (error) { if (version === imageChecks.version) note.textContent = error.message; }
    finally {
      polling = false;
      if (version === imageChecks.version && job && ["running","pausing"].includes(job.status)) setTimeout(poll, 1500);
    }
  };
  const start = button("开始审核勾选项", "button primary", async () => {
    if (state.dirty || version !== imageChecks.version || imageChecks.modelRunning) return;
    const ids = [...selections].filter(([,control]) => control.checked).map(([id]) => id);
    if (!ids.length || ids.length > 8) { note.textContent = "请勾选1至8条候选。"; return; }
    if (!await confirmVision(data,ids)) return;
    start.disabled = true;
    try {
      job = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-batches`, {
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({base_revision:data.bundle_revision,advanced:data.advanced,match_ids:ids,consent:true}),
      });
      render(); poll();
    } catch (error) { note.textContent = error.message; start.disabled = false; }
  });
  const pause = button("完成当前条后暂停", "button secondary", async () => {
    if (!job || version !== imageChecks.version) return;
    try {
      job = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-batches/${job.job_id}/pause`, {method:"POST"});
      render();
    } catch (error) { note.textContent = error.message; }
  });
  const resume = button("确认后继续未完成项", "button secondary", async () => {
    if (!job || version !== imageChecks.version || state.dirty) return;
    if (job.base_revision!==data.bundle_revision || job.advanced!==data.advanced) {
      note.textContent="请打开该批次对应的修订和图像检查范围，再预览尚未发送的材料。";return;
    }
    const pendingJob=job.job_id;
    if (!await confirmVision(data,job.items.filter(i=>i.status==="pending").map(i=>i.match_id)) || pendingJob!==job?.job_id) return;
    try {
      job = await api(`/api/runs/${encodeURIComponent(data.run_id)}/image-batches/${job.job_id}/resume`, {
        method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({consent:true}),
      });
      render(); poll();
    } catch (error) { note.textContent = error.message; }
  });
  const refresh = button("更新进度（不调用模型）", "button secondary", poll);
  const results = button("载入已保存审核结果", "button secondary", () => $("image-checks-run").click());
  panel.append(start,pause,resume,refresh,results,note,list);
  render();
  poll();
  return panel;
}
