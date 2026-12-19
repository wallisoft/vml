#!/usr/bin/env python3
"""Try TinySMS as a phone would run it, with no phone and no server.

    python3 tests/try_tinysms.py [signin|work|paused|down|google|signup] [--shot FILE.png]

Builds the Android app, takes its page out, and puts behind it a pretend phone (texts "sent" at once, one text
arriving) and a pretend server (sign-in, two texts waiting, then nothing). Prints what the app asked of each and
what is on show; --shot also saves a 360x640 picture of the screen. It needs Chromium.
"""
import html, json, re, subprocess, sys, zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
PHONE = r"""<script>
window.__notes=[]; window.onerror=(m,s,l)=>{window.__notes.push("ERROR "+m+" @"+l)};
const MODE=%s; let waiting=[{id:7,to:"+447700900123",text:"Disk 91%% full on tw1"},{id:8,to:"+447700900456",text:"Backup finished"}];
const note=t=>window.__notes.push(t);
window.VisualisedDevice={
 info(){return JSON.stringify({platform:"android-app",app:true,model:"SM-A065F",android:"14",battery:88,online:true})},
 fetch(id,u,b){ let q={}; try{q=JSON.parse(b)}catch(e){} let a={ok:true};
   note("SERVER "+(q.event||q.action)+(q.message_id?" #"+q.message_id+" "+q.status:"")+(q.from_number?" from "+q.from_number+" ["+q.body+"]":"")+(q.version?" ("+q.version+")":""));
   if(q.action=="start") a={ok:true,url:"https://tiny-web.uk/api/oauth.php?go=c1",code:"c1",secret:"s1",wait:600};
   if(q.action=="poll") a={ok:true,done:true,user:{provider:"google",email:"someone@gmail.com",name:"Some One"},token:"tok.en"};
   if(q.action=="email"||q.action=="oauth"){ note("SERVER asked for name "+q.username+", number "+q.phone+(q.email?", email "+q.email:"")); a={ok:true,secret:"sec1",code:"246810",username:q.username} }
   if(q.action=="phone"){ window.__phoneOk=true; a={ok:true} }
   if(q.action=="status"){ window.__st=(window.__st||0)+1; a=!window.__phoneOk?{ok:true,done:false,waiting:"phone"}:window.__st<3?{ok:true,done:false,waiting:"email"}:{ok:true,done:true,username:"bbc1",ticket:"tick1"} }
   if(q.event=="register"&&q.ticket) note("SERVER given the sign-up ticket: "+q.ticket);
   if(q.event=="register"&&q.oauth_token) note("SERVER given the sign-in token: "+q.oauth_token);
   if(MODE=="down"&&q.event=="next"){ return setTimeout(()=>window.vmlFromPhone("fetch:"+id,"","No connection"),40) }
   if(q.event=="register") a={ok:true,device_key:"k1",poll:10,username:"sms@tinymail.uk",plan:"pro",linked:true};
   if(q.event=="next"){ const m=waiting.shift(); a=m?Object.assign({ok:true,more:waiting.length},m):{ok:true,id:0} }
   setTimeout(()=>window.vmlFromPhone("fetch:"+id,JSON.stringify(a),""),40) },
 smsSend(id,n,t){ note("PHONE texts "+n+" ["+t+"]"); const bad=n.endsWith("456"); if(t.indexOf("TinySMS code")==0) setTimeout(()=>window.vmlFromPhone("sms",n,t),300); setTimeout(()=>window.vmlFromPhone("sms-sent:"+id,bad?"failed":"sent",bad?"No service":""),40) },
 smsWatch(on){note("PHONE listens for texts: "+on)}, messagesWatch(on){}, background(on){note("PHONE background: "+on)},
 pushWatch(f){ if(f) setTimeout(()=>window.vmlFromPhone("push","token","tok123"),60) },
 readContacts(id){ setTimeout(()=>window.vmlFromPhone("contacts:"+id,"[]",""),30) },
 lookupNames(id,n){ setTimeout(()=>window.vmlFromPhone("names:"+id,"{}",""),30) },
 open(u){note("PHONE opens "+u)}, keepAwake(){},vibrate(){},notify(){},log(){} };
console.error=(...a)=>{note("CONSOLE "+a.join(" ").slice(0,300))};
function shown(){return [...document.querySelectorAll("*")].filter(x=>x.children.length==0&&x.offsetParent&&(x.textContent.trim()||x.placeholder))}
function tap(t){const e=shown().filter(x=>x.textContent.trim().startsWith(t)).pop(); if(e)e.click(); else note("NOTHING CALLED "+t)}
function type(n,v){const i=[...document.querySelectorAll("input,textarea")].filter(x=>x.offsetParent)[n]; if(!i)return note("NO BOX "+n); i.value=v;i.dispatchEvent(new Event("input",{bubbles:true}));i.dispatchEvent(new Event("change",{bubbles:true}))}
function snap(l){note("== "+l+": "+shown().map(x=>(x.textContent.trim()||"["+x.placeholder+"]").replace(/\n/g," / ").slice(0,90)).join(" | "))}
let steps=[null,null,()=>snap("first"),];
if(MODE=="google") steps=steps.concat([()=>tap("Google"),null,null,null,null,null,null,null,null,null,null,null,()=>snap("after")]);
else if(MODE=="signup") steps=steps.concat([()=>tap("Create your account"),null,()=>snap("form"),()=>{type(0,"BBC1");type(1,"tiny.sms.uk@gmail.com");type(2,"07356 297913")},()=>tap("Create my account"),null,null,null,()=>snap("texting"),
  null,null,null,null,null,null,null,null,null,()=>snap("waiting"),null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,()=>snap("after")]);
else if(MODE!="signin") steps=steps.concat([()=>{type(0,"sms@tinymail.uk");type(1,"secret")},()=>tap("Sign in"),null,null,null,null,
  ()=>window.vmlFromPhone("sms","+447700900999","On it, thanks"),null,null,()=>{ if(MODE=="paused") tap("Pause") },null,()=>snap("after")]);
window.addEventListener("load",()=>{let i=0;const go=()=>{ if(i<steps.length){const s=steps[i++]; try{s&&s()}catch(e){note("STEP ERROR "+e)} setTimeout(go,350)}
  else{const p=document.createElement("pre");p.id="RESULT";p.style.display="none";p.textContent=window.__notes.join("\n");document.body.appendChild(p)}};setTimeout(go,300)});
</script>"""

def main(argv):
    mode = next((a for a in argv if a in ("signin", "work", "paused", "down", "google", "signup")), "work")
    work = HERE / "try-out"; work.mkdir(exist_ok=True)
    apk = work / "tinysms.apk"
    made = subprocess.run([sys.executable, "-m", "vml", "apk", str(HERE / "apps" / "TinySMS.vml"), str(apk)], cwd=HERE, capture_output=True, text=True)
    if made.returncode != 0 or not apk.is_file():
        print("the app didn't build:\n" + (made.stdout + made.stderr)[-600:]); return 1
    page = zipfile.ZipFile(apk).read("assets/app/index.html").decode("utf-8")
    i = page.index("<head>") + 6
    out_page = work / f"tinysms-{mode}.html"
    out_page.write_text(page[:i] + PHONE % json.dumps(mode) + page[i:], encoding="utf-8")
    base = ["chromium", "--headless=new", "--no-sandbox", "--disable-gpu", "--virtual-time-budget=40000", "--window-size=360,640", "--hide-scrollbars"]
    out = subprocess.run(base + ["--dump-dom", f"file://{out_page}"], capture_output=True, text=True, timeout=300)
    got = re.search(r'<pre id="RESULT"[^>]*>(.*?)</pre>', out.stdout, re.S)
    print(html.unescape(got.group(1)) if got else "the page didn't finish")
    if "--shot" in argv:
        shot = Path(argv[argv.index("--shot") + 1]).resolve()
        subprocess.run(base + [f"--screenshot={shot}", f"file://{out_page}"], capture_output=True, text=True, timeout=300)
        print("picture:", shot, shot.is_file())
    return 0 if got else 1

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
