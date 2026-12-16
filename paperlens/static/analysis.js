"use strict";
(() => {
  const panel=el("section","report-workspace");panel.id="analysis-panel";panel.hidden=true;$("stats").before(panel);
  const advancedPanel=$("image-checks-panel");advancedPanel.hidden=true;
  const message=el("p","helper");message.setAttribute("role","status");
  const controls=el("div","report-controls"),results=el("div"),tools=el("div","analysis-actions"),body=el("div");
  const history=el("select");history.setAttribute("aria-label","选择检测记录");
  const filters=el("select");filters.setAttribute("aria-label","筛选检测结果");
  for(const [key,title] of [["all","全部结果"],...Object.entries(ReportView.names)])filters.append(new Option(title,key));
  const scope=el("details","scope-box");scope.append(el("summary","","检测范围"));
  const choices=el("div","analysis-actions");scope.append(choices);
  function option(label,parent){
    const cb=el("input");cb.type="checkbox";cb.checked=true;const l=el("label");l.append(cb,document.createTextNode(label));parent.append(l);return cb;
  }
  const num=option("数值检测",choices),img=option("图像检测",choices);
  const more=el("details");more.append(el("summary","","高级选项"));scope.append(more);
  const ext=option("扩展图像检查",more);
  let aid="",run="",generation=0,timer=null,data=null,busy=false,active=false,limit=12,signature="",scopeBusy=false;
  const selected=new Set(),expanded=new Set(),deepExpanded=new Set();
  function guarded(fn){return async()=>{try{await fn();}catch(e){tell(e.message,true);}};}
  const base=()=>"/api/analyses/"+encodeURIComponent(aid);
  const post=(url,body)=>api(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const sessionKey=()=>"paperlens:report:"+run;
  function view(on){
    panel.hidden=!on;$("workspace").classList.toggle("report-mode",on);
    document.body.classList.toggle("reading-report",on);
    $("breadcrumb").textContent=on?"论文检测报告":"内容核对";
    $("open-analysis").textContent=on?"返回论文准备":"检测与报告";
    if(!on)advancedPanel.open=false;
    if(run)sessionStorage.setItem(sessionKey()+":view",on?"report":"prepare");
  }
  function sync(){
    const same=data&&data.aid===aid&&data.revision===state.bundle?.bundle_revision&&data.done===data.total&&
      (data.branches.numeric!=="未选择")===num.checked&&(data.branches.image!=="未选择")===img.checked&&(!img.checked||data.advanced===ext.checked);
    start.textContent=same?"所选范围已检测":"开始检测";
    start.disabled=!!same||busy||active||state.dirty||!state.bundle?.confirmed||(!num.checked&&!img.checked);
    ext.disabled=!img.checked;
    reviewStart.disabled=scopeBusy||!selected.size;
  }
  const start=button("开始检测","button primary",guarded(async()=>{
    if(start.disabled||!confirm(num.checked?"开始检测当前已确认修订？数值检测将发送必要论文材料到已配置的模型服务。":"开始当前修订的本地图像检测？"))return;
    busy=true;sync();
    try{const row=await post("/api/runs/"+encodeURIComponent(run)+"/analysis",{base_revision:state.bundle.bundle_revision,numeric:num.checked,image:img.checked,advanced:img.checked&&ext.checked});await open(row.analysis_id);}
    finally{busy=false;sync();}
  }));start.id="start-analysis";num.onchange=img.onchange=ext.onchange=sync;
  const resume=button("继续未完成分支","button secondary",guarded(async()=>{resume.disabled=true;try{await post(base()+"/resume",{});await refresh(true);}finally{resume.disabled=false;}}));
  const html=button("导出可读报告","button secondary",guarded(async()=>{html.disabled=true;try{await ReportView.download(data);}finally{html.disabled=false;}}));
  html.id="export-readable";
  const raw=el("a","text-button","导出 JSON");raw.target="_blank";raw.rel="noopener";raw.download="PaperLens.json";
  const actionRow=el("div","analysis-actions");actionRow.append(scope,start);
  controls.append(actionRow,history);
  const section=el("section","report-section"),head=el("div","report-list-head");
  const title=el("h2","","检测明细");head.append(title,filters);section.append(head,body);
  const reviewBox=el("details","review-box"),reviewTitle=el("summary"),reviewList=el("div"),reviewActions=el("div","analysis-actions");
  const reviewStart=button("审核选中项","button primary",guarded(async()=>{
    if(!selected.size||scopeBusy)return;
    scopeBusy=true;sync();
    try{await post(base()+"/review",{finding_ids:[...selected]});selected.clear();await refresh(true);}finally{scopeBusy=false;sync();}
  }));
  function choose(all){selected.clear();if(all)data.items.filter(i=>i.eligible).forEach(i=>selected.add(i.id));renderReview();}
  reviewActions.append(button("全选待核","button secondary",()=>choose(true)),button("取消选择","button secondary",()=>choose(false)),reviewStart);
  reviewBox.append(reviewTitle,el("p","helper","仅审核勾选的数值陈述。未选择的陈述保留待核。"),reviewList,reviewActions);
  const exportsMore=el("details","report-advanced");
  exportsMore.append(el("summary","","高级操作"),raw);
  tools.append(button("查看详细结果","button secondary",()=>section.scrollIntoView()),html,exportsMore,resume);panel.append(results,message,controls,tools,reviewBox,section,advancedPanel);
  function renderReview(){
    const eligible=data.items.filter(i=>i.eligible),ids=new Set(eligible.map(i=>i.id));
    for(const id of selected)if(!ids.has(id))selected.delete(id);
    reviewTitle.textContent="选择待审核任务（"+eligible.length+"）";reviewBox.hidden=!eligible.length;
    reviewList.replaceChildren();
    for(const i of eligible){
      const row=el("label","review-choice"),cb=el("input");cb.type="checkbox";cb.value=i.id;cb.checked=selected.has(i.id);
      cb.onchange=()=>{if(cb.checked)selected.add(i.id);else selected.delete(i.id);sync();};
      const text=el("span","",i.title);text.append(el("small","",ReportView.explanation(i)));row.append(cb,text);reviewList.append(row);
    }
    sync();
  }
  function locate(loc){
    if(data.revision!==state.bundle.bundle_revision){window.open(base()+"/original#page="+loc.page,"_blank","noopener");return;}
    view(false);if(state.sourceHidden)setSourceVisible(true);
    state.page=loc.page;state.selected=null;state.cellBox=loc.bbox||null;renderPage();renderEditor();$("workbench").scrollIntoView();
    if(loc.bbox){
      const page=$("page-image"),scroll=()=>{$("page-scroll").scrollTop=Math.max(0,loc.bbox[1]*page.height-90);};
      if(page.complete)scroll();else page.addEventListener("load",scroll,{once:true});
    }
  }
  async function advanced(match){
    try {
    if(data.revision!==state.bundle.bundle_revision||state.dirty){tell("此修订只可查看已保存的复核记录。",true);return;}
    if(imageChecks.result&&imageChecks.result.advanced!==data.advanced){if(!discardImageReviewsAllowed())return;resetImageChecks();}
    $("image-checks-advanced").checked=!!data.advanced;
    const expected=aid,version=imageChecks.version;
    if(!imageChecks.result){
      const saved=await api(base()+"/image-details");
      if(expected!==aid||version!==imageChecks.version||state.dirty)return;
      imageChecks.result=saved;showImageChecks(saved);$("image-checks-export").hidden=$("image-report-export").hidden=false;
    }
    advancedPanel.open=true;syncImageChecks();
    const card=Array.from(advancedPanel.querySelectorAll(".image-match")).find(c=>c.dataset.match===match);
    (card||advancedPanel).scrollIntoView();
    } catch(e){tell(e.message,true);}
  }
  function rows(){
    body.replaceChildren();
    const all=data.items.filter(i=>filters.value==="all"||i.status===filters.value);
    if(!all.length)body.append(el("p","helper","当前范围内尚无可显示的记录。"));
    for(const i of all.slice(0,limit)){
      const n=ReportView.detail(i,{pdf:base()+"/original",locate,advanced:data.revision===state.bundle.bundle_revision?advanced:null});
      n.open=expanded.has(i.id);n.addEventListener("toggle",()=>{if(n.isConnected){if(n.open)expanded.add(i.id);else expanded.delete(i.id);}});
      const deep=n.querySelector(".report-evidence");
      deep.open=deepExpanded.has(i.id);
      deep.addEventListener("toggle",()=>{
        if(!deep.isConnected)return;
        if(deep.open)deepExpanded.add(i.id);else deepExpanded.delete(i.id);
      });
      body.append(n);
    }
    if(all.length>limit)body.append(button("显示更多（剩余 "+(all.length-limit)+"）","button secondary",()=>{limit+=12;rows();}));
  }
  filters.onchange=()=>{limit=12;rows();};
  function draw(d){
    data=d;results.replaceChildren(ReportView.header(d),ReportView.branches(d));
    if(d.unfinished.length)results.append(ReportView.incomplete(d));
    history.hidden=history.options.length<2;if(!signature)scope.open=false;tools.hidden=section.hidden=false;
    advancedPanel.hidden=d.images==null||d.revision!==state.bundle.bundle_revision;
    raw.href=base()+"/report";renderReview();rows();
  }
  async function refresh(force=false){
    clearTimeout(timer);if(!aid||panel.hidden)return;
    const key=aid,g=generation,s=await api(base());
    if(key!==aid||g!==generation||state.bundle?.run_id!==run)return;
    active=Object.values(s.branches).some(v=>["running","pending"].includes(v.state));sync();
    resume.hidden=active||!Object.values(s.branches).some(v=>["failed","partially_completed"].includes(v.state));
    const sig=JSON.stringify(s);
    if(force||sig!==signature){
      const d=await api(base()+"/reader");
      if(key!==aid||g!==generation||state.bundle?.run_id!==run)return;
      draw(d);signature=sig;
      message.textContent="已扫描 "+s.progress.scanned_batches+" 批正文 · 二次审核"+d.review_state;
    }
    if(active||Object.values(s.reviews).some(v=>["running","pending"].includes(v.state)))timer=setTimeout(guarded(()=>refresh()),1400);
  }
  async function open(preferred){
    if(!state.bundle)return;
    const g=++generation;run=state.bundle.run_id;view(true);clearTimeout(timer);
    tools.hidden=reviewBox.hidden=section.hidden=advancedPanel.hidden=true;
    results.replaceChildren();message.textContent="正在读取已保存的检测记录…";start.disabled=true;
    const rows=await api("/api/runs/"+encodeURIComponent(run)+"/analyses");
    if(g!==generation||state.bundle?.run_id!==run)return;
    rows.sort((a,b)=>a.created.localeCompare(b.created));history.replaceChildren(...rows.map(r=>new Option("修订 "+r.snapshot.revision+" · "+r.created,r.analysis_id)));
    const remembered=preferred||sessionStorage.getItem(sessionKey());
    const key=rows.some(r=>r.analysis_id===remembered)?remembered:rows.at(-1)?.analysis_id||"";
    if(key!==aid){data=null;selected.clear();expanded.clear();deepExpanded.clear();exportsMore.open=false;limit=12;filters.value="all";advancedPanel.open=false;}
    aid=key;history.value=aid;signature="";active=false;sync();
    if(aid){sessionStorage.setItem(sessionKey(),aid);await refresh(true);}
    else{results.replaceChildren(el("h1","","论文检测"));message.textContent=state.bundle.confirmed?"此修订尚无检测记录。选择范围后可开始检测。":"请先在论文准备页保存并确认修订。";
      scope.open=true;scopeBusy=false;section.hidden=tools.hidden=reviewBox.hidden=history.hidden=advancedPanel.hidden=true;}
  }
  history.onchange=guarded(()=>open(history.value));
  $("open-analysis").onclick=guarded(async()=>{if(panel.hidden){await open();window.scrollTo(0,0);}else view(false);});
  advancedPanel.addEventListener("toggle",guarded(async()=>{if(advancedPanel.open&&aid&&!imageChecks.result&&!panel.hidden)await advanced();else if(!advancedPanel.open&&aid&&!panel.hidden)await refresh(true);}));
  window.addEventListener("paperlens-image-updated",guarded(()=>refresh(true)));
  window.addEventListener("paperlens-loaded",guarded(async()=>{
    generation++;aid="";data=null;active=false;clearTimeout(timer);run=state.bundle.run_id;panel.hidden=true;
    $("workspace").classList.remove("report-mode");document.body.classList.remove("reading-report");$("open-analysis").textContent="检测与报告";
    if(sessionStorage.getItem(sessionKey()+":view")==="report")await open();
  }));
  window.addEventListener("paperlens-show-source",()=>{view(false);$("workbench").scrollIntoView();});
  window.addEventListener("paperlens-changed",sync);
})();
