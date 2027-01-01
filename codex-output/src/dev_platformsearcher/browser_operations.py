"""Read-only viewport observations and guarded operations shared by the two drivers."""
import base64
import os
import re
import shutil
import subprocess


class CapabilityError(RuntimeError):
    pass


# Fixed code, no model-supplied selectors or expressions. Return visible references,
# not inferred works. Never read input values, storage, cookies or hidden markup.
CONTROLS = 'button,[role="button"]'
OBSERVE = r"""(() => {
 const visible = e => {
   const b=e.getBoundingClientRect(), s=getComputedStyle(e);
   const x=Math.max(0,Math.ceil(b.left)),y=Math.max(0,Math.ceil(b.top));
   const w=Math.floor(Math.min(innerWidth,b.right))-x,h=Math.floor(Math.min(innerHeight,b.bottom))-y;
   if(w<4||h<4||s.visibility!=='visible'||+s.opacity===0||e.closest('[inert],[aria-hidden=true]'))return;
   const hit=document.elementFromPoint(x+w/2,y+h/2);
   if(hit&&e.contains(hit))return [x,y,w,h];
 };
 const nodes=[], text=[];
 const name=e=>(e.getAttribute('aria-label')||e.innerText?.trim()||e.title||e.alt||
     e.querySelector('img')?.alt||'').slice(0,240);
 const dialogs=[...document.querySelectorAll('dialog[open],[aria-modal=true],[role=dialog]')].filter(visible);
 const password=[...document.querySelectorAll('input[type="password"]')].some(visible);
 const publicContent=(password || dialogs.length>0) && [...document.querySelectorAll(
   'a[href], img, video, canvas'
 )].some(e=>!e.closest('form,header,nav,footer,aside,[role="dialog"]')&&visible(e));
 const modal=dialogs.find(e=>e.matches(':modal')) || (!publicContent && dialogs[0]);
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
   if((!modal||modal.contains(b))&&!b.disabled&&!b.closest('a,[aria-disabled=true]')&&(!b.closest('form')||!!modal&&b.type==='button'))
     add('button',b,{index});
 });
 for(const e of scope.querySelectorAll('img,video,canvas,iframe,[role=img]')){
   if(e.tagName==='IMG'&&(!e.complete||!e.naturalWidth))continue;
   add('media',e,{kind:e.tagName.toLowerCase()});
 }
 for(const e of scope.querySelectorAll('h1,h2,h3,p,li,dt,dd,figcaption,[role=heading],div:not(:has(*)),span:not(:has(*))')){
   if(text.length>=48)break;
   if(visible(e)&&e.innerText?.trim())text.push(e.innerText.trim().slice(0,400));
 }
 return {url:location.href,snapshot:document.title.slice(0,256),nodes,text,
    modal:!!modal,loginOnly:password&&!publicContent,busy:document.readyState==='loading'||[...scope.querySelectorAll('[aria-busy=true],[role=progressbar]')].some(visible),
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
        if not valid:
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
    pattern = (r"close|dismiss|not now|关闭|暂不|×|✕|x" if modal else
               r"(?:show|view|load) more(?: [\w -]{1,32})?|next(?: page)?|更多|加载更多|显示更多|下一页")
    if node["type"]!="button" or not re.fullmatch(pattern,node["name"].strip(),re.I):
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
