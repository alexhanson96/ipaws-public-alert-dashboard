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
  event.waitUntil(self.clients.matchAll({type:"window",includeUncontrolled:true}).then(clients=>{
    const existing=clients.find(client=>new URL(client.url).origin===target.origin);
    return existing?existing.navigate(target.href).then(client=>client?.focus()):self.clients.openWindow(target.href);
  }));
});
self.addEventListener("install",event=>self.skipWaiting());
self.addEventListener("activate",event=>event.waitUntil(self.clients.claim()));
