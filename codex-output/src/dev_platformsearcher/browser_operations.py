"""Read-only viewport observations and guarded operations shared by the two drivers."""
import base64
import os
import re
import shutil
import struct
import subprocess
import zlib


class CapabilityError(RuntimeError):
    pass


def blank_preview(png: bytes) -> bool:
    """Recognize uniform RGB/RGBA browser screenshots."""
    if len(png)<33 or png[:16]!=b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR":
        return False
    width,height,depth,color,compression,method,interlace = struct.unpack_from(">IIBBBBB",png,16)
    channels = {2:3,6:4}.get(color)
    if not channels or not 0<width*height<=4_194_304 or (depth,compression,method,interlace)!=(8,0,0,0):
        return False
    offset, blocks = 8, []
    while offset+12<=len(png):
        size,kind = struct.unpack_from(">I4s",png,offset)
        end = offset+12+size
        if end>len(png):
            return False
        if kind==b"IDAT":
            blocks.append(png[offset+8:end-4])
        offset = end
    stride = width*channels+1
    inflater = zlib.decompressobj()
    try:
        rows = inflater.decompress(b"".join(blocks),stride*height+1)
    except zlib.error:
        return False
    if len(rows)!=stride*height or not inflater.eof:
        return False
    pixel = rows[1:1+channels]
    zero = bytes(channels)

    def expected(up):
        def residual(predictor):
            return bytes((value-estimate)%256 for value,estimate in zip(pixel,predictor))
        half_up = bytes(value//2 for value in up)
        average = bytes((a+b)//2 for a,b in zip(pixel,up))
        # PNG filters in order: None, Sub, Up, Average, Paeth.
        return tuple(residual(first)+residual(rest)*(width-1) for first,rest in
                     ((zero,zero),(zero,pixel),(up,up),(half_up,average),(up,pixel)))

    first, following = expected(zero),expected(pixel)
    return all(rows[start]<5 and rows[start+1:start+stride]==
               (first if start==0 else following)[rows[start]]
               for start in range(0,len(rows),stride))


# Fixed code, no model-supplied selectors or expressions. Return visible references,
# not inferred works. Never read input values, storage, cookies or hidden markup.
CONTROLS = 'button,[role="button"]'
OBSERVE = r"""(() => {
 const visible = (e, media=false) => {
   const b=e.getBoundingClientRect(), s=getComputedStyle(e);
   const x=Math.max(0,Math.ceil(b.left)),y=Math.max(0,Math.ceil(b.top));
   const w=Math.floor(Math.min(innerWidth,b.right))-x,h=Math.floor(Math.min(innerHeight,b.bottom))-y;
   if(w<4||h<4||s.visibility!=='visible'||+s.opacity===0||e.closest('[inert],[aria-hidden=true]'))return;
   if(media&&e.checkVisibility&&!e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}))return;
   const hits=(u,v)=>{
     const hit=document.elementFromPoint(x+w*u,y+h*v);
     return hit&&(e.contains(hit)||(media&&s.pointerEvents==='none'&&hit.contains(e)));
   };
   if(!media ? hits(.5,.5) : [[.5,.5],[.25,.25],[.75,.25],[.25,.75],[.75,.75]]
       .filter(([u,v])=>hits(u,v)).length>=3)return [x,y,w,h];
 };
 const nodes=[], text=[];
 const name=e=>(e.getAttribute('aria-label')||e.innerText?.trim()||e.title||e.alt||
     e.querySelector('img')?.alt||'').slice(0,240);
 const dialogs=[...document.querySelectorAll('dialog[open],[aria-modal=true],[role=dialog]')].filter(e=>visible(e));
 const password=[...document.querySelectorAll('input[type="password"]')].some(e=>visible(e));
 const publicContent=(password || dialogs.length>0) && [...document.querySelectorAll(
   'a[href], img, video, canvas'
 )].some(e=>!e.closest('form,header,nav,footer,aside,[role="dialog"]')&&visible(e));
 const modal=dialogs.find(e=>e.matches(':modal,[aria-modal=true]')||
     e.querySelector('input[type="password"]')) || (!publicContent && dialogs[0]);
 const scope=modal||document;
 const add=(type,e,extra={})=>{
   const box=visible(e);
   if(box&&nodes.length<160)nodes.push({type,name:name(e),box,...extra});
 };
 for(const a of scope.querySelectorAll('a[href]')){
   if(!a.hasAttribute('download')&&!a.relList.contains('sponsored')&&/^https?:$/.test(a.protocol))
     add('link',a,{url:a.href,rel:a.rel||''});
 }
 document.querySelectorAll('button,[role="button"]').forEach((b,index)=>{
   if((!modal||modal.contains(b))&&!b.disabled&&!b.closest('a,[aria-disabled=true]')&&(!(b.form||b.closest('form'))||!!modal&&b.type==='button'))
     add('button',b,{index,...(modal ? {dismissLabel:[
       b.getAttribute('aria-label'), b.title, b.querySelector('svg title')?.textContent
     ].find(Boolean)?.slice(0,240)||'', dismissIcon:[...b.classList].some(token=>
       /^(?:(?:modal|dialog|popup|btn)[_-]+close|close(?:[_-](?:button|icon|modal|dialog))?)$/i.test(token))
     } : {})});
 });
 const previewEvidence={total:0,unready:0,not_visible:0,below_viewport:0,below_area:0,limited:0};
 const mediaNodes=[];
 for(const e of scope.querySelectorAll('img,video,canvas,iframe,[role=img]')){
   previewEvidence.total++;
   const rect=e.getBoundingClientRect(),style=getComputedStyle(e);
   if(rect.width>=32&&rect.height>=32&&rect.top>=innerHeight&&style.visibility==='visible'&&+style.opacity>0&&
      !e.closest('[inert],[aria-hidden=true]')){
     previewEvidence.below_viewport++;
     previewEvidence.below_area=Math.max(previewEvidence.below_area,
         Math.floor(Math.min(rect.width,innerWidth)*Math.min(rect.height,innerHeight)));
   }
   if((e.tagName==='IMG'&&(!e.complete||!e.naturalWidth))||
      (e.tagName==='VIDEO'&&e.readyState<2)){previewEvidence.unready++;continue}
   const box=visible(e,true);
   if(!box){previewEvidence.not_visible++;continue}
   mediaNodes.push({type:'media',name:name(e),box,kind:e.tagName.toLowerCase()});
 }
 mediaNodes.sort((a,b)=>b.box[2]*b.box[3]-a.box[2]*a.box[3]);
 // Keep the largest preview even on pages with many links and controls.
 if(mediaNodes.length&&nodes.length===160)nodes.pop();
 const available=160-nodes.length;
 previewEvidence.limited=mediaNodes.length-Math.min(mediaNodes.length,available);
 nodes.push(...mediaNodes.slice(0,available));
 for(const e of scope.querySelectorAll('h1,h2,h3,p,li,dt,dd,figcaption,[role=heading],div:not(:has(*)),span:not(:has(*))')){
   if(text.length>=48)break;
   if(visible(e)&&e.innerText?.trim())text.push(e.innerText.trim().slice(0,400));
 }
 const searches=[];
 if(!modal) for(const input of document.querySelectorAll('form input[type=search],form[role=search] input[type=text]')){
   const f=input.form;
   if(visible(input)&&input.name&&!input.disabled&&f?.method==='get'&&!f.querySelector('input[type=password]'))
     searches.push({action:f.action,field:input.name});
 }
 return {url:location.href,snapshot:document.title.slice(0,256),nodes,text,previewEvidence,searches,
    modal:!!modal,loginOnly:password&&!publicContent,busy:document.readyState==='loading'||[...scope.querySelectorAll('[aria-busy=true],[role=progressbar]')].some(e=>visible(e)),
    viewport:[innerWidth,innerHeight],y:Math.round(scrollY),
    bottom:scrollY+innerHeight>=document.documentElement.scrollHeight-2};
})()"""


def observation(data, url):
    if not isinstance(data,dict) or data.get("url")!=url:
        raise CapabilityError("observation_url_mismatch")
    try:
        w,h = data["viewport"]
        valid = (type(w) is int and type(h) is int and 0<w<=32768 and 0<h<=32768
                        and type(data["y"]) is int and isinstance(data["snapshot"],str)
                        and all(type(data[k]) is bool for k in ("bottom","modal","busy"))
                        and type(data.get("loginOnly",False)) is bool
                        and isinstance(data["text"],list) and all(isinstance(t,str) for t in data["text"])
                        and isinstance(data["nodes"],list) and len(data["nodes"])<=160)
        if not valid or not isinstance(data.get("searches",[]),list):
            raise ValueError
        for form in data.get("searches",[]):
            if not all(isinstance(form[key],str) for key in ("action","field")):
                raise ValueError
        for node in data["nodes"]:
            x,y,width,height=node["box"]
            if (not all(type(n) is int for n in node["box"]) or min(x,y)<0 or min(width,height)<=0
                    or x+width>w or y+height>h or not isinstance(node["name"],str)
                    or node["type"] not in ("link","button","media")):
                raise ValueError
            if node["type"]=="button" and (type(node["index"]) is not int or node["index"]<0):
                raise ValueError
            if node["type"]=="link" and (not isinstance(node["url"],str) or not isinstance(node.get("rel",""),str)):
                raise ValueError
    except (ValueError,KeyError,TypeError) as exc:
        raise CapabilityError("invalid_backend_observation") from exc
    return data


def button(node, modal):
    # A model may only nominate a visible, non-submitting pagination or dismissal button.
    if modal:
        pattern = r"close(?: (?:this )?(?:dialog|modal|window|popup|pop-up))?|dismiss(?: dialog)?|not now|关闭(?:弹窗|对话框)?|暂不|[×✕✖❌x]"
        # Keep labels separate so an icon and its accessibility label both work.
        labels = (node["name"],node.get("dismissLabel",""))
    else:
        pattern = r"(?:show|view|load) more(?: [\w -]{1,32})?|next(?: page)?|更多|加载更多|显示更多|下一页"
        labels = (node["name"],)
    matched = any(re.fullmatch(pattern,label.strip(),re.I) for label in labels)
    unlabeled_close = modal and not any(label.strip() for label in labels) and node.get("dismissIcon") is True
    if node["type"]!="button" or not (matched or unlabeled_close):
        raise CapabilityError("unsafe_button")


def crop_screenshot(encoded, viewport, box):
    """Crop an OpenCLI viewport offline; no full-page screenshot goes to disk or the model."""
    binary=shutil.which("ffmpeg")
    if not binary:
        raise CapabilityError("opencli_crop_requires_ffmpeg")
    if not isinstance(encoded,str) or len(encoded)>32*1024*1024:
        raise CapabilityError("opencli_screenshot_unavailable")
    raw=base64.b64decode(encoded.split(",")[-1],validate=True)
    codec="png" if raw.startswith(b"\x89PNG") else "mjpeg" if raw.startswith(b"\xff\xd8") else None
    if not codec:
        raise CapabilityError("opencli_screenshot_format")
    x,y,w,h=box
    try:
        cropped = subprocess.run([binary,"-v","error","-nostdin","-protocol_whitelist","pipe",
            "-f","image2pipe","-c:v",codec,"-max_pixels","16777216","-i","pipe:0",
            "-vf",f"scale={viewport[0]}:{viewport[1]},crop={w}:{h}:{x}:{y}",
            "-frames:v","1","-threads","1","-c:v","png","-f","image2pipe","pipe:1"],
            input=raw,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=8,check=True,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0) if os.name=="nt" else 0,
            env={k:os.environ[k] for k in ("SYSTEMROOT","WINDIR") if k in os.environ}).stdout
        if not cropped.startswith(b"\x89PNG\r\n\x1a\n"):
            raise CapabilityError("opencli_screenshot_crop_empty")
        return cropped
    except (OSError,subprocess.SubprocessError) as exc:
        raise CapabilityError("opencli_screenshot_crop_failed") from exc
