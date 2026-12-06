"use strict";
const OVERLAY_FONT='-apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif';
// Names saved in capitals read as shouting on camera; show them in title case instead.
function displayName(name) {
  if(!name || name!==name.toUpperCase() || name===name.toLowerCase()) return name;
  return name.toLowerCase().replace(/(^|[\s'’-])(\p{L})/gu,(_,before,letter)=>before+letter.toUpperCase());
}
function capsule(ctx,x,y,w,h) {
  const r=h/2;ctx.beginPath();ctx.moveTo(x+r,y);ctx.lineTo(x+w-r,y);ctx.arc(x+w-r,y+r,r,-Math.PI/2,Math.PI/2);ctx.lineTo(x+r,y+h);ctx.arc(x+r,y+r,r,Math.PI/2,Math.PI*1.5);ctx.closePath();
}
class FaceTracker {
  constructor({video,canvas,request,capture,onUpdate,pause=()=>false,guide=()=>null}) {
    Object.assign(this,{video,canvas,request,capture,onUpdate,pause,guide});
    this.generation=0;this.running=false;this.analysis=null;this.readyStreak=0;this.lastSample=0;
    this.box=null;this.matched=false;this.highlights=[];
    this.renderFrame=null;
  }
  start() {
    this.stop();this.running=true;const generation=++this.generation;
    this.status(null);this.check(generation);
  }
  async check(generation) {
    let delay=400;
    while(this.running && generation===this.generation) {
      if(this.pause()) {await new Promise(resolve=>setTimeout(resolve,150));continue;}
      try {
        const capturedAt=performance.now();
        const image=this.capture(),data=await this.request(image);
        if(!this.running || generation!==this.generation) return;
        this.accept(data,image,capturedAt);
        delay=data.face_count ? 250 : Math.min(1200,delay+200);
      }catch(error){
        if(!this.running || generation!==this.generation) return;
        this.readyStreak=0;this.analysis=null;this.highlights=[];
        this.status({status:'adjust',message:error.message,code:error.code || 'connection'});this.render();this.onUpdate();
        delay=['network_unavailable','server_timeout','server_unavailable'].includes(error.code)?Math.min(15000,Math.max(1000,delay*2)):400;
      }
      await new Promise(resolve=>setTimeout(resolve,delay));
    }
  }
  invalidate() {this.readyStreak=0;this.analysis=null;this.lastCapturedAt=performance.now();this.onUpdate();}
  accept(data,image,capturedAt=performance.now(),render=true) {
    if(!this.running || capturedAt<(this.lastCapturedAt || 0)) return;
    this.lastCapturedAt=capturedAt;
    this.readyStreak=data.status==='ready' && data.face_count===1 ? this.readyStreak+1 : 0;
    this.analysis={data,image,time:performance.now(),id:++this.lastSample};
    this.status(data);
    if(render) this.render();
    this.onUpdate();
  }
  status(data) {
    const ready=data?.status==='ready',panel=document.getElementById('tracking-status');
    panel.classList.toggle('ready',ready);panel.classList.toggle('adjust',!!data && !ready);
    const title = ready ? data.face_count > 1 ? `${data.face_count} faces detected` : 'Face detected'
      : data?.face_count > 0 ? 'Faces need adjustment' : this.running ? 'Looking for faces' : 'Camera off';
    const detail = data?.message || (this.running ? 'Tracking starts when faces enter the frame.' : 'Enable camera to see live facial landmarks.');
    const text = data?.faces ? `${data.face_count} faces · ${data.ready_count || 0} ready`
      : data?.quality ? `Face ${data.quality.face_size_px}px` : 'No face yet';
    const tooltip = data?.quality ? `Normalized sharpness ${data.quality.sharpness}; brightness ${data.quality.brightness}` : '';
    const heading = document.getElementById('tracking-title'), description = document.getElementById('tracking-detail');
    const metrics = document.getElementById('tracking-metrics'), count = document.getElementById('face-metric');
    const clarity = document.getElementById('clarity-metric');
    if (heading.textContent !== title) heading.textContent = title;
    if (description.textContent !== detail) description.textContent = detail;
    if (metrics.hidden !== !this.running) metrics.hidden = !this.running;
    if (count.textContent !== text) count.textContent = text;
    if (count.title !== tooltip) count.title = tooltip;
    if (clarity.textContent !== 'Local facial landmarks') clarity.textContent = 'Local facial landmarks';
  }
  highlight(box,matched) {this.box=box;this.matched=matched;this.highlights=[];this.highlightTime=performance.now();this.queueRender();}
  highlightGroup(faces) {this.box=null;this.highlights=faces;this.highlightTime=performance.now();this.queueRender();}
  queueRender() {
    // Shared previews still need their overlay when the source tab is hidden.
    if (document.hidden || typeof requestAnimationFrame !== 'function') { this.render(); return; }
    if (this.renderFrame !== null) return;
    this.renderFrame = requestAnimationFrame(() => {
      this.renderFrame = null;
      this.render();
    });
  }
  cancelRender() {
    if (this.renderFrame === null) return;
    cancelAnimationFrame(this.renderFrame);
    this.renderFrame = null;
  }
  render() {
    this.cancelRender();
    const canvas=this.canvas,video=this.video;
    if(!video.videoWidth || !canvas.clientWidth) return;
    const width=Math.round(canvas.clientWidth*devicePixelRatio),height=Math.round(canvas.clientHeight*devicePixelRatio);
    if(canvas.width!==width || canvas.height!==height) {canvas.width=width;canvas.height=height;}
    const ctx=canvas.getContext('2d');
    if(this.overlayHasContent!==false)ctx.clearRect(0,0,width,height);
    const guide=this.guide(),unit=devicePixelRatio;
    this.overlayHasContent=!!guide;
    if(guide){
      // Dotted crossing line with a capsule on each side; each arrow points at the line.
      ctx.save();ctx.strokeStyle='rgba(255,255,255,.75)';ctx.lineWidth=3*unit;ctx.lineCap='round';ctx.setLineDash([.1,11*unit]);ctx.beginPath();
      if(guide.axis==='x'){ctx.moveTo(width/2,0);ctx.lineTo(width/2,height);}else{ctx.moveTo(0,height/2);ctx.lineTo(width,height/2);}ctx.stroke();ctx.setLineDash([]);
      const inFirst=guide.direction==='positive',arrows=guide.axis==='x'?['→','←']:['↓','↑'];
      const labels=[`${inFirst?'Check in':'Check out'} ${arrows[0]}`,`${arrows[1]} ${inFirst?'Check out':'Check in'}`];
      ctx.font=`600 ${15*unit}px ${OVERLAY_FONT}`;ctx.textBaseline='middle';
      const lh=36*unit,gap=14*unit,edge=18*unit;
      labels.forEach((text,index)=>{
        const lw=ctx.measureText(text).width+34*unit;
        const lx=guide.axis==='x'?(index?width/2+gap:width/2-gap-lw):edge,ly=guide.axis==='x'?edge:(index?height/2+gap:height/2-gap-lh);
        capsule(ctx,lx,ly,lw,lh);ctx.fillStyle='rgba(28,28,30,.72)';ctx.fill();ctx.strokeStyle='rgba(255,255,255,.16)';ctx.lineWidth=unit;ctx.stroke();
        ctx.fillStyle='#fff';ctx.fillText(text,lx+17*unit,ly+lh/2);
      });
      ctx.restore();
    }
    // The video fills the card (object-fit: cover), so faces use the same cover scale.
    const scale=Math.max(width/video.videoWidth,height/video.videoHeight),ox=(width-video.videoWidth*scale)/2,oy=(height-video.videoHeight*scale)/2;
    const point=p=>[ox+(1-p.x)*video.videoWidth*scale,oy+p.y*video.videoHeight*scale];
    const data=this.analysis && performance.now()-this.analysis.time<1800 ? this.analysis.data : null;
    const color=data?.status==='ready'?'#75edc5':'#efcd83';
    const highlighted=performance.now()-this.highlightTime<1800;
    const regions=highlighted && this.highlights.length ? this.highlights : highlighted && this.box ? [{box:this.box,matched:this.matched}] : data?.faces || (data?.box ? [data] : (data?.boxes || []).map(box=>({box})));
    for(const region of regions) {
      if(["unknown","empty"].includes(region.status))continue;
      const box=region.box;if(!box) continue;
      this.overlayHasContent=true;
      const [bx,by,bw,bh]=box,[x,y]=point({x:bx+bw,y:by}),w=bw*video.videoWidth*scale,h=bh*video.videoHeight*scale;
      const warning=['adjust','unknown','ambiguous','empty'].includes(region.status) || (!region.matched && data?.status!=='ready');
      const tone=region.matched?'#30d158':warning?'#ffd60a':'#ffffff';
      // Rounded corner brackets with a soft shadow so they read on bright and dark backgrounds.
      const side=Math.min(w,h),length=side*.2,radius=Math.min(length*.6,side*.1);
      ctx.save();ctx.strokeStyle=tone;ctx.lineWidth=3*unit;ctx.lineCap='round';ctx.lineJoin='round';ctx.shadowColor='rgba(0,0,0,.35)';ctx.shadowBlur=8*unit;
      for(const[cx,cy,sx,sy]of[[x,y,1,1],[x+w,y,-1,1],[x,y+h,1,-1],[x+w,y+h,-1,-1]]){
        ctx.beginPath();ctx.moveTo(cx+length*sx,cy);ctx.arcTo(cx,cy,cx,cy+length*sy,radius);ctx.lineTo(cx,cy+length*sy);ctx.stroke();
      }
      ctx.restore();
      if(region.label){
        // Name capsule centred above the face, with a status badge for confirmed or uncertain matches.
        const expanded=canvas.closest('.camera-expanded');
        const size=(expanded?Math.max(16,Math.min(26,canvas.clientWidth*.022)):Math.max(13,Math.min(19,canvas.clientWidth*.0135)))*unit;
        ctx.save();ctx.font=`600 ${size}px ${OVERLAY_FONT}`;ctx.textBaseline='middle';
        const th=size*2.2,badge=region.matched || warning ? th*.64 : 0,inset=badge ? (th-badge)/2 : size*.95,gap=badge ? size*.5 : 0,end=size*.95,margin=8*unit;
        const chars=Array.from(displayName(region.label)),available=Math.max(1,width-2*margin-inset-badge-gap-end);let label=chars.join('');
        while(chars.length>1 && ctx.measureText(label).width>available){chars.pop();label=chars.join('')+'…';}
        const tw=inset+badge+gap+ctx.measureText(label).width+end;
        const tx=Math.max(margin,Math.min(x+w/2-tw/2,width-tw-margin)),ty=Math.max(margin,Math.min(y-th-12*unit,height-th-margin));
        ctx.shadowColor='rgba(0,0,0,.32)';ctx.shadowBlur=18*unit;ctx.shadowOffsetY=4*unit;
        capsule(ctx,tx,ty,tw,th);ctx.fillStyle='rgba(28,28,30,.8)';ctx.fill();
        ctx.shadowColor='transparent';ctx.strokeStyle='rgba(255,255,255,.16)';ctx.lineWidth=unit;ctx.stroke();
        if(badge){
          const cx=tx+inset+badge/2,cy=ty+th/2;
          ctx.beginPath();ctx.arc(cx,cy,badge/2,0,Math.PI*2);ctx.fillStyle=tone;ctx.fill();
          ctx.lineCap='round';ctx.lineJoin='round';ctx.lineWidth=badge*.12;ctx.beginPath();
          if(region.matched){ctx.strokeStyle='#fff';ctx.moveTo(cx-badge*.24,cy+badge*.02);ctx.lineTo(cx-badge*.06,cy+badge*.2);ctx.lineTo(cx+badge*.25,cy-badge*.18);ctx.stroke();}
          else{ctx.strokeStyle='#1c1c1e';ctx.moveTo(cx,cy-badge*.22);ctx.lineTo(cx,cy+badge*.04);ctx.stroke();ctx.beginPath();ctx.arc(cx,cy+badge*.21,badge*.06,0,Math.PI*2);ctx.fillStyle='#1c1c1e';ctx.fill();}
        }
        ctx.fillStyle='#fff';ctx.fillText(label,tx+inset+badge+gap,ty+th/2);ctx.restore();
      }
    }
    canvas.dataset.faceCount=String(data?.face_count || 0);
    let count=0;
    if(document.getElementById('show-mesh').checked) {
      for(const face of data?.faces || (data?.landmarks ? [data] : [])) {
        if(["unknown","empty"].includes(face.status))continue;
        const anchors=(face.landmarks || []).map(p=>({x:p[0],y:p[1]}));count+=anchors.length;
        ctx.strokeStyle='rgba(117,237,197,.45)';ctx.lineWidth=devicePixelRatio;ctx.beginPath();
        for(const[start,end]of[[0,2],[1,2],[2,3],[2,4],[3,4]]) {if(!anchors[start] || !anchors[end])continue;ctx.moveTo(...point(anchors[start]));ctx.lineTo(...point(anchors[end]));}ctx.stroke();
        ctx.fillStyle=face.status==='adjust'?'#efcd83':color;
        for(const p of anchors){ctx.beginPath();ctx.arc(...point(p),3*devicePixelRatio,0,2*Math.PI);ctx.fill();}
      }
    }
    if(count)this.overlayHasContent=true;
    canvas.dataset.landmarkCount=String(count);
  }
  stop() {
    this.cancelRender();
    this.running=false;this.generation++;this.analysis=null;this.readyStreak=0;this.box=null;this.matched=false;this.highlights=[];
    this.canvas.getContext('2d').clearRect(0,0,this.canvas.width,this.canvas.height);this.overlayHasContent=false;this.canvas.dataset.landmarkCount='0';this.canvas.dataset.faceCount='0';
    this.status(null);
  }
}
