"use strict";

// The preview endpoint performs local rendering only. Every outbound action awaits this dialog.
async function confirmVision(data, ids, paragraphs=[], parent=null){
  if(document.querySelector(".vision-consent")||!ids.length||state.dirty)return false;
  const generation=imageChecks.version;
  const current=()=>generation===imageChecks.version&&state.bundle?.run_id===data.run_id&&state.bundle?.bundle_revision===data.bundle_revision&&!state.dirty;
  const dialog=el("dialog","vision-consent"),title=el("h2","","确认发送视觉审核材料");
  dialog.setAttribute("aria-label",title.textContent);
  const content=el("div"),message=el("p","helper","正在本机准备所选候选的图片。"),footer=el("footer");
  const cancel=button("取消","button secondary",()=>dialog.close("cancel")),send=button("确认发送","button primary",()=>dialog.close("send"));send.disabled=true;
  dialog.append(title,message,content,footer);footer.append(cancel,send);document.body.append(dialog);
  const urls=[];
  const closed=new Promise(resolve=>dialog.addEventListener("close",()=>resolve(dialog.returnValue==="send"&&!send.disabled&&current()),{once:true}));
  dialog.showModal();
  (async()=>{
    try{
      for(const [index,id] of ids.entries()){
        const m=data.matches.find(v=>v.match_id===id);
        if(!m||!current())throw Error("候选或论文修订已经改变，请重新选择。");
        const response=await api("/api/runs/"+encodeURIComponent(data.run_id)+"/image-model-preview",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({base_revision:data.bundle_revision,match_id:id,advanced:data.advanced})});
        if(!dialog.open||!current())return;
        if(!response.sheets?.length)throw Error("没有取得待发送的图片。");
        content.append(el("h3","","候选 "+(index+1)),el("p","",m.review?.reason||"本地图像匹配线索"));
        if(m.score!=null)content.append(el("p","helper","算法匹配分值："+m.score));
        const pair=el("div","report-image-pair");content.append(pair);
        for(const [i,encoded] of response.sheets.entries()){
          const bytes=Uint8Array.from(atob(encoded),v=>v.charCodeAt(0)),url=URL.createObjectURL(new Blob([bytes],{type:"image/jpeg"}));
          urls.push(url);const fig=el("figure"),img=el("img");img.alt="待发送的整图与局部证据图";img.src=url;
          fig.append(img,el("figcaption","","第 "+(m.images[i]?.page??"未知")+" 页 · "+(m.images[i]?.caption||"无图注")));pair.append(fig);
          await img.decode();
        }
      }
      if(parent?.advice){content.append(el("h3","","随附的初次视觉意见"));const labels={explained_reuse:"已有说明",review_required:"建议复核",insufficient:"证据不足"};
        for(const s of [labels[parent.advice.status],parent.advice.reason?.slice(0,600),parent.advice.context_reason??"核对复用用途是否在正文中说明"])if(s)content.append(el("p","",s));}
      for(const p of paragraphs)content.append(el("blockquote","","第 "+p.page+" 页 · "+p.text));
      message.textContent="以上内容将发送给配置的视觉服务，共 "+ids.length+" 条候选。失败或超时也占用预算。";
      send.disabled=!current();
    }catch(e){message.textContent="无法完成发送预览："+e.message;send.disabled=true;}
  })();
  try{return await closed;}finally{dialog.remove();for(const url of urls)URL.revokeObjectURL(url);}
}
