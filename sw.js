// The notification click is persisted locally because an iOS Home Screen app
// can be suspended on lock and miss a navigation or a postMessage event.
const PUSH_TAP_CACHE="ipaws-push-taps-v1";
const PUSH_TAP_PATH="/__ipaws_push_tap__/";
function tapCacheKey(token){return new URL(PUSH_TAP_PATH+token,self.location.origin).href;}
async function rememberPushTap(message){
  try{
    const cache=await caches.open(PUSH_TAP_CACHE);
    await cache.put(tapCacheKey(message.token),new Response(JSON.stringify(message),{headers:{"Content-Type":"application/json"}}));
    return true;
  }catch(error){console.warn("Unable to remember notification tap:",error);return false;}
}
self.addEventListener("push",event=>{
  let payload={};
  try{payload=event.data?event.data.json():{};}catch(_){payload={title:"IPAWS Alert",body:"A new emergency alert is available.",url:"/"};}
  event.waitUntil(self.registration.showNotification(payload.title||"IPAWS Alert",{
    body:payload.body||"A new public alert is available.",
    tag:payload.tag||"ipaws-alert",
    data:{url:payload.url||"/"},
    renotify:false
  }));
});
self.addEventListener("notificationclick",event=>{
  event.notification.close();
  let target;
  try{target=new URL(event.notification.data?.url||"/",self.location.origin);}catch(_){target=new URL("/",self.location.origin);}
  if(target.origin!==self.location.origin)target=new URL("/",self.location.origin);
  const tappedAt=Date.now();
  const token=crypto.randomUUID?.()||`${tappedAt}-${Math.random().toString(36).slice(2)}`;
  const alertId=target.searchParams.get("alert");
  if(alertId){target.searchParams.set("pushTap",token);target.searchParams.set("pushTapAt",String(tappedAt));}
  const message={type:"OPEN_PUSH_ALERT",url:target.href,token,tappedAt};
  event.waitUntil((async()=>{
    // Start the local handoff before waking the app; do not block focus on disk I/O.
    const saved=alertId?rememberPushTap(message):Promise.resolve(false);
    let existing;
    try{
      const clients=await self.clients.matchAll({type:"window",includeUncontrolled:true});
      existing=clients.find(client=>{const url=new URL(client.url);return url.origin===target.origin&&url.pathname==="/";});
    }catch(error){console.warn("Unable to find existing alert dashboard:",error);}
    if(existing){
      try{
        // Focusing first avoids navigating a suspended page and then posting
        // into a newly created document that has not registered its listener.
        const destination=await existing.focus()||existing;
        try{destination.postMessage(message);}catch(error){console.warn("Unable to message alert dashboard:",error);}
        if(await saved||!alertId)return destination;
        // Local storage might be blocked. Retain a direct URL fallback.
        try{return await destination.navigate(target.href)||destination;}catch(_){return destination;}
      }catch(error){console.warn("Unable to focus alert dashboard:",error);}
    }
    // Cold start, or focus failure; pass the alert ID in the launch URL as well.
    try{return await self.clients.openWindow(target.href);}finally{await saved;}
  })());
});
self.addEventListener("install",event=>self.skipWaiting());
self.addEventListener("activate",event=>event.waitUntil(self.clients.claim()));
