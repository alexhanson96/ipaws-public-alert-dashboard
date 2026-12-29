import { sendPushNotification } from "@mmmike/web-push/send";

const NWS_URL = "https://api.weather.gov/alerts/active";
const GITHUB_URL = "https://api.github.com/rate_limit";
const FEMA_EAS_URL = "https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest/eas/recent/";
const FEMA_WEA_URL = "https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE/rest/PublicWEA/recent/";
const SUPABASE_URL = "https://fpaoeshrqmppbmgahgix.supabase.co";
const NWS_HEADERS = {
  "Accept": "application/geo+json, application/json",
  "User-Agent": "IPAWS-Alert-Dashboard/1.0 (https://github.com/alexhanson96/ipaws-public-alert-dashboard)"
};

async function checkService(url, options = {}) {
  try {
    const response = await fetch(url, { ...options, signal: AbortSignal.timeout(15000) });
    const body = await response.text();
    if (!response.ok) return { online: false, status: response.status, error: body.slice(0, 1000) };
    return { online: true, status: response.status };
  } catch (error) {
    return { online: false, status: 0, error: error.message || String(error) };
  }
}
async function getHealth() {
  const timestamp = new Date(Date.now() - 5 * 60 * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
  const [nws, github, eas, publicWea] = await Promise.all([
    checkService(NWS_URL, { headers: NWS_HEADERS }),
    checkService(GITHUB_URL, { headers: { "Accept": "application/vnd.github+json", "User-Agent": "IPAWS-Alert-Dashboard/1.0 (https://github.com/alexhanson96/ipaws-public-alert-dashboard)" } }),
    checkService(FEMA_EAS_URL + timestamp),
    checkService(FEMA_WEA_URL + timestamp)
  ]);
  return { checkedAt: new Date().toISOString(), nws, github, fema: { online: eas.online && publicWea.online, eas, publicWea } };
}
function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data, null, 2), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store",
      "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type" }
  });
}
function pushResponse(data,status=200){
  return new Response(JSON.stringify(data),{status,headers:{
    "Content-Type":"application/json; charset=utf-8","Cache-Control":"no-store",
    "Access-Control-Allow-Origin":"https://ipawsalerts.app","Vary":"Origin"
  }});
}
function requirePushConfig(env){
  if(!env.SUPABASE_SERVICE_ROLE_KEY||!env.VAPID_PUBLIC_KEY||!env.VAPID_PRIVATE_KEY||!env.VAPID_SUBJECT){
    throw new Error("Push service secrets are not fully configured.");
  }
}
function supabaseHeaders(env,extra={}){
  return {"apikey":env.SUPABASE_SERVICE_ROLE_KEY,"Authorization":"Bearer "+env.SUPABASE_SERVICE_ROLE_KEY,
    "Content-Type":"application/json",...extra};
}
async function supabaseRequest(env,path,options={}){
  try{
    const response=await fetch(SUPABASE_URL+"/rest/v1/"+path,{...options,headers:supabaseHeaders(env,options.headers||{})});
    if(!response.ok)throw new Error("HTTP "+response.status+": "+(await response.text()).slice(0,500));
    if(response.status===204)return null;
    const text=await response.text();
    return text?JSON.parse(text):null;
  }catch(error){
    throw new Error("Supabase request failed for "+path+": "+(error?.message||String(error)));
  }
}
function validOrigin(request){
  const origin=request.headers.get("Origin");
  return !origin||origin==="https://ipawsalerts.app";
}
function alertCategory(row){
  const source=String(row.source||"").toUpperCase(),type=String(row.alert_type||"").toUpperCase();
  const cap=JSON.stringify(row.raw_cap||{});
  const issuingMetadata=[row.sender||"",cap].join(" ");
  // A NWS-issued alert can be distributed through FEMA WEA; do not treat it
  // as a FEMA-originated IPAWS alert for this initial push test.
  if(/\bNWS\b|NATIONAL WEATHER SERVICE|NOAA\.GOV|W-NWS/i.test(issuingMetadata)||source.includes("NWS")||type==="NWS")return "";
  if(source.includes("PUBLICWEA")||source.includes("WEA")||type==="WEA")return "WEA";
  if(source.includes("EAS")||type==="EAS"||type==="CEM"||type==="RWT")return "EAS";
  return "";
}
const stateFips={"01":"AL","02":"AK","04":"AZ","05":"AR","06":"CA","08":"CO","09":"CT","10":"DE","11":"DC","12":"FL","13":"GA","15":"HI","16":"ID","17":"IL","18":"IN","19":"IA","20":"KS","21":"KY","22":"LA","23":"ME","24":"MD","25":"MA","26":"MI","27":"MN","28":"MS","29":"MO","30":"MT","31":"NE","32":"NV","33":"NH","34":"NJ","35":"NM","36":"NY","37":"NC","38":"ND","39":"OH","40":"OK","41":"OR","42":"PA","44":"RI","45":"SC","46":"SD","47":"TN","48":"TX","49":"UT","50":"VT","51":"VA","53":"WA","54":"WV","55":"WI","56":"WY","60":"AS","66":"GU","69":"MP","72":"PR","78":"VI"};
function alertStates(row){
  const found=new Set();
  const add=value=>{
    const text=String(value||"").trim().toUpperCase();
    text.split(/[,;\s]+/).forEach(part=>{
      if(stateFips[part.padStart(2,"0")])found.add(stateFips[part.padStart(2,"0")]);
      else if(/^[A-Z]{2}$/.test(part))found.add(part);
      const ugc=part.match(/^([A-Z]{2})Z\d{3}$/);if(ugc)found.add(ugc[1]);
    });
  };
  add(row.state);add(row.state_code);add(row.county_code);
  const geo=row.geocode;
  if(typeof geo==="string")add(geo);
  else if(geo&&typeof geo==="object")add(JSON.stringify(geo));
  return [...found];
}
function isTestAlert(row){
  const event=[row.event,row.event_code,row.headline].filter(Boolean).join(" ").toUpperCase();
  return /\b(RWT|RMT|DMO)\b/.test(event)||/\b(TEST|EXERCISE|DRILL)\b/.test(event);
}
function alertLocation(row){
  return [row.county,row.state].filter(Boolean).join(", ")||String(row.area_description||"United States").slice(0,100);
}
function weaShortText(row){
  const raw=row.raw_cap||{};
  const infos=Array.isArray(raw.info)?raw.info:(raw.info?[raw.info]:[]);
  for(const info of infos){
    const parameters=Array.isArray(info?.parameter)?info.parameter:(info?.parameter?[info.parameter]:[]);
    for(const parameter of parameters){
      const name=String(parameter?.valueName?.["#text"]??parameter?.valueName??parameter?.valuename?.["#text"]??parameter?.valuename??"").trim().toUpperCase();
      if(name!=="CMAMTEXT")continue;
      const value=parameter?.value?.["#text"]??parameter?.value;
      if(typeof value==="string"&&value.trim())return value.trim().replace(/\\s+/g," ").slice(0,90);
    }
  }
  return "";
}
async function sendToSubscription(env,record,payload){
  return await sendPushNotification(record.subscription,payload,{
    publicKey:env.VAPID_PUBLIC_KEY,privateKey:env.VAPID_PRIVATE_KEY,subject:env.VAPID_SUBJECT
  });
}
async function handlePushApi(request,env){
  if(!validOrigin(request))return pushResponse({error:"Origin not allowed."},403);
  const url=new URL(request.url);
  if(request.method==="OPTIONS")return new Response(null,{status:204,headers:{
    "Access-Control-Allow-Origin":"https://ipawsalerts.app","Access-Control-Allow-Methods":"GET, POST, OPTIONS",
    "Access-Control-Allow-Headers":"Content-Type","Access-Control-Max-Age":"86400","Vary":"Origin"
  }});
  if(url.pathname==="/api/push/diagnostics"&&request.method==="GET"){
    const present=value=>typeof value==="string"&&value.trim().length>0;
    return pushResponse({
      diagnostics:"push-config-v1",
      bindings:{
        VAPID_PUBLIC_KEY:{present:present(env.VAPID_PUBLIC_KEY),length:present(env.VAPID_PUBLIC_KEY)?env.VAPID_PUBLIC_KEY.length:0},
        VAPID_PRIVATE_KEY:{present:present(env.VAPID_PRIVATE_KEY)},
        VAPID_SUBJECT:{present:present(env.VAPID_SUBJECT)},
        SUPABASE_SERVICE_ROLE_KEY:{present:present(env.SUPABASE_SERVICE_ROLE_KEY)}
      }
    });
  }
  if(url.pathname==="/api/push/config"&&request.method==="GET"){
    return env.VAPID_PUBLIC_KEY?pushResponse({publicKey:env.VAPID_PUBLIC_KEY}):pushResponse({error:"Push keys have not been configured."},503);
  }
  try{requirePushConfig(env);}catch(error){return pushResponse({error:error.message},503);}
  if(request.method!=="POST")return pushResponse({error:"Method not allowed."},405);
  let body;try{body=await request.json();}catch(_){return pushResponse({error:"Invalid JSON body."},400);}
  try{
    if(url.pathname==="/api/push/preferences"){
      // The caller must possess this device's complete PushSubscription, not
      // merely a subscription ID. Never return endpoints, auth keys, or other
      // subscribers' data, and never put private preferences in public caches.
      const sub=body?.subscription;
      if(!sub||typeof sub.endpoint!=="string"||!sub.endpoint.startsWith("https://")||sub.endpoint.length>4096||
         typeof sub.keys?.p256dh!=="string"||!sub.keys.p256dh||typeof sub.keys?.auth!=="string"||!sub.keys.auth)
        return pushResponse({error:"The browser supplied an invalid push subscription."},400);
      let rows;
      try{
        const query=new URLSearchParams({select:"subscription,states,categories,include_tests",endpoint:"eq."+sub.endpoint,limit:"1"});
        rows=await supabaseRequest(env,"push_subscriptions?"+query.toString());
      }catch(_){
        // Do not log the push endpoint (a device-specific capability URL).
        console.error("Push preference lookup failed.");
        return pushResponse({error:"Unable to load saved push preferences."},503);
      }
      const record=rows?.[0],keys=record?.subscription?.keys;
      if(!keys||keys.p256dh!==sub.keys.p256dh||keys.auth!==sub.keys.auth)return pushResponse({registered:false});
      return pushResponse({registered:true,preferences:{states:Array.isArray(record.states)?record.states:[],categories:Array.isArray(record.categories)?record.categories:[],include_tests:record.include_tests===true}});
    }
    if(url.pathname==="/api/push/subscribe"){
      const sub=body.subscription;
      if(!sub||typeof sub.endpoint!=="string"||!sub.endpoint.startsWith("https://")||!sub.keys?.p256dh||!sub.keys?.auth)
        return pushResponse({error:"The browser supplied an invalid push subscription."},400);
      const states=Array.isArray(body.states)?[...new Set(body.states.map(x=>String(x).toUpperCase()).filter(x=>/^[A-Z]{2}$/.test(x)))].slice(0,60):[];
      const categories=Array.isArray(body.categories)?[...new Set(body.categories.filter(x=>["WEA","EAS","NWS"].includes(x)))]:[];
      if(!states.length)return pushResponse({error:"Select at least one state."},400);
      if(!categories.length)return pushResponse({error:"Select at least one alert category."},400);
      const record={endpoint:sub.endpoint,subscription:sub,states,categories,include_tests:body.include_tests===true,
        user_agent:String(body.user_agent||"").slice(0,300),updated_at:new Date().toISOString()};
      await supabaseRequest(env,"push_subscriptions?on_conflict=endpoint",{method:"POST",
        headers:{"Prefer":"resolution=merge-duplicates,return=minimal"},body:JSON.stringify(record)});
      return pushResponse({ok:true,message:"This device is subscribed.",preferences:{states:record.states,categories:record.categories,include_tests:record.include_tests}});
    }
    if(url.pathname==="/api/push/unsubscribe"){
      if(typeof body.endpoint!=="string"||!body.endpoint.startsWith("https://"))return pushResponse({error:"Invalid endpoint."},400);
      await supabaseRequest(env,"push_subscriptions?endpoint=eq."+encodeURIComponent(body.endpoint),{method:"DELETE"});
      return pushResponse({ok:true});
    }
    if(url.pathname==="/api/push/test"){
      if(typeof body.endpoint!=="string"||!body.endpoint.startsWith("https://"))return pushResponse({error:"Invalid endpoint."},400);
      const rows=await supabaseRequest(env,"push_subscriptions?select=id,subscription&endpoint=eq."+encodeURIComponent(body.endpoint)+"&limit=1");
      if(!rows?.length)return pushResponse({error:"This device is not registered. Enable push alerts first."},404);
      const delivered=await sendToSubscription(env,rows[0],{title:"IPAWS Alerts — Test Notification",
        body:"Push notifications are working on this device. You are ready for the private test.",
        url:"https://ipawsalerts.app/",tag:"ipaws-push-test"});
      if(!delivered){await supabaseRequest(env,"push_subscriptions?id=eq."+encodeURIComponent(rows[0].id),{method:"DELETE"});return pushResponse({error:"The browser push service reports that this subscription has expired."},410);}
      return pushResponse({ok:true});
    }
    return pushResponse({error:"Unknown push endpoint."},404);
  }catch(error){console.error("Push API error:",error);return pushResponse({error:error.message||"Push request failed."},500);}
}
async function processPushAlerts(env){
  requirePushConfig(env);
  const now=new Date(),cutoff=new Date(now.getTime()-30*60*1000).toISOString();
  const query=new URLSearchParams({select:"id,cap_identifier,event,event_code,alert_type,headline,state,state_code,county,county_code,area_description,geocode,source,sender,raw_cap,issued_at,expires_at,created_at,status,description",
    // Filter known NWS rows at the database, retaining the existing
    // sender/raw CAP check for NWS-originated alerts carried through IPAWS.
    and:"(or(source.is.null,source.not.ilike.*NWS*),or(alert_type.is.null,alert_type.not.ilike.NWS))",
    created_at:"gte."+cutoff,status:"eq.active",expires_at:"gt."+now.toISOString(),order:"created_at.asc",limit:"250"});
  const [alerts,subscriptions]=await Promise.all([
    supabaseRequest(env,"alerts?"+query.toString()),
    supabaseRequest(env,"push_subscriptions?select=id,endpoint,subscription,states,categories,include_tests")
  ]);
  if(!alerts?.length||!subscriptions?.length)return;
  for(const alert of alerts){
    const category=alertCategory(alert);if(!category)continue;
    const states=alertStates(alert);
    const key=String(alert.cap_identifier||alert.id);
    for(const record of subscriptions){
      const prefs=Array.isArray(record.categories)?record.categories:[];
      if(!prefs.includes(category))continue;
      if(isTestAlert(alert)&&record.include_tests!==true)continue;
      const wanted=Array.isArray(record.states)?record.states:[];
      if(!wanted.some(state=>states.includes(state)))continue;
      const existing=await supabaseRequest(env,"push_deliveries?select=id&subscription_id=eq."+encodeURIComponent(record.id)+"&alert_key=eq."+encodeURIComponent(key)+"&limit=1");
      if(existing?.length)continue;
      const event=String(alert.event||alert.headline||"Emergency alert").slice(0,100);
      const title=category==="NWS"?"New NWS Alert":category==="WEA"?"New Wireless Emergency Alert":"New Emergency Alert System Alert";
      const context=[event,alertLocation(alert)].filter(Boolean).join(" — ").slice(0,140);
      const shortText=category==="WEA"?weaShortText(alert):"";
      const body=shortText?context+"\n"+shortText:context.slice(0,170);
      try{
        const delivered=await sendToSubscription(env,record,{title,body,url:"https://ipawsalerts.app/?alert="+encodeURIComponent(alert.id),tag:"ipaws-alert-"+String(alert.id)});
        if(!delivered){
          await supabaseRequest(env,"push_subscriptions?id=eq."+encodeURIComponent(record.id),{method:"DELETE"});
          continue;
        }
        await supabaseRequest(env,"push_deliveries",{method:"POST",headers:{"Prefer":"return=minimal"},
          body:JSON.stringify({subscription_id:record.id,alert_key:key})});
      }catch(error){
        console.error("Could not deliver push alert:",JSON.stringify({
          alertKey:key,
          subscriptionId:record.id,
          message:error?.message||String(error),
          stack:error?.stack||null
        }));
      }
    }
  }
}

async function purgeExpiredNwsAlerts(env){
  if(!env.SUPABASE_SERVICE_ROLE_KEY)return;
  // Keep native NWS alerts for 24 hours after expiration. Select at most
  // 200 IDs per run so cleanup cannot issue an unbounded DELETE.
  const cutoff=new Date(Date.now()-24*60*60*1000).toISOString();
  const filters={
    source:"eq.NWS",
    expires_at:"lt."+cutoff
  };
  const candidates=await supabaseRequest(env,"alerts?"+new URLSearchParams({
    select:"id",
    ...filters,
    order:"expires_at.asc,id.asc",
    limit:"200"
  }).toString());
  if(!Array.isArray(candidates))throw new Error("Unexpected NWS cleanup candidate response.");
  if(!candidates.length)return;
  // Validate IDs before constructing the PostgREST in() filter. Abort on any
  // unexpected response instead of sending an incomplete or unbounded delete.
  const ids=[...new Set(candidates.map(row=>{
    const id=row?.id;
    if(typeof id==="number"&&Number.isSafeInteger(id)&&id>=0)return String(id);
    if(typeof id==="string"&&(/^\d+$/.test(id)||/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)))return id;
    throw new Error("Invalid NWS cleanup candidate ID.");
  }))];
  if(ids.length>200)throw new Error("NWS cleanup batch exceeded its configured limit.");
  // Recheck source and expiration at deletion time in case the publisher
  // updated an alert after the candidate query. Never delete IPAWS sources.
  const deleted=await supabaseRequest(env,"alerts?"+new URLSearchParams({
    select:"id",
    ...filters,
    id:"in.("+ids.join(",")+")"
  }).toString(),{
    method:"DELETE",
    headers:{"Prefer":"return=representation"}
  });
  if(Array.isArray(deleted)&&deleted.length){
    console.log("Expired NWS alerts deleted:",deleted.length);
  }
}

// Public read-only API: use the existing browser publishable key (RLS applies),
// never the service-role key or any subscription data in shared caches.
const PUBLIC_ALERT_KEY="sb_publishable_MaRcElxYWOIVPV3xSBXJWg_R8wWcB9G";
const PUBLIC_ALERT_COLUMNS="id,cap_identifier,sender,source,event,event_code,alert_type,headline,description,instruction,state,state_code,county,county_code,area_description,geocode,polygon,circle,issued_at,effective_at,expires_at,status,updated_at,created_at,raw_cap";
const PUBLIC_ARCHIVE_FEMA="(alert_type.eq.WEA,alert_type.eq.EAS,source.ilike.*FEMA*)";
const PUBLIC_ARCHIVE_NWS="(source.eq.NWS,alert_type.eq.NWS)";
const PUBLIC_MINUTE=60000;
const PUBLIC_MAX_PAGES=20;
const publicLoads=new Map();

async function publicAlertRequest(params,options={}){
  const result=await fetch(SUPABASE_URL+"/rest/v1/alerts?"+params.toString(),{
    ...options,headers:{apikey:PUBLIC_ALERT_KEY,Authorization:"Bearer "+PUBLIC_ALERT_KEY,...(options.headers||{})}
  });
  if(!result.ok)throw new Error("Public alert database HTTP "+result.status);
  return result;
}
function validPublicId(id){
  return (typeof id==="number"&&Number.isSafeInteger(id)&&id>=0)||
    (typeof id==="string"&&(/^\d+$/.test(id)||/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)));
}
async function readPublicAlertRows(filters){
  const rows=[];
  let lastId=null;
  for(let page=0;page<PUBLIC_MAX_PAGES;page++){
    const params=new URLSearchParams({select:PUBLIC_ALERT_COLUMNS,order:"id.asc",limit:"1000",...filters});
    if(lastId!==null)params.set("id","gt."+lastId);
    const result=await publicAlertRequest(params);
    const batch=await result.json();
    if(!Array.isArray(batch))throw new Error("Unexpected public alert database response");
    rows.push(...batch);
    if(batch.length<1000)return rows;
    const next=batch[batch.length-1]?.id;
    if(!validPublicId(next)||String(lastId)===String(next))throw new Error("Invalid public alert page cursor");
    lastId=next;
  }
  throw new Error("Too many alerts in the requested range; narrow the date range");
}
function publicIso(ms){return new Date(ms).toISOString();}
function publicDate(value){
  if(!value)return "";
  const ms=Date.parse(value);
  if(!Number.isFinite(ms)||!/^\d{4}-\d{2}-\d{2}T/.test(value))throw new Error("Invalid archive date");
  return publicIso(ms);
}
async function publicArchiveCount(asOf){
  const now=publicIso(asOf),cutoff=publicIso(asOf-72*60*60*1000);
  // Former client count used expires_at, then updated_at, then issued_at;
  // count on the database without transferring historical alert bodies.
  const params=new URLSearchParams({select:"id",limit:"1",or:
    "(and(expires_at.gte."+cutoff+",expires_at.lte."+now+"),"+
    "and(expires_at.is.null,status.not.eq.active,or(and(updated_at.gte."+cutoff+",updated_at.lte."+now+"),"+
    "and(updated_at.is.null,issued_at.gte."+cutoff+",issued_at.lte."+now+"))))"});
  const result=await publicAlertRequest(params,{method:"HEAD",headers:{Prefer:"count=exact"}});
  const total=(result.headers.get("Content-Range")||"").match(/\/(\d+)$/);
  if(!total)throw new Error("Archive count unavailable");
  return Number(total[1]);
}
async function publicAlertPayload(mode,asOf,options){
  const now=publicIso(asOf);
  if(mode==="count")return {mode,asOf,count:await publicArchiveCount(asOf)};
  if(mode==="snapshot"){
    const filters={and:"(or(status.eq.active,status.is.null),or(expires_at.is.null,expires_at.gt."+now+"))"};
    return {mode,asOf,rows:await readPublicAlertRows(filters)};
  }
  if(mode==="delta"){
    // Overlap one minute to account for publisher/query timing.
    // Include inactive updates (cancel/supersede) as well as new active alerts.
    const since=publicIso(options.since-PUBLIC_MINUTE);
    const filters={or:"(updated_at.gte."+since+",created_at.gte."+since+")"};
    return {mode,asOf,rows:await readPublicAlertRows(filters)};
  }
  const section=options.section,clauses=[
    "or("+(section==="fema"?PUBLIC_ARCHIVE_FEMA:PUBLIC_ARCHIVE_NWS).slice(1,-1)+")",
    "or(status.not.eq.active,expires_at.lte."+now+")"
  ];
  if(section==="fema")clauses.push("or(alert_type.not.eq.NWS,alert_type.is.null)");
  if(section==="nws"){
    const cutoff=publicIso(asOf-2*60*60*1000);
    clauses.push("or(expires_at.gte."+cutoff+",and(expires_at.is.null,issued_at.gte."+cutoff+"))");
  }
  if(options.from)clauses.push("issued_at.gte."+options.from);
  else if(!options.to&&section==="fema")clauses.push("issued_at.gte."+publicIso(asOf-24*60*60*1000));
  if(options.to)clauses.push("issued_at.lte."+options.to);
  return {mode,asOf,rows:await readPublicAlertRows({and:"("+clauses.join(",")+")"})};
}
function publicAlertResponse(payload,cacheStatus){
  return new Response(JSON.stringify(payload),{headers:{"Content-Type":"application/json; charset=utf-8","Cache-Control":"no-store","X-IPAWS-Cache":cacheStatus}});
}
async function handlePublicAlerts(request){
  if(request.method!=="GET")return jsonResponse({error:"Method not allowed"},405);
  const url=new URL(request.url);
  let mode=url.searchParams.get("mode")||"snapshot";
  const now=Date.now(),asOf=Math.floor(now/PUBLIC_MINUTE)*PUBLIC_MINUTE;
  const options={};
  if(!["snapshot","delta","archive","count"].includes(mode))return jsonResponse({error:"Invalid public alert request"},400);
  if(mode==="delta"){
    const input=url.searchParams.get("since");
    const value=Number(input);
    if(!input||!Number.isSafeInteger(value)||value<=0||value>now+PUBLIC_MINUTE)return jsonResponse({error:"Invalid update cursor"},400);
    options.since=Math.floor(value/PUBLIC_MINUTE)*PUBLIC_MINUTE;
    if(options.since>asOf)options.since=asOf;
    if(asOf-options.since>20*PUBLIC_MINUTE){mode="snapshot";delete options.since;}
  }
  if(mode==="archive"){
    options.section=url.searchParams.get("section");
    if(!["fema","nws"].includes(options.section))return jsonResponse({error:"Invalid archive section"},400);
    try{
      options.from=publicDate(url.searchParams.get("from"));
      options.to=publicDate(url.searchParams.get("to"));
      if(options.from&&options.to&&options.from>options.to)throw new Error("Invalid archive range");
    }catch(error){return jsonResponse({error:error.message},400);}
  }
  // Canonical keys, without user headers or arbitrary database query fields.
  // Minute buckets align callers and keep fresh data bounded to the same epoch.
  const cacheKey=new Request("https://ipawsalerts.app/_public-alert-cache/v1?"+new URLSearchParams({mode,asOf:String(asOf),...options}).toString());
  const cache=globalThis.caches?.default;
  try{
    const cached=await cache?.match(cacheKey);
    if(cached)return new Response(cached.body,{headers:{"Content-Type":"application/json; charset=utf-8","Cache-Control":"no-store","X-IPAWS-Cache":"HIT"}});
  }catch(error){console.warn("Public alert cache read failed:",error.message);}
  // Coalesce concurrent requests in this isolate; Cloudflare shares successful
  // results within each cache location. Never cache a failed database response.
  let inFlight=publicLoads.get(cacheKey.url);
  const shared=!!inFlight;
  if(!inFlight){
    inFlight=(async()=>{
      const payload=await publicAlertPayload(mode,asOf,options);
      if(cache){
        try{await cache.put(cacheKey,new Response(JSON.stringify(payload),{headers:{"Content-Type":"application/json; charset=utf-8","Cache-Control":"public, max-age=60"}}));}
        catch(error){console.warn("Public alert cache write failed:",error.message);}
      }
      return payload;
    })();
    publicLoads.set(cacheKey.url,inFlight);
  }
  try{return publicAlertResponse(await inFlight,shared?"SHARED":"MISS");}
  catch(error){
    console.error("Public alert API failed:",error.message);
    return jsonResponse({error:error.message.includes("narrow the date range")?error.message:"Unable to retrieve current public alert data."},503);
  }finally{
    if(publicLoads.get(cacheKey.url)===inFlight)publicLoads.delete(cacheKey.url);
  }
}

export default {
  async scheduled(controller,env,ctx){
    ctx.waitUntil(processPushAlerts(env).catch(error=>{
      console.error("Scheduled push delivery failed:",JSON.stringify({message:error?.message||String(error),stack:error?.stack||null}));
    }));
    // Keep minute-by-minute push delivery; run one bounded cleanup every five minutes.
    if(new Date(controller.scheduledTime).getUTCMinutes()%5===0){
      ctx.waitUntil(purgeExpiredNwsAlerts(env).catch(error=>{
        console.error("Expired NWS alert cleanup failed:",JSON.stringify({message:error?.message||String(error),stack:error?.stack||null}));
      }));
    }
  },
  async fetch(request,env){
    const url=new URL(request.url);
    // Minnesota-only page is retired. Keep the domain useful without its
    // old one-minute database, weather, road and airport polling.
    if(url.hostname.toLowerCase()==="mn.ipawsalerts.app"||url.pathname==="/mn"||url.pathname.startsWith("/mn/")){
      return Response.redirect("https://ipawsalerts.app/",302);
    }
    if(url.pathname==="/api/public-alerts")return handlePublicAlerts(request);
    if(url.pathname.startsWith("/api/push/"))return handlePushApi(request,env);
    if(request.method==="OPTIONS")return new Response(null,{status:204,headers:{
      "Access-Control-Allow-Origin":"*","Access-Control-Allow-Methods":"GET, OPTIONS","Access-Control-Allow-Headers":"Content-Type"}});
    if(url.pathname==="/api/mndot-wzdx"||url.pathname==="/api/faa-airports"){
      return jsonResponse({error:"Minnesota dashboard has been retired."},410);
    }
    if(url.pathname==="/health"){
      if(request.method!=="GET")return jsonResponse({error:"Method not allowed"},405);
      return jsonResponse(await getHealth());
    }
    if(env.ASSETS){
      return env.ASSETS.fetch(request);
    }
    return new Response("Static assets binding is unavailable.",{status:500});
  }
};
