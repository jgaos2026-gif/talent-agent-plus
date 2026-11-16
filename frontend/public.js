/* Talent Agent Plus — public site script (v1.1).
   Sales page only: tiers, signup, trial, public checkout, Discover,
   artist sign-in. No owner login here, no owner-portal route in this
   file: after an artist signs in, the server hands the dashboard
   entry to the authenticated session (/api/app-entry).
   Offline: tiers + Discover are cached in localStorage and shown with
   a clear STALE note + timestamp when the network is down; signups,
   trial claims, checkouts and connection requests queue in the
   outbox (see outbox.js) and sync on reconnect — a payment queued
   offline is PENDING, never paid. */
var token = localStorage.getItem("tap_token") || "";
var principal = localStorage.getItem("tap_principal") || "";
function v(id){ return document.getElementById(id).value; }
function setOut(t){ document.getElementById("out").textContent = t; }
function netbar(show, text){
  var b = document.getElementById("netbar");
  if(!b) return;
  b.style.display = show ? "block" : "none";
  if(show) b.textContent = text;
}
function offlineNote(){ return "You are offline — showing the last saved copy. Prices and listings may be out of date; nothing here can take a payment while offline."; }
async function api(path, body, method){
  var opts={method: method||(body?"POST":"GET"), headers:{"Content-Type":"application/json"}};
  if(token) opts.headers["Authorization"]="Bearer "+token;
  if(body) opts.body=JSON.stringify(body);
  var r;
  try{ r = await fetch(path, opts); }
  catch(e){ netbar(true, offlineNote()); throw new Error("offline — the server could not be reached"); }
  var j;
  try{ j = await r.json(); }catch(e){ j = {}; }
  if(!r.ok) throw new Error(j.error||("HTTP "+r.status));
  netbar(false);
  return j;
}
function cached(key, value){
  try{
    if(value===undefined){ var raw=localStorage.getItem(key); return raw?JSON.parse(raw):null; }
    localStorage.setItem(key, JSON.stringify({at: Date.now(), data: value}));
  }catch(e){ return null; }
}
async function loadTiers(){
  var box=document.getElementById("tiers");
  try{
    var tiers=await api("/api/public/tiers");
    cached("tap_tiers_cache", tiers);
    renderTiers(tiers, false);
  }catch(e){
    var c=cached("tap_tiers_cache");
    if(c){ renderTiers(c.data, true, c.at); setOut("Offline — showing saved plans."); }
    else if(box){ box.textContent="Plans could not be loaded (offline). Try, Starter $19/$190, Pro $49/$490, Full Label $129/$1,290 — all flat, per month/year."; }
  }
}
function renderTiers(tiers, stale, at){
  var box=document.getElementById("tiers"); if(!box) return;
  box.innerHTML = tiers.map(function(t){
    return "<div class='card'><h3>"+t.name+" — "+t.monthly+(t.yearly!=="FREE"?" / "+t.yearly+" yearly":"")+"</h3><ul>"+
      t.features.map(function(f){return "<li>"+f+"</li>";}).join("")+"</ul></div>";
  }).join("") + (stale?"<p class='muted'>STALE — saved copy, saved at "+new Date(at).toISOString()+". Prices may be out of date.</p>":"");
}
async function signup(){
  try{
    var j=await TapOutbox.sendOrQueue("signup", "/api/public/signup", {name: v("suName"), email: v("suEmail"),
      password: v("suPw"), trial: document.getElementById("suTrial").checked}, token);
    token=j.token; principal=j.principal;
    localStorage.setItem("tap_token", token); localStorage.setItem("tap_principal", principal);
    document.getElementById("suOut").textContent="Account created: "+j.artist_id+" ("+j.email+"). Your artist ID is "+j.artist_id+" — keep it; you sign in with it. Trial: "+JSON.stringify(j.trial);
    setOut("Welcome, "+j.artist_id+". Your account is on Try (free).");
    var w=document.getElementById("who"); if(w) w.textContent="Signed in as "+principal;
  }catch(e){ document.getElementById("suOut").textContent=(e.queued ? "Saved offline — PENDING. " : "Error: ")+e.message; }
}
async function claimTrial(){
  try{
    var j=await TapOutbox.sendOrQueue("trial.claim", "/api/public/trial/claim", {email: v("trialEmail")}, token);
    document.getElementById("trialOut").textContent="Trial claimed for "+j.email+" — 7 days of Full Label, one time per email, ever.";
  }catch(e){ document.getElementById("trialOut").textContent=(e.queued ? "Saved offline — PENDING. " : "Error: ")+e.message; }
}
async function startCheckout(){
  try{
    var j=await TapOutbox.sendOrQueue("stripe.checkout", "/api/public/checkout", {kind: "subscription", artist_id: v("payArtist"),
      tier: v("payTier"), yearly: v("payYearly")==="true", "public": true}, token);
    document.getElementById("payOut").textContent="Checkout ready ("+j.mode+", $"+(j.amount_cents/100).toFixed(2)+"). Opening secure checkout…";
    if(j.checkout_url) window.location.href=j.checkout_url;
    else document.getElementById("payOut").textContent="Checkout created but Stripe returned no URL. Session: "+j.session_id;
  }catch(e){ document.getElementById("payOut").textContent=(e.queued ? "Saved offline — PENDING, not paid. " : "Error: ")+e.message; }
}
async function loadDiscover(){
  try{
    var list=await api("/api/discover/artists");
    cached("tap_discover_cache", list);
    document.getElementById("discList").textContent=JSON.stringify(list, null, 2);
  }catch(e){
    var c=cached("tap_discover_cache");
    if(c){ document.getElementById("discList").textContent=JSON.stringify(c.data, null, 2)+"\n(STALE — saved copy, saved at "+new Date(c.at).toISOString()+", offline.)"; }
    else document.getElementById("discList").textContent="Discover is unavailable offline.";
  }
}
async function requestConnection(){
  try{
    var j=await TapOutbox.sendOrQueue("discover.connect", "/api/discover/connect", {artist_id: v("cArtist2"), seeker_name: v("cName"),
      seeker_contact: v("cContact"), message: v("cMsg")}, token);
    document.getElementById("connOut").textContent="Connection request pending: "+j.request_id+". The artist decides — this is not a booking.";
  }catch(e){ document.getElementById("connOut").textContent=(e.queued ? "Saved offline — PENDING. " : "Error: ")+e.message; }
}
async function loginArtist(){
  try{
    var j=await api("/api/login-artist", {artist_id: v("artistId"), password: v("artistPw")});
    token=j.token; principal=j.principal;
    localStorage.setItem("tap_token", token); localStorage.setItem("tap_principal", principal);
    setOut("Signed in as artist "+j.principal+". Opening your dashboard…");
    var entry=await api("/api/app-entry");
    if(entry.entry) window.location.href=entry.entry;
  }catch(e){ setOut("Error: "+e.message); }
}
async function logout(){
  try{ await api("/api/logout", {}); }catch(e){}
  token=""; principal="";
  localStorage.removeItem("tap_token"); localStorage.removeItem("tap_principal");
  setOut("Signed out.");
}
window.addEventListener("online", function(){ netbar(false); loadTiers(); syncOutbox(); });
window.addEventListener("offline", function(){ netbar(true, offlineNote()); });
if(principal){ var w=document.getElementById("who"); if(w) w.textContent="Signed in as "+principal; }
loadTiers();

/* Offline outbox: show the queue, and sync it whenever we are back
   online. A synced offline signup hands us its token (the account
   only exists after the sync), so adopt it here. */
function adoptSyncedSignup(){
  var results = (TapOutbox.lastResults && TapOutbox.lastResults()) || [];
  results.forEach(function(res){
    if(res.status === "synced" && res.kind === "signup" && res.result && res.result.token){
      token = res.result.token; principal = res.result.principal;
      localStorage.setItem("tap_token", token); localStorage.setItem("tap_principal", principal);
      var w2=document.getElementById("who"); if(w2) w2.textContent="Signed in as "+principal;
      setOut("Welcome, "+res.result.artist_id+". Your account is on Try (free).");
    }
  });
}
function syncOutbox(){
  if(!navigator.onLine) return;
  TapOutbox.sync(token).then(function(){ adoptSyncedSignup(); }).catch(function(){});
}
TapOutbox.render();
syncOutbox();
