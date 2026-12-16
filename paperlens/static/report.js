"use strict";

// The exported document uses the same evidence cards as the interactive report.
const ReportView = (() => {
  const names={supported:"支持",refuted:"异常",undetermined:"待核",technical:"检测未完成",image:"图像候选"};
  function badge(key){return el("span","report-badge "+key,names[key]||key);}
  function metric(label,value,kind=""){
    const box=el("div","report-metric "+kind);
    box.append(el("span","",label),el("strong","",value==null?"—":String(value)));
    return box;
  }
  function header(d){
    const section=el("header","report-hero");
    section.append(el("p","report-kicker","论文检测报告"),el("h1","",d.title||d.filename||"论文报告"));
    const date=new Date(d.created);
    section.append(el("p","report-meta",[d.filename,Number.isNaN(+date)?d.created:date.toLocaleString("zh-CN",{hour12:false}),"修订 "+d.revision,d.state].filter(Boolean).join("　·　")));
    const metrics=el("div","report-metrics");
    for(const k of ["supported","refuted","undetermined"])metrics.append(metric("数值"+names[k],d.counts[k],k));
    metrics.append(metric("疑似图像候选",d.images,"image"),metric("已完成分支",d.done+" / "+d.total));
    section.append(metrics);
    const n=d.numeric_stats["已完成初检"];
    const text=n==null?"数值检测"+d.branches.numeric+"。":"已有 "+n+" 条数值陈述完成初检，其中 "+d.counts.refuted+" 条最终记为异常，"+d.counts.undetermined+" 条待核。";
    section.append(el("p","report-summary",text+(d.images==null?"图像检测"+d.branches.image+"。":"本地检查返回 "+d.images+" 条图像线索，候选仍需结合原文判断。")+(d.done<d.total?" 尚有 "+(d.total-d.done)+" 个选定分支未完成。":"")));
    return section;
  }
  function branches(d){
    const wrap=el("div","report-branches");
    for(const [key,title,stats] of [["numeric","数值检测",d.numeric_stats],["image","图像检测",d.image_stats]]){
      const box=el("section","report-branch"),h=el("h3","",title);h.append(el("small","",d.branches[key]));box.append(h);
      const dl=el("dl","branch-counts");
      for(const [label,value] of Object.entries(stats)){
        if(value==null)continue;
        const line=el("div");line.append(el("dt","",label),el("dd","",String(value)));dl.append(line);
      }
      if(dl.children.length)box.append(dl);
      if(key==="image"&&d.mode)box.append(el("p","helper","本次范围："+d.mode+"（整图与裁剪比对"+(d.advanced?"，含局部变换、图内复制及参考图差异":"")+"）。"));
      if(key==="image"&&d.image_warning)box.append(el("p","helper",d.image_warning));
      wrap.append(box);
    }
    return wrap;
  }
  function part(body,title,content){
    if(!content)return;
    body.append(el("h4","",title),typeof content==="string"?el("p","",content):content);
  }
  function location(loc,opt){
    if(!loc?.page)return document.createDocumentFragment();
    const a=el("a","report-locate","查看论文原文 · 第 "+loc.page+" 页 ↗");
    a.href=opt.pdf+"#page="+loc.page;
    if(opt.locate)a.onclick=e=>{e.preventDefault();opt.locate(loc);};
    return a;
  }
  function roi(box,coords){
    if(!Array.isArray(coords)||coords.length!==4||!coords.every(v=>Number.isFinite(v)&&v>=0&&v<=1))return;
    const r=el("span","image-match-box");
    Object.assign(r.style,{left:coords[0]*100+"%",top:coords[1]*100+"%",width:(coords[2]-coords[0])*100+"%",height:(coords[3]-coords[1])*100+"%"});
    box.append(r);
  }
  // Use the reader's saved facts. Never infer a new verdict or translate missing evidence.
  function narrative(value){
    if(typeof value!=="string")return "";
    const text=value.trim();
    if(!text || /^[{\[]|^```|\{\s*"[^"]+"\s*:/.test(text) || /Traceback \(most recent call|\b(?:E\d{6,}|P\d{4}-(?:T|TB|IM)\d{3,}|[Nn]-s21-[0-9a-f]{16,})\b|"(?:verdict|arguments|checks)"\s*:/.test(text))return "";
    return text;
  }
  function explanation(item){
    const incomplete="现有记录未提供完整的中文判断依据。";
    const text=narrative(item.explanation);
    const adopted=(item.facts||[]).find(f=>f.used && f.valid && f.formula && text==="检测采用了"+f.name+"，计算记录为 "+f.formula+"。");
    if(adopted){
      // Rephrase the two displayed values only when the saved formatter identifies both.
      const reported=adopted.name==="报告值核对" && /^数据行 \d+、列 \d+ 显示 ([+-]?[\d.]+)，报告值 ([+-]?[\d.]+) \((percent|scalar|points)\)$/.exec(adopted.formula);
      if(reported){
        const unit={percent:"%",scalar:"",points:" 分"}[reported[3]];
        return "原表显示 "+reported[1]+unit+"，原文报告 "+reported[2]+unit+"。";
      }
      return "本次判定采用了"+adopted.name+"的结果，记录未另附完整的中文解释。";
    }
    return text && /[\u3400-\u9fff]/.test(text)?text:incomplete;
  }
  function evidencePanel(label){
    const node=el("details","report-evidence");
    node.append(el("summary","",label));return node;
  }
  function positionKey(loc){
    return loc?.page?JSON.stringify([loc.page,loc.bbox||null]):"";
  }
  function numericDetails(body,item,opt){
    part(body,"判断原因",explanation(item));
    const details=evidencePanel("展开查看计算依据与详细证据");
    const places=new Map(),tables=[...new Set((item.tables||[]).filter(Boolean))];
    for(const loc of item.locations||[])if(loc?.page)places.set(positionKey(loc),loc);
    const usedLocations=new Set(), quotes=new Map();
    for(const fact of item.facts||[]){
      const card=el("div","fact");
      card.append(el("strong","",fact.name+" · "+(fact.used?"判定采用":"局部检查")+(fact.valid?"":" · 未完成")));
      if(fact.formula)card.append(el("p","",narrative(fact.formula)||"计算说明不完整。"));
      for(const op of fact.operands||[]){
        const line=el("p","",op.text);line.append(location(op.loc,opt));card.append(line);
        if(op.loc?.bbox)usedLocations.add(positionKey(op.loc));
      }
      details.append(card);
    }
    for(const e of [...(item.cited||[]),...(item.excerpts||[])]){
      if(!e.text)continue;
      if(e.text.trim()===item.title?.trim()){
        if(e.loc?.page)places.set(positionKey(e.loc),e.loc);
        continue;
      }
      if((item.cited||[]).includes(e)&&e.loc?.bbox&&usedLocations.has(positionKey(e.loc)))continue;
      if(!quotes.has(e.text))quotes.set(e.text,new Map());
      if(e.loc?.page)quotes.get(e.text).set(positionKey(e.loc),e.loc);
    }
    if(quotes.size)details.append(el("h4","","引用材料"));
    for(const [quote,locations] of quotes){
      const block=el("blockquote","",quote);
      for(const loc of locations.values())block.append(location(loc,opt));
      details.append(block);
    }
    part(details,"尚待确认",[...new Set((item.issues||[]).map(narrative).filter(Boolean))].join("\n"));
    if(item.review)part(details,"二次审核","初检"+item.initial+" · "+item.review+(item.review_note?"　"+narrative(item.review_note):""));
    const positions=el("div","evidence-locations");
    for(const table of tables)positions.append(el("p","",table));
    if(!places.size){
      const other=[...(item.facts||[]).flatMap(f=>f.operands||[]),...(item.cited||[]),...(item.excerpts||[])].find(e=>e.loc?.page);
      if(other)places.set(positionKey(other.loc),other.loc);
    }
    for(const loc of places.values())positions.append(location(loc,opt));
    if(!places.size)positions.append(el("p","helper","此记录缺少页码，无法精确定位原文。"));
    part(body,"证据位置",positions);
    if(details.childElementCount===1)details.append(el("p","helper","此记录未保存更多计算或引文。"));
    body.append(details);
  }
  function figures(pictures,opt,annotated){
    const pair=el("div",annotated?"report-image-pair":"report-previews");
    for(const [index,p] of pictures.entries()){
      const fig=el("figure"),visual=el("div","image-match-visual");
      if(p.url){
        const img=el("img");img.src=p.url;img.alt=(annotated?"对应区域":"原始图片")+" "+(index+1);
        img.loading=opt.exporting?"eager":"lazy";visual.append(img);
        if(annotated)roi(visual,p.box);
      }else visual.append(el("span","helper","缺少图片预览。"));
      fig.append(visual);
      if(annotated)fig.append(el("figcaption","","图 "+(index+1)+(p.loc?.page?" · 第 "+p.loc.page+" 页":"")));
      else fig.append(el("figcaption","",p.caption||"未记录图注"),location(p.loc,opt));
      pair.append(fig);
    }
    return pair;
  }
  function imageDetails(body,item,opt){
    part(body,"本地算法提示",explanation(item));
    const pics=item.pics||[];
    if(pics.length)body.append(figures(pics,opt,false));
    else body.append(el("p","helper","此记录缺少图片或原文位置。"));
    part(body,"人工复核状态",item.human||"未记录");
    const deep=evidencePanel("展开查看图像对照与复核依据");
    if(pics.length)deep.append(figures(pics,opt,true));
    if(item.score!=null)deep.append(el("p","","本地算法匹配分值："+item.score));
    for(const [label,value] of Object.entries(item.measurements||{}))deep.append(el("p","",label+"："+value));
    part(deep,"视觉辅助意见",(item.vision||[]).map(narrative).filter(Boolean).join("\n")||"暂无已保存的视觉审核意见。");
    part(deep,"人工复核记录",narrative(item.human_reason)||(item.human==="待人工复核"?"尚无人工意见。":"未保存进一步说明。"));
    if(opt.advanced)deep.append(button("进入图像详细复核","button secondary",()=>opt.advanced(item.match)));
    body.append(deep);
  }
  function detail(item,opt){
    const node=el("details","result-row analysis-item");node.dataset.key=item.id;
    const sum=el("summary");
    sum.append(badge(item.status),el("span","result-title",item.title||"未保存原文"),el("span","detail-action","查看详情"));
    node.append(sum);node.ontoggle=()=>{sum.lastChild.textContent=node.open?"收起详情":"查看详情";};
    const body=el("div","result-body");
    if(item.kind==="numeric")numericDetails(body,item,opt);else imageDetails(body,item,opt);
    node.append(body);return node;
  }
  function incomplete(d){
    const group=el("details","unfinished");
    group.append(el("summary","","暂缓及未完成记录（"+d.unfinished.length+"）"));
    for(const r of d.unfinished)group.append(el("h4","",r.title),el("p","",r.reason||"未保存具体原因。"));
    return group;
  }
  async function download(d){
    const doc=document.implementation.createHTMLDocument("PaperLens · "+(d.title||d.filename));
    const meta=doc.createElement("meta");meta.setAttribute("charset","utf-8");doc.head.prepend(meta);
    const css=el("style");css.textContent=await fetch("/static/report.css").then(r=>{if(!r.ok)throw Error("未能读取报告样式");return r.text();});
    doc.head.append(css);doc.body.className="portable";
    doc.body.append(header(d),branches(d));
    const heading=el("h2","","完整检测明细");doc.body.append(heading,el("p","","原文定位可与同目录下的 "+d.filename+" 配合使用。"));
    const opt={pdf:"./"+encodeURIComponent(d.filename),exporting:true};
    for(const i of d.items){const n=detail(i,opt);n.open=true;n.ontoggle=null;n.querySelector(".detail-action").remove();doc.body.append(n);}
    const gaps=incomplete(d);gaps.open=true;doc.body.append(gaps);
    const embedded=new Map();
    for(const img of doc.querySelectorAll("img")){
      const src=img.getAttribute("src");
      if(!embedded.has(src)){
        const resp=await fetch(src);
        if(!resp.ok){img.replaceWith(el("p","","图片未能载入，请按标注页码查阅原文。"));continue;}
        const blob=await resp.blob();
        const encoded=await new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve(r.result);r.onerror=reject;r.readAsDataURL(blob);});
        embedded.set(src,encoded);
      }
      img.src=embedded.get(src);
    }
    const url=URL.createObjectURL(new Blob(["<!doctype html>\n",doc.documentElement.outerHTML],{type:"text/html;charset=utf-8"}));
    const a=el("a");a.href=url;a.download=(d.filename||"论文")+"-检测报告.html";a.click();setTimeout(()=>URL.revokeObjectURL(url),10000);
  }
  return {header,branches,detail,incomplete,download,names,explanation};
})();
