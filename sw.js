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
  const target=new URL(event.notification.data?.url||"/",self.location.origin);
  event.waitUntil(self.clients.matchAll({type:"window",includeUncontrolled:true}).then(async clients=>{
    const existing=clients.find(client=>new URL(client.url).origin===target.origin);
    if(!existing)return self.clients.openWindow(target.href);
    const navigated=await existing.navigate(target.href);
    const destination=navigated||existing;
    destination.postMessage({type:"OPEN_PUSH_ALERT",url:target.href});
    await destination.focus();
    return destination;
  }));
});
self.addEventListener("install",event=>self.skipWaiting());
self.addEventListener("activate",event=>event.waitUntil(self.clients.claim()));
